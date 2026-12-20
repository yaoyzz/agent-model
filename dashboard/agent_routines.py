"""Routines for a single server-authorized agent home. Never change process globals."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from contextlib import contextmanager
from pathlib import Path


_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _check(path, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    safe = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not safe or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise RuntimeError
    return info


def _store(home):
    if not _check(home, directory=True):
        raise RuntimeError
    _check(home / "config.yaml")
    folder = home / "cron"
    if not _check(folder, directory=True):
        return None
    # Native writes also open the advisory lock and secure the output directory.
    _check(folder / ".jobs.lock")
    _check(folder / "output", directory=True)
    return _check(folder / "jobs.json")


@contextmanager
def _scope(home):
    from cron import jobs
    import hermes_constants as hc

    if not _check(home, directory=True):
        raise RuntimeError
    token = hc.set_hermes_home_override(str(home))
    try:
        with jobs.use_cron_store(home):
            folder = home.resolve(strict=True) / "cron"
            store = jobs._current_cron_store()
            if (hc.get_hermes_home().resolve() != folder.parent or store.cron_dir != folder
                    or store.jobs_file != folder / "jobs.json" or store.output_dir != folder / "output"):
                raise RuntimeError
            yield jobs
    finally:
        hc.reset_hermes_home_override(token)


def _name(job):
    # Hermes can persist the first 50 characters of the payload as the name.
    name = job.get("name")
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        return job["id"]
    for key in ("prompt", "script", "command", "monitor_script"):
        payload = job.get(key)
        if isinstance(payload, str) and payload.strip().startswith(name.strip()):
            return job["id"]
    return name.strip()[:128]


def _recurring(jobs, text, job):
    if not isinstance(text, str) or not 0 < len(text) <= 128 or not text.isprintable():
        raise ValueError
    zone = job.get("timezone")
    parsed = jobs.parse_schedule(text, timezone=zone)
    if parsed["kind"] == "interval" and parsed["minutes"] > 0:
        label = f"every {parsed['minutes']}m"
    elif parsed["kind"] == "cron" and len(parsed["expr"].split()) == 5:
        label = parsed["expr"]
    else:
        raise ValueError
    jobs.validate_schedule_knobs(parsed, zone, job.get("grace_minutes"))
    if not jobs.compute_next_run(parsed, timezone=zone):
        raise ValueError
    return parsed, label


def _routine(jobs, job):
    schedule = job.get("schedule") or {}
    kind = schedule.get("kind")
    label = ""
    reason = ""
    if kind == "once":
        reason = "One-time routine."
    elif kind in ("cron", "interval"):
        text = schedule.get("expr") if kind == "cron" else f"every {schedule.get('minutes')}m"
        try:
            parsed, label = _recurring(jobs, text, job)
            if parsed["kind"] != kind or parsed.get("minutes") != schedule.get("minutes"):
                raise ValueError
        except (ValueError, OverflowError):
            label, reason = "", "Unsupported schedule."
    else:
        reason = "Unsupported schedule."
    state = jobs.effective_job_state(job)
    if state not in ("scheduled", "paused", "completed", "expired", "error"):
        state = "unknown"
    repeat = job.get("repeat") or {}
    limit = repeat.get("times")
    if state not in ("scheduled", "paused"):
        reason = "Inactive or unsupported routine."
    elif limit is not None and (type(limit) is not int or limit <= 1 or repeat.get("completed", 0) >= limit):
        reason = "Single run or exhausted repeat limit."
    elif (job.get("paused_draft") or job.get("run_claim") or job.get("manual_run_at")
          or job.get("pending_slot") or job.get("quota_hold_until")
          or type(job.get("enabled", True)) is not bool
          or jobs.is_job_runnable(job) != (state == "scheduled")):
        reason = "Manage this routine in Hermes."
    return dict(id=job["id"], name=_name(job), enabled=jobs.is_job_runnable(job),
                state=state, schedule=label, locked=bool(reason), reason=reason)


def _read(jobs, home, bot):
    # list_jobs/load_jobs can create directories, repair the file and consult
    # the execution ledger. Use the native repair-free parser on the same store.
    path = home / "cron" / "jobs.json"
    data = {"jobs": []}
    info = _store(home)
    if info:
        if info.st_size > 16 << 20:
            raise RuntimeError
        data, repaired = jobs._parse_jobs_file(path)
        if repaired:
            raise RuntimeError
    records = data["jobs"]
    if not isinstance(records, list):
        raise RuntimeError
    by_id = {}
    for job in records:
        job_id = job["id"]
        completed = (job.get("repeat") or {}).get("completed", 0)
        if (not _ID.fullmatch(job_id) or job_id in by_id
                or type(completed) is not int or completed < 0):
            raise RuntimeError
        by_id[job_id] = job
    version = json.dumps([str(home), home.stat().st_ino, bot, data], sort_keys=True, allow_nan=False)
    return dict(routines=[_routine(jobs, job) for job in records],
                revision=hashlib.sha256(version.encode()).hexdigest()), by_id


def snapshot(home: Path, bot: str) -> dict:
    try:
        with _scope(home) as jobs:
            return _read(jobs, home, bot)[0]
    except Exception:
        raise RuntimeError("Cannot read routines safely.") from None


class _Invalid(ValueError):
    """Only our constant validation messages may reach the caller."""


def _apply(jobs, home, bot, body):
    current, records = _read(jobs, home, bot)
    if current["revision"] != body["revision"]:
        raise RuntimeError
    job_id = body["id"]
    job = records.get(job_id)
    if not job:
        raise _Invalid("Unknown routine.")
    target = next(row for row in current["routines"] if row["id"] == job_id)
    if target["locked"]:
        raise _Invalid("This routine is read-only.")
    if "enabled" in body:
        enabled = body["enabled"]
        if enabled == target["enabled"]:
            return current
        change = jobs.resume_job if enabled else jobs.pause_job
        result = change(job_id)
        expected = dict(target, enabled=enabled, state="scheduled" if enabled else "paused")
    else:
        try:
            schedule, text = _recurring(jobs, body["schedule"], job)
        except (ValueError, OverflowError):
            raise _Invalid("Enter a recurring interval or five-field cron schedule.") from None
        if text == target["schedule"]:
            return current
        changes = {"schedule": schedule}
        if not target["enabled"]:
            # Resume would otherwise catch up a slot from the OLD schedule.
            changes["next_run_at"] = None
        result = jobs.update_job(job_id, changes)
        expected = dict(target, schedule=text)
    saved, _ = _read(jobs, home, bot)
    if not result or expected not in saved["routines"]:
        raise RuntimeError
    return saved


def update(home: Path, bot: str, body: dict) -> dict:
    fields = {"bot", "revision", "id"}
    if (not isinstance(body, dict) or set(body) not in (fields | {"enabled"}, fields | {"schedule"})
            or body.get("bot") != bot or not isinstance(body.get("revision"), str)
            or not isinstance(body.get("id"), str) or not _ID.fullmatch(body["id"])
            or ("enabled" in body and type(body["enabled"]) is not bool)):
        raise ValueError("Invalid routine change.")
    try:
        with _scope(home) as jobs:
            if not _store(home):
                raise RuntimeError
            # The native lock is reentrant. Check revision, mutate and read back
            # inside the same critical section as CLI and scheduler writes.
            with jobs._jobs_lock():
                return _apply(jobs, home, bot, body)
    except _Invalid:
        raise
    except Exception:
        raise RuntimeError("Routine changed or could not be saved. Reload before retrying.") from None