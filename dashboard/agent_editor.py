"""Root-authorized agent editor. No client-supplied paths or process home changes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from pathlib import Path

from fastapi import HTTPException


SOUL_LIMIT = 1 << 20
_LOCK = threading.Lock()


def _check(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    # Also reject dangling links, NTFS junctions/reparse points, devices and hard links.
    safe = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not safe or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise HTTPException(409, "Linked or unsafe agent files cannot be edited.")
    return info


def _stamp(path):
    info = _check(path)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) if info else None


def _home(root, bot):
    from hermes_cli import profiles
    from hermes_constants import PROFILE_ID_RE, get_default_hermes_root

    if not isinstance(bot, str) or not PROFILE_ID_RE.fullmatch(bot):
        raise HTTPException(404, "Unknown agent.")
    if root != get_default_hermes_root() or not _check(root, directory=True):
        raise HTTPException(403, "Default Hermes home required.")
    home = profiles.get_profile_dir(bot)
    if bot == "default" and home != root:
        raise HTTPException(403, "Default Hermes home required.")
    if bot != "default":
        folder = root / "profiles"
        if home != folder / bot or not _check(folder, directory=True):
            raise HTTPException(404, "Unknown agent.")
        _check(folder / ".deleted", directory=True)
        # Exact spelling, including on Windows. Don't probe sibling profiles
        # (possibly redirects) or accept filesystem aliases as canonical ids.
        if bot not in os.listdir(folder):
            raise HTTPException(404, "Unknown agent.")
    if not _check(home, directory=True):
        raise HTTPException(404, "Unknown agent.")
    for name in ("profile.yaml", "SOUL.md", "config.yaml", "config.yaml.lock"):
        _check(home / name)
    if not profiles.profile_exists(bot):
        raise HTTPException(404, "Unknown agent.")
    return home


def _catalog(base: Path):
    # Hermes' iter_skill_index_files follows symlinks. Keep its exclusions but
    # never descend into redirects, project skills or configured external dirs.
    from agent import skill_utils as su
    if not _check(base, directory=True):
        return []
    entries = []
    pending = [base]
    while pending:
        folder = pending.pop()
        _check(folder, directory=True)
        md = folder / "SKILL.md"
        installed = _check(md)
        if installed and folder != base:
            with md.open(encoding="utf-8-sig") as stream:
                fields, _ = su.parse_frontmatter(stream.read(4000))
            name = fields.get("name", folder.name)
            if isinstance(name, str) and re.fullmatch(r"[\w.-]{1,64}", name) and name not in (".", ".."):
                entries.append(dict(name=name, path=md, tier=su.TIER_LOCAL, root=base))
        for child in folder.iterdir():
            if child.name in su.EXCLUDED_SKILL_DIRS or (installed and child.name in su.SKILL_SUPPORT_DIRS):
                continue
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise HTTPException(409, "Linked skill directories cannot be edited.")
            if stat.S_ISDIR(info.st_mode):
                pending.append(child)
    return [s for s in su.resolve_skill_catalog(sorted(entries, key=lambda e: e["path"])) if s["load_name"]]


def _settings(home):
    from hermes_cli.config_backend import read_config_doc

    def document(name):
        path = home / name
        info = _check(path)
        if info is None:
            return {}
        if info.st_size > 8 << 20:
            raise HTTPException(413, "Profile settings too large for this editor.")
        raw = read_config_doc(path)
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("Invalid YAML document")
        return raw or {}

    # read_profile_meta intentionally returns empty defaults on parse errors;
    # unlike a roster, an editor must never offer those defaults for saving.
    meta = document("profile.yaml")
    config = document("config.yaml")
    ui = meta.get("ui_meta", {})
    revisions = meta.get("_ui_meta_revisions", {})
    skills = config.get("skills", {})
    if (not all(isinstance(v, dict) for v in (ui, revisions, skills))
            or not isinstance(ui.get("hermes-bots", {}), dict)
            or type(revisions.get("hermes-bots", 0)) is not int):
        raise ValueError("Invalid profile settings")
    disabled = skills.get("disabled")
    if disabled is not None and not isinstance(disabled, str) and not (
            isinstance(disabled, list) and all(isinstance(v, str) for v in disabled)):
        raise ValueError("Invalid disabled skills")
    return config


def _snapshot(home, bot):
    from agent.skill_utils import ESSENTIAL_SKILLS, is_disabled_entry
    from hermes_cli import config_backend, profiles
    from hermes_cli.skills_config import get_disabled_skills

    if config_backend.get_config_backend().name != "file":
        raise HTTPException(409, "Only local Hermes profiles can be edited.")
    disabled = get_disabled_skills(_settings(home))
    catalog = _catalog(home / "skills")
    skills = [{"name": s["load_name"], "enabled": not is_disabled_entry(s, disabled),
               "essential": s["name"] in ESSENTIAL_SKILLS} for s in catalog]
    path = home / "SOUL.md"
    if path.exists() and path.stat().st_size > SOUL_LIMIT:
        raise HTTPException(413, "SOUL.md exceeds 1 MiB.")
    soul = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    meta = profiles.read_profile_meta(home)
    data = dict(bot=bot, name=meta["bot_title"] or meta["display_name"] or bot,
                description=meta["description"], soul=soul, skills=skills)
    version = [data, home.stat().st_ino, sorted(disabled)]
    for file in [home / "profile.yaml", home / "SOUL.md", home / "config.yaml", *(s["path"] for s in catalog)]:
        version.append(_stamp(file))
    data["revision"] = hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()
    return data, disabled


def _changes(current, disabled, body):
    if set(body) != set(current) or not all(isinstance(body[k], str) for k in current if k != "skills"):
        raise HTTPException(400, "Send the complete agent settings and revision.")
    if body["revision"] != current["revision"]:
        raise HTTPException(409, "Agent changed. Reload before saving.")
    name = body["name"].strip()
    description = body["description"].strip()
    soul = body["soul"].replace("\r\n", "\n").replace("\r", "\n")
    if not name or len(name) > 64 or not name.isprintable():
        raise HTTPException(400, "Enter a single-line display name of 1–64 characters.")
    if len(description) > 4096 or "\0" in description or "\0" in soul:
        raise HTTPException(400, "Invalid text or description longer than 4096 characters.")
    if len(soul.encode()) > SOUL_LIMIT:
        raise HTTPException(413, "SOUL.md exceeds 1 MiB.")
    available = {s["name"]: s for s in current["skills"]}
    requested = body["skills"]
    if not isinstance(requested, list) or len(requested) > len(available):
        raise HTTPException(400, "Choose existing skills only.")
    updated = disabled.copy()
    for row in requested:
        if (not isinstance(row, dict) or row.keys() - {"name", "enabled", "essential"}
                or not isinstance(row.get("name"), str) or type(row.get("enabled")) is not bool):
            raise HTTPException(400, "Invalid skill selection.")
        key = row["name"]
        skill = available.pop(key, None)
        if not skill or (not row["enabled"] and skill["essential"]):
            raise HTTPException(400, "Unknown, duplicate or protected skill.")
        if row["enabled"] == skill["enabled"]:
            continue
        if row["enabled"]:
            if key not in disabled:
                raise HTTPException(409, "A shared disabled skill name covers multiple copies. Resolve it in Hermes.")
            updated.discard(key)
        else:
            updated.add(key)
    changes = {}
    meta = {}
    if name != current["name"]:
        meta.update({"display_name": name, "ui_meta.hermes-bots.title": name})
    if description != current["description"]:
        meta.update(description=description, description_auto=False)
    if meta:
        changes["profile.yaml"] = meta
    if soul != current["soul"]:
        changes["SOUL.md"] = soul
    if updated != disabled:
        changes["config.yaml"] = sorted(updated)
    return changes


def _stage(path, value):
    from hermes_cli.config_backend import read_config_doc, write_config_key
    from utils.files import atomic_roundtrip_yaml_patch, atomic_write_text

    if path.name == "SOUL.md":
        atomic_write_text(path, value, preserve_mode=True, create_mode=0o600)
        if path.read_text(encoding="utf-8-sig") != value:
            raise ValueError("SOUL.md not saved")
        return

    expected = (read_config_doc(path) or {}) if path.exists() else {}
    if path.name == "config.yaml":
        # save_disabled_skills would save a merged config in the REQUEST home.
        # Persist only the user-layer global key through the native keyed writer.
        write_config_key(path, "skills.disabled", value)
        updates = {"skills.disabled": value}
    else:
        # write_profile_meta doesn't handle Bot Mode titles. Change both labels
        # and the gateway's per-namespace CAS counter in one Hermes YAML patch.
        updates = dict(value)
        if "display_name" in updates:
            revision = expected.get("_ui_meta_revisions", {}).get("hermes-bots", 0)
            updates["_ui_meta_revisions.hermes-bots"] = revision + 1
        atomic_roundtrip_yaml_patch(path, set_keys=updates)

    # Check the entire staged document, including untouched keys: aliasing or
    # ambiguous literal dotted keys must not silently redirect a keyed update.
    for key, item in updates.items():
        parts = key.split(".")
        section = expected
        for part in parts[:-1]:
            section[part] = dict(section.get(part, {}))
            section = section[part]
        section[parts[-1]] = item
    if read_config_doc(path) != expected:
        raise ValueError("YAML change did not round trip")


def _save(root, home, current, changes):
    import shutil

    bot = current["bot"]
    # Prepare all changes before publishing any of them. No native writer is
    # given a live symlink target; replace publishes each regular file atomically.
    with tempfile.TemporaryDirectory(dir=home, prefix=".agent-edit-") as tmp:
        stage = Path(tmp)
        before = {}
        prepared = {}
        for filename, value in changes.items():
            source = home / filename
            before[source] = _stamp(source)
            if before[source]:
                backup = stage / (filename + ".old")
                shutil.copy2(source, backup)
                shutil.copy2(backup, stage / filename)
            _stage(stage / filename, value)
            prepared[source] = _stamp(stage / filename)
        if _snapshot(_home(root, bot), bot)[0] != current:
            raise HTTPException(409, "Agent changed. Reload before saving.")
        published = {}
        try:
            for filename in changes:
                target = _home(root, bot) / filename
                if _stamp(target) != before[target] or _stamp(stage / filename) != prepared[target]:
                    raise HTTPException(409, "Agent changed during save. Reload before retrying.")
                os.replace(stage / filename, target)
                published[target] = prepared[target]
            result, saved_disabled = _snapshot(_home(root, bot), bot)
            if any(_stamp(path) != stamp for path, stamp in published.items()):
                raise HTTPException(409, "Could not verify the saved agent. Reload before retrying.")
            if "config.yaml" in changes and sorted(saved_disabled) != changes["config.yaml"]:
                raise HTTPException(409, "Could not verify saved skills. Reload before retrying.")
            return result
        except Exception:
            # A later replace can fail (e.g. Windows sharing violation). Never
            # undo another writer's replacement during best-effort rollback.
            for target, stamp in reversed(published.items()):
                if _home(root, bot) == home and _stamp(target) == stamp:
                    old = stage / (target.name + ".old")
                    if old.exists():
                        os.replace(old, target)
                    else:
                        target.unlink()
            raise


def request(root, bot, body=None):
    from hermes_cli.config_backend import CONFIG_MUTATION_LOCK, path_write_lock

    with _LOCK:
        home = _home(root, bot)
        current, disabled = _snapshot(home, bot)
        if body is None:
            return current
        changes = _changes(current, disabled, body)
        if not changes:
            return current
        # Serialize across plugin copies/processes as well as rule/config edits.
        with CONFIG_MUTATION_LOCK, path_write_lock(home / "config.yaml", "config"):
            return _save(root, _home(root, bot), current, changes)
