"""Exercise the plugin router with real Hermes adapters and isolated homes only."""
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import hermes_cli
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError:
    hermes_cli = None


@unittest.skipUnless(hermes_cli, "Hermes runtime and FastAPI tests required")
class AgentEditorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".hermes"
        self.home = self.root / "profiles" / "writer"
        env = patch.dict(os.environ, HERMES_HOME=str(self.root), HOME=tmp.name,
                         USERPROFILE=tmp.name, LOCALAPPDATA=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        import hermes_constants as hc
        from hermes_cli import profiles
        memo = patch.object(hc, "_default_hermes_root_memo", None, create=True)
        memo.start()
        self.addCleanup(memo.stop)
        self.assertEqual(hc.get_hermes_home(), self.root)
        self.assertEqual(hc.get_default_hermes_root(), self.root)
        self.assertEqual(profiles.get_profile_dir("writer"), self.home)
        self.home.mkdir(parents=True)
        self.meta = self.home / "profile.yaml"
        self.soul = self.home / "SOUL.md"
        self.config = self.home / "config.yaml"
        self.meta.write_text("display_name: CLI\ndescription: Original\ndescription_auto: true\n"
                             "ui_meta: {hermes-bots: {title: Bot, sectionId: private-team}, other: keep}\n"
                             "_ui_meta_revisions: {hermes-bots: 4}\n", encoding="utf-8")
        self.soul.write_bytes(b"Hello!\n")
        self.config.write_bytes(b"# preserve\nmodel: private-model\nskills:\n  disabled: [read, absent]\n"
                                b"  platform_disabled: {cli: [edit]}\n")
        for name in ("read", "edit", "hermes-agent"):
            path = self.home / "skills" / "category" / name
            path.mkdir(parents=True)
            (path / "SKILL.md").write_bytes(b"# private-body")
        path = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"
        spec = importlib.util.spec_from_file_location("editor_api_test", path)
        assert spec and spec.loader
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        app = FastAPI()
        app.include_router(self.api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_save_updates_both_labels_and_only_global_disabled_for_existing_skills(self):
        from hermes_cli import profiles, config_backend
        from hermes_cli.skills_config import get_disabled_skills
        before = self.load()
        payload = dict(before, name="文案", description="New role", soul="New soul!\n",
                       skills=[{"name": "edit", "enabled": False}, {"name": "read", "enabled": True}])
        response = self.client.post("/agent", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        after = self.load()
        self.assertEqual(response.json(), after)
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertEqual(after["bot"], "writer")
        meta = profiles.read_profile_meta(self.home)
        self.assertEqual((meta["bot_title"], meta["display_name"]), ("文案", "文案"))
        self.assertEqual(meta["description"], "New role")
        self.assertFalse(meta["description_auto"])
        raw = config_backend.read_config_doc(self.meta)
        self.assertEqual(raw["_ui_meta_revisions"]["hermes-bots"], 5)
        self.assertEqual(raw["ui_meta"]["hermes-bots"]["sectionId"], "private-team")
        self.assertEqual(raw["ui_meta"]["other"], "keep")
        self.assertEqual(self.soul.read_text(encoding="utf-8"), payload["soul"])
        cfg = config_backend.read_config_doc(self.config)
        self.assertEqual(get_disabled_skills(cfg), {"edit", "absent"})
        self.assertEqual(cfg["skills"]["platform_disabled"], {"cli": ["edit"]})
        self.assertEqual(cfg["model"], "private-model")
        self.assertIn(b"# preserve", self.config.read_bytes())
        self.assertFalse((self.root / "config.yaml").exists())
        self.assertEqual(self.client.post("/agent", json=before).status_code, 409)
        self.assertEqual(after, self.load())

    def test_default_requires_no_existing_files_and_noop_does_not_materialize_defaults(self):
        row = self.load("default")
        self.assertEqual(row["name"], "default")
        self.assertEqual(self.client.post("/agent", json=row).json(), row)
        self.assertEqual(list(self.root.iterdir()), [self.root / "profiles"])
        saved = self.client.post("/agent", json=dict(row, name="Root", soul="new"))
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.load("default")["name"], "Root")
        self.assertEqual((self.root / "SOUL.md").read_text(encoding="utf-8"), "new")
        self.assertEqual(self.load()["name"], "Bot")

    def test_agent_sections_validate_home_scope_and_target_before_any_mutation(self):
        for section in ('plugins', 'routines'):
            path = '/agent/' + section
            self.assertEqual(self.client.get(path, params={'bot': '../writer'}).status_code, 404)
            with patch.object(self.api.account_pool, 'management_block', return_value='blocked'):
                self.assertEqual(self.client.post(path, json={'bot': 'writer'}).status_code, 403)
                self.assertEqual(self.client.get(path, params={'bot': 'writer'}).status_code, 403)
            res = self.client.get(path, params={'bot': 'writer'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers['cache-control'], 'no-store')
            self.assertEqual(res.json()['bot'], 'writer')
            self.assertIsInstance(res.json()[section], list)
            self.assertTrue(res.json()['revision'])
            self.assertIn(self.client.post(path, json={'bot': 'writer', 'path': 'bogus'}).status_code, (400, 409))

    def test_scope_rejects_other_homes_and_other_secret_stamps(self):
        import hermes_constants as hc
        from agent.secret_scope import set_secret_scope, reset_secret_scope
        row = dict(self.load(), soul="do not write")
        for install, reset in ((lambda: hc.set_hermes_home_override(self.home), hc.reset_hermes_home_override),
                               (lambda: set_secret_scope({}, profile_home=str(self.home)), reset_secret_scope)):
            token = install()
            try:
                self.assertEqual(self.client.get("/agent?bot=writer").status_code, 403)
                self.assertEqual(self.client.post("/agent", json=row).status_code, 403)
            finally:
                reset(token)
        self.assertEqual(self.soul.read_bytes(), b"Hello!\n")

    def test_unknown_noncanonical_ghost_and_deleted_profiles(self):
        row = self.load()
        (self.home.parent / "ghost").mkdir()
        deleted = self.home.parent / ".deleted"
        deleted.mkdir()
        (deleted / "writer").touch()
        for bot in ("../writer", "..\\writer", "WRITER", " writer", "writer\n", "missing", "ghost", "writer"):
            self.assertEqual(self.client.get("/agent", params={"bot": bot}).status_code, 404)
            self.assertEqual(self.client.post("/agent", json=dict(row, bot=bot)).status_code, 404)
        self.assertFalse((self.home / "config.yaml.lock").exists())

    def test_validate_whole_payload_before_writing_any_field(self):
        row = self.load()
        changes: list[dict] = [{"skills": [{"name": key, "enabled": value}]} for key, value in
                   [("absent", True), ("../other", True), ("read", 1), ("hermes-agent", False)]]
        changes += [{"name": ""}, {"name": "too\nlong"}, {"name": "x" * 65}, {"soul": 1},
                    {"description": "a" * 4097}, {"skills": [row["skills"][0]] * 2}, {"path": "../"}]
        for change in changes:
            response = self.client.post("/agent", json={**row, "soul": "another", **change})
            self.assertEqual(response.status_code, 400, change)
        self.assertEqual(self.client.post("/agent", json=dict(row, soul="a" * 1048577)).status_code, 413)
        self.assertEqual(self.load(), row)
        self.assertFalse((self.home / "config.yaml.lock").exists())

    def test_invalid_yaml_and_wrong_shapes_fail_closed_without_leaking_details(self):
        for target, text in [(self.meta, "ui_meta: [private-label"), (self.meta, "ui_meta: private-label"),
                             (self.config, "skills: private-label"), (self.config, "skills: {disabled: {k: 3}}")]:
            with self.subTest(text=text):
                original = target.read_bytes()
                target.write_bytes(text.encode())
                response = self.client.get("/agent?bot=writer")
                target.write_bytes(original)
                self.assertEqual(response.status_code, 409)
                self.assertNotIn("private-label", response.text)
                self.assertNotIn(str(self.home), response.text)

    def test_competing_saves_have_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        row = self.load()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda x: self.client.post("/agent", json=dict(row, soul=x)), ["A", "B"]))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assertEqual(next(r.json() for r in results if r.status_code == 200), self.load())

    def test_external_changes_invalidate_revision_even_when_skill_name_unchanged(self):
        for target in (self.soul, self.meta, self.config, self.home / "skills/category/edit/SKILL.md"):
            with self.subTest(file=target.name):
                old = self.load()
                target.write_bytes(target.read_bytes() + b"\n# modified\n")
                result = self.client.post("/agent", json=dict(old, name="Stale"))
                self.assertEqual(result.status_code, 409)
                self.assertEqual(self.load()["name"], "Bot")

    def test_reject_linked_files_including_lock_and_skill_index(self):
        row = self.load()
        outside = self.root.parent / "outside"
        outside.write_bytes(b"sensitive")
        for target in (self.soul, self.meta, self.config, self.home / "config.yaml.lock",
                       self.home / "skills/category/read/SKILL.md"):
            backup = target.with_suffix(".hold")
            if target.exists():
                target.rename(backup)
            target.hardlink_to(outside)
            for result in (self.client.get("/agent?bot=writer"),
                           self.client.post("/agent", json=dict(row, name="No"))):
                self.assertEqual(result.status_code, 409, target.name)
                self.assertNotIn("sensitive", result.text)
            target.unlink()
            if backup.exists():
                backup.rename(target)
            self.assertEqual(outside.read_bytes(), b"sensitive")

    def test_linked_directory_rejected_including_windows_junction(self):
        row = self.load()
        for folder in (self.home / "skills/category", self.home / "skills", self.home, self.home.parent):
            outside = self.root.parent / "outside"
            folder.rename(outside)
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(folder))
            else:
                folder.symlink_to(outside, target_is_directory=True)
            try:
                self.assertEqual(self.client.get("/agent?bot=writer").status_code, 409)
                self.assertEqual(self.client.post("/agent", json=dict(row, soul="No")).status_code, 409)
            finally:
                folder.rmdir() if os.name == "nt" else folder.unlink()
                outside.rename(folder)
        self.assertEqual(self.soul.read_bytes(), b"Hello!\n")

    def test_stage_failure_or_silent_writer_does_not_publish_partial_edit(self):
        for fail in (OSError("private-failure"), None):
            with self.subTest(fail=fail):
                row = self.load()
                update = dict(row, name="Changed", soul="new", skills=[{"name": "edit", "enabled": False}])
                with patch("hermes_cli.config_backend.write_config_key", side_effect=fail):
                    response = self.client.post("/agent", json=update)
                self.assertEqual(response.status_code, 409)
                self.assertNotIn("private-failure", response.text)
                self.assertEqual(row, self.load())
                self.assertFalse(list(self.home.glob(".agent-edit-*")))

    def test_external_edit_mid_publish_is_preserved_and_earlier_file_rolled_back(self):
        row = self.load()
        original = self.meta.read_bytes()
        replace = os.replace

        def race(source, dest, *args, **kwargs):
            result = replace(source, dest, *args, **kwargs)
            if Path(dest) == self.meta:
                self.soul.write_bytes(b"concurrent edit")
            return result

        with patch("os.replace", side_effect=race):
            response = self.client.post("/agent", json=dict(row, name="Another", soul="will conflict"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.soul.read_bytes(), b"concurrent edit")
        self.assertEqual(self.meta.read_bytes(), original)

    def test_local_catalog_uses_declared_names_and_ignores_external_and_support_dirs(self):
        skill = self.home / "skills/category/read"
        (skill / "SKILL.md").write_bytes(b"---\nname: reader\n---\nprivate-body")
        for folder in (self.root / "shared", skill / "references"):
            folder.mkdir()
            (folder / "SKILL.md").write_bytes(b"hidden")
        self.config.write_bytes(b"skills: {disabled: [reader], external_dirs: [../../shared]}\n")
        row = self.load()
        self.assertEqual({s["name"]: s["enabled"] for s in row["skills"]},
                         {"reader": False, "edit": True, "hermes-agent": True})
        result = self.client.post("/agent", json=dict(row, skills=[{"name": "reader", "enabled": True}]))
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(all(s["enabled"] for s in self.load()["skills"]))
        self.assertIn(b"../../shared", self.config.read_bytes())

    def test_cannot_silently_enable_one_copy_covered_by_a_shared_disabled_name(self):
        second = self.home / "skills/other/read"
        second.mkdir(parents=True)
        (second / "SKILL.md").write_bytes(b"second copy")
        row = self.load()
        copies = [s for s in row["skills"] if s["name"].endswith("/read")]
        self.assertEqual(len(copies), 2)
        self.assertFalse(any(s["enabled"] for s in copies))
        copies[0]["enabled"] = True
        result = self.client.post("/agent", json=row)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(self.load()["revision"], row["revision"])

    def load(self, bot="writer"):
        response = self.client.get("/agent", params={"bot": bot})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def test_read_is_profile_local_and_projects_only_editable_fields(self):
        row = self.load()
        self.assertEqual(set(row), {"bot", "revision", "name", "description", "soul", "skills"})
        self.assertEqual((row["bot"], row["name"], row["description"], row["soul"]),
                         ("writer", "Bot", "Original", "Hello!\n"))
        self.assertNotIn("private-", str(row))
        self.assertNotIn(str(self.root), str(row))
        self.assertEqual({s["name"]: s["enabled"] for s in row["skills"]},
                         {"read": False, "edit": True, "hermes-agent": True})
        self.assertTrue(next(s for s in row["skills"] if s["name"] == "hermes-agent")["essential"])
        self.assertEqual(row, self.load())
        self.assertEqual(self.load("default")["skills"], [])
        self.assertFalse((self.home / "config.yaml.lock").exists())
