"""Real Hermes selection/declaration readers, disposable profiles, no live CLI writes."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import hermes_cli
except ImportError:
    hermes_cli = None


@unittest.skipUnless(hermes_cli, "Hermes runtime required")
class PluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".hermes"
        self.home = self.root / "profiles" / "writer"
        self.home.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, HERMES_HOME=str(self.root), HOME=tmp.name,
                                     USERPROFILE=tmp.name, LOCALAPPDATA=tmp.name,
                                     HERMES_CONFIG_BACKEND="file"))
        self.cli = self.enterContext(patch("subprocess.run"))
        self.cli.return_value = subprocess.CompletedProcess([], 0)
        from dashboard import agent_plugins
        self.api = agent_plugins
        self.config = self.home / "config.yaml"

    def plugin(self, name, extra="", *, home=None, manifest="plugin.yaml"):
        tree = (home or self.home) / "plugins" / name
        tree.mkdir(parents=True)
        (tree / manifest).write_text(f'name: {name}\nversion: "1.10"\n{extra}', encoding="utf-8")
        return tree

    def snapshot(self):
        return self.api.snapshot(self.home, "writer")

    def test_profile_local_inventory_reads_data_only(self):
        self.assertEqual(self.snapshot()["plugins"], [])
        self.assertFalse((self.home / "plugins").exists())
        self.plugin("root-only", home=self.root)
        self.plugin("zeta", manifest="plugin.yml")
        tree = self.plugin("alpha", "description: PRIVATE")
        marker = self.home / "executed"
        (tree / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()")
        self.config.write_text("plugins: {enabled: [alpha, zeta, missing], disabled: [zeta]}\n")
        data = self.snapshot()
        self.assertEqual(data, self.snapshot())
        self.assertEqual(set(data), {"plugins", "revision"})
        self.assertTrue(data["revision"])
        self.assertEqual(data["plugins"], [
            dict(name="alpha", version="1.10", enabled=True, locked=False, reason=""),
            dict(name="zeta", version="1.10", enabled=False, locked=False, reason=""),
        ])
        self.assertFalse(marker.exists())
        self.assertFalse(self.cli.called)

    def action(self, name="alpha", enabled=True):
        return dict(bot="writer", revision=self.snapshot()["revision"], name=name, enabled=enabled)

    def update(self, body):
        return self.api.update(self.home, "writer", body)

    def test_native_enable_disable_with_readback(self):
        self.plugin("alpha")
        self.plugin("other")
        self.config.write_text("plugins: {enabled: [other]}")
        for state, verb in [(True, "enable"), (False, "disable")]:
            before = self.action(enabled=state)

            def run(argv, **kwargs):
                self.assertEqual(argv[-5:], ["-p", "writer", "plugins", verb, "alpha"])
                self.assertTrue(Path(argv[0]).is_absolute())
                self.assertEqual(Path(kwargs["env"]["HERMES_HOME"]), self.root)
                self.assertEqual(kwargs["env"]["HERMES_DISABLE_LAZY_INSTALLS"], "1")
                self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
                self.assertFalse(kwargs.get("shell"))
                self.assertGreaterEqual(kwargs["timeout"], 180)  # cold PM sync can exceed a minute
                self.config.write_text("plugins: {enabled: [other, alpha]}" if state else
                                       "plugins: {enabled: [other], disabled: [alpha]}")
                return subprocess.CompletedProcess(argv, 0)

            self.cli.side_effect = run
            result = self.update(before)
            self.assertEqual(result, self.snapshot())
            self.assertNotEqual(before["revision"], result["revision"])
            self.assertEqual([row["enabled"] for row in result["plugins"]], [state, True])
            self.cli.assert_called_once()
            self.cli.reset_mock()
            with self.assertRaises(RuntimeError):
                self.update(before)
            self.assertFalse(self.cli.called)

    def test_protect_dashboard_and_refuse_automatic_installs_or_consent(self):
        self.plugin("agent-model", home=self.root)
        (self.root / "config.yaml").write_text("plugins: {enabled: [agent-model]}")
        data = self.api.snapshot(self.root, "default")
        self.assertTrue(data["plugins"][0]["locked"])
        with self.assertRaises(ValueError):
            self.api.update(self.root, "default", dict(bot="default", revision=data["revision"],
                                                      name="agent-model", enabled=False))
        self.plugin("agent-model")
        self.plugin("declared", "python_dependencies: [requests]")
        self.plugin("consent", "capabilities: [tools.override]")
        self.plugin("package").joinpath("pyproject.toml").write_text(
            '[project]\nname="package"\ndependencies=["requests"]\n')
        self.plugin("provider", "kind: model-provider")
        rows = {r["name"]: r for r in self.snapshot()["plugins"]}
        self.assertFalse(rows["agent-model"]["locked"])
        self.assertTrue(rows["provider"]["enabled"])
        for name in ("declared", "package", "consent", "provider"):
            with self.subTest(name=name):
                self.assertTrue(rows[name]["locked"])
                self.assertTrue(rows[name]["reason"])
                with self.assertRaises(ValueError):
                    self.update(self.action(name, not rows[name]["enabled"]))
        self.config.write_text("plugins: {enabled: [declared, consent]}")
        for row in self.snapshot()["plugins"]:
            if row["name"] in ("declared", "consent"):
                self.assertFalse(row["locked"], "Disable must remain possible")
        self.assertFalse(self.cli.called)

    def test_untrusted_names_metadata_and_strict_body(self):
        self.plugin("alpha")
        self.plugin("--yes-deps")
        self.plugin("fake").joinpath("plugin.yaml").write_text("name: ../escape")
        self.plugin("hidden").joinpath("plugin.yaml").write_text("name: agent-model")
        self.plugin("odd").joinpath("plugin.yaml").write_text("name: odd\nversion: {PRIVATE: value}")
        data = self.snapshot()
        self.assertEqual([p["name"] for p in data["plugins"]], ["alpha", "odd"])
        self.assertNotIn("PRIVATE", str(data))
        valid = self.action()
        for override in (dict(name="../escape"), dict(name="--yes-deps"), dict(name="missing"),
                         dict(name="hidden"), dict(name="agent-model"), dict(name=["alpha"]),
                         dict(enabled=1), dict(enabled="true"), dict(bot="default"),
                         dict(revision=None), dict(approve=True)):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.update({**valid, **override})
        self.assertEqual(self.update(self.action(enabled=False)), data)
        self.assertFalse(self.cli.called)

    def test_duplicate_claim_cannot_redirect_cli(self):
        self.plugin("alpha")
        self.plugin("zzz").joinpath("plugin.yaml").write_text("name: alpha")
        with self.assertRaises(ValueError):
            self.update(self.action())
        self.assertFalse(self.cli.called)

    def test_same_version_manifest_replaced(self):
        tree = self.plugin("alpha")
        before = self.action()
        (tree / "plugin.yaml").write_text('name: alpha\nversion: "1.10"\nprovides_tools: [changed]\n')
        with self.assertRaises(RuntimeError):
            self.update(before)
        self.assertFalse(self.cli.called)

    def test_links_cannot_redirect_discovery_or_cli(self):
        tree = self.plugin("alpha")
        before = self.action()
        outside = self.root / "outside"
        outside.write_text("PRIVATE")
        for dest in (self.config, tree / "pyproject.toml", tree / "__init__.py",
                     tree.parent / ".install-metadata.json", tree / "plugin.yaml"):
            with self.subTest(dest=dest):
                dest.unlink(missing_ok=True)
                os.link(outside, dest)
                try:
                    with self.assertRaises(RuntimeError) as failure:
                        self.update(before)
                    self.assertNotIn("PRIVATE", str(failure.exception))
                    self.assertFalse(self.cli.called)
                finally:
                    dest.unlink()

    def test_cli_errors_and_unverified_success_are_sanitized(self):
        self.plugin("alpha")
        request = self.action()
        for result in (OSError("PRIVATE"), RuntimeError("PRIVATE"), subprocess.TimeoutExpired("PRIVATE", 1),
                       subprocess.CompletedProcess([], 2, "PRIVATE", "PRIVATE"),
                       subprocess.CompletedProcess([], 0, "PRIVATE", "PRIVATE")):
            self.cli.side_effect = [result]
            with self.assertRaises(RuntimeError) as error:
                self.update(request)
            self.assertNotIn("PRIVATE", str(error.exception))
            self.assertNotIn(str(self.home), str(error.exception))
        self.config.write_text("plugins: {enabled: PRIVATE}")
        with self.assertRaises(RuntimeError) as error:
            self.snapshot()
        self.assertNotIn("PRIVATE", str(error.exception))

    def test_link_below_plugin_cannot_reach_cli(self):
        tree = self.plugin("alpha")
        request = self.action()
        outside = self.root / "outside"
        outside.write_text("PRIVATE")
        (tree / "lib").mkdir()
        os.link(outside, tree / "lib" / "main.py")
        with self.assertRaises(RuntimeError):
            self.update(request)
        self.assertFalse(self.cli.called)

    def test_reject_unrelated_selection_changes_during_cli(self):
        self.plugin("alpha")
        self.plugin("beta")
        self.config.write_text("plugins: {enabled: [beta]}")

        def concurrent_edit(*args, **kwargs):
            self.config.write_text("plugins: {enabled: [alpha]}")
            return subprocess.CompletedProcess([], 0)

        self.cli.side_effect = concurrent_edit
        with self.assertRaises(RuntimeError):
            self.update(self.action())
        self.assertEqual(self.cli.call_count, 1)

    def test_declared_version_and_portable_package(self):
        tree = self.plugin("alpha")
        (tree / "plugin.yaml").write_text("name: alpha\nversion: 1.10\n")
        portable = tree.parent / "portable"
        portable.mkdir()
        (portable / "plugin.json").write_text(
            '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
            '"name":"portable","version":"2.0"}')
        self.assertEqual([(p["name"], p["version"]) for p in self.snapshot()["plugins"]],
                         [("alpha", "1.10"), ("portable", "2.0")])

    def test_missing_shared_install_does_not_hide_local_plugins(self):
        self.plugin("alpha")
        target = self.root / "plugins" / "absent"
        target.mkdir(parents=True)
        link = self.home / "plugins" / "absent"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        target.rmdir()
        self.assertEqual([p["name"] for p in self.snapshot()["plugins"]], ["alpha"])
        self.api._check_cli_files(self.home)
        target.mkdir()
        with self.assertRaises(RuntimeError):
            self.snapshot()
        with self.assertRaises(ValueError):
            self.api._check_cli_files(self.home)

    def test_directory_link_is_not_an_install(self):
        outside = self.plugin("linked", home=self.root)
        link = self.home / "plugins" / "linked"
        link.parent.mkdir()
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            self.snapshot()
        self.assertFalse(self.cli.called)
