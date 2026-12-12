"""End-to-end tests of dashboard/plugin_api.py against a throwaway Hermes home.

Needs a Hermes install on PYTHONPATH (``hermes_cli``) plus FastAPI's TestClient; skipped otherwise.
Network catalogs are stubbed so the test is deterministic and offline.
"""

import importlib.util
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

try:
    import hermes_cli  # noqa: F401
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    HAVE_HERMES = True
except Exception:  # pragma: no cover - depends on the environment
    HAVE_HERMES = False

CODEX_CATALOG = ["gpt-6.2-sol", "gpt-6-sol", "gpt-6-luna"]
ANTHROPIC_CATALOG = ["claude-opus-5-5", "claude-sonnet-5-5"]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@unittest.skipUnless(HAVE_HERMES, "Hermes (hermes_cli) and fastapi.testclient are not importable")
class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agent-model-test-")
        self.home = Path(self.tmp) / ".hermes"
        _write(self.home / "config.yaml",
               "# main config\nmodel:\n  default: gpt-6.2-sol\n  provider: openai-codex\nagent:\n  max_turns: 40\n")
        _write(self.home / "profiles" / "alpha" / "config.yaml",
               "model:\n  default: claude-sonnet-5-5\n  provider: anthropic\n  context_length: 1000\n"
               "fallback_model:\n  provider: openai-codex\n  model: gpt-5.4\n")
        _write(self.home / "profiles" / "beta" / "config.yaml",
               "model:\n  default: gpt-5.4\n  provider: openai-codex\n")
        # Scratch can be nested inside the native Hermes root. In that case
        # HERMES_HOME alone resolves back to the real installation on Windows.
        env = patch.dict(os.environ, HERMES_HOME=str(self.home), LOCALAPPDATA=self.tmp,
                         USERPROFILE=self.tmp, HOME=self.tmp)
        env.start()
        self.addCleanup(env.stop)
        self._reset_hermes_memos()

        name = "agent_model_plugin_api_under_test"
        sys.modules.pop(name, None)
        sys.modules.pop("hermes_plugin_agent_model_core", None)
        spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
        assert spec is not None and spec.loader is not None
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        # Safety: never run against a real Hermes home.
        if Path(self.api._hermes_root()).resolve() != self.home.resolve():
            self.fail(f"plugin resolved {self.api._hermes_root()} instead of the temp home; refusing to continue")
        catalogs = {"openai-codex": CODEX_CATALOG, "anthropic": ANTHROPIC_CATALOG}
        self.api._fetch_catalog = lambda p: self._fake_catalog(p, catalogs)
        self.api._providers = lambda: [{"id": "anthropic", "label": "Anthropic", "aliases": [], "authenticated": True},
                                       {"id": "openai-codex", "label": "Codex", "aliases": ["codex"], "authenticated": True}]
        self.api._providers_cache = (1e18, self.api._providers())
        self.api._md_models = lambda p: {}
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/agent-model")
        self.client = TestClient(app)

    def _fake_catalog(self, provider, catalogs):
        ids = catalogs.get(provider)
        with self.api._catalog_lock:
            self.api._catalog_cache[provider.lower()] = (1e18, ids)
            self.api._catalog_inflight.pop(provider.lower(), None)
        return ids

    def _reset_hermes_memos(self):
        try:
            import hermes_constants
            hermes_constants._default_hermes_root_memo = None
        except Exception:
            pass

    def tearDown(self):
        self._reset_hermes_memos()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def url(self, path):
        return "/api/plugins/agent-model" + path

    def raw(self, profile):
        from hermes_cli.config import read_user_config_raw
        base = self.home if profile == "default" else self.home / "profiles" / profile
        return read_user_config_raw(base / "config.yaml")

    def test_state_includes_ungrouped_profiles_on_partial_discovery(self):
        from hermes_cli import profiles

        root = self.home / "profiles"
        _write(root / "solo" / "profile.yaml",
               "display_name: Unassigned\nui_meta:\n  hermes-bots:\n    title: Solo bot\n")
        _write(root / "tester" / "config.yaml", "{}")
        _write(root / ".deleted" / "tester", "deleted\n")
        _write(root / "ghost" / "logs" / "agent.log", "")
        _write(root / "bad.name" / "config.yaml", "{}")
        _write(root / "default" / "profile.yaml", "display_name: Wrong default")
        res = self.client.post(self.url("/rules/from-bot"), json={"bot": "alpha"})
        self.assertEqual(res.status_code, 200)
        alpha = next(p for p in profiles.list_profiles(lazy_skill_count=True) if p.name == "alpha")
        alpha.bot_title = "Assigned bot"
        with patch.object(profiles, "list_profiles", return_value=[alpha]):
            state = self.client.get(self.url("/state")).json()
        self.assertCountEqual([b["name"] for b in state["bots"]], ["default", "alpha", "beta", "solo"])
        bots = {b["name"]: b for b in state["bots"]}
        self.assertEqual(bots["alpha"]["bot_title"], "Assigned bot")
        self.assertEqual(bots["solo"]["bot_title"], "Solo bot")
        self.assertEqual(bots["solo"]["display_name"], "Unassigned")
        self.assertIsNone(bots["solo"]["rule_id"])
        self.assertIsNone(bots["solo"]["primary"])
        self.assertFalse((root / "solo" / "config.yaml").exists())

    def test_state_without_profile_helpers_uses_only_live_profile_homes(self):
        root = self.home / "profiles"
        _write(root / "solo" / "profile.yaml", "ui_meta: {hermes-bots: {title: Solo}}")
        _write(root / "tester" / "profile.yaml", "{}")
        _write(root / ".deleted" / "tester", "incomplete\n")
        _write(root / "ghost" / "logs" / "log", "")
        _write(root / ".hidden" / "config.yaml", "{}")
        _write(root / "bad.name" / "config.yaml", "{}")
        with patch.dict(sys.modules, {"hermes_cli.profiles": None}):
            res = self.client.get(self.url("/state"))
        self.assertEqual(res.status_code, 200)
        bots = res.json()["bots"]
        self.assertCountEqual([b["name"] for b in bots], ["default", "alpha", "beta", "solo"])
        self.assertEqual(next(b["bot_title"] for b in bots if b["name"] == "solo"), "Solo")

    def test_profile_links_cannot_escape_the_root(self):
        outside = Path(self.tmp) / "outside"
        _write(outside / "config.yaml", "model: leaked\n")
        link = self.home / "profiles" / "escape"
        if os.name == "nt":  # junctions do not need Windows symlink privileges
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        state = self.client.get(self.url("/state")).json()
        self.assertCountEqual([b["name"] for b in state["bots"]], ["default", "alpha", "beta"])
        res = self.client.post(self.url("/assign"), json={"bot": "escape", "rule_id": None})
        self.assertEqual(res.status_code, 404)

    def test_usage_counts_session_input_and_output_by_start_time(self):
        now = 2_000_000_000.5
        cutoff = now - 7 * 86400
        db = self.home / "profiles" / "alpha" / "state.db"
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("""CREATE TABLE sessions(started_at REAL, ended_at REAL,
                           input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                           reasoning_tokens INTEGER)""")
            writer.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)", [
                (cutoff - 1, now, 8, 2, 0, 0), (cutoff, now, 90, 10, 0, 0),
                (cutoff + 0.1, None, 5, 2, 1000, 500), (now, None, None, 3, 0, 0),
            ])
            writer.commit()  # committed rows still live in the WAL
            with patch.object(self.api, "time") as clock:
                clock.time.return_value = now
                res = self.client.get(self.url("/usage"), params={"bot": "alpha"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"last_7_days": 10, "total": 120})

    def test_usage_all_reads_one_live_roster_with_one_cutoff(self):
        now = 2_000_000_000.5
        cutoff = now - 7 * 86400
        root = self.home / "profiles"
        _write(root / "solo" / "profile.yaml", "display_name: Unassigned\n")
        _write(root / "beta" / "state.db", "not a database")
        _write(root / "missing" / "config.yaml", "{}")
        for home, rows in [(self.home, []), (root / "alpha", [(cutoff, 8, 2), (cutoff + 0.1, 5, 2)]),
                           (root / "solo", [(cutoff + 0.1, 3, 1)]), (root / "tester", [(now, 99, 1)])]:
            home.mkdir(exist_ok=True)
            with closing(sqlite3.connect(home / "state.db")) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE sessions(started_at REAL, input_tokens INTEGER, output_tokens INTEGER)")
                conn.executemany("INSERT INTO sessions VALUES (?, ?, ?)", rows)
                conn.commit()
        _write(root / ".deleted" / "tester", "deleted\n")
        before = set(self.home.rglob("*"))
        with (patch.object(self.api, "_profile_homes", wraps=self.api._profile_homes) as roster,
              patch.object(self.api, "time") as clock):
            clock.time.return_value = now
            res = self.client.get(self.url("/usage/all"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"usage": {
            "default": {"last_7_days": 0, "total": 0},
            "alpha": {"last_7_days": 7, "total": 17},
            "beta": {"last_7_days": None, "total": None},
            "missing": {"last_7_days": None, "total": None},
            "solo": {"last_7_days": 4, "total": 4},
        }})
        roster.assert_called_once_with()
        clock.time.assert_called_once_with()
        self.assertEqual(set(self.home.rglob("*")), before)

    def test_usage_leaves_idle_wal_database_and_missing_files_untouched(self):
        db = self.home / "state.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE sessions(started_at REAL, input_tokens INTEGER, output_tokens INTEGER)")
        _write(self.home / "profiles" / "beta" / "state.db", "not a database")
        _write(self.home / "profiles" / "tester" / "config.yaml", "{}")
        _write(self.home / "profiles" / ".deleted" / "tester", "deleted\n")
        _write(self.home / "plugin-data" / "bot-model" / "rules.json", "{}")
        before = set(self.home.rglob("*"))
        snapshot = db.read_bytes()
        self.assertEqual(self.client.get(self.url("/usage?bot=default")).json(), {"last_7_days": 0, "total": 0})
        for name in ("alpha", "beta"):
            self.assertEqual(self.client.get(self.url("/usage"), params={"bot": name}).json(),
                             {"last_7_days": None, "total": None})
        for name in ("unknown", "Alpha", "../alpha", "tester", ""):
            self.assertEqual(self.client.get(self.url("/usage"), params={"bot": name}).status_code, 404)
        self.assertEqual(db.read_bytes(), snapshot)
        self.assertEqual(set(self.home.rglob("*")), before)

    def test_activity_only_unexpired_turns_without_full_profile_or_catalog_poll(self):
        from hermes_cli import profiles

        now = 2_000_000_000.5
        root = self.home / "profiles"
        _write(root / "solo" / "profile.yaml", "display_name: Other name\n")
        _write(root / "bad" / "state.db", "broken")
        _write(root / "missing" / "config.yaml", "{}")
        for home, times in [(self.home, [now - 1, now]), (root / "alpha", [now + 1, now + 2]),
                            (root / "beta", []), (root / "solo", [now + 0.1]), (root / "tester", [now + 5])]:
            home.mkdir(exist_ok=True)
            with closing(sqlite3.connect(home / "state.db")) as conn:
                conn.execute("CREATE TABLE session_turn_leases(expires_at REAL)")
                conn.executemany("INSERT INTO session_turn_leases VALUES (?)", [(t,) for t in times])
                conn.commit()
        _write(root / ".deleted" / "tester", "deleted\n")
        before = set(self.home.rglob("*"))
        with (patch.object(self.api, "time") as clock,
              patch.object(profiles, "list_profiles") as listing,
              patch.object(self.api, "_read_cfg") as config,
              patch.object(self.api, "_health") as health):
            clock.time.return_value = now
            res = self.client.get(self.url("/activity"))
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.json(), {"running": ["alpha", "solo"]})
            clock.time.return_value = now + 2
            self.assertEqual(self.client.get(self.url("/activity")).json(), {"running": []})
            listing.assert_not_called()
            config.assert_not_called()
            health.assert_not_called()
        self.assertEqual(set(self.home.rglob("*")), before)

    def test_malformed_counters_and_lease_expiry_do_not_report_usage_or_activity(self):
        with closing(sqlite3.connect(self.home / "state.db")) as conn:
            conn.executescript("""
                CREATE TABLE sessions(started_at REAL, input_tokens INTEGER, output_tokens INTEGER);
                INSERT INTO sessions VALUES (1, 1.5, 0);
                CREATE TABLE session_turn_leases(expires_at REAL);
                INSERT INTO session_turn_leases VALUES ('broken');
            """)
        self.assertEqual(self.client.get(self.url("/activity")).json(), {"running": []})
        usage = self.client.get(self.url("/usage?bot=default")).json()
        self.assertIsNone(usage["total"])

    def _duplicate_rules(self):
        path = self.home / "plugin-data" / "agent-model" / "rules.json"
        _write(path, json.dumps({"rules": [
            {"id": "first", "name": "First", "bots": ["alpha", "alpha"],
             "primary": {"provider": "anthropic", "model": "claude-sonnet-5-5"}},
            {"id": "later", "name": "Later", "bots": ["alpha", "default", "beta", "default", "alpha"],
             "primary": {"provider": "anthropic", "model": "claude-opus-5-5"}},
        ]}))
        return path

    def test_duplicate_memberships_first_win_without_saving_on_read(self):
        path = self._duplicate_rules()
        before = path.read_bytes()
        res = self.client.get(self.url("/state"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(path.read_bytes(), before)
        state = res.json()
        self.assertEqual([(r["id"], r["bots"]) for r in state["rules"]],
                         [("first", ["alpha"]), ("later", ["default", "beta"])])
        self.assertEqual({b["name"]: b["rule_id"] for b in state["bots"]},
                         {"alpha": "first", "default": "later", "beta": "later"})

    def test_missing_or_nonlist_memberships_do_not_claim_bots(self):
        path = self.home / "plugin-data" / "agent-model" / "rules.json"
        primary = {"provider": "anthropic", "model": "claude-sonnet-5-5"}
        fields = [{}, {"bots": "alpha"}, {"bots": {"alpha": True}}, {"bots": None},
                  {"bots": [None, {}, "alpha", 42, "beta", "alpha"]}]
        rules = [{"id": str(i), "name": str(i), "primary": primary, **field}
                 for i, field in enumerate(fields)]
        _write(path, json.dumps({"rules": rules}))
        before = path.read_bytes()
        res = self.client.get(self.url("/state"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r["bots"] for r in res.json()["rules"]], [[], [], [], [], ["alpha", "beta"]])
        self.assertEqual(path.read_bytes(), before)

    def _check_losing_rule(self, *, edit):
        path = self._duplicate_rules()
        alpha = self.home / "profiles" / "alpha" / "config.yaml"
        before = alpha.read_bytes()
        if edit:
            model = "gpt-6-sol"
            res = self.client.patch(self.url("/rules/later"), json={
                "primary": {"provider": "openai-codex", "model": model}})
        else:
            model = "claude-opus-5-5"
            res = self.client.post(self.url("/rules/later/apply"))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(alpha.read_bytes(), before)
        backups = path.parent / "backups"
        self.assertFalse((backups / "alpha.jsonl").exists())
        members = ["default", "beta"]
        self.assertEqual(res.json()["applied"], [{"bot": b, "changed": True, "error": ""} for b in members])
        for b in members:
            self.assertEqual(self.raw(b)["model"]["default"], model)
            self.assertEqual(len((backups / f"{b}.jsonl").read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual([r["bots"] for r in res.json()["state"]["rules"]], [["alpha"], members])
        if edit:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([r["bots"] for r in saved["rules"]], [["alpha"], members])

    def test_edit_losing_rule_only_changes_its_unique_members(self):
        self._check_losing_rule(edit=True)

    def test_apply_losing_rule_only_changes_its_unique_members(self):
        self._check_losing_rule(edit=False)

    def test_full_flow(self):
        state = self.client.get(self.url("/state?wait=1")).json()
        names = sorted(b["name"] for b in state["bots"])
        self.assertEqual(names, ["alpha", "beta", "default"])
        beta = next(b for b in state["bots"] if b["name"] == "beta")
        self.assertEqual(state["health"][beta["primary_key"]]["status"], "error")   # gpt-5.4 retired / gone

        # create a rule; bad input is a 400
        self.assertEqual(self.client.post(self.url("/rules"), json={"name": "x"}).status_code, 400)
        res = self.client.post(self.url("/rules"), json={
            "name": "Smart", "primary": {"provider": "anthropic", "model": "claude-opus-5-5"},
            "fallback": {"provider": "openai-codex", "model": "gpt-6.2-sol"}}).json()
        rule = res["state"]["rules"][0]
        self.assertEqual(res["state"]["health"][rule["primary_key"]]["status"], "ok")

        # assign alpha: its config is rewritten, unrelated keys survive, backup written
        res = self.client.post(self.url("/assign"), json={"bot": "alpha", "rule_id": rule["id"]}).json()
        self.assertEqual(res["applied"], [{"bot": "alpha", "changed": True, "error": ""}])
        cfg = self.raw("alpha")
        self.assertEqual(cfg["model"], {"default": "claude-opus-5-5", "provider": "anthropic"})
        self.assertEqual(cfg["fallback_model"], {"provider": "openai-codex", "model": "gpt-6.2-sol"})
        backups = self.home / "plugin-data" / "agent-model" / "backups" / "alpha.jsonl"
        self.assertIn("claude-sonnet-5-5", backups.read_text(encoding="utf-8"))
        alpha = next(b for b in res["state"]["bots"] if b["name"] == "alpha")
        self.assertTrue(alpha["in_sync"])

        # assign default: comments and other sections preserved
        self.client.post(self.url("/assign"), json={"bot": "default", "rule_id": rule["id"]})
        text = (self.home / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("max_turns: 40", text)
        self.assertIn("# main config", text)   # comments survive the rewrite
        self.assertIn("claude-opus-5-5", text)

        # drift: someone edits alpha by hand → out of sync → apply fixes it
        cfg_path = self.home / "profiles" / "alpha" / "config.yaml"
        cfg_path.write_text(cfg_path.read_text(encoding="utf-8").replace("claude-opus-5-5", "claude-sonnet-5-5"),
                            encoding="utf-8")
        state = self.client.get(self.url("/state")).json()
        self.assertFalse(next(b for b in state["bots"] if b["name"] == "alpha")["in_sync"])
        res = self.client.post(self.url(f"/rules/{rule['id']}/apply")).json()
        self.assertTrue(next(b for b in res["state"]["bots"] if b["name"] == "alpha")["in_sync"])

        # editing the rule re-applies to members; an outdated model gets flagged
        res = self.client.patch(self.url(f"/rules/{rule['id']}"), json={
            "primary": {"provider": "openai-codex", "model": "gpt-5.4"}, "fallback": None}).json()
        self.assertEqual(sorted(a["bot"] for a in res["applied"] if a["changed"]), ["alpha", "default"])
        self.assertNotIn("fallback_model", self.raw("alpha"))
        self.assertEqual(self.raw("alpha")["model"]["provider"], "openai-codex")
        new_rule = res["state"]["rules"][0]
        health = res["state"]["health"][new_rule["primary_key"]]
        self.assertEqual(health["status"], "error")
        self.assertIn("retired", [i["code"] for i in health["issues"]])

        # unassign keeps the config; delete keeps configs; unknown ids are 404
        self.client.post(self.url("/assign"), json={"bot": "alpha", "rule_id": None})
        self.assertEqual(self.raw("alpha")["model"]["default"], "gpt-5.4")
        self.assertEqual(self.client.post(self.url("/assign"), json={"bot": "ghost", "rule_id": None}).status_code, 404)
        self.assertEqual(self.client.delete(self.url("/rules/nope")).status_code, 404)
        res = self.client.delete(self.url(f"/rules/{rule['id']}")).json()
        self.assertEqual(res["state"]["rules"], [])
        self.assertEqual(self.raw("default")["model"]["default"], "gpt-5.4")

    def test_rules_imported_from_old_bot_model_dir(self):
        old = self.home / "plugin-data" / "bot-model"
        (old / "backups").mkdir(parents=True)
        (old / "rules.json").write_text(json.dumps({"version": 1, "rules": [
            {"id": "r_old", "name": "Top Tier", "primary": {"provider": "anthropic", "model": "claude-opus-5-5"},
             "fallback": {"provider": "openai-codex", "model": "gpt-6.2-sol"}, "bots": ["alpha"]}]}), encoding="utf-8")
        (old / "backups" / "alpha.jsonl").write_text("{}\n", encoding="utf-8")
        state = self.client.get(self.url("/state")).json()
        self.assertEqual([(r["name"], r["bots"], r["fallbacks"]) for r in state["rules"]],
                         [("Top Tier", ["alpha"], [{"provider": "openai-codex", "model": "gpt-6.2-sol"}])])
        new = self.home / "plugin-data" / "agent-model"
        self.assertTrue((new / "rules.json").is_file() and (new / "backups" / "alpha.jsonl").is_file())
        self.assertTrue((old / "rules.json").is_file(), "old data is copied, not moved")
        # Only once: later changes to the old dir are not re-imported.
        (old / "rules.json").write_text(json.dumps({"rules": []}), encoding="utf-8")
        self.assertEqual(len(self.client.get(self.url("/state")).json()["rules"]), 1)

    def test_fallback_chain_written_in_order(self):
        chain = [{"provider": "openai-codex", "model": "gpt-6.2-sol"}, {"provider": "anthropic", "model": "claude-opus-5-5"},
                 {"provider": "openai-codex", "model": "gpt-6-luna"}]
        res = self.client.post(self.url("/rules"), json={
            "name": "Chain", "primary": {"provider": "anthropic", "model": "claude-sonnet-5-5"}, "fallbacks": chain}).json()
        rule = res["state"]["rules"][0]
        self.assertEqual(rule["fallbacks"], chain)
        self.assertEqual(len(rule["fallback_keys"]), 3)
        state = self.client.get(self.url("/state?wait=1")).json()
        self.assertEqual([state["health"][k]["status"] for k in rule["fallback_keys"]], ["ok", "ok", "ok"])
        self.client.post(self.url("/assign"), json={"bot": "beta", "rule_id": rule["id"]})
        self.assertEqual(self.raw("beta")["fallback_model"], chain)
        # Hermes reads it as an ordered chain (it walks these in sequence when a model fails) ...
        from agent.agent_init_fallback import _fallback_entries
        self.assertEqual([(e["provider"], e["model"]) for e in _fallback_entries(self.raw("beta")["fallback_model"])],
                         [(c["provider"], c["model"]) for c in chain])
        # ... and its config validator accepts it.
        from hermes_cli.config import _validate_fallback_model
        issues = []
        _validate_fallback_model(self.raw("beta")["fallback_model"], issues)
        self.assertEqual([(i.severity, i.message) for i in issues], [], "no errors or warnings")
        bad: list = []
        _validate_fallback_model([{"model": "no-provider"}], bad)
        self.assertTrue(bad, "validator check is live (it does report a broken chain)")
        # Reorder + shorten: config follows; empty list removes the block.
        res = self.client.patch(self.url(f"/rules/{rule['id']}"), json={"fallbacks": [chain[2], chain[0]]}).json()
        self.assertEqual(self.raw("beta")["fallback_model"], [chain[2], chain[0]])
        self.client.patch(self.url(f"/rules/{rule['id']}"), json={"fallbacks": []})
        self.assertNotIn("fallback_model", self.raw("beta"))

    def test_create_rule_from_bot(self):
        before = (self.home / "profiles" / "alpha" / "config.yaml").read_text(encoding="utf-8")
        res = self.client.post(self.url("/rules/from-bot"), json={"bot": "alpha"}).json()
        self.assertEqual(res["rule_name"], "New rule 0")
        rule = next(r for r in res["state"]["rules"] if r["id"] == res["rule_id"])
        self.assertEqual(rule["primary"], {"provider": "anthropic", "model": "claude-sonnet-5-5"})
        self.assertEqual(rule["fallbacks"], [{"provider": "openai-codex", "model": "gpt-5.4"}])
        self.assertEqual(rule["bots"], ["alpha"])
        alpha = next(b for b in res["state"]["bots"] if b["name"] == "alpha")
        self.assertTrue(alpha["in_sync"])
        # The bot's config is left exactly as it was (the rule was copied from it).
        self.assertEqual((self.home / "profiles" / "alpha" / "config.yaml").read_text(encoding="utf-8"), before)

        res = self.client.post(self.url("/rules/from-bot"), json={"bot": "beta"}).json()
        self.assertEqual(res["rule_name"], "New rule 1")
        self.assertEqual([r["name"] for r in res["state"]["rules"]], ["New rule 0", "New rule 1"])
        self.assertEqual(self.client.post(self.url("/rules/from-bot"), json={"bot": "ghost"}).status_code, 404)

        (self.home / "profiles" / "empty").mkdir(parents=True)
        (self.home / "profiles" / "empty" / "config.yaml").write_text("agent:\n  max_turns: 3\n", encoding="utf-8")
        resp = self.client.post(self.url("/rules/from-bot"), json={"bot": "empty"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("no model", resp.json()["detail"])

    def test_catalog_falls_back_when_live_list_fails(self):
        # e.g. Anthropic answering 401 inside the gateway process: the live list comes back empty.
        self.api._fetch_catalog = lambda p: self._fake_catalog(p, {})
        cat = self.client.get(self.url("/catalog"), params={"provider": "anthropic"}).json()
        self.assertEqual(cat["models_source"], "offline")
        self.assertTrue(cat["models"], "Hermes' curated Anthropic list is offered instead of nothing")
        self.assertTrue(all(m.startswith("claude") for m in cat["models"]))
        # ...but health never judges against that fallback list
        check = self.client.get(self.url("/check"), params={"provider": "anthropic", "model": "claude-x"}).json()
        self.assertEqual(check["health"]["status"], "unknown")

    def test_state_reports_backend_version(self):
        state = self.client.get(self.url("/state")).json()
        version = [l for l in (ROOT / "plugin.yaml").read_text(encoding="utf-8").splitlines() if l.startswith("version:")][0]
        self.assertIn(state["backend_version"], version)
        self.assertTrue(state["backend_version"])

    def test_check_and_catalog(self):
        ok = self.client.get(self.url("/check"), params={"provider": "anthropic", "model": "claude-opus-5-5"}).json()
        self.assertEqual(ok["health"]["status"], "ok")
        gone = self.client.get(self.url("/check"), params={"provider": "anthropic", "model": "claude-2"}).json()
        self.assertEqual(gone["health"]["issues"][0]["code"], "not_offered")
        self.assertEqual(self.client.get(self.url("/check"), params={"provider": "", "model": ""}).status_code, 400)
        cat = self.client.get(self.url("/catalog"), params={"provider": "anthropic"}).json()
        self.assertEqual(cat["models"], ANTHROPIC_CATALOG)
        # main config uses openai-codex (signed in) -> it is the default and listed first
        self.assertEqual(cat["default_provider"], "openai-codex")
        self.assertEqual([p["id"] for p in cat["providers"]], ["openai-codex", "anthropic"])
        self.assertTrue(cat["providers"][0]["default"])
        codex = self.client.get(self.url("/catalog"), params={"provider": "openai-codex"}).json()
        self.assertEqual(codex["models"], ["gpt-6.2-sol", "gpt-6-sol", "gpt-6-luna"])


if __name__ == "__main__":
    unittest.main()
