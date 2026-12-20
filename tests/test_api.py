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
    def test_failed_section_import_never_caches_a_partial_module(self):
        module = self.home / "failed_section.py"
        _write(module, 'raise ImportError("fixture")\n')
        name = f"hermes_plugin_failed_section_{module.stat().st_mtime_ns}"
        self.addCleanup(sys.modules.pop, name, None)
        with patch.object(self.api, "__file__", str(self.home / "plugin_api.py")):
            for _ in range(2):
                with self.assertRaises(ImportError):
                    self.api._load_core(module.name)
                self.assertNotIn(name, sys.modules)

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
        self.real_fetch_catalog = self.api._fetch_catalog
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

    def test_portrait_team_is_the_bots_section_not_the_model_rule(self):
        for name in ('alpha', 'beta'):
            _write(self.home / 'profiles' / name / 'profile.yaml',
                   'ui_meta: {hermes-bots: {sectionName: Research, sectionId: group-a, private: secret-note}}')
        def check():
            res = self.client.get(self.url('/state'))
            self.assertNotIn('secret-note', res.text)
            teams = {b['name']: b.get('team') for b in res.json()['bots']}
            self.assertEqual(teams, {'default': '', 'alpha': 'group-a', 'beta': 'group-a'})
        check()
        with patch.dict(sys.modules, {'hermes_cli.profiles': None}):
            check()

    def test_codex_options_do_not_wait_for_account_catalog(self):
        with patch.object(self.api, '_catalog_future', side_effect=AssertionError('catalog is slow')):
            for provider in ('openai-codex', 'openai'):
                for model in ('gpt-6.3-astra', 'gpt-6.2-sol'):
                    res = self.client.get(self.url('/check'), params=dict(provider=provider, model=model, options_only=1))
                    self.assertEqual(res.status_code, 200)
                    self.assertTrue(res.json()['fast'])
                    self.assertIn('high', res.json()['efforts'])
                    self.assertNotIn('health', res.json())

    def test_model_options_respect_route_and_endpoint(self):
        from types import SimpleNamespace
        def check(model, **kwargs):
            return self.client.get(self.url('/check'), params={'provider': 'anthropic', 'model': model, **kwargs}).json()
        with patch('agent.models_dev.get_model_capabilities', return_value=SimpleNamespace(supports_reasoning=True)):
            opus = check('claude-opus-5-5')
            self.assertTrue(opus.get('fast'))
            self.assertIn('high', opus['efforts'])
            self.assertFalse(check('claude-opus-5-5', base_url='https://relay.example/v1')['fast'])
            self.assertFalse(check('claude-sonnet-5-5')['fast'])
        with patch('agent.models_dev.get_model_capabilities', return_value=SimpleNamespace(supports_reasoning=False)):
            self.assertEqual(check('plain-chat-model')['efforts'], [])

    def test_stale_editor_cannot_restore_sonnet_over_opus(self):
        sonnet = {'provider': 'anthropic', 'model': 'claude-sonnet-5-5'}
        opus = {'provider': 'anthropic', 'model': 'claude-opus-5-5'}
        self.client.post(self.url('/rules'), json={'name': 'Team', 'primary': sonnet})
        rule = self.client.get(self.url('/state')).json()['rules'][0]
        old = self.client.post(self.url('/assign'), json={'bot': 'alpha', 'rule_id': rule['id']}).json()['state']['rules'][0]
        route = self.url('/rules/' + rule['id'])
        with patch.object(self.api.core, '_now', return_value=old['updated_at'] + 1):
            changed = self.client.patch(route, json={'primary': opus, 'expected_updated_at': old['updated_at']})
        self.assertEqual(changed.status_code, 200)
        stale = self.client.patch(route, json={'name': 'New title', 'primary': sonnet,
                                               'expected_updated_at': old['updated_at']})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.raw('alpha')['model']['default'], opus['model'])
        self.assertEqual(self.client.get(self.url('/state')).json()['rules'][0]['primary'], opus)

    def test_fast_mode_is_opt_in_for_the_whole_rule(self):
        primary = {'provider': 'anthropic', 'model': 'claude-sonnet-5-5'}
        fallback = {'provider': 'anthropic', 'model': 'claude-opus-5-5', 'reasoning_effort': 'high'}
        body = {'name': 'Speed', 'primary': primary, 'fallbacks': [fallback], 'service_tier': 'fast'}
        for invalid in ({'service_tier': 'turbo'}, {'fallbacks': []}):
            self.assertEqual(self.client.post(self.url('/rules'), json={**body, **invalid}).status_code, 400)
        result = self.client.post(self.url('/rules'), json=body).json()
        rule = result['state']['rules'][0]
        self.assertEqual(rule['service_tier'], 'fast')
        res = self.client.post(self.url('/assign'), json={'bot': 'default', 'rule_id': rule['id']}).json()
        self.assertTrue(next(b for b in res['state']['bots'] if b['name'] == 'default')['in_sync'])
        cfg = self.raw('default')
        self.assertEqual(cfg['agent']['service_tier'], 'fast')
        self.assertEqual(cfg['agent']['max_turns'], 40)
        self.assertEqual(cfg['agent']['reasoning_overrides'][fallback['model']], 'high')
        self.assertNotIn('service_tier', cfg['fallback_model'])
        url = self.url('/rules/' + rule['id'])
        self.assertEqual(self.client.patch(url, json={'fallbacks': []}).status_code, 400)
        self.assertEqual(self.client.patch(url, json={'service_tier': 'normal'}).status_code, 200)
        self.assertEqual(self.raw('default')['agent']['service_tier'], 'normal')
        backups = self.home / 'plugin-data' / 'agent-model' / 'backups' / 'default.jsonl'
        self.assertEqual(json.loads(backups.read_text(encoding='utf-8').splitlines()[-1])['service_tier'], 'fast')
        self.assertEqual(self.client.patch(url, json={'service_tier': 'default'}).status_code, 200)
        self.assertEqual(self.raw('default')['agent']['service_tier'], 'normal')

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

    def test_activity_distinguishes_an_exact_task_pin_from_a_matching_fallback(self):
        home = self.home / 'profiles' / 'alpha'
        with closing(sqlite3.connect(home / 'state.db')) as conn:
            conn.executescript("""
                CREATE TABLE session_turn_leases(conversation_id TEXT, expires_at REAL);
                INSERT INTO session_turn_leases VALUES ('active', 4000000000);
                CREATE TABLE sessions(id TEXT, parent_session_id TEXT, end_reason TEXT, billing_provider TEXT,
                    model TEXT, last_activity_at REAL, started_at REAL, source TEXT);
                INSERT INTO sessions VALUES ('active', NULL, NULL, 'anthropic', 'claude-opus-5-5', 100, 90, 'kanban');
            """)
        folder = self.home / 'kanban' / 'boards' / 'test-board'
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / 'kanban.db')) as board:
            board.executescript("""
                CREATE TABLE tasks(id TEXT, assignee TEXT, current_run_id INT, status TEXT, model_override TEXT, provider_override TEXT);
                CREATE TABLE task_events(id INTEGER PRIMARY KEY, task_id TEXT, run_id INT, kind TEXT, payload TEXT);
                INSERT INTO tasks VALUES ('t_12345678', 'alpha', 5, 'running', 'claude-opus-5-5', 'anthropic');
                INSERT INTO task_events VALUES (1, 't_12345678', 4, 'owner_admitted', '{"session_id":"active"}');
            """)
            current = lambda: self.client.get(self.url('/activity')).json()['current']['alpha']
            self.assertNotIn('pin', current(), 'previous run is not this admission')
            board.execute('INSERT INTO task_events VALUES (?, ?, ?, ?, ?)', (2, 't_12345678', 5, 'owner_admitted',
                          json.dumps({'session_id': 'active', 'db': str(home / 'state.db'), 'other': 'PRIVATE'})))
            board.commit()
            self.assertEqual(current()['pin'], {'board': 'test-board', 'task': 't_12345678', 'run': 5})
            board.execute('UPDATE tasks SET model_override=NULL, provider_override=NULL')
            board.commit()
            self.assertNotIn('pin', current())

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
            self.assertEqual(res.json(), {"running": ["alpha", "solo"], "current": {}})
            clock.time.return_value = now + 2
            self.assertEqual(self.client.get(self.url("/activity")).json(), {"running": [], "current": {}})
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
        self.assertEqual(self.client.get(self.url("/activity")).json(), {"running": [], "current": {}})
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

    def test_agent_model_status_and_enable_route(self):
        pe = self.api.profile_enable
        _write(self.home / "profiles" / "beta" / "plugins" / "agent-model" / "plugin.yaml", "name: agent-model\n")
        bots = {b["name"]: b for b in self.client.get("/api/plugins/agent-model/state").json()["bots"]}
        self.assertEqual(bots["alpha"]["agent_model"]["status"], "missing")
        self.assertEqual(bots["beta"]["agent_model"]["status"], "disabled")
        calls = []

        def runner(name, args):
            calls.append((name, args))
            return False, "no network in tests"

        real_start = pe.start
        with patch.object(pe, "start", lambda targets: real_start(targets, runner=runner, wait=True)):
            r = self.client.post("/api/plugins/agent-model/agent-model/enable", json={"bots": ["alpha", "beta"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sorted(r.json()["started"]), ["alpha", "beta"])
        self.assertEqual(dict(calls)["beta"], ["plugins", "enable", "agent-model"])
        self.assertEqual(dict(calls)["alpha"][:2], ["plugins", "install"])
        status = self.client.get("/api/plugins/agent-model/agent-model").json()["bots"]
        self.assertEqual(status["alpha"]["job"], "failed")
        self.assertEqual(status["alpha"]["error"], "no network in tests")
        # Nothing was written by the dashboard itself.
        self.assertNotIn("plugins", (self.home / "profiles" / "beta" / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(self.client.post("/api/plugins/agent-model/agent-model/enable",
                                          json={"bots": ["ghost"]}).status_code, 404)
        self.assertEqual(self.client.post("/api/plugins/agent-model/agent-model/enable",
                                          json={"bots": []}).status_code, 400)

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

    def test_activity_reports_the_model_a_running_bot_is_on(self):
        now = 2_000_000_000.5
        root = self.home / "profiles"
        _write(root / "solo" / "profile.yaml", "display_name: Solo\n")
        schema = """
            CREATE TABLE session_turn_leases(conversation_id TEXT PRIMARY KEY, holder TEXT, acquired_at REAL, expires_at REAL);
            CREATE TABLE sessions(id TEXT PRIMARY KEY, model TEXT, billing_provider TEXT, parent_session_id TEXT,
                                  end_reason TEXT, started_at REAL, last_activity_at REAL);
        """
        usage = """CREATE TABLE session_model_usage(session_id TEXT, model TEXT, billing_provider TEXT,
                                                    task TEXT, last_seen REAL);"""
        with closing(sqlite3.connect(root / "alpha" / "state.db")) as conn:
            conn.executescript(schema + usage)
            conn.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)", [
                ("root", "claude-sonnet-5-5", "anthropic", None, "compression", 1, 1),
                ("child", "claude-sonnet-5-5", "anthropic", "root", None, 2, 2),
                ("forked", "gpt-6-sol", "openai-codex", "child", "user_exit", 3, 3),   # parent not compressed
                ("other", "claude-opus-5-5", "anthropic", None, None, 4, 4),
            ])
            conn.executemany("INSERT INTO session_model_usage VALUES (?, ?, ?, ?, ?)", [
                ("root", "claude-sonnet-5-5", "anthropic", "", 1),
                ("child", "gpt-6-luna", "openai-codex", "", 5),          # fallback took over this turn
                ("child", "gpt-6-sol", "openai-codex", "background_review", 9),
                ("forked", "gpt-6-sol", "openai-codex", "", 10),
                ("other", "claude-opus-5-5", "anthropic", "", 11),
            ])
            conn.execute("INSERT INTO session_turn_leases VALUES ('root', 'h', ?, ?)", (now - 5, now + 30))
            conn.commit()
        with closing(sqlite3.connect(root / "beta" / "state.db")) as conn:   # older schema: no usage table
            conn.executescript(schema)
            conn.execute("INSERT INTO sessions VALUES ('s', 'gpt-6-sol', 'openai-codex', NULL, NULL, 1, 2)")
            conn.execute("INSERT INTO session_turn_leases VALUES ('s', 'h', ?, ?)", (now - 5, now + 30))
            conn.commit()
        (root / "solo").mkdir(exist_ok=True)
        with closing(sqlite3.connect(root / "solo" / "state.db")) as conn:   # lease only
            conn.execute("CREATE TABLE session_turn_leases(conversation_id TEXT, expires_at REAL)")
            conn.execute("INSERT INTO session_turn_leases VALUES ('x', ?)", (now + 30,))
            conn.commit()
        with patch.object(self.api, "time") as clock:
            clock.time.return_value = now
            res = self.client.get(self.url("/activity")).json()
        self.assertEqual(sorted(res["running"]), ["alpha", "beta", "solo"])
        self.assertEqual(res["current"], {"alpha": {"provider": "openai-codex", "model": "gpt-6-luna"},
                                          "beta": {"provider": "openai-codex", "model": "gpt-6-sol"}})

    def _alpha_with_secrets(self):
        text = ("# alpha profile - keep this comment\n"
                "model:\n  default: claude-sonnet-5-5\n  provider: anthropic\n  max_tokens: 4096\n"
                "  api_key: «redacted:sk-…»\n"
                "fallback_model:\n"
                "  - provider: custom\n    model: local-llm\n"
                "    base_url: https://u:***@llm.internal/v1?token=sk-FB-QUERY\n"
                "    api_key: sk-FB-INLINE\n    key_env: ALPHA_FB_KEY\n"
                "  - provider: openai-codex\n    model: gpt-5.4\n"
                "# agent settings - keep this one too\n"
                "agent:\n  max_turns: 77\n  reasoning_effort: low\n  reasoning_overrides:\n    some.other-model: max\n"
                "providers:\n  custom:\n    api_key: «redacted:sk-…»\n"
                "toolsets: [web, terminal]\n"
                "display:\n  skin: mono\n")
        _write(self.home / "profiles" / "alpha" / "config.yaml", text)
        return text

    def test_rule_compaction_modes(self):
        path = self.home / 'profiles' / 'beta' / 'config.yaml'
        with path.open('a', encoding='utf-8') as stream:
            stream.write('compression:\n  threshold: 0.64\n  enabled: false\n  codex_responses_native: auto\n')
        body = {'name': 'Context', 'primary': {'provider': 'openai-codex', 'model': 'gpt-6.2-sol'}, 'compaction': 'hermes'}
        rule = self.client.post(self.url('/rules'), json=body).json()['state']['rules'][0]
        self.assertEqual(rule['compaction'], 'hermes')
        self.client.post(self.url('/assign'), json={'bot': 'beta', 'rule_id': rule['id']})
        self.assertEqual(self.raw('beta')['compression'], {'enabled': True, 'threshold': 0.64,
            'codex_responses_native': False, 'codex_app_server_auto': 'hermes'})
        route = self.url('/rules/' + rule['id'])
        for value in ('invalid', [], True):
            self.assertEqual(self.client.patch(route, json={'compaction': value}).status_code, 400)
        edited = self.client.patch(route, json={'compaction': 'provider'}).json()
        self.assertTrue(edited['applied'][0]['changed'])
        self.assertTrue(next(b for b in edited['state']['bots'] if b['name'] == 'beta')['in_sync'])
        self.assertEqual(self.raw('beta')['compression'], {'enabled': True, 'threshold': 0.64,
            'codex_responses_native': True, 'codex_app_server_auto': 'native'})
        backup = self.home / 'plugin-data' / 'agent-model' / 'backups' / 'beta.jsonl'
        saved = json.loads(backup.read_text(encoding='utf-8').splitlines()[0])['compression']
        self.assertEqual(saved, {'enabled': False, 'codex_responses_native': 'auto', 'codex_app_server_auto': None})
        path.write_text(path.read_text(encoding='utf-8').replace('codex_app_server_auto: native', 'codex_app_server_auto: hermes'), encoding='utf-8')
        bots = self.client.get(self.url('/state')).json()['bots']
        self.assertFalse(next(b for b in bots if b['name'] == 'beta')['in_sync'])
        before = path.read_bytes()
        self.client.patch(route, json={'compaction': 'default'})
        self.assertEqual(path.read_bytes(), before)

    def test_apply_writes_only_rule_keys_with_keyed_updates(self):
        from hermes_cli import config_backend
        self._alpha_with_secrets()
        before = self.raw("alpha")
        others = {p: p.read_bytes() for p in (self.home / "config.yaml", self.home / "profiles" / "beta" / "config.yaml")}
        res = self.client.post(self.url("/rules"), json={
            "name": "Think", "primary": {"provider": "anthropic", "model": "claude-opus-5-5", "reasoning_effort": "high"},
            "fallbacks": [{"provider": "openai-codex", "model": "gpt-6.2-sol", "reasoning_effort": "none"}]}).json()
        rule = res["state"]["rules"][0]
        self.assertEqual(rule["primary"]["reasoning_effort"], "high")
        sent = []
        real = config_backend.write_config_keys

        def record(path, updates):
            sent.append((Path(path), dict(updates)))
            return real(path, updates)

        def refuse(*_a, **_k):
            raise AssertionError("whole-document config write")

        with (patch.object(config_backend, "write_config_keys", side_effect=record),
              patch.object(config_backend, "write_config_document", side_effect=refuse),
              patch("hermes_cli.config.atomic_config_replace", side_effect=refuse, create=True)):
            res = self.client.post(self.url("/assign"), json={"bot": "alpha", "rule_id": rule["id"]}).json()
        self.assertEqual(res["applied"], [{"bot": "alpha", "changed": True, "error": ""}])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], self.home / "profiles" / "alpha" / "config.yaml")
        self.assertEqual(set(sent[0][1]), {"model.default", "model.api_key", "fallback_model", "agent.reasoning_overrides"})

        after = self.raw("alpha")
        self.assertEqual(after["model"], {"default": "claude-opus-5-5", "provider": "anthropic", "max_tokens": 4096})
        self.assertEqual(after["fallback_model"], {"provider": "openai-codex", "model": "gpt-6.2-sol"})
        self.assertEqual(after["agent"], {"max_turns": 77, "reasoning_effort": "low", "reasoning_overrides": {
            "some.other-model": "max", "claude-opus-5-5": "high", "gpt-6.2-sol": "none"}})
        for key in set(before) - {"model", "fallback_model", "agent"}:
            self.assertEqual(after[key], before[key], f"unrelated setting {key} survives")
        text = (self.home / "profiles" / "alpha" / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("# alpha profile - keep this comment", text)
        self.assertIn("# agent settings - keep this one too", text)
        for path, raw in others.items():
            self.assertEqual(path.read_bytes(), raw, "other profiles are not touched")

        # Hermes resolves the written levels for the primary and for fallback activation.
        from hermes_constants import resolve_reasoning_config
        self.assertEqual(resolve_reasoning_config(after, "claude-opus-5-5"), {"enabled": True, "effort": "high"})
        self.assertEqual(resolve_reasoning_config(after, "gpt-6.2-sol"), {"enabled": False})
        self.assertEqual(resolve_reasoning_config(after, "some.other-model"), {"enabled": True, "effort": "max"})

        backup = (self.home / "plugin-data" / "agent-model" / "backups" / "alpha.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("sk-", backup)
        self.assertNotIn("ALPHA_FB_KEY", backup)
        entry = json.loads(backup)
        self.assertEqual(entry["model"], {"provider": "anthropic", "default": "claude-sonnet-5-5"})
        self.assertEqual(entry["fallback_model"], [
            {"provider": "custom", "model": "local-llm", "base_url": "https://llm.internal/v1"},
            {"provider": "openai-codex", "model": "gpt-5.4"}])
        self.assertEqual(entry["reasoning_overrides"], {"claude-opus-5-5": None, "gpt-6.2-sol": None})

        # In sync now; a hand-edited level is drift that "apply" repairs without a second backup of secrets.
        state = self.client.get(self.url("/state")).json()
        bot = next(b for b in state["bots"] if b["name"] == "alpha")
        self.assertTrue(bot["in_sync"])
        self.assertEqual(bot["primary"]["reasoning_effort"], "high")
        from hermes_cli.config_backend import write_config_key
        write_config_key(self.home / "profiles" / "alpha" / "config.yaml", "agent.reasoning_overrides",
                         {**after["agent"]["reasoning_overrides"], "claude-opus-5-5": "low"})
        state = self.client.get(self.url("/state")).json()
        self.assertFalse(next(b for b in state["bots"] if b["name"] == "alpha")["in_sync"])
        res = self.client.post(self.url(f"/rules/{rule['id']}/apply")).json()
        self.assertEqual(res["applied"], [{"bot": "alpha", "changed": True, "error": ""}])
        self.assertEqual(self.raw("alpha")["agent"]["reasoning_overrides"]["claude-opus-5-5"], "high")
        lines = (self.home / "plugin-data" / "agent-model" / "backups" / "alpha.jsonl").read_text(encoding="utf-8")
        self.assertEqual(json.loads(lines.splitlines()[-1])["reasoning_overrides"],
                         {"claude-opus-5-5": "low", "gpt-6.2-sol": "none"})
        self.assertNotIn("sk-", lines)

    def test_thinking_level_validation_and_supported_levels(self):
        bad = self.client.post(self.url("/rules"), json={
            "name": "Bad", "primary": {"provider": "anthropic", "model": "claude-opus-5-5", "reasoning_effort": "turbo"}})
        self.assertEqual(bad.status_code, 400)
        clash = self.client.post(self.url("/rules"), json={
            "name": "Clash", "primary": {"provider": "anthropic", "model": "claude-opus-5-5", "reasoning_effort": "high"},
            "fallbacks": [{"provider": "anthropic", "model": "claude-opus-5-5", "reasoning_effort": "low"}]})
        self.assertEqual(clash.status_code, 400)
        self.assertIn("thinking", clash.json()["detail"])
        levels = self.client.get(self.url("/check"), params={"provider": "openai-codex", "model": "gpt-6.2-sol"}).json()["efforts"]
        from agent.reasoning_effort import route_supported_efforts
        self.assertTrue(levels)
        self.assertTrue(set(levels) <= set(route_supported_efforts('openai-codex', 'gpt-6.2-sol')))
        self.assertTrue(set(levels) <= set(self.api.core.REASONING_EFFORTS))
        self.assertEqual(levels, sorted(levels, key=self.api.core.REASONING_EFFORTS.index))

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

    def _codex_pool_patches(self, pool, per_token, resolver):
        """Stub the Codex pool, per-account live catalogs and the single-credential resolver."""
        return [
            patch("hermes_cli.auth.read_credential_pool", lambda provider: pool),
            patch("hermes_cli.auth._codex_access_token_is_expiring", lambda tok, skew: tok.startswith("expired")),
            patch("hermes_cli.codex_models._fetch_models_from_api",
                  lambda tok, base_url=None: list(per_token.get(tok, []))),
            patch("hermes_cli.models.provider_model_ids", lambda provider, **kw: resolver),
        ]

    def test_codex_catalog_unions_every_pooled_account(self):
        # The resolver picked a Free seat (luna only); Plus seats in the pool serve the Astra family.
        free = ["gpt-6-luna", "gpt-5.6-luna"]
        plus = ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-luna"]
        pool = [
            {"access_token": "free-tok", "last_status": "ok"},
            {"access_token": "plus-tok", "last_status": "exhausted"},  # rate-limited, still entitled
            {"access_token": "dead-tok", "last_status": "dead"},
            {"access_token": "expired-tok", "last_status": "ok"},
            {"access_token": "free-tok", "last_status": "ok"},  # duplicate token probed once
        ]
        per_token = {"free-tok": free, "plus-tok": plus, "dead-tok": ["gpt-dead"], "expired-tok": ["gpt-expired"]}
        patches = self._codex_pool_patches(pool, per_token, free)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        ids = self.real_fetch_catalog("openai-codex")
        self.assertEqual(ids, plus)
        self.assertNotIn("gpt-dead", ids)
        self.assertNotIn("gpt-expired", ids)
        # Other providers never touch the Codex pool.
        self.assertEqual(self.real_fetch_catalog("anthropic"), free)
        self.api._fetch_catalog = self.real_fetch_catalog
        with self.api._catalog_lock:
            self.api._catalog_cache.clear()
        cat = self.client.get(self.url("/catalog"), params={"provider": "openai-codex"}).json()
        self.assertEqual(cat["models_source"], "live")
        self.assertIn("gpt-6.3-astra", cat["models"])
        check = self.client.get(self.url("/check"), params={"provider": "openai-codex", "model": "gpt-6.3-astra"}).json()
        self.assertEqual(check["health"]["status"], "ok")

    def test_codex_catalog_ignores_curated_fallback_and_keeps_resolver_without_pool(self):
        from hermes_cli.models_catalog_static import CuratedFallbackModels

        curated = CuratedFallbackModels(["gpt-5.4", "gpt-6-luna"])
        patches = self._codex_pool_patches([{"access_token": "plus-tok"}], {"plus-tok": ["gpt-6.3-astra"]}, curated)
        for p in patches:
            p.start()
        try:
            self.assertEqual(self.real_fetch_catalog("openai-codex"), ["gpt-6.3-astra"])
        finally:
            for p in patches:
                p.stop()
        # No pool (single auth.json login): the resolver's answer is used unchanged.
        patches = self._codex_pool_patches([], {}, ["gpt-6-sol", "gpt-6-luna"])
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.assertEqual(self.real_fetch_catalog("openai-codex"), ["gpt-6-sol", "gpt-6-luna"])


if __name__ == "__main__":
    unittest.main()
