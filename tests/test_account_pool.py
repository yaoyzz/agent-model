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

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_native_rotation_skips_parked_and_model_limited_entries(self):
        from agent.credential_pool import load_pool
        from hermes_cli.auth import read_credential_pool
        source = Path(os.environ['ACCOUNT_POOL_TEST_PLUGIN'])
        shutil.copytree(source, self.home / 'plugins' / 'account-pool', ignore=shutil.ignore_patterns('__pycache__', '.git'))
        # Keep companion imports isolated and reuse the production integration. No provider accepts these keys.
        for key in ('hermes_dashboard_plugin_account-pool', 'account_pool_core', 'account_pool_providers',
                    'account_pool_signin', 'account_pool_tracker', 'account_pool_winsys'):
            old = sys.modules.pop(key, None)
            def restore(k=key, v=old):
                sys.modules.pop(k, None)
                if v is not None:
                    sys.modules[k] = v
            self.addCleanup(restore)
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
        self.assertEqual(self.client.post('/account-pool/park', json={**request, 'id': 'a2', 'parked': True}).status_code, 409)
        unparked = self.client.post('/account-pool/park', json={**request, 'parked': False})
        self.assertEqual(unparked.status_code, 200, unparked.text)
        self.assertEqual(load_pool('openrouter').select(model='working-model').id, 'a1')
        self.assertEqual(load_pool('openrouter').select(model='limited-model').id, 'a2')
        self.assertEqual(read_credential_pool('openrouter')[0]['access_token'], 'first-fixture-key')
