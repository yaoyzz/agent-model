"""Integration tests against the installed Hermes cron API, never a live store."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("hermes_cli"), "Requires Hermes")
class RoutineTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / ".hermes"
        self.home = self.root / "profiles" / "writer"
        self.home.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, HERMES_HOME=str(self.root), HOME=tmp,
                                     LOCALAPPDATA=tmp, USERPROFILE=tmp))
        import hermes_constants as hc
        from cron import jobs
        self.jobs = jobs
        self.enterContext(jobs.use_cron_store(self.root))
        self.assertEqual(hc.get_hermes_home(), self.root)
        self.path = self.home / "cron" / "jobs.json"
        self.job = dict(id="a123", name="Morning", enabled=True, state="scheduled",
                        schedule=dict(kind="interval", minutes=30), schedule_display="private",
                        prompt="private prompt", script="private.py", command="private command",
                        paused_reason="private", deliver="private", skills=[], skill=None,
                        repeat=dict(times=5, completed=2), timezone="UTC")

    def store(self, *records):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps({"jobs": records}), encoding="utf-8")

    def snapshot(self):
        from dashboard import agent_routines
        return agent_routines.snapshot(self.home, "writer")

    def test_read_only_scoped_listing(self):
        self.assertEqual(self.snapshot()["routines"], [])
        self.assertFalse(self.path.parent.exists())
        self.store(self.job, dict(self.job, id="b", name="private prompt"),
                   dict(self.job, id="c", name=None), dict(self.job, id="d", name="private.py"))
        before = self.path.read_bytes()
        data = self.snapshot()
        self.assertEqual(set(data), {"revision", "routines"})
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(data["routines"][0], dict(id="a123", name="Morning", enabled=True,
                         schedule="every 30m", state="scheduled", locked=False, reason=""))
        self.assertEqual([row["id"] for row in data["routines"]], ["a123", "b", "c", "d"])
        self.assertEqual(data, self.snapshot())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertFalse((self.root / "cron").exists())

    def test_unsafe_and_repairable_files_fail_closed(self):
        self.store(self.job)
        external = self.root / "other"
        external.write_bytes(self.path.read_bytes())
        for target in (self.path, self.path.parent / ".jobs.lock", self.path.parent / "output"):
            with self.subTest(target=target.name):
                target.unlink(missing_ok=True)
                target.hardlink_to(external)
                with self.assertRaises(RuntimeError):
                    self.snapshot()
                target.unlink()
                self.store(self.job)
        for invalid in ([self.job], {"jobs": [self.job, self.job]}, {"jobs": [None]},
                        {"jobs": [dict(self.job, id="../private")]},
                        {"jobs": [dict(self.job, repeat={"completed": -1})]}):
            with self.subTest():
                self.path.write_text(json.dumps(invalid), encoding="utf-8")
                before = self.path.read_bytes()
                with self.assertRaises(RuntimeError) as error:
                    self.snapshot()
                self.assertNotIn("private", str(error.exception))
                self.assertEqual(self.path.read_bytes(), before)

    def test_symlinked_cron_directory(self):
        target = self.root / "external"
        target.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(self.path.parent))
        else:
            self.path.parent.symlink_to(target, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            self.snapshot()

    def test_only_recurring_editable_rows(self):
        protected = [dict(schedule={"kind": "once", "run_at": "2099-01-01"}),
                     dict(schedule={"kind": "once", "run_at": "2020-01-01"}),
                     dict(state="completed"), dict(state="expired"), dict(state="error"),
                     dict(repeat={"times": 1, "completed": 0}),
                     dict(repeat={"times": 2, "completed": 2}), dict(paused_draft={"id": "draft"}),
                     dict(schedule={"kind": "interval", "minutes": 0}),
                     dict(schedule={"kind": "cron", "expr": "private command"}),
                     dict(state="private"), dict(run_claim="owner")]
        self.store(dict(self.job, schedule={"kind": "cron", "expr": "0 9 * * MON-FRI"}),
                   *(dict(self.job, id=str(i), **row) for i, row in enumerate(protected)))
        data = self.snapshot()
        self.assertNotIn("private", json.dumps(data))
        first, *rest = data["routines"]
        self.assertEqual(first["schedule"], "0 9 * * MON-FRI")
        self.assertFalse(first["locked"])
        self.assertEqual(len(rest), len(protected))
        for row in rest:
            self.assertTrue(row["locked"] and row["reason"], row)

    def update(self, current, **action):
        from dashboard import agent_routines
        body = {"bot": "writer", "revision": current["revision"], "id": "a123", **action}
        return agent_routines.update(self.home, "writer", body)

    def test_pause_resume_in_named_profile_preserves_other_stores_and_scope(self):
        import hermes_constants as hc
        from dashboard import agent_routines
        self.store(self.job, dict(self.job, id="other"))
        root_store = self.root / "cron" / "jobs.json"
        root_store.parent.mkdir()
        original = self.path.read_bytes()
        root_store.write_bytes(original)
        start = self.snapshot()
        root_data = agent_routines.snapshot(self.root, "default")
        with self.assertRaises(RuntimeError):
            self.update(root_data, enabled=False)
        paused = self.update(start, enabled=False)
        self.assertEqual(paused, self.snapshot())
        self.assertNotEqual(start["revision"], paused["revision"])
        self.assertFalse(paused["routines"][0]["enabled"])
        self.assertEqual(paused["routines"][0]["state"], "paused")
        with self.assertRaises(RuntimeError):
            self.update(start, enabled=True)
        self.assertEqual(self.update(paused, enabled=False), paused)
        resumed = self.update(paused, enabled=True)
        self.assertEqual(resumed, self.snapshot())
        self.assertEqual(resumed["routines"], start["routines"])
        first, second = json.loads(self.path.read_bytes())["jobs"]
        self.assertTrue(first["next_run_at"])
        self.assertIsNone(first["paused_at"])
        self.assertEqual(first["repeat"], self.job["repeat"])
        self.assertEqual(second, dict(self.job, id="other"))
        self.assertEqual(hc.get_hermes_home(), self.root)
        self.assertEqual(self.jobs._current_cron_store().jobs_file, root_store.resolve())
        self.assertEqual(root_store.read_bytes(), original)
        self.assertEqual(os.environ["HERMES_HOME"], str(self.root))

    def test_edit_schedule_preserves_pause_timezone_budget_and_payload(self):
        self.store(dict(self.job, enabled=False, state="paused", paused_at="2023-01-01",
                        next_run_at="2024-01-01T09:00:00+00:00"))
        current = self.snapshot()
        edited = self.update(current, schedule="every monday 9am")
        self.assertEqual(edited, self.snapshot())
        row = edited["routines"][0]
        self.assertEqual(row["schedule"], "0 9 * * 1")
        self.assertFalse(row["enabled"])
        self.assertEqual(edited, self.update(edited, schedule=row["schedule"]))
        job, = json.loads(self.path.read_bytes())["jobs"]
        self.assertIsNone(job["next_run_at"])
        self.assertEqual(job["paused_at"], "2023-01-01")
        active = self.update(edited, enabled=True)
        again = self.update(active, schedule="2h")
        self.assertEqual(again["routines"][0]["schedule"], "every 120m")
        saved, = json.loads(self.path.read_bytes())["jobs"]
        self.assertTrue(saved["enabled"] and saved["next_run_at"])
        for key in ("id", "repeat", "timezone", "prompt", "deliver", "script", "command"):
            self.assertEqual(saved[key], self.job[key])

    def test_reject_non_actions_and_bad_schedules_without_disclosing_input(self):
        self.store(self.job)
        current = self.snapshot()
        before = self.path.read_bytes()
        invalid = [{}, {"enabled": 1}, {"enabled": False, "path": "private"},
                   {"schedule": "30m", "enabled": True}, {"enabled": True, "bot": "elsewhere"},
                   {"enabled": False, "id": "../private"}, {"enabled": False, "id": "Morning"},
                   {"enabled": True, "revision": None}, {"run": True}, {"delete": True}]
        invalid.extend({"schedule": text} for text in (None, {}, "", "0m", "in 1h", "2099-01-01",
                       "0 0 31 2 *", "* * * * * *", "private command", "9" * 100 + "d", "1h\n"))
        for action in invalid:
            with self.subTest(action=action):
                with self.assertRaises(ValueError) as error:
                    self.update(current, **action)
                self.assertNotIn("private", str(error.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_protected_updates_and_hidden_changes(self):
        self.store(dict(self.job, state="completed"),
                   dict(self.job, id="once", schedule={"kind": "once", "run_at": "2099-01-01"}),
                   dict(self.job, id="busy", pending_slot={"owner": "private"}),
                   dict(self.job, id="held", quota_hold_until="2099-01-01T09:00:00+00:00"))
        current = self.snapshot()
        before = self.path.read_bytes()
        for row in current["routines"]:
            for change in ({"enabled": False}, {"schedule": "every 2h"}):
                with self.subTest(job=row["id"], change=change), self.assertRaises(ValueError):
                    self.update(current, id=row["id"], **change)
        self.assertEqual(self.path.read_bytes(), before)
        self.store(self.job)
        current = self.snapshot()
        self.store(dict(self.job, prompt="replacement"))
        self.assertEqual(current["routines"], self.snapshot()["routines"])
        with self.assertRaises(RuntimeError):
            self.update(current, enabled=False)

    def test_failures_are_sanitized_and_do_not_leak_scope(self):
        import hermes_constants as hc
        self.store(self.job)
        current = self.snapshot()
        before = self.path.read_bytes()
        for failure in (ValueError("private"), self.job):
            with patch.object(self.jobs, "pause_job", side_effect=[failure]), self.assertRaises(RuntimeError) as error:
                self.update(current, enabled=False)
            self.assertNotIn("private", str(error.exception))
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(hc.get_hermes_home(), self.root)
            self.assertEqual(self.jobs._current_cron_store().cron_dir, self.root.resolve() / "cron")

    def test_no_native_write_through_redirect_after_listing(self):
        self.store(self.job)
        current = self.snapshot()
        other = self.root / "other"
        other.hardlink_to(self.path)
        original = other.read_bytes()
        with self.assertRaises(RuntimeError):
            self.update(current, enabled=False)
        self.assertEqual(other.read_bytes(), original)
        self.assertFalse((self.path.parent / ".jobs.lock").exists())

    def test_native_update_cannot_target_an_unexpected_store(self):
        self.store(self.job)
        current = self.snapshot()
        other = self.root / "cron" / "jobs.json"
        other.parent.mkdir()
        original = self.path.read_bytes()
        other.write_bytes(original)
        # Simulate an incompatible Hermes build that ignores the profile scope.
        with patch.object(self.jobs, "use_cron_store", return_value=self.jobs.use_cron_store(self.root)):
            with self.assertRaises(RuntimeError):
                self.update(current, enabled=False)
        self.assertEqual(original, other.read_bytes())
        self.assertEqual(original, self.path.read_bytes())
