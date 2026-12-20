"""Profile-local Hermes plugins. The caller resolves and validates the live profile home."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path

import hermes_cli
from hermes_cli.left_core_migration import legacy_plugin_alias
from hermes_cli.plugin_identity import plugin_identity
from hermes_cli.plugins_manifest import MANIFEST_FILES, package_manifest_version
from hermes_constants import PROFILE_ID_RE
from pm.plugin_declarations import read_python_declaration
from pm.plugins_state import read_home_selection


_WRITER = threading.Lock()
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")


def _check(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise ValueError("Unsafe plugin files.")
    return info


def _missing_shared_link(home: Path, tree: Path) -> bool:
    # A removed shared package can leave a dangling profile junction. Ignore only
    # that exact absent sibling, without following it or accepting live links.
    if home.parent.name != "profiles" or not (tree.is_symlink() or
            getattr(tree, "is_junction", lambda: False)()):
        return False
    shared = home.parent.parent / "plugins" / tree.name
    target = Path(os.readlink(tree).removeprefix("\\\\?\\"))
    if target != shared:
        return False
    _check(shared.parent)
    return _check(shared) is None


def _inventory(home, bot):
    if os.environ.get("HERMES_CONFIG_BACKEND", "").strip().lower() not in ("", "file"):
        raise ValueError("Local profiles only.")
    stamps = []

    def checked(path, limit=1 << 20):
        info = _check(path)
        if info is None:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("Invalid settings file.")
        stamps.append((str(path.relative_to(home)), info.st_ino, info.st_mtime_ns, info.st_size))
        return True

    checked(home / "config.yaml", 8 << 20)
    config = read_home_selection(home) or {}
    selection = config.get("plugins") or {}
    enabled = set(selection.get("enabled") or ())
    disabled = set(selection.get("disabled") or ())
    rows: list[dict] = []
    base = home / "plugins"
    conflicts = set()
    if _check(base):
        checked(base / ".install-metadata.json", 8 << 20)
    for tree in sorted(base.iterdir()) if _check(base) else ():
        if _missing_shared_link(home, tree) or not stat.S_ISDIR(_check(tree).st_mode):
            continue
        if not any(checked(tree / f) for f in MANIFEST_FILES):
            continue
        checked(tree / "pyproject.toml")
        checked(tree / "__init__.py", 8 << 20)
        declaration = read_python_declaration(tree)
        manifest = declaration.manifest
        name = manifest.get("name")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            continue
        # The CLI resolves flat trees by manifest name, with the last claim winning.
        # A differently named directory must not be able to hijack a visible toggle.
        if name != tree.name:
            conflicts.add(name)
            continue
        aliases = plugin_identity(name)
        provider = manifest.get("kind") == "model-provider"
        memory = (config.get("memory") or {}).get("provider") in aliases
        active = bool((provider or memory or aliases & enabled) and not aliases & disabled)
        reason = ""
        if bot == "default" and name.casefold() == "agent-model":
            reason = "Required by this dashboard."
        elif provider or memory:
            reason = "Manage providers in Hermes."
        elif not active and (declaration.requirements or declaration.pyproject_installs):
            reason = "Review dependencies in the Hermes CLI before enabling."
        elif not active and manifest.get("capabilities"):
            reason = "Review capabilities in the Hermes CLI before enabling."
        version = package_manifest_version(tree)
        rows.append(dict(name=name, version=version if re.fullmatch(r"[a-zA-Z0-9.+_-]{1,64}", version) else "",
                         enabled=active, locked=bool(reason), reason=reason))
    for row in rows:
        name = row["name"]
        if name in conflicts or legacy_plugin_alias(name) not in ("", name):
            row.update(locked=True, reason="Ambiguous plugin identity. Review in Hermes.")
    version = (bot, sorted(enabled), sorted(disabled), stamps, rows)
    return {"plugins": rows, "revision": hashlib.sha256(json.dumps(version).encode()).hexdigest()}


def snapshot(home: Path, bot: str) -> dict:
    """Read selection and declarations, never import or register installed plugins."""
    try:
        return _inventory(home, bot)
    except Exception:
        raise RuntimeError("Cannot read local plugin settings safely.") from None


def _check_cli_files(home):
    # The native CLI can discover sibling plugins and activate code. Check below
    # manifest depth too, but only on a write; never follow a directory link.
    for filename in (".env", "config.yaml.lock"):
        _check(home / filename)
    pending = [home / "plugins"]
    remaining = 50_000
    while pending:
        directory = pending.pop()
        if not stat.S_ISDIR(_check(directory).st_mode):
            raise ValueError("Invalid plugin tree.")
        for path in directory.iterdir():
            remaining -= 1
            if remaining < 0:
                raise ValueError("Plugin trees too large for this editor.")
            if directory == home / "plugins" and _missing_shared_link(home, path):
                continue
            if stat.S_ISDIR(_check(path).st_mode):
                pending.append(path)


def _toggle(home, bot, name, enabled):
    root = home if bot == "default" else home.parent.parent
    # Pin both CLI and import root to this runtime, not PATH or the user's current project.
    scripts = Path(sys.executable).parent
    cli = scripts / ("hermes.exe" if os.name == "nt" else "hermes")
    argv = [str(cli)] if cli.is_file() else [
        sys.executable, "-c", "import sys; from hermes_cli.main import main; sys.exit(main())"]
    env = dict(os.environ, HERMES_HOME=str(root), HERMES_DISABLE_LAZY_INSTALLS="1",
               PYTHONPATH=str(Path(hermes_cli.__file__).resolve().parents[1]))
    return subprocess.run(
        [*argv, "-p", bot, "plugins", "enable" if enabled else "disable", name],
        cwd=scripts, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def update(home: Path, bot: str, body: dict) -> dict:
    """Apply exactly one local selection change via Hermes, verifying the persisted result."""
    if (not isinstance(body, dict) or set(body) != {"bot", "revision", "name", "enabled"}
            or not isinstance(bot, str) or not PROFILE_ID_RE.fullmatch(bot) or body["bot"] != bot
            or not isinstance(body["revision"], str) or not body["revision"]
            or not isinstance(body["name"], str) or not _NAME.fullmatch(body["name"])
            or not isinstance(body["enabled"], bool)):
        raise ValueError("Invalid plugin change.")
    name, enabled = body["name"], body["enabled"]
    with _WRITER:
        current = snapshot(home, bot)
        if current["revision"] != body["revision"]:
            raise RuntimeError("Plugin settings changed. Reload before saving.")
        row = next((p for p in current["plugins"] if p["name"] == name), None)
        if row is None or row["locked"]:
            raise ValueError("Choose a configurable installed plugin.")
        if row["enabled"] == enabled:
            return current
        try:
            _check_cli_files(home)
        except Exception:
            raise RuntimeError("Cannot safely verify the local plugin files.") from None
        if snapshot(home, bot)["revision"] != current["revision"]:
            raise RuntimeError("Plugin settings changed. Reload before saving.")
        try:
            result = _toggle(home, bot, name, enabled)
        except Exception:
            raise RuntimeError("Hermes could not complete the plugin change. Reload and check.") from None
        if result.returncode:
            raise RuntimeError("Hermes refused the plugin change. Review it in the CLI.")
        after = snapshot(home, bot)
        expected = {p["name"]: p["enabled"] for p in current["plugins"]}
        expected[name] = enabled
        if {p["name"]: p["enabled"] for p in after["plugins"]} != expected:
            raise RuntimeError("Could not verify the plugin change. Reload and check.")
        return after
