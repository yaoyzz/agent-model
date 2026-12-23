"""Turn Agent Model on in agent profiles, one group (rule card or Unassigned) at a time.

Hermes loads a profile's plugins from that profile's own ``plugins/`` directory and its own
``plugins.enabled`` list. An agent whose profile lacks Agent Model still follows the models a rule
writes into its config, but its sessions do not re-rank the shared account pool and its account-limit
errors are not classified for rotation. The dashboard button closes that gap.

Every change goes through the Hermes CLI scoped to the agent (``hermes -p <profile> plugins ...``):
the same install record, admission and activation path as a user typing it. Nothing here writes a
profile's ``config.yaml`` or plugin tree directly.

Status per profile:
  active    installed, enabled and on the same revision as this dashboard's copy
  outdated  installed from another revision: reinstalled at this copy's revision, then enabled
  disabled  installed but not in ``plugins.enabled``
  missing   not installed in the profile
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Callable, Optional

PLUGIN = "agent-model"
HOMEPAGE = "https://github.com/yaoyzz/agent-model"
RUN_TIMEOUT = 300  # a clone plus admission; Hermes' own install is the slow part
_SHA = re.compile(r"[0-9a-f]{40}")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

_lock = threading.Lock()
_jobs: dict[str, dict] = {}  # profile name -> {"state": "running"|"failed", "action", "error", "at"}
_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="agent-model-enable")


def _metadata(plugins_dir: Path) -> dict:
    try:
        data = json.loads((plugins_dir / ".install-metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    record = data.get(PLUGIN) if isinstance(data, dict) else None
    return record if isinstance(record, dict) else {}


def reference(plugin_root: Optional[Path] = None) -> dict:
    """Where this dashboard's own copy came from: ``{"source", "revision"}`` (revision may be None)."""
    plugin_root = Path(plugin_root or Path(__file__).resolve().parents[1])
    record = _metadata(plugin_root.parent)
    source = str(record.get("source") or "").strip() or HOMEPAGE
    revision = str(record.get("revision") or "").strip().lower()
    return {"source": source, "revision": revision if _SHA.fullmatch(revision) else None}


def _selection(home: Path) -> dict:
    try:
        from pm.plugins_state import read_home_selection
        config = read_home_selection(home)
        if isinstance(config, dict):
            return config
    except Exception:
        pass
    try:
        import yaml
        data = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8-sig")) or {}
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _listed(names, key: str = PLUGIN) -> bool:
    return isinstance(names, list) and any(isinstance(n, str) and n.strip() == key for n in names)


def status(home: Path, ref: Optional[dict] = None) -> dict:
    """``{"status", "revision"}`` of Agent Model in the profile at *home* (read-only)."""
    home = Path(home)
    tree = home / "plugins" / PLUGIN
    if not (tree / "plugin.yaml").is_file():
        return {"status": "missing", "revision": None}
    revision = str(_metadata(home / "plugins").get("revision") or "").strip().lower() or None
    want = (ref or reference()).get("revision")
    plugins = _selection(home).get("plugins")
    plugins = plugins if isinstance(plugins, dict) else {}
    enabled = _listed(plugins.get("enabled")) and not _listed(plugins.get("disabled"))
    if want and revision and revision != want:
        state = "outdated"
    elif not enabled:
        state = "disabled"
    else:
        state = "active"
    return {"status": state, "revision": revision}


def describe(name: str, home: Path, ref: Optional[dict] = None) -> dict:
    """Status plus any job the dashboard started for this profile."""
    out = status(home, ref)
    with _lock:
        job = dict(_jobs.get(name) or {})
    if job:
        out["job"] = job.get("state")
        out["error"] = job.get("error") or ""
    return out


def plan(current: str, ref: dict) -> Optional[list[str]]:
    """The ``hermes plugins ...`` arguments that make a profile active, or None when it already is."""
    if current == "active":
        return None
    if current == "disabled":
        return ["plugins", "enable", PLUGIN]
    args = ["plugins", "install", ref["source"]]
    if ref.get("revision"):
        args += ["--ref", ref["revision"]]
    if current == "outdated":
        args.append("--force")
    return args + ["--enable", "--yes-deps"]


def hermes_argv() -> list[str]:
    """The Hermes CLI of the running install (never a different one found first on PATH)."""
    scripts = Path(sys.executable).parent
    for candidate in (scripts / "hermes.exe", scripts / "hermes"):
        if candidate.is_file():
            return [str(candidate)]
    # An interpreter without the console script: call the same entry point it would.
    return [sys.executable, "-c", "import sys; from hermes_cli.main import main; sys.exit(main())"]


def _clean(text: str) -> str:
    lines = [_ANSI.sub("", line).strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line and not line.startswith(("\u26a0 install out of sync",))]
    return lines[-1][:300] if lines else ""


def root_of(home: Path) -> Path:
    """The Hermes root that owns the profile at *home*."""
    home = Path(home)
    return home.parent.parent if home.parent.name == "profiles" else home


def run_cli(profile: str, args: list[str], root: Optional[Path] = None) -> tuple[bool, str]:
    """Run the CLI for *profile*. *root* pins the Hermes home a queued job was started for."""
    env = {**os.environ, **({"HERMES_HOME": str(root)} if root else {})}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        proc = subprocess.run([*hermes_argv(), "-p", profile, *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=RUN_TIMEOUT, env=env, creationflags=flags)
    except subprocess.TimeoutExpired:
        return False, f"Hermes did not finish within {RUN_TIMEOUT}s"
    except OSError as exc:
        return False, f"Could not start Hermes: {exc}"
    if proc.returncode == 0:
        return True, ""
    return False, _clean(proc.stderr) or _clean(proc.stdout) or f"hermes exited with code {proc.returncode}"


def _work(name: str, home: Path, ref: dict, args: list[str], runner: Callable[[str, list[str]], tuple[bool, str]]):
    try:
        ok, error = runner(name, args)
        if ok:
            after = status(home, ref)["status"]
            if after != "active":
                ok, error = False, f"Hermes finished but Agent Model is still {after} in this profile"
    except Exception as exc:  # never leave a job stuck in "running"
        ok, error = False, str(exc) or type(exc).__name__
    with _lock:
        if ok:
            _jobs.pop(name, None)
        else:
            _jobs[name] = {"state": "failed", "action": args[1], "error": error, "at": time.time()}


def start(targets: dict[str, Path], *, ref: Optional[dict] = None,
          runner: Optional[Callable[[str, list[str]], tuple[bool, str]]] = None, wait: bool = False) -> list[str]:
    """Start enabling Agent Model in each ``{profile: home}`` that is not active. Returns the started names.

    A profile with a job already running is skipped. *wait* blocks until the started jobs finish (tests).
    """
    ref = ref or reference()
    futures, started = [], []
    for name, home in targets.items():
        args = plan(status(home, ref)["status"], ref)
        if args is None:
            with _lock:
                _jobs.pop(name, None)  # a stale failure no longer applies
            continue
        with _lock:
            if (_jobs.get(name) or {}).get("state") == "running":
                continue
            _jobs[name] = {"state": "running", "action": args[1], "error": "", "at": time.time()}
        started.append(name)
        run = runner or partial(run_cli, root=root_of(home))
        futures.append(_executor.submit(_work, name, Path(home), ref, args, run))
    if wait:
        for future in futures:
            future.result()
    return started
