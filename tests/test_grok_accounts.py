"""Grok Build API keys in Account Config: add, limit, rank, remove."""
import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_cli import auth
from hermes_constants import get_default_hermes_root

DASHBOARD = Path(__file__).resolve().parents[1] / 'dashboard'
KEY = 'crsr_fixture_key_0123456789'
GROK = 'grok-build'


class GrokHome(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='agent-model-grok-', ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / '.hermes'
        self.home.mkdir()
        import hermes_constants
        for item in (patch.dict(os.environ, HERMES_HOME=str(self.home), LOCALAPPDATA=temp.name,
                                USERPROFILE=temp.name, HOME=temp.name),
                     patch.object(hermes_constants, '_default_hermes_root_memo', None)):
            item.start()
            self.addCleanup(item.stop)
        self.assertEqual(get_default_hermes_root().resolve(), self.home.resolve(), 'refusing to touch real Hermes home')
        (self.home / 'config.yaml').write_text('plugins:\n  enabled: []\n', encoding='utf-8')
        spec = importlib.util.spec_from_file_location('agent_model_grok_api', DASHBOARD / 'plugin_api.py')
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.pool = self.api.account_pool
        app = FastAPI()
        app.include_router(self.api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.models = ['claude-opus-5-6', 'grok-4.7']
        profile = SimpleNamespace(base_url='https://api.cursor.com', fetch_models=lambda **kw: self.models)
        for item in (patch.object(self.pool, 'grok_profile', side_effect=lambda: profile),
                     patch.object(self.pool, '_refresh_inventory')):
            item.start()
            self.addCleanup(item.stop)
        # Never let a test start a real Hermes install, and never let a job outlive this home.
        self.api.grok_ready.run_cli = lambda *a: (False, 'installs are disabled in tests')
        self.addCleanup(self.api.grok_ready.wait)

    def add(self, **kw):
        return self.client.post('/account-pool/api-key', json={'provider': GROK, 'label': 'Work', 'key': KEY,
                                                               'limits': {'weekly': 50, 'monthly': 200}, **kw})

    def rows(self):
        return self.client.get('/account-pool').json()['accounts']

    def spend(self, usd):
        book = self.pool.ledger(self.home)
        book.settle(book.admit(self.pool.budget().fingerprint(KEY), 'x'), cost=usd)

class GrokAccountTests(GrokHome):
    def test_key_options_require_actual_pool_and_listed_models(self):
        url = '/account-pool/key-options'
        self.assertEqual(self.client.get(url).json(), {'providers': []})
        self.add()
        view = self.client.get(url)
        self.assertNotIn(KEY, view.text)
        self.assertEqual(view.json()['providers'], [{'provider': GROK, 'models': self.models, 'alias': 'Work'}])
        # Discovery alone must not put a previously unlinked model onto paid credit.
        self.assertNotIn(GROK, self.api._route_catalogs())
        self.assertEqual(self.api._route_catalogs()['api:' + GROK], self.models)
        # Hermes may pick either key. Never advertise a model only one of them lists.
        self.add(key=KEY + 'two', label='Other')
        with patch.object(self.pool, 'grok_profile', return_value=SimpleNamespace(
                base_url='https://api.cursor.com', fetch_models=lambda api_key, **kw: self.models if api_key == KEY else ['grok-4.7'])):
            self.assertEqual(self.client.get(url).json()['providers'][0]['models'], ['grok-4.7'])
        invalid = {'provider': 'anthropic', 'model': 'unlisted', 'api_provider': GROK}
        self.assertEqual(self.client.post('/rules', json={'name': 'bad', 'primary': invalid}).status_code, 400)

    def test_linked_fallback_cannot_be_promoted_after_key_removal(self):
        self.add()
        self.client.get('/account-pool/key-options')
        link = dict(provider='anthropic', model='claude-opus-5-6', api_provider=GROK)
        primary = dict(provider='openai-codex', model='gpt-6.2-sol')
        res = self.client.post('/rules', json={'name': 'A', 'primary': primary, 'fallbacks': [link]})
        path = '/rules/' + res.json()['state']['rules'][0]['id']
        with patch.object(self.api, '_api_rows', return_value={}):
            self.assertEqual(self.client.patch(path, json={'name': 'B'}).status_code, 200)
            res = self.client.patch(path, json={'primary': link, 'fallbacks': [primary]})
            self.assertEqual(res.status_code, 400)

    def test_replaced_key_cannot_inherit_a_previous_catalog(self):
        self.add()
        self.client.get('/account-pool/key-options')
        link = dict(provider='anthropic', model='claude-opus-5-6', api_provider=GROK)
        self.assertEqual(self.client.post('/rules', json={'name': 'A', 'primary': link}).status_code, 200)
        self.add(key=KEY + 'new', label='Another')
        res = self.client.post('/rules', json={'name': 'B', 'primary': link})
        self.assertEqual(res.status_code, 400, res.text)

    def test_endpoint_override_never_inherits_a_listing_or_sends_a_key(self):
        self.add()
        url = '/account-pool/key-options'
        self.assertTrue(self.client.get(url).json()['providers'])
        rows = auth.read_credential_pool(GROK)
        auth.write_credential_pool(GROK, [dict(rows[0], base_url='https://relay.example')])
        with patch.object(self.pool.grok_profile(), 'fetch_models') as fetch:
            self.assertEqual(self.client.get(url).json()['providers'], [])
            fetch.assert_not_called()

    def test_key_options_use_alias_for_a_registered_pool_without_a_known_logo(self):
        auth.write_credential_pool('lab', [{'id': 'one', 'label': 'Internal', 'auth_type': 'api_key',
                                            'access_token': KEY, 'source': 'manual'}])
        self.api._save_alias('lab', 'one', 'Lab proxy')
        profile = SimpleNamespace(base_url='https://lab.example', fetch_models=lambda api_key, **kw: ['lab-1'] if api_key == KEY else [])
        with patch('providers.get_provider_profile', return_value=profile), patch('hermes_cli.models.provider_model_ids', return_value=['not-verified']):
            view = self.client.get('/account-pool/key-options')
        self.assertNotIn(KEY, view.text)
        self.assertEqual(view.json()['providers'], [{'provider': 'lab', 'alias': 'Lab proxy', 'models': ['lab-1']}])

    def test_added_key_shows_spend_as_a_share_of_each_limit(self):
        res = self.add()
        self.assertEqual(res.status_code, 200, res.text)
        self.spend(20)
        view = self.client.get('/account-pool')
        self.assertNotIn(KEY, res.text + view.text)
        row = view.json()['accounts'][0]
        self.assertEqual((row['provider'], row['login'], row['status']), (GROK, 'api-key', 'Available'))
        self.assertEqual((row['monthly']['spent'], row['monthly']['limit'], row['monthly']['used_percent']), (20, 200, 10))
        self.assertEqual((row['weekly']['used_percent'], row['weekly']['remaining']), (40, 60))
        self.assertIsNone(row['session'])
        self.assertTrue(row['can_delete'] and row['can_limit'])
        self.assertTrue(view.json()['can_add_key'])
        with patch.object(self.pool, 'grok_profile', return_value=None):
            self.assertFalse(self.client.get('/account-pool').json()['can_add_key'])

    def test_a_key_that_cannot_list_models_is_not_saved(self):
        self.models = None
        self.assertEqual(self.add().status_code, 400)
        self.assertEqual(auth.read_credential_pool(GROK), [])

    def test_bad_input_never_reaches_the_pool_or_the_reply(self):
        for kw in ({'key': ''}, {'key': 'has space ' * 3}, {'key': 7}, {'limits': {'weekly': -5}},
                   {'provider': 'openai-codex'}, {'label': 'a\nb'}, {'label': KEY}):
            res = self.add(**kw)
            self.assertEqual(res.status_code, 400, str(kw))
            self.assertNotIn(KEY, res.text)
        self.assertEqual(auth.read_credential_pool(GROK), [])
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual(self.add(label='Again').status_code, 409)

    def test_only_the_default_profile_can_change_keys_and_limits(self):
        self.add()
        row = self.rows()[0]
        with patch.object(self.pool, 'management_block', return_value='Switch to default profile.'):
            self.assertEqual(self.add(key=KEY + 'x').status_code, 409)
            self.assertEqual(self.client.post('/account-pool/limits', json={
                'provider': GROK, 'id': row['id'], 'weekly': 1}).status_code, 409)

    def limit(self, **limits):
        return self.client.post('/account-pool/limits', json={'provider': GROK, 'id': self.rows()[0]['id'], **limits})

    def test_reached_limit_leaves_rotation_and_raising_it_returns(self):
        self.add(limits={'weekly': 10})
        self.spend(10)
        row = self.rows()[0]
        self.assertEqual((row['status'], row['in_rotation']), ('Rate-Limited', False))
        # Hermes cooled the key when the provider refused a request; that must not outlive the limit.
        raw = auth.read_credential_pool(GROK)[0]
        auth.write_credential_pool(GROK, [dict(raw, last_status='exhausted', last_status_at=time.time(),
            last_error_code=429, last_error_reason='grok_limit_reached', last_error_reset_at=time.time() + 90000,
            failure_reason='billing')])
        self.assertEqual(self.limit(weekly=100).status_code, 200)
        row = self.rows()[0]
        self.assertEqual((row['status'], row['in_rotation'], row['weekly']['used_percent']), ('Available', True, 10))

    def test_changing_a_limit_keeps_a_cooldown_the_provider_imposed(self):
        self.add()
        raw = auth.read_credential_pool(GROK)[0]
        auth.write_credential_pool(GROK, [dict(raw, last_status='exhausted', last_status_at=time.time(),
            last_error_code=429, last_error_reason='rate_limited', last_error_reset_at=time.time() + 90000)])
        self.limit(weekly=100)
        self.assertEqual(self.rows()[0]['status'], 'Rate-Limited')

    def test_limits_can_be_cleared_and_are_validated(self):
        self.add()
        self.assertEqual(self.limit(weekly=-1).status_code, 400)
        self.assertEqual(self.limit(session=5, weekly=None, monthly=None).status_code, 200)
        row = self.rows()[0]
        self.assertEqual(row['session']['limit'], 5)
        self.assertIsNone(row['weekly'])

    def test_the_only_key_can_be_removed(self):
        self.add()
        res = self.client.post('/account-pool/delete', json={'provider': GROK, 'id': self.rows()[0]['id'], 'confirm': True})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.rows(), [])

    def profile_copy(self, **changes):
        """What Hermes leaves behind when a profile using the shared key hits a limit."""
        home = self.home / 'profiles' / 'planner'
        home.mkdir(parents=True, exist_ok=True)
        (home / 'config.yaml').write_text('{}\n', encoding='utf-8')
        raw = auth.read_credential_pool(GROK)[0]
        with self.pool.home_scope(home):
            auth.write_credential_pool(GROK, [dict(
                raw, last_status='exhausted', last_status_at=time.time(), last_error_code=429,
                last_error_reason='grok_limit_reached', last_error_reset_at=time.time() + 90000, **changes)])
        return home

    def profile_rows(self, home):
        with self.pool.home_scope(home):
            return auth.read_credential_pool(GROK)

    def test_raising_a_limit_reaches_a_profile_that_hit_it(self):
        self.add()
        home = self.profile_copy()
        self.assertEqual(self.limit(weekly=100).status_code, 200)
        self.assertEqual([r.get('last_status') for r in self.profile_rows(home)], [None])

    def test_deleting_a_key_removes_the_copies_profiles_hold(self):
        self.add()
        home = self.profile_copy()
        self.client.post('/account-pool/delete', json={'provider': GROK, 'id': self.rows()[0]['id'], 'confirm': True})
        self.assertEqual(self.profile_rows(home), [])
        self.assertNotIn(KEY, (home / 'auth.json').read_text(encoding='utf-8'))

    def test_a_running_agent_cannot_bring_back_a_deleted_key(self):
        self.add()
        rows = auth.read_credential_pool(GROK)
        home = self.profile_copy()
        self.client.post('/account-pool/delete', json={'provider': GROK, 'id': rows[0]['id'], 'confirm': True})
        for target in (home, self.home):  # an agent that still holds the old pool in memory saves it
            with self.pool.home_scope(target):
                auth.write_credential_pool(GROK, [dict(rows[0], last_error_reason='rate_limited')])
        self.api.reroute_agents(force=True)
        self.assertEqual((self.profile_rows(home), self.profile_rows(self.home)), ([], []))
        self.assertEqual(self.add().status_code, 200, 'the same key can be added again')
        self.api.reroute_agents(force=True)
        self.assertEqual(len(self.profile_rows(self.home)), 1)

    def test_a_running_agent_cannot_restore_the_block_of_a_raised_limit(self):
        self.add(limits={'weekly': 10})
        self.spend(10)
        home = self.profile_copy()
        self.api.reroute_agents(force=True)
        self.assertEqual(self.profile_rows(home)[0]['last_status'], 'exhausted', 'the limit is still reached')
        self.limit(weekly=100)
        self.profile_copy()
        self.api.reroute_agents(force=True)
        self.assertEqual([r.get('last_status') for r in self.profile_rows(home)], [None])

    def test_a_profile_keeps_a_key_of_its_own(self):
        self.add()
        home = self.profile_copy(id='own123', access_token='another-private-key-000')
        self.limit(weekly=100)
        self.assertEqual([r['id'] for r in self.profile_rows(home)], ['own123'])

    def test_damaged_ledger_takes_the_key_out_of_rotation(self):
        self.add()
        self.pool.ledger(self.home).limits_path.write_text('{', encoding='utf-8')
        row = self.rows()[0]
        self.assertEqual((row['status'], row['in_rotation']), ('Error', False))


class RouteAgentTests(GrokHome):
    """The ranking reaches the config an agent's next session reads."""

    def setUp(self):
        super().setUp()
        self.bot = self.home / 'profiles' / 'planner'
        self.bot.mkdir(parents=True)
        (self.bot / 'config.yaml').write_text('agent:\n  max_turns: 7\n', encoding='utf-8')
        self.install()
        self.weekly = {'remaining': 5, 'reset_at': time.time() + 5 * 86400}
        catalogs = patch.object(self.api, '_route_catalogs', return_value={
            'anthropic': ['claude-opus-5-6'], GROK: ['claude-opus-5-6'], 'api:' + GROK: ['claude-opus-5-6']})
        catalogs.start()
        self.addCleanup(catalogs.stop)
        real = self.pool.inventory
        login = lambda: {'provider': 'anthropic', 'id': 'login', 'weekly': self.weekly, 'session': None,
                         'monthly': None, 'in_rotation': True, 'status': 'Available'}
        rows = patch.object(self.pool, 'inventory', side_effect=lambda *a, **kw: (
            lambda out: {**out, 'accounts': [*out['accounts'], login()]})(real(*a, **kw)))
        rows.start()
        self.addCleanup(rows.stop)

    def install(self):
        tree = self.bot / 'plugins' / GROK
        tree.mkdir(parents=True, exist_ok=True)
        (tree / 'plugin.yaml').write_text('name: grok-build\nkind: model-provider\n', encoding='utf-8')

    def rule(self):
        rules = self.client.get('/state').json()['rules'] or self.client.post('/rules', json={
            'name': 'Smart', 'primary': {'provider': 'anthropic', 'model': 'claude-opus-5-6'}}).json()['state']['rules']
        rule = rules[0]['id']
        self.state = self.client.post('/assign', json={'bot': 'planner', 'rule_id': rule}).json()['state']

    def config(self):
        import yaml
        return yaml.safe_load((self.bot / 'config.yaml').read_text(encoding='utf-8'))

    def provider(self):
        return self.config()['model']['provider']

    def test_linked_primary_is_not_expanded_twice_and_releases_after_spend(self):
        self.add()
        login = {'provider': 'anthropic', 'model': 'claude-opus-5-6'}
        res = self.client.post('/rules', json={'name': 'One', 'primary': dict(login, api_provider=GROK)})
        rule = res.json()['state']['rules'][0]
        state = self.client.post('/assign', json={'bot': 'planner', 'rule_id': rule['id']}).json()['state']
        self.assertEqual(self.provider(), GROK)
        self.assertEqual(self.config()['fallback_model'], login)
        self.assertTrue(next(b for b in state['bots'] if b['name'] == 'planner')['in_sync'])
        self.spend(50)
        self.api.reroute_agents(force=True)
        self.assertEqual(self.provider(), 'anthropic')
        self.assertNotIn('fallback_model', self.config())

    def test_linked_fallback_keeps_its_login_and_uses_the_ranked_api_provider(self):
        self.add()
        primary = {'provider': 'openai-codex', 'model': 'gpt-6.2-sol'}
        login = {'provider': 'anthropic', 'model': 'claude-opus-5-6'}
        link = dict(login, api_provider=GROK)
        res = self.client.post('/rules', json={'name': 'Two', 'primary': primary, 'fallbacks': [link]})
        self.assertEqual(res.status_code, 200, res.text)
        rule = res.json()['state']['rules'][0]
        self.assertEqual(rule['fallbacks'], [link])
        state = self.client.post('/assign', json={'bot': 'planner', 'rule_id': rule['id']}).json()['state']
        self.assertEqual(self.config()['fallback_model'], [dict(login, provider=GROK), login])
        self.assertIn('planner', self.api._needs_grok())
        self.assertTrue(next(b for b in state['bots'] if b['name'] == 'planner')['in_sync'])
        self.spend(50)
        self.api.reroute_agents(force=True)
        self.assertEqual(self.config()['fallback_model'], login)

    def test_assigning_a_rule_uses_the_better_ranked_provider(self):
        self.add()
        self.rule()
        cfg = self.config()
        self.assertEqual(cfg['model'], {'provider': GROK, 'default': 'claude-opus-5-6'})
        self.assertEqual(cfg['fallback_model'], {'provider': 'anthropic', 'model': 'claude-opus-5-6'})
        self.assertEqual(cfg['agent']['max_turns'], 7)
        bot = next(b for b in self.state['bots'] if b['name'] == 'planner')
        self.assertTrue(bot['in_sync'], 'the routed provider is not drift')
        self.assertEqual(self.state['rules'][0]['primary']['provider'], 'anthropic', 'the rule is what the user wrote')

    def test_sessions_follow_the_ranking_as_it_changes(self):
        self.add()
        self.rule()
        self.weekly = {'remaining': 95, 'reset_at': time.time() + 86400}
        self.assertEqual(self.api.reroute_agents(force=True), ['planner'])
        self.assertEqual(self.provider(), 'anthropic')
        self.assertEqual(self.api.reroute_agents(force=True), [])

    def test_a_spent_limit_sends_the_next_session_back_to_the_login(self):
        self.add()
        self.rule()
        self.spend(50)
        self.api.reroute_agents(force=True)
        cfg = self.config()
        self.assertEqual(cfg['model']['provider'], 'anthropic')
        self.assertNotIn('fallback_model', cfg)

    def test_a_model_chosen_by_hand_is_left_alone(self):
        self.add()
        self.rule()
        (self.bot / 'config.yaml').write_text('model: {provider: nous, default: hermes-5}\n', encoding='utf-8')
        self.assertEqual(self.api.reroute_agents(force=True), [])
        self.assertEqual(self.provider(), 'nous')

    def edit(self, change):
        import yaml
        cfg = self.config()
        change(cfg)
        (self.bot / 'config.yaml').write_text(yaml.safe_dump(cfg), encoding='utf-8')
        return cfg

    def test_an_endpoint_or_fallback_changed_by_hand_is_left_alone(self):
        self.add()
        for change in (lambda c: c['model'].update(base_url='https://relay.example', key_env='RELAY_KEY'),
                       lambda c: c.pop('fallback_model')):
            self.weekly = {'remaining': 95, 'reset_at': time.time() + 86400}
            self.rule()
            self.assertEqual(self.provider(), 'anthropic')
            edited = self.edit(change)
            self.weekly = {'remaining': 5, 'reset_at': time.time() + 5 * 86400}
            self.assertEqual(self.api.reroute_agents(force=True), [])
            self.assertEqual(self.config(), edited)

    def test_a_relay_set_up_before_this_feature_is_left_alone(self):
        self.rule()
        self.edit(lambda c: c['model'].update(base_url='https://relay.example', key_env='RELAY_KEY'))
        for record in self.home.rglob('routes/*.json'):
            record.unlink()
        self.add()
        self.assertEqual(self.api.reroute_agents(force=True), [])

    def test_custom_fallback_settings_are_never_stripped_from_an_unrecorded_agent(self):
        self.rule()
        relay = {'provider': 'openai-codex', 'model': 'gpt-6.2-sol', 'base_url': 'https://relay.example', 'key_env': 'RELAY_KEY'}
        rule = self.client.get('/state').json()['rules'][0]['id']
        self.client.patch(f'/rules/{rule}', json={'fallbacks': [{'provider': 'openai-codex', 'model': 'gpt-6.2-sol'}]})
        edited = self.edit(lambda c: c.update(fallback_model=relay))
        for with_key in (False, True):
            for record in self.home.rglob('routes/*.json'):
                record.unlink()
            if with_key:
                self.add()
            self.api.reroute_agents(force=True)
            self.assertEqual(self.config(), edited)

    def test_without_a_key_an_agent_on_its_login_is_never_rewritten(self):
        self.rule()
        with patch.object(self.api, '_apply_rule') as apply:
            self.api.reroute_agents(force=True)
        self.assertFalse(any(call.args[1] for call in apply.call_args_list))

    def test_a_process_that_dies_while_switching_does_not_freeze_the_agent(self):
        self.add()
        self.rule()
        self.weekly = {'remaining': 95, 'reset_at': time.time() + 86400}
        for step in ('_write_cfg', '_settle_route'):  # dies before, then right after, the config is written
            with patch.object(self.api, step, side_effect=SystemExit), self.assertRaises(SystemExit):
                self.api.reroute_agents(force=True)
        self.api.reroute_agents(force=True)
        self.assertEqual(self.provider(), 'anthropic')
        self.weekly = {'remaining': 5, 'reset_at': time.time() + 5 * 86400}
        self.assertEqual(self.api.reroute_agents(force=True), ['planner'])

    def test_a_rule_saved_during_a_reroute_waits_and_then_wins(self):
        import threading
        self.add()
        self.rule()
        rule = self.client.get('/state').json()['rules'][0]['id']
        self.weekly = {'remaining': 95, 'reset_at': time.time() + 86400}
        real, edits = self.api._write_routes, []

        def during(*args):
            if not edits:
                edits.append(threading.Thread(target=lambda: self.client.patch(f'/rules/{rule}', json={
                    'primary': {'provider': 'openai-codex', 'model': 'gpt-6.2-sol'}})))
                edits[0].start()
                time.sleep(0.3)
            return real(*args)
        with patch.object(self.api, '_write_routes', side_effect=during):
            self.api.reroute_agents(force=True)
            edits[0].join(20)
        self.assertFalse(edits[0].is_alive(), 'the edit must not deadlock with the reroute')
        self.assertEqual(self.config()['model'], {'provider': 'openai-codex', 'default': 'gpt-6.2-sol'})

    def test_a_context_length_set_by_hand_does_not_pause_routing(self):
        self.add()
        self.rule()
        self.edit(lambda c: c['model'].update(context_length=200_000))
        self.weekly = {'remaining': 95, 'reset_at': time.time() + 86400}
        self.assertEqual(self.api.reroute_agents(force=True), ['planner'])

    def paused(self):
        return next(b for b in self.client.get('/state').json()['bots'] if b['name'] == 'planner').get('route_paused')

    def test_the_board_says_when_a_hand_edit_paused_routing(self):
        self.add()
        self.rule()
        self.assertFalse(self.paused())
        self.edit(lambda c: c['model'].update(key_env='RELAY_KEY'))
        self.assertTrue(self.paused())
        self.rule()
        self.assertFalse(self.paused())

    def test_records_hold_no_config_values(self):
        self.add()
        self.edit(lambda c: c.update(model={'provider': 'anthropic', 'default': 'claude-opus-5-6', 'api_key': 'inline-secret'}))
        self.rule()
        self.assertFalse(any('claude' in p.read_text() or 'inline' in p.read_text() for p in self.home.rglob('routes/*.json')))

    def test_leaving_a_rule_returns_the_agent_to_the_login_the_rule_named(self):
        for leave in (lambda rule: self.client.post('/assign', json={'bot': 'planner', 'rule_id': None}),
                      lambda rule: self.client.delete(f'/rules/{rule}')):
            if not any(r['provider'] == GROK for r in self.rows()):
                self.add()
            self.rule()
            self.assertEqual(self.provider(), GROK)
            leave(self.client.get('/state').json()['rules'][0]['id'])
            self.assertEqual(self.provider(), 'anthropic')
            self.assertNotIn('fallback_model', self.config())

    def test_agents_return_to_the_login_when_the_last_key_is_deleted(self):
        self.add()
        self.rule()
        self.assertEqual(self.provider(), GROK)
        key = next(r for r in self.rows() if r['provider'] == GROK)
        self.client.post('/account-pool/delete', json={'provider': GROK, 'id': key['id'], 'confirm': True})
        self.api.reroute_agents(force=True)
        self.assertEqual(self.provider(), 'anthropic')
        self.assertNotIn('fallback_model', self.config())

    def test_a_shorter_model_list_does_not_strand_an_agent_on_the_key(self):
        self.add()
        self.rule()
        self.weekly = {'remaining': 95, 'reset_at': time.time() + 86400}
        with patch.object(self.api, '_route_catalogs', return_value={GROK: ['grok-4.7']}):
            self.assertEqual(self.api.reroute_agents(force=True), ['planner'])
        self.assertEqual(self.provider(), 'anthropic')

    def test_agents_without_the_provider_keep_the_login(self):
        import shutil
        shutil.rmtree(self.bot / 'plugins')
        self.add()
        self.rule()
        self.assertEqual(self.provider(), 'anthropic')

    def test_without_a_key_nothing_is_read_or_written(self):
        self.rule()
        before = (self.bot / 'config.yaml').read_bytes()
        with patch.object(self.pool, 'inventory') as inventory:
            self.assertEqual(self.api.reroute_agents(force=True), [])
            inventory.assert_not_called()
        self.assertEqual((self.bot / 'config.yaml').read_bytes(), before)

    def test_checks_are_throttled(self):
        self.add()
        self.rule()
        self.api.reroute_agents(force=True)
        with patch.object(self.pool, 'inventory') as inventory:
            self.api.reroute_agents()
            inventory.assert_not_called()


class RankTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('agent_model_grok_rank', DASHBOARD / 'account_pool.py')
        self.pool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pool)

    def rank(self, *rows):
        full = [{'provider': GROK, 'weekly': None, 'session': None, 'monthly': None, **r} for r in rows]
        return [r['id'] for r in self.pool.rank_accounts(full, 0)]

    def test_api_keys_and_subscriptions_share_one_weekly_scale(self):
        day = 86400
        codex = {'id': 'codex', 'provider': 'openai-codex', 'weekly': {'remaining': 50, 'reset_at': 5 * day}}
        self.assertEqual(self.rank(codex, {'id': 'key', 'weekly': {'remaining': 50, 'reset_at': 2 * day}}), ['key', 'codex'])
        self.assertEqual(self.rank(codex, {'id': 'key', 'weekly': {'remaining': 5, 'reset_at': 2 * day}}), ['codex', 'key'])

    def test_a_monthly_limit_is_compared_as_a_week(self):
        day = 86400
        # Untouched month and untouched week: spending evenly, neither is ahead by more than rounding.
        month = {'remaining': 100, 'reset_at': 30 * day, 'start_at': 0}
        ahead = {'id': 'codex', 'provider': 'openai-codex', 'weekly': {'remaining': 100, 'reset_at': 6 * day}}
        behind = {'id': 'codex', 'provider': 'openai-codex', 'weekly': {'remaining': 80, 'reset_at': 7 * day}}
        self.assertEqual(self.rank(ahead, {'id': 'key', 'monthly': month}), ['codex', 'key'])
        self.assertEqual(self.rank(behind, {'id': 'key', 'monthly': month}), ['key', 'codex'])

    def test_the_tighter_of_two_limits_decides(self):
        day = 86400
        codex = {'id': 'codex', 'provider': 'openai-codex', 'weekly': {'remaining': 40, 'reset_at': 5 * day}}
        key = {'id': 'key', 'weekly': {'remaining': 100, 'reset_at': 5 * day},
               'monthly': {'remaining': 2, 'reset_at': 15 * day, 'start_at': -15 * day}}
        self.assertEqual(self.rank(key, codex), ['codex', 'key'])


if __name__ == '__main__':
    unittest.main()
