"""Unit tests of dashboard/profile_enable.py: status, plan and background jobs (no Hermes CLI runs)."""

import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REV = "7676159842dfa724c7e973310419563114cb9d69"
OLD = "963cf94125ef6821f5f6364257ffb89eba25f882"


def _load():
    spec = importlib.util.spec_from_file_location("agent_model_profile_enable_under_test",
                                                  ROOT / "dashboard" / "profile_enable.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ProfileEnableTests(unittest.TestCase):
    def setUp(self):
        self.pe = _load()
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-model-enable-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ref = {"source": "https://github.com/yaoyzz/agent-model", "revision": REV}

    def profile(self, name, *, installed=False, enabled=False, revision=None, disabled=False):
        home = self.tmp / name
        home.mkdir()
        lists = []
        if enabled:
            lists.append("  enabled: [google, agent-model]")
        if disabled:
            lists.append("  disabled: [agent-model]")
        home.joinpath("config.yaml").write_text(
            "model:\n  default: x\n" + ("plugins:\n" + "\n".join(lists) + "\n" if lists else ""), encoding="utf-8")
        if installed:
            tree = home / "plugins" / "agent-model"
            tree.mkdir(parents=True)
            tree.joinpath("plugin.yaml").write_text("name: agent-model\n", encoding="utf-8")
            if revision:
                home.joinpath("plugins", ".install-metadata.json").write_text(json.dumps(
                    {"agent-model": {"revision": revision, "source": self.ref["source"]}}), encoding="utf-8")
        return home

    def test_status_of_each_profile_shape(self):
        st = lambda home: self.pe.status(home, self.ref)["status"]
        self.assertEqual(st(self.profile("a")), "missing")
        self.assertEqual(st(self.profile("b", enabled=True)), "missing", "enabled without the plugin tree")
        self.assertEqual(st(self.profile("c", installed=True)), "disabled")
        self.assertEqual(st(self.profile("d", installed=True, enabled=True, disabled=True)), "disabled")
        self.assertEqual(st(self.profile("e", installed=True, enabled=True, revision=REV)), "active")
        self.assertEqual(st(self.profile("f", installed=True, enabled=True)), "active", "unknown revision is not stale")
        self.assertEqual(st(self.profile("g", installed=True, enabled=True, revision=OLD)), "outdated")
        self.assertEqual(st(self.profile("h", installed=True, revision=OLD)), "outdated")
        self.assertEqual(self.pe.status(self.tmp / "g", {"source": "x", "revision": None})["status"], "active")

    def test_plan_uses_hermes_plugin_commands_at_this_revision(self):
        self.assertIsNone(self.pe.plan("active", self.ref))
        self.assertEqual(self.pe.plan("disabled", self.ref), ["plugins", "enable", "agent-model"])
        self.assertEqual(self.pe.plan("missing", self.ref),
                         ["plugins", "install", self.ref["source"], "--ref", REV, "--enable", "--yes-deps"])
        self.assertEqual(self.pe.plan("outdated", self.ref),
                         ["plugins", "install", self.ref["source"], "--ref", REV, "--force", "--enable", "--yes-deps"])
        self.assertNotIn("--ref", self.pe.plan("missing", {"source": "s", "revision": None}))

    def test_reference_reads_this_copys_install_record(self):
        plugins = self.tmp / "root" / "plugins"
        (plugins / "agent-model").mkdir(parents=True)
        (plugins / ".install-metadata.json").write_text(json.dumps(
            {"agent-model": {"revision": REV.upper(), "source": "https://example.test/agent-model"}}), encoding="utf-8")
        self.assertEqual(self.pe.reference(plugins / "agent-model"),
                         {"source": "https://example.test/agent-model", "revision": REV})
        (plugins / ".install-metadata.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.pe.reference(plugins / "agent-model"),
                         {"source": self.pe.HOMEPAGE, "revision": None})

    def test_start_runs_only_inactive_profiles_and_reports_results(self):
        homes = {"on": self.profile("on", installed=True, enabled=True, revision=REV),
                 "off": self.profile("off", installed=True, revision=REV),
                 "none": self.profile("none"),
                 "bad": self.profile("bad")}
        calls = []

        def runner(name, args):
            calls.append((name, args))
            if name == "off":  # what `hermes -p off plugins enable agent-model` does
                homes["off"].joinpath("config.yaml").write_text("plugins:\n  enabled: [agent-model]\n", encoding="utf-8")
                return True, ""
            if name == "none":  # Hermes exits 0 but nothing changed
                return True, ""
            return False, "Access is denied"

        started = self.pe.start(homes, ref=self.ref, runner=runner, wait=True)
        self.assertEqual(sorted(started), ["bad", "none", "off"])
        self.assertEqual(dict(calls)["off"], ["plugins", "enable", "agent-model"])
        self.assertEqual(dict(calls)["none"][:2], ["plugins", "install"])
        self.assertEqual(self.pe.describe("off", homes["off"], self.ref), {"status": "active", "revision": REV})
        none = self.pe.describe("none", homes["none"], self.ref)
        self.assertEqual((none["job"], none["status"]), ("failed", "missing"))
        self.assertIn("still missing", none["error"])
        self.assertEqual(self.pe.describe("bad", homes["bad"], self.ref)["error"], "Access is denied")
        self.assertEqual(self.pe.describe("on", homes["on"], self.ref), {"status": "active", "revision": REV})

    def test_a_running_job_is_not_started_twice_and_crashes_are_reported(self):
        import threading
        home = self.profile("w")
        gate = threading.Event()

        def slow(name, args):
            gate.wait(5)
            raise RuntimeError("boom")

        self.assertEqual(self.pe.start({"w": home}, ref=self.ref, runner=slow), ["w"])
        self.assertEqual(self.pe.describe("w", home, self.ref)["job"], "running")
        self.assertEqual(self.pe.start({"w": home}, ref=self.ref, runner=slow), [])
        gate.set()
        for _ in range(100):
            if self.pe.describe("w", home, self.ref).get("job") != "running":
                break
            threading.Event().wait(0.05)
        self.assertEqual(self.pe.describe("w", home, self.ref)["error"], "boom")

    def test_cli_error_text_is_the_last_meaningful_line(self):
        out = "\u26a0 install out of sync (venv)\nCloning...\nTraceback (most recent call last):\n  File x\n\x1b[31mPermissionError: denied\x1b[0m\n"
        self.assertEqual(self.pe._clean(out), "PermissionError: denied")


if __name__ == "__main__":
    unittest.main()
