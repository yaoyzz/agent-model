"""Account Pool projection and API tests. Live usage is separately verified against Hermes."""
import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli import auth
    from hermes_constants import get_default_hermes_root
    HERMES = True
except ImportError:
    HERMES = False

PATH = Path(__file__).resolve().parents[1] / 'dashboard' / 'account_pool.py'


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(PATH.is_file(), 'Account Pool backend is missing')
        spec = importlib.util.spec_from_file_location('agent_model_pool_under_test', PATH)
        assert spec is not None and spec.loader is not None
        self.pool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pool)

    def test_rank_within_all_providers_by_weekly_headroom_per_hour(self):
        def row(id_, pct, reset, session=100):
            return {'id': id_, 'label': id_, 'provider': 'anthropic',
                    'weekly': {'remaining': pct, 'reset_at': reset} if pct is not None else None,
                    'session': {'remaining': session, 'reset_at': 13600}}
        rows = [row('large', 90, 72100), row('soon', 30, 7300), row('unknown', None, None),
                row('short', None, None, 30), row('none', 0, 7300)]
        rows[1]['provider'] = 'openai-codex'
        self.assertEqual([x['id'] for x in self.pool.rank_accounts(rows, 100)],
                         ['soon', 'large', 'none', 'unknown', 'short'])

    def test_authorization_urls_cannot_send_users_to_another_origin(self):
        self.assertIsNotNone(self.pool.authorization_url('openai-codex', 'https://auth.openai.com/oauth/authorize?state=abc'))
        for url in ('javascript:alert(1)', 'https://auth.openai.com@bad.test/authorize',
                    'https://auth.openai.com.bad.test/authorize', 'https://auth.openai.com/other'):
            self.assertIsNone(self.pool.authorization_url('openai-codex', url))


@unittest.skipUnless(HERMES, 'Hermes and FastAPI are required')
class PoolApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-model-pool-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / '.hermes'
        self.home.mkdir()
        env = patch.dict(os.environ, HERMES_HOME=str(self.home), LOCALAPPDATA=self.temp.name,
                         USERPROFILE=self.temp.name, HOME=self.temp.name)
        env.start()
        self.addCleanup(env.stop)
        import hermes_constants
        memo = patch.object(hermes_constants, '_default_hermes_root_memo', None)
        memo.start()
        self.addCleanup(memo.stop)
        self.assertEqual(get_default_hermes_root().resolve(), self.home.resolve(), 'refusing to touch real Hermes home')
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: [account-pool]\n', encoding='utf-8')
        spec = importlib.util.spec_from_file_location('agent_model_account_api', PATH.with_name('plugin_api.py'))
        assert spec is not None and spec.loader is not None
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        app = FastAPI()
        app.include_router(self.api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_running_turn_is_joined_by_exact_pool_entry_id_and_model(self):
        import json
        now = time.time()
        auth.write_credential_pool('openrouter', [
            {'id': 'first', 'label': 'Same label', 'source': 'manual', 'access_token': 'fixture-secret-first'},
            {'id': 'second', 'label': 'Same label', 'source': 'manual', 'access_token': 'fixture-secret-second'}])
        with closing(sqlite3.connect(self.home / 'state.db')) as db, db:
            db.executescript('CREATE TABLE session_turn_leases(conversation_id TEXT, expires_at REAL);'
                             'CREATE TABLE sessions(id TEXT, parent_session_id TEXT, end_reason TEXT);')
            db.executemany('INSERT INTO session_turn_leases VALUES (?, ?)', [('live', now + 60), ('old', now - 1)])
        common = dict(profile='default', provider='openrouter', last_seen=now, account='Same label')
        self.home.joinpath('account-pool-sessions.json').write_text(json.dumps({'sessions': {
            'one': dict(common, account_id='second', session_id='live', model='live-model'),
            'two': dict(common, account_id='first', session_id='old', model='old-model')}}), encoding='utf-8')
        res = self.client.get('/account-pool')
        self.assertEqual(res.status_code, 200, res.text)
        self.assertNotIn('fixture-secret', res.text)
        first, second = res.json()['accounts']
        self.assertEqual(first['status'], 'Available')
        self.assertEqual(second['status'], 'Active')
        self.assertEqual(second['bots'], [{'name': 'default', 'model': 'live-model'}])

    def _install_companion(self, version=None):
        source = Path(os.environ['ACCOUNT_POOL_TEST_PLUGIN'])
        target = self.home / 'plugins' / 'account-pool'
        shutil.copytree(source, target, ignore=shutil.ignore_patterns('__pycache__', '.git'))
        if version:
            text = target.joinpath('plugin.yaml').read_text(encoding='utf-8')
            import re
            target.joinpath('plugin.yaml').write_text(re.sub(r'(?m)^version:.*$', f'version: {version}', text), encoding='utf-8')
        # Keep companion imports isolated and reuse the production integration. No provider accepts these keys.
        for key in ('hermes_dashboard_plugin_account-pool', 'account_pool_core', 'account_pool_providers',
                    'account_pool_signin', 'account_pool_tracker', 'account_pool_winsys'):
            old = sys.modules.pop(key, None)
            def restore(k=key, v=old):
                sys.modules.pop(k, None)
                if v is not None:
                    sys.modules[k] = v
            self.addCleanup(restore)

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_companion_needs_loader_consent_and_a_4x_manifest(self):
        self._install_companion()
        for config in ('plugins:\n  enabled: account-pool\n',
                       'plugins:\n  enabled: [account-pool]\n  disabled: [account-pool]\n',
                       'plugins:\n  enabled: [other]\n'):
            self.home.joinpath('config.yaml').write_text(config, encoding='utf-8')
            self.assertIsNone(self.api._pool_backend(), config)
            self.assertNotIn('hermes_dashboard_plugin_account-pool', sys.modules, 'imported without consent')
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: [account-pool]\n', encoding='utf-8')
        self.assertIsNotNone(self.api._pool_backend())

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_companion_from_another_major_version_is_not_loaded(self):
        self._install_companion('3.9.0')
        self.assertIsNone(self.api._pool_backend())
        self.assertNotIn('hermes_dashboard_plugin_account-pool', sys.modules)

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_another_profile_cannot_change_the_shared_pool(self):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        self._install_companion()
        auth.write_credential_pool('openrouter', [
            {'id': 'a1', 'label': 'First', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'first-fixture-key'},
            {'id': 'a2', 'label': 'Second', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'second-fixture-key'}])
        profile = self.home / 'profiles' / 'other'
        profile.mkdir(parents=True)
        token = set_hermes_home_override(str(profile))
        try:
            res = self.client.post('/account-pool/park', json={'provider': 'openrouter', 'id': 'a1', 'parked': True})
            listing = self.client.get('/account-pool').json()
        finally:
            reset_hermes_home_override(token)
        self.assertEqual(res.status_code, 409, res.text)
        self.assertFalse(listing['management'])
        self.assertIn('default profile', listing['management_note'])
        self.assertIsNone(auth.read_credential_pool('openrouter')[0].get('last_status'))

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_last_usable_account_cannot_be_parked_when_others_are_cooling(self):
        self._install_companion()
        now = time.time()
        auth.write_credential_pool('openrouter', [
            {'id': 'a1', 'label': 'First', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'first-fixture-key'},
            {'id': 'a2', 'label': 'Second', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'second-fixture-key',
             'last_status': 'exhausted', 'last_status_at': now, 'last_error_code': 429, 'last_error_reset_at': now + 3600}])
        res = self.client.post('/account-pool/park', json={'provider': 'openrouter', 'id': 'a1', 'parked': True})
        self.assertEqual(res.status_code, 409, res.text)
        self.assertIn('only usable account', res.json()['detail'])
        self.assertIsNone(auth.read_credential_pool('openrouter')[0].get('last_status'))
        # Parking the cooling account removes no capacity, so it is allowed.
        res = self.client.post('/account-pool/park', json={'provider': 'openrouter', 'id': 'a2', 'parked': True})
        self.assertEqual(res.status_code, 200, res.text)

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_unpark_restores_running_cooldowns_and_cooldown_kinds(self):
        from agent.credential_pool import load_pool
        self._install_companion()
        now = time.time()
        reset = now + 3600
        auth.write_credential_pool('openrouter', [
            {'id': 'a1', 'label': 'First', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'first-fixture-key',
             'last_status': 'exhausted', 'last_status_at': now, 'last_error_code': 429,
             'last_error_reason': 'rate_limit_error', 'last_error_reset_at': reset,
             'model_cooldowns': {'benched-model': now + 86400}, 'model_cooldown_kinds': {'benched-model': 'entitlement'}},
            {'id': 'a2', 'label': 'Second', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'second-fixture-key'}])
        request = {'provider': 'openrouter', 'id': 'a1'}
        self.assertEqual(self.client.post('/account-pool/park', json={**request, 'parked': True}).status_code, 200)
        self.assertEqual(auth.read_credential_pool('openrouter')[0]['last_error_reason'], 'parked')
        self.assertEqual(self.client.post('/account-pool/park', json={**request, 'parked': False}).status_code, 200)
        row = auth.read_credential_pool('openrouter')[0]
        self.assertEqual(row['last_status'], 'exhausted')
        self.assertAlmostEqual(row['last_error_reset_at'], reset, delta=1)
        self.assertEqual(row['last_error_reason'], 'rate_limit_error')
        self.assertIn('benched-model', row['model_cooldowns'])
        self.assertEqual(row.get('model_cooldown_kinds'), {'benched-model': 'entitlement'})
        self.assertEqual(self.client.get('/account-pool').json()['accounts'][0]['status'], 'Rate-Limited')
        self.assertEqual(load_pool('openrouter').select(model='working-model').id, 'a2')

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_native_rotation_skips_parked_and_model_limited_entries(self):
        from agent.credential_pool import load_pool
        from hermes_cli.auth import read_credential_pool
        self._install_companion()
        self.assertIsNotNone(self.api._pool_backend())
        now = time.time()
        auth.write_credential_pool('openrouter', [
            {'id': 'a1', 'label': 'First', 'source': 'manual', 'auth_type': 'api_key', 'priority': 0,
             'access_token': 'first-fixture-key', 'model_cooldowns': {'limited-model': now + 1200}},
            {'id': 'a2', 'label': 'Second', 'source': 'manual', 'auth_type': 'api_key', 'priority': 1,
             'access_token': 'second-fixture-key'}])
        request = {'provider': 'openrouter', 'id': 'a1'}
        self.assertEqual(load_pool('openrouter').select(model='working-model').id, 'a1')
        parked = self.client.post('/account-pool/park', json={**request, 'parked': True})
        self.assertEqual(parked.status_code, 200, parked.text)
        self.assertEqual(load_pool('openrouter').select(model='working-model').id, 'a2')
        self.assertEqual(self.client.get('/account-pool').json()['accounts'][0]['status'], 'Parked')
        refused = self.client.post('/account-pool/park', json={**request, 'id': 'a2', 'parked': True})
        self.assertEqual(refused.status_code, 409, refused.text)
        unparked = self.client.post('/account-pool/park', json={**request, 'parked': False})
        self.assertEqual(unparked.status_code, 200, unparked.text)
        self.assertEqual(load_pool('openrouter').select(model='working-model').id, 'a1')
        self.assertEqual(load_pool('openrouter').select(model='limited-model').id, 'a2')
        self.assertEqual(read_credential_pool('openrouter')[0]['access_token'], 'first-fixture-key')


@unittest.skipUnless(HERMES, 'Hermes is required')
class SigninSafetyTests(unittest.TestCase):
    """The companion's relay is replaced by a stub; suppression state uses the real Hermes auth store."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-model-signin-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / '.hermes'
        self.home.mkdir()
        env = patch.dict(os.environ, HERMES_HOME=str(self.home), LOCALAPPDATA=self.temp.name,
                         USERPROFILE=self.temp.name, HOME=self.temp.name)
        env.start()
        self.addCleanup(env.stop)
        import hermes_constants
        memo = patch.object(hermes_constants, '_default_hermes_root_memo', None)
        memo.start()
        self.addCleanup(memo.stop)
        self.assertEqual(get_default_hermes_root().resolve(), self.home.resolve(), 'refusing to touch real Hermes home')
        spec = importlib.util.spec_from_file_location('agent_model_pool_signin_test', PATH)
        assert spec is not None and spec.loader is not None
        self.pool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pool)
        self.pending = self.home / 'plugin-data' / 'agent-model' / 'account-pool-signin.json'

    def companion(self, rows=(), steps=()):
        from contextlib import nullcontext
        from types import SimpleNamespace
        api = SimpleNamespace(_FLOWS={}, _exclusive=nullcontext, seen=[])
        api.core = SimpleNamespace(_pool=lambda provider: SimpleNamespace(entries=lambda: list(rows)))

        def start(body):
            # `hermes auth add` clears every suppression for the provider first.
            auth.unsuppress_credential_source(body['provider'], 'env:FIXTURE_KEY')
            api._FLOWS['flow-id-0123456789'] = {'provider': body['provider'], 'label': body['target'], 'before': {'old'}}
            return {'flow': 'flow-id-0123456789', 'kind': 'code', 'url': 'https://claude.ai/oauth/authorize'}

        def step(body):
            api.seen.append(set(api._FLOWS[body['flow']]['before']))
            api._FLOWS.pop(body['flow'])
            return dict(steps[len(api.seen) - 1])

        api.signin_start, api.signin_step = start, step
        api.signin_cancel = lambda body: api._FLOWS.pop(body['flow'], None)
        return api

    def test_cancel_and_failure_restore_suppressed_sources_but_success_keeps_native_behaviour(self):
        for outcome, restored in (('cancel', True), ({'status': 'rejected'}, True), ({'status': 'done'}, False)):
            auth.suppress_credential_source('anthropic', 'env:FIXTURE_KEY')
            api = self.companion(steps=[outcome] if isinstance(outcome, dict) else [])
            flow = self.pool.signin_start(api, self.home, self.pending, 'anthropic', 'code', 'me@example.test')['flow']
            self.assertFalse(auth.is_source_suppressed('anthropic', 'env:FIXTURE_KEY'))
            self.assertIsNone(self.pool.signin_start(api, self.home, self.pending, 'anthropic', 'code', 'me@example.test'),
                              'only one sign-in at a time')
            if outcome == 'cancel':
                self.pool.signin_cancel(api, self.home, self.pending, flow)
            else:
                self.pool.signin_step(api, self.home, self.pending, flow, '')
            self.assertEqual(auth.is_source_suppressed('anthropic', 'env:FIXTURE_KEY'), restored, outcome)
            auth.unsuppress_credential_source('anthropic', 'env:FIXTURE_KEY')

    def test_abandoned_sign_in_is_repaired_after_a_restart(self):
        auth.suppress_credential_source('anthropic', 'env:FIXTURE_KEY')
        api = self.companion()
        self.pool.signin_start(api, self.home, self.pending, 'anthropic', 'code', 'me@example.test')
        api._FLOWS.clear()  # the dashboard process restarted
        self.pool.reconcile_signins(self.companion(), self.home, self.pending)
        self.assertTrue(auth.is_source_suppressed('anthropic', 'env:FIXTURE_KEY'))

    def test_completion_cannot_pick_a_row_another_sign_in_added(self):
        from types import SimpleNamespace
        rows = [SimpleNamespace(id='old', label='Old'), SimpleNamespace(id='other', label='someone@example.test'),
                SimpleNamespace(id='mine', label='me@example.test')]
        api = self.companion(rows, steps=[{'status': 'done'}])
        flow = self.pool.signin_start(api, self.home, self.pending, 'anthropic', 'code', 'me@example.test')['flow']
        self.pool.signin_step(api, self.home, self.pending, flow, '')
        self.assertEqual(api.seen, [{'old', 'other'}])
