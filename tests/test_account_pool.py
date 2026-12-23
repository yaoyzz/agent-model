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
        for url in ('javascript:alert(1)', 'https://***@bad.test/authorize',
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

    def test_codex_json_signin_requires_provider_confirmation_and_appends_in_owner_scope(self):
        from hermes_cli import auth_codex
        from unittest.mock import MagicMock
        from agent import credential_pool as cp
        provider = self._shared_codex_pool()
        before = auth.read_credential_pool(provider)
        email = 'owner+test@example.test'
        req = {'provider': provider, 'label': email, 'method': 'device'}
        path = '/account-pool/signin/'
        with patch.object(self.api.account_pool, '_refresh_inventory'):
            info = self.client.get('/account-pool').json()
        self.assertTrue(info.get('codex_signin'))
        challenge = dict(device_auth_id='private-id', user_code='TEST-ONLY', interval=3)
        fresh = dict(access_token='fixture-fresh', refresh_token='fixture-refresh')
        response = MagicMock(status_code=200)
        http = MagicMock()
        http.__enter__.return_value.post.return_value = response
        with patch.object(auth_codex, '_codex_request_device_code', return_value=challenge) as start, \
             patch.object(auth_codex, '_codex_http_client', return_value=http), \
             patch.object(auth_codex, '_codex_exchange_authorization_code', return_value=fresh), \
             patch.object(cp, 'label_from_token', side_effect=lambda t, default: email if t == 'fixture-fresh' else default):
            self.assertEqual(self.client.post(path + 'start', json={**req, 'tokens': fresh}).status_code, 400)
            start.assert_not_called()
            def begin():
                r = self.client.post(path + 'start', json=req)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertNotIn('private-id', r.text)
                return {'flow': r.json()['flow']}
            def finish(flow):
                with patch.object(self.api.codex_signin, 'now', return_value=self.api.codex_signin.now() + 5):
                    r = self.client.post(path + 'step', json=flow)
                    self.assertNotIn('fixture', r.text)
                    return r.json()['status']
            cancelled = begin()
            self.assertEqual(self.client.post(path + 'cancel', json=cancelled).status_code, 200)
            self.assertEqual(finish(cancelled), 'error')
            with patch.object(self.api.account_pool, 'management_block', return_value='owner only'):
                self.assertEqual(self.client.post(path + 'start', json=req).status_code, 409)
            interrupted = begin()
            def interrupt(*args, **kwargs):
                self.api.codex_signin.cancel(self.api._hermes_root(), interrupted['flow'])
                return response
            with patch.object(http.__enter__.return_value, 'post', side_effect=interrupt):
                self.assertEqual(finish(interrupted), 'error')
                auth_codex._codex_exchange_authorization_code.assert_not_called()
            with patch.object(cp, 'label_from_token', return_value='wrong@example.test'):
                self.assertEqual(finish(begin()), 'error')
            self.assertEqual(before, auth.read_credential_pool(provider))
            flow = begin()
            self.assertEqual(self.client.post(path + 'step', json=flow).json()['status'], 'pending')
            self.assertEqual(before, auth.read_credential_pool(provider))
            self.assertEqual(finish(flow), 'done')
            self.assertEqual(finish(flow), 'error')
            self.assertEqual(finish(begin()), 'error')
        rows = auth.read_credential_pool(provider)
        self.assertEqual(rows[:-1], before)
        self.assertEqual(rows[-1]['label'], email)
        self.assertEqual(rows[-1]['source'], 'manual:device_code')
        self.assertEqual(rows[-1]['access_token'], fresh['access_token'])
        self.assertTrue((self.home / 'auth.json').exists())

    def test_standalone_park_capability_is_not_companion_management(self):
        self._shared_codex_pool()
        with patch.object(self.api.account_pool, '_refresh_inventory'):
            data = self.client.get('/account-pool').json()
        self.assertTrue(data['can_park'])
        self.assertFalse(data['management'])
        self.assertIsNone(data['management_note'])
        self.assertEqual(data['signin'], [])
        self.assertEqual(data['rotation'], 'native')

    def test_standalone_park_changes_native_codex_selection_by_exact_id(self):
        from agent.credential_pool import load_pool
        provider = self._shared_codex_pool()
        rows = auth.read_credential_pool(provider)
        rows[0].update(model_cooldowns={'limited': time.time() + 3600},
                       model_cooldown_kinds={'limited': 'entitlement'})
        auth.write_credential_pool(provider, rows)
        url = '/account-pool/park'
        def change(parked, key='id0'):
            return self.client.post(url, json=dict(provider=provider, id=key, parked=parked))
        self.assertEqual(load_pool(provider).select(model='working').id, 'id0')
        self.assertEqual(change('false').status_code, 400)
        self.assertEqual(change(True, '1').status_code, 404)
        for _ in range(2):
            result = change(True)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json(), {'ok': True})
        parked, backup = auth.read_credential_pool(provider)
        self.assertEqual(parked['last_error_reason'], 'parked')
        self.assertIsNone(parked.get('last_error_code'))  # 429 would let the Codex probe reopen the park.
        self.assertEqual(backup, rows[1])
        self.assertEqual(load_pool(provider).select(model='working').id, 'id1')
        with patch.object(self.api.account_pool, '_refresh_inventory'):
            data = self.client.get('/account-pool').json()
        target = next(r for r in data['accounts'] if r['id'] == 'id0')
        self.assertEqual(target['status'], 'Parked')
        self.assertFalse(target['can_delete'])
        self.assertEqual(change(True, 'id1').status_code, 409)
        self.assertEqual(change(False).status_code, 200)
        self.assertEqual(load_pool(provider).select(model='working').id, 'id0')
        self.assertEqual(load_pool(provider).select(model='limited').id, 'id1')
        restored = auth.read_credential_pool(provider)[0]
        for field in ('model_cooldowns', 'model_cooldown_kinds', 'access_token'):
            self.assertEqual(restored[field], rows[0][field])
        self.assertEqual(change(False).status_code, 409)

    def test_standalone_park_restores_cooldown_and_later_spent_window(self):
        from agent.credential_pool import load_pool
        provider = 'openrouter'
        now = time.time()
        limited = dict(id='held', source='manual', access_token='fixture-held', last_status='exhausted',
                       last_status_at=now, last_error_code=429, last_error_reason='rate_limit_error',
                       last_error_message='private provider message', last_error_reset_at=now + 3600,
                       failure_reason='rate_limit', cooldown_kind='window', status_cleared_at=now - 60,
                       model_cooldowns={'limited': now + 7200}, model_cooldown_kinds={'limited': 'entitlement'})
        auth.write_credential_pool(provider, [limited, dict(id='ready', source='manual', access_token='fixture-ready')])
        def change(key, park):
            return self.client.post('/account-pool/park', json=dict(provider=provider, id=key, parked=park))
        self.assertEqual(change('ready', True).status_code, 409)
        for later in (None, {'remaining': 0, 'reset_at': now + 5400}):
            self.assertEqual(change('held', True).status_code, 200)
            held = self.api._pool_files()[0].read_text(encoding='utf-8')
            self.assertNotIn('fixture-', held)
            self.assertNotIn('private provider message', held)
            with patch.object(self.api.account_pool, '_quota_for_entry', return_value=(later, None, now, bool(later))):
                self.assertEqual(change('held', False).status_code, 200)
            row = auth.read_credential_pool(provider)[0]
            self.assertEqual(row['last_error_reset_at'], later['reset_at'] if later else limited['last_error_reset_at'])
            for field in ('last_status', 'last_error_code', 'last_error_reason', 'status_cleared_at',
                          'model_cooldowns', 'model_cooldown_kinds', 'failure_reason', 'cooldown_kind'):
                self.assertEqual(row[field], limited[field])
            self.assertEqual(load_pool(provider).choose(model='working').id, 'ready')

    def test_standalone_park_honours_existing_companion_holds(self):
        import json
        provider = 'openrouter'
        path = self.home / 'account-pool-parking.json'
        # A future companion balance releases an unlisted park; keep the metadata in sync.
        other = {'_provider': 'another', 'id': 'one', '_by': 'fixture'}
        existing = {'_provider': provider, 'id': 'two', '_by': 'account-pool'}
        path.write_text(json.dumps({'version': 4, 'parked': [other, existing]}), encoding='utf-8')
        auth.write_credential_pool(provider, [dict(id=key, source='manual', access_token='fixture-' + key,
                                                   label='fixture-' + key) for key in ('one', 'two')])
        def change(key, parked):
            return self.client.post('/account-pool/park', json=dict(provider=provider, id=key, parked=parked))
        self.assertEqual(change('one', True).status_code, 409)
        self.assertEqual(change('two', False).status_code, 200)  # List only: leave Hermes status alone.
        self.assertEqual(change('one', True).status_code, 200)
        saved = path.read_text(encoding='utf-8')
        self.assertNotIn('fixture-one', saved)
        metadata = json.loads(saved)
        self.assertEqual(metadata['version'], 4)
        self.assertEqual([(row['_provider'], row['id']) for row in metadata['parked']],
                         [('another', 'one'), (provider, 'one')])
        self.assertEqual(change('one', False).status_code, 200)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['parked'], [other])

    def test_standalone_park_refuses_external_dead_and_wrong_scope(self):
        from agent.secret_scope import reset_secret_scope, set_secret_scope
        provider = 'openrouter'
        pool = self.api.account_pool
        auth.write_credential_pool(provider, [dict(id='external', source='env:TEST_UNUSED'),
            dict(id='gone', source='manual', access_token='fixture-dead', last_status='dead'),
            dict(id='ready', source='manual', access_token='fixture-ready'),
            dict(id='backup', source='manual', access_token='fixture-backup')])
        before = auth.read_credential_pool(provider)
        def park(key):
            return self.client.post('/account-pool/park', json=dict(provider=provider, id=key, parked=True))
        worker = self._worker()
        with pool.home_scope(worker):
            self.assertEqual(park('ready').status_code, 409)
            self.assertFalse(self.client.get('/account-pool').json()['can_park'])
        token = set_secret_scope({}, profile_home=str(worker))
        try:
            self.assertEqual(park('ready').status_code, 409)
            self.assertFalse(self.client.get('/account-pool').json()['can_park'])
        finally:
            reset_secret_scope(token)
        for key in ('external', 'gone'):
            self.assertEqual(park(key).status_code, 409)
        self.assertEqual(auth.read_credential_pool(provider), before)
        self.assertFalse((self.home / 'account-pool-parking.json').exists())
        data = self.client.get('/account-pool').json()
        self.assertTrue(next(r['read_only'] for r in data['accounts'] if r['id'] == 'external'))

    def test_standalone_park_keeps_unrelated_fields_and_refuses_unreadable_cooldown(self):
        provider = 'openrouter'
        auth.write_credential_pool(provider, [dict(id=key, source='manual', access_token='fixture-' + key,
                                                   custom=None) for key in ('one', 'two')])
        def change(parked):
            return self.client.post('/account-pool/park', json=dict(provider=provider, id='one', parked=parked))
        original = auth.read_credential_pool(provider)
        with patch.object(auth, 'write_credential_pool', return_value=[]):
            self.assertEqual(change(True).status_code, 409)
        self.assertEqual(auth.read_credential_pool(provider), original)
        self.assertEqual(change(True).status_code, 200)
        before = auth.read_credential_pool(provider)
        held = self.api._pool_files()[0]
        held.parent.mkdir(parents=True, exist_ok=True)
        held.write_text('{', encoding='utf-8')
        self.assertEqual(change(False).status_code, 409)
        self.assertEqual(auth.read_credential_pool(provider), before)
        held.unlink()
        self.assertEqual(change(False).status_code, 200)
        after = auth.read_credential_pool(provider)[0]
        for key, value in original[0].items():
            self.assertEqual(after[key], value)

    def test_native_delete_manual_codex_without_companion(self):
        # No companion installed: only independent, persisted credentials can be removed.
        provider = 'openai-codex'
        url = '/account-pool/delete'
        row = dict(provider=provider, id='gone', confirm=True)
        auth.write_credential_pool(provider, [dict(id=key, source='manual:loopback_pkce',
            auth_type='oauth', access_token='fixture-' + key, label='duplicate',
            last_status='dead' if key == 'gone' else 'ok') for key in ('gone', 'good')])
        before = auth.read_credential_pool(provider)
        with patch.object(self.api.account_pool, '_refresh_inventory'):
            view = self.client.get('/account-pool').json()
        self.assertFalse(view['management'])
        self.assertTrue(next(a['can_delete'] for a in view['accounts'] if a['id'] == 'gone'))
        self.assertEqual(self.client.post(url, json=dict(row, confirm=False)).status_code, 400)
        self.assertEqual(self.client.post(url, json=dict(row, id='1')).status_code, 404)
        self.assertEqual(self.client.post(url, json=dict(row, id='good')).status_code, 409)
        with patch.object(self.api.account_pool, 'management_block', return_value='Switch to default profile.'):
            self.assertEqual(self.client.post(url, json=row).status_code, 409)
            with patch.object(self.api.account_pool, '_refresh_inventory'):
                self.assertFalse(self.client.get('/account-pool').json()['accounts'][0]['can_delete'])
        self.assertEqual(auth.read_credential_pool(provider), before)
        self.assertEqual(self.client.post(url, json=row).status_code, 200)
        self.assertEqual(auth.read_credential_pool(provider), [before[1]])
        self.assertEqual(self.client.post(url, json=row).status_code, 404)

    def test_native_delete_sign_in_failure_is_not_a_backup_for_the_last_healthy_login(self):
        provider = 'openai-codex'
        auth.write_credential_pool(provider, [dict(id=key, source='manual:loopback_pkce', auth_type='oauth',
            access_token='fixture-' + key, last_status='ok') for key in ('expired', 'good')])
        pool = self.api.account_pool
        def remove(key):
            return self.client.post('/account-pool/delete', json=dict(provider=provider, id=key, confirm=True))
        def fault(request, snapshot):
            return pool._SIGN_IN if request['api_key'] == 'fixture-expired' else None
        with patch.object(pool, '_usage_failure', side_effect=fault):
            self.assertEqual(remove('good').status_code, 409)
            self.assertEqual(remove('expired').status_code, 200)
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['good'])

    def test_delete_recovered_codex_with_stale_billing_marker(self):
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from datetime import datetime, timezone
        provider = 'openai-codex'
        pool = self.api.account_pool
        auth.write_credential_pool(provider, [dict(id=key, source='manual:loopback_pkce', auth_type='oauth',
            access_token='fixture-' + key, last_status='ok', failure_reason='billing', cooldown_kind='window')
            for key in ('expired', 'good', 'recovered')])
        def remove(key):
            return self.client.post('/account-pool/delete', json=dict(provider=provider, id=key, confirm=True))
        def fault(request, snapshot):
            return pool._SIGN_IN if request['api_key'] == 'fixture-expired' else None
        snap = AccountUsageSnapshot(provider, 'test', datetime.now(timezone.utc), windows=(
            AccountUsageWindow('Weekly', 15, None),))
        with (patch.object(pool, '_usage_failure', side_effect=fault),
              patch('agent.account_usage_cache.cached_account_usage', return_value=snap)):
            self.assertEqual(remove('expired').status_code, 200)
            self.assertEqual(remove('recovered').status_code, 200)
            self.assertEqual(remove('good').status_code, 409)
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['good'])

    def test_native_delete_never_removes_external_or_parked_credentials(self):
        provider = 'openai-codex'
        rows = [dict(id='external', source='env:UNUSED_TEST', auth_type='api_key', access_token='fixture-external'),
                dict(id='held', source='manual:loopback_pkce', auth_type='oauth', access_token='fixture-held'),
                dict(id='ready', source='manual:loopback_pkce', auth_type='oauth', access_token='fixture-ready')]
        auth.write_credential_pool(provider, rows)
        self.home.joinpath('account-pool-parking.json').write_text(
            '{"parked":[{"_provider":"openai-codex","id":"held"}]}', encoding='utf-8')
        before = auth.read_credential_pool(provider)
        for key in ('external', 'held'):
            res = self.client.post('/account-pool/delete', json=dict(provider=provider, id=key, confirm=True))
            self.assertEqual(res.status_code, 409)
        self.assertEqual(auth.read_credential_pool(provider), before)

    def test_latest_chat_uses_recency_not_background_work(self):
        with closing(sqlite3.connect(self.home / 'state.db')) as db:
            db.execute('CREATE TABLE sessions(id, source, title, hidden, archived, message_count, started_at, last_activity_at)')
            db.executemany('INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?)', [
                ('old', 'gui', None, 0, 0, 3, 4, 5), ('latest', 'local', 'Bot Chat', 1, 0, 2, 1, 7),
                ('cron', 'cron', None, 0, 0, 9, 8, 9), ('archived', 'gui', None, 0, 1, 2, 9, 10),
                ('empty', 'gui', None, 0, 0, 0, 10, 11), ('internal', 'local', None, 1, 0, 5, 8, 11)])
            db.execute('ALTER TABLE sessions ADD COLUMN parent_session_id')
            db.execute('ALTER TABLE sessions ADD COLUMN end_reason')
            db.commit()
        self.assertEqual(self.client.get('/latest-chat?bot=default').json(), {'id': 'latest', 'bot_chat': True})
        self.assertEqual(self.client.get('/latest-chat?bot=unknown').status_code, 404)

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_runtime_prefers_quota_per_hour_only_within_eligible_model_group(self):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import remember_account_usage, _identity_id_for
        from agent.credential_pool import CredentialPool, PooledCredential

        spec = importlib.util.spec_from_file_location('agent_model_runtime_test', PATH.parents[1] / '__init__.py')
        assert spec is not None and spec.loader is not None
        plugin = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = plugin
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(plugin)
        hooks = {}
        ctx = SimpleNamespace(register_hook=lambda name, fn: hooks.update({name: fn}))
        original = CredentialPool._available_entries
        # The reroute worker outlives a hook call; never let it run past this isolated home.
        rerouted = patch.object(plugin, 'reroute')
        rerouted.start()
        self.addCleanup(rerouted.stop)
        plugin.register(ctx)
        self.assertEqual(set(hooks), {'on_session_open', 'on_session_start', 'post_gateway_admission', 'on_session_end',
                                      'on_kanban_dispatch_tick', 'transform_api_error_classification'})
        self.assertIs(CredentialPool._available_entries, original)
        self._install_companion()
        self.home.joinpath('config.yaml').write_text(
            'plugins:\n  enabled: [account-pool, agent-model]\nmodel:\n  provider: anthropic\n  default: claude-sonnet-5\n',
            encoding='utf-8')
        now = datetime.now(timezone.utc)
        provider = 'anthropic'
        def account(id_, priority, left, hours, session=80):
            entry = PooledCredential(provider, id_, id_, 'oauth', priority, 'manual', 'fixture-' + id_)
            windows = [AccountUsageWindow('Current week', 100 - left, now + timedelta(hours=hours)),
                       AccountUsageWindow('Current session', 100 - session, now + timedelta(hours=2))]
            if id_ == 'soon':
                windows.append(AccountUsageWindow('Opus week', 100, now + timedelta(hours=1), scope='model'))
                entry.model_cooldowns = {'blocked': time.time() + 1000}
            remember_account_usage(provider, AccountUsageSnapshot(provider, 'test', now, windows=tuple(windows)),
                                   identity_id=_identity_id_for(provider, entry))
            return entry
        entries = [account('large', 0, 90, 20), account('soon', 1, 30, 2), account('full', 2, 95, 1, 0)]
        from agent.credential_pool import load_pool
        auth.write_credential_pool(provider, [e.to_dict() for e in entries])
        def picked(model):
            choice = load_pool(provider).choose(model=model)
            assert choice is not None
            return choice.id

        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[]):
            self.assertEqual(picked('claude-sonnet-5'), 'large')
            hooks['on_session_open'](session_id='example')
            self.assertEqual(picked('claude-sonnet-5'), 'soon')
            self.assertEqual(picked('blocked'), 'large')
            hooks['on_session_start'](model='claude-opus-5')
            self.assertEqual(picked('claude-opus-5'), 'large')
            (self.home / 'profiles' / 'unrelated').mkdir(parents=True)
            with self.api.account_pool.home_scope(self.home / 'profiles' / 'unrelated'):
                hooks['on_session_start'](model='claude-sonnet-5')
            # A worker that borrows the shared pool selects in its order, so its session ranks it too.
            self.assertEqual(picked('claude-sonnet-5'), 'soon')
            hooks['on_session_start'](model='claude-opus-5')
            self.assertEqual(picked('claude-sonnet-5'), 'large')
            hooks['post_gateway_admission']()
            self.assertEqual(picked('claude-sonnet-5'), 'soon')
            # A subsequent chat sees changed usage without parking the old login.
            now = datetime.now(timezone.utc)
            account('soon', 1, 30, 2, session=14)
            hooks['on_session_open'](session_id='new-chat')
            self.assertEqual(picked('claude-sonnet-5'), 'large')
            self.assertEqual({e.id for e in load_pool(provider).entries()}, {'large', 'soon', 'full'})
            now = datetime.now(timezone.utc)
            account('soon', 1, 30, 2, session=15)
            hooks['on_session_open'](session_id='later-chat')
            self.assertEqual(picked('claude-sonnet-5'), 'soon')

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_shared_codex_priority_applies_to_other_agents_and_fallbacks(self):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import _identity_id_for, remember_account_usage
        from agent.credential_pool import PooledCredential, load_pool
        self._install_companion()
        provider = 'openai-codex'
        self.home.joinpath('config.yaml').write_text(
            'plugins:\n  enabled: [account-pool, agent-model]\nmodel:\n  provider: anthropic\n  default: claude-opus-5\n',
            encoding='utf-8')
        now = datetime.now(timezone.utc)
        entries = []
        for i, hours in enumerate([40, 2, 6]):
            entry = PooledCredential(provider, f'id{i}', f'fixture{i}', 'oauth', i, 'manual', f'fixture-{i}')
            if i == 1:
                entry.model_cooldowns = {'restricted': time.time() + 2000}
                entry.model_cooldown_kinds = {'restricted': 'entitlement'}
            entries.append(entry.to_dict())
            snap = AccountUsageSnapshot(provider, 'test', now, windows=(
                AccountUsageWindow('Weekly', 50, now + timedelta(hours=hours)),))
            remember_account_usage(provider, snap, identity_id=_identity_id_for(provider, entry))
        auth.write_credential_pool(provider, entries)
        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[]):
            self.api.account_pool.prioritize_shared()
        pool = load_pool(provider)
        unrestricted = pool.choose(model='unrestricted')
        restricted = pool.choose(model='restricted')
        assert unrestricted and restricted
        self.assertEqual(unrestricted.id, 'id1')
        self.assertEqual(restricted.id, 'id2')

    def test_standalone_priorities_follow_account_config_in_native_pool(self):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import _identity_id_for, remember_account_usage
        from agent.credential_pool import PooledCredential, load_pool
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: [agent-model]\n', encoding='utf-8')
        provider = 'openai-codex'
        now = datetime.now(timezone.utc)
        entries = []
        for i, hours in enumerate((50, 1, 10, 2)):
            entry = PooledCredential(provider, f'id{i}', f'fixture{i}', 'oauth', i, 'manual', f'fixture-{i}')
            if i == 1:
                entry.model_cooldowns = {'restricted': time.time() + 3600}
                entry.model_cooldown_kinds = {'restricted': 'entitlement'}
            entries.append(entry.to_dict())
            snap = AccountUsageSnapshot(provider, 'test', now, windows=(
                AccountUsageWindow('Weekly', 50, now + timedelta(hours=hours)),))
            remember_account_usage(provider, snap, identity_id=_identity_id_for(provider, entry))
        auth.write_credential_pool(provider, entries)
        before = auth.read_credential_pool(provider)
        with (patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[]),
              patch.object(self.api.account_pool, '_refresh_inventory')):
            visible = self.client.get('/account-pool').json()['accounts']
            expected = [r['id'] for r in visible if r['provider'] == provider]
            self.assertEqual(expected, ['id1', 'id3', 'id2', 'id0'])
            self.assertEqual(auth.read_credential_pool(provider), before)
            self.api.account_pool.prioritize_shared()
            for model, winner in zip(('unrestricted', 'restricted'), expected):
                choice = load_pool(provider).choose(model=model)
                assert choice is not None
                self.assertEqual(choice.id, winner)
            self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], expected)

    def _shared_codex_pool(self, hours=(50, 2)):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import _identity_id_for, remember_account_usage
        from agent.credential_pool import PooledCredential
        provider = 'openai-codex'
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: [agent-model]\n', encoding='utf-8')
        now = datetime.now(timezone.utc)
        entries = []
        for i, left in enumerate(hours):
            entry = PooledCredential(provider, f'id{i}', f'fixture{i}', 'oauth', i, 'manual', f'fixture-{i}')
            entries.append(entry.to_dict())
            # Readings land in the root's slots, as the Account Config page sees them.
            snap = AccountUsageSnapshot(provider, 'test', now, windows=(
                AccountUsageWindow('Weekly', 50, now + timedelta(hours=left)),))
            remember_account_usage(provider, snap, identity_id=_identity_id_for(provider, entry))
        auth.write_credential_pool(provider, entries)
        return provider

    def _worker(self, name='planner'):
        home = self.home / 'profiles' / name
        home.mkdir(parents=True)
        home.joinpath('config.yaml').write_text('plugins:\n  enabled: [agent-model]\n', encoding='utf-8')
        return home

    def test_named_profile_session_ranks_the_shared_pool_it_borrows(self):
        """Workers (planner, reviewer, Kanban) select from the root's pool, so their sessions must rank it."""
        import json
        pool = self.api.account_pool
        provider = self._shared_codex_pool()
        worker = self._worker()
        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[]):
            with pool.home_scope(worker):
                pool.prioritize_shared('requested')
                from agent.credential_pool import load_pool
                choice = load_pool(provider).choose(model='requested')
                assert choice is not None
                self.assertEqual(choice.id, 'id1')
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['id1', 'id0'])
        # The worker keeps borrowing: no private copy of the shared logins.
        store = worker / 'auth.json'
        rows = json.loads(store.read_text(encoding='utf-8')).get('credential_pool', {}) if store.exists() else {}
        self.assertFalse(rows.get(provider))

    def test_profile_with_its_own_logins_leaves_both_pools_alone(self):
        pool = self.api.account_pool
        provider = self._shared_codex_pool()
        worker = self._worker()
        with pool.home_scope(worker):
            auth.write_credential_pool(provider, [
                {'id': f'own{i}', 'label': f'own{i}', 'auth_type': 'oauth', 'priority': i, 'source': 'manual',
                 'access_token': f'fixture-own{i}'} for i in range(2)])
        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[]):
            with pool.home_scope(worker):
                pool.prioritize_shared('requested')
                self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['own0', 'own1'])
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['id0', 'id1'])

    def test_named_profile_deferred_refresh_ranks_the_shared_pool(self):
        import threading
        pool = self.api.account_pool
        provider = self._shared_codex_pool()
        worker = self._worker()
        plugin_dir = self.home / 'plugins' / 'agent-model'
        plugin_dir.mkdir(parents=True)
        shutil.copy(PATH.parents[1] / 'plugin.yaml', plugin_dir)
        from agent import account_usage_cache
        slots = dict(account_usage_cache._snapshots)
        account_usage_cache._snapshots.clear()  # cold: the readings arrive with the refresh
        release, applied = threading.Event(), threading.Event()
        def refresh():
            release.wait(5)
            account_usage_cache._snapshots.update(slots)
        worker_thread = threading.Thread(target=refresh)
        worker_thread.start()
        save = auth.write_credential_pool
        def record(*args, **kwargs):
            result = save(*args, **kwargs)
            applied.set()
            return result
        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[worker_thread]), \
                patch.object(auth, 'write_credential_pool', side_effect=record):
            try:
                with pool.home_scope(worker):
                    pool.prioritize_shared('requested')
                self.assertFalse(applied.is_set())
            finally:
                release.set()
                worker_thread.join(3)
            self.assertTrue(applied.wait(3), 'a worker session must rank the shared pool once its refresh lands')
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['id1', 'id0'])

    def test_codex_other_model_cooldown_does_not_hide_top_choice(self):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import _identity_id_for, remember_account_usage
        from agent.credential_pool import PooledCredential, load_pool
        provider = 'openai-codex'
        now = datetime.now(timezone.utc)
        entries = []
        for i, hours in enumerate((40, 1)):
            row = PooledCredential(provider, f'row{i}', f'fixture{i}', 'oauth', i, 'manual', f'fixture-{i}')
            if i:
                row.model_cooldowns = {'other': time.time() + 600}
            entries.append(row.to_dict())
            snap = AccountUsageSnapshot(provider, 'test', now, windows=(
                AccountUsageWindow('Weekly', 50, now + timedelta(hours=hours)),))
            remember_account_usage(provider, snap, identity_id=_identity_id_for(provider, row))
        auth.write_credential_pool(provider, entries)
        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[]):
            self.api.account_pool.prioritize_shared('requested')
        pool = load_pool(provider)
        for model, expected in [('requested', 'row1'), ('other', 'row0')]:
            choice = pool.choose(model=model)
            assert choice is not None
            self.assertEqual(choice.id, expected)

    def test_account_config_and_selection_share_session_reserve_by_provider(self):
        pool = self.api.account_pool
        def row(name, provider, weekly, session, active=True):
            return {'provider': provider, 'id': name, 'in_rotation': active,
                    'weekly': {'remaining': weekly, 'reset_at': None},
                    'session': {'remaining': session, 'reset_at': None}}
        rows = [row('low', 'openai-codex', 90, 10), row('unrelated', 'anthropic', 80, 75),
                row('parked', 'openai-codex', 70, 90, False), row('ready', 'openai-codex', 60, 15)]
        self.assertEqual([r['id'] for r in pool.rank_accounts(rows, 100)],
                         ['ready', 'unrelated', 'parked', 'low'])

    def test_cold_refresh_reorders_after_hook_returns(self):
        import threading
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import _identity_id_for, remember_account_usage
        from agent.credential_pool import PooledCredential
        provider = 'openai-codex'
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: [agent-model]\n', encoding='utf-8')
        plugin_dir = self.home / 'plugins' / 'agent-model'
        plugin_dir.mkdir(parents=True)
        shutil.copy(PATH.parents[1] / 'plugin.yaml', plugin_dir)
        entries = [PooledCredential(provider, key, key, 'oauth', i, 'manual', 'fixture-' + key)
                   for i, key in enumerate(('slow', 'fast'))]
        auth.write_credential_pool(provider, [e.to_dict() for e in entries])
        release = threading.Event()
        applied = threading.Event()
        def record(name, rows, **kwargs):
            result = save(name, rows, **kwargs)
            applied.set()
            return result
        def refresh():
            release.wait(5)
            now = datetime.now(timezone.utc)
            for entry, hours in zip(entries, (50, 2)):
                snap = AccountUsageSnapshot(provider, 'test', now, windows=(
                    AccountUsageWindow('Weekly', 50, now + timedelta(hours=hours)),))
                remember_account_usage(provider, snap, identity_id=_identity_id_for(provider, entry))
        worker = threading.Thread(target=refresh)
        worker.start()
        save = auth.write_credential_pool
        with patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[worker]), \
                patch.object(auth, 'write_credential_pool', side_effect=record):
            try:
                self.api.account_pool.prioritize_shared('requested')
                self.assertFalse(applied.is_set())
            finally:
                release.set()
                worker.join(3)
            self.assertTrue(applied.wait(3), 'rank the completed refresh without needing a second message')
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['fast', 'slow'])

    def test_inventory_requires_live_account_windows_even_with_a_running_bot(self):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        provider = 'openai-codex'
        auth.write_credential_pool(provider, [{'id': 'seat', 'auth_type': 'oauth', 'access_token': 'fixture-key'}])
        now = datetime.now(timezone.utc)
        live = [dict(id='seat', name='worker', model='test', inferred=False, provider=provider)]
        weekly = AccountUsageWindow('Weekly', 40, now + timedelta(hours=2))
        def snapshot(*windows, age=0):
            return AccountUsageSnapshot(provider, 'test', now - timedelta(hours=age), windows=windows)
        def row(snap, bots=live):
            with (patch('agent.account_usage_cache.cached_account_usage', return_value=snap),
                  patch.object(self.api.account_pool, '_refresh_inventory')):
                return self.api.account_pool.inventory(self.home, bots, None)['accounts'][0]
        for snap in (None, snapshot(), snapshot(weekly, age=1),
                     snapshot(AccountUsageWindow('Weekly', 40, now - timedelta(hours=1))),
                     snapshot(AccountUsageWindow('Model', 15, None, scope='model'))):
            account = row(snap)
            self.assertEqual(account['status'], 'Unknown')
            self.assertTrue(account['health_detail'])
            self.assertFalse(account['in_rotation'])
            self.assertTrue(account['bots'])
        self.assertEqual(row(snapshot(weekly))['status'], 'Active')
        self.assertEqual(row(snapshot(weekly), [])['status'], 'Available')
        self.assertTrue(row(snapshot(weekly))['in_rotation'])
        self.assertEqual(row(snapshot(AccountUsageWindow('Session', 100, None)))['status'], 'Rate-Limited')

    def test_recovered_rate_limit_marker_does_not_mask_verified_quota_or_new_failure(self):
        from agent.credential_pool import PooledCredential
        pool = self.api.account_pool
        row = PooledCredential.from_dict('openai-codex', dict(id='recovered', auth_type='oauth',
            access_token='fixture', last_status='ok', failure_reason='rate_limit'))
        def check(measured, failure=None):
            return pool._account_health(row, False, None, time.time(), False, measured, [], failure)[0]
        self.assertEqual(check(True), 'Available')
        self.assertEqual(check(False), 'Unknown')
        self.assertEqual(check(False, pool._SIGN_IN), 'Sign-in required')

    def test_manual_resets_show_only_usable_credits_and_nearest_expiry(self):
        pool = self.api.account_pool
        from datetime import datetime, timezone
        now = 1800000000
        def credit(key, seconds, **fields):
            expiry = datetime.fromtimestamp(now + seconds, timezone.utc).isoformat()
            return dict({'id': key, 'status': 'available', 'expires_at': expiry,
                         'is_supported_by_plan': True}, **fields)
        credits = [credit('a', 300), credit('b', 120), credit('c', 0),
                   credit('d', 10, status='redeemed'), credit('e', 20, is_supported_by_plan=False),
                   credit('f', 5, expires_at='bad'), credit('b', 120)]
        parse = pool._reset_expiries
        self.assertEqual(parse({'available_count': 2, 'credits': credits}, now), (now + 120, now + 300))
        for data in (None, {}, {'credits': []}, {'available_count': 0, 'credits': credits},
                     {'available_count': 1, 'credits': [None, credit('z', -30)]}):
            self.assertEqual(parse(data, now), ())

    def test_manual_reset_inventory_is_read_only_scoped_cached_and_optional(self):
        import httpx
        import threading
        from datetime import datetime, timezone
        start = threading.Thread.start
        pool = self.api.account_pool
        provider = 'openai-codex'
        def login(name, **kw):
            return dict(id=name, auth_type='oauth', access_token='SECRET-' + name, **kw)
        auth.write_credential_pool(provider, [login('yes'), login('none'), login('denied'),
            login('custom', base_url='https://example.invalid'), login('dead', last_status='dead')])
        before = auth.read_credential_pool(provider)
        now = int(time.time())
        def credit(seconds):
            return {'status': 'available', 'id': 'PRIVATE' + str(seconds),
                    'expires_at': datetime.fromtimestamp(now + seconds, timezone.utc).isoformat()}
        def fetch(url, *, headers, **opts):
            name = headers['ChatGPT-Account-ID']
            if name == 'denied':
                return httpx.Response(403)
            items = [credit(900), credit(30)] if name == 'yes' else []
            return httpx.Response(200, json={'available_count': len(items), 'credits': items})
        def read():
            response = self.client.get('/account-pool')
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('SECRET-', response.text)
            self.assertNotIn('PRIVATE', response.text)
            return {r['id']: r for r in response.json()['accounts'] if r['provider'] == provider}
        with (patch.object(pool, '_refresh_inventory'),
              patch.object(threading.Thread, 'start', lambda th: th.run() if th.name == 'agent-model-resets' else start(th)),
              patch('agent.codex_headers.codex_account_headers', side_effect=lambda t: {'ChatGPT-Account-ID': t[7:]}),
              patch('httpx.get', side_effect=fetch) as get):
            initial = read()
            rows = read()
            self.assertEqual(rows['yes'].get('manual_resets'), {'count': 2, 'expires_at': now + 30})
            for key in ('none', 'denied', 'custom', 'dead'):
                self.assertIsNone(rows[key].get('manual_resets'))
                self.assertEqual(rows[key]['status'], initial[key]['status'])
            with patch.object(time, 'time', return_value=now + 31):
                self.assertEqual(read()['yes']['manual_resets'], {'count': 1, 'expires_at': now + 900})
            self.assertEqual(get.call_count, 3)
            for call in get.call_args_list:
                self.assertEqual(call.args[0], 'https://chatgpt.com/backend-api/wham/rate-limit-reset-credits')
                self.assertFalse(call.kwargs['follow_redirects'])
                headers = call.kwargs['headers']
                self.assertEqual(headers['Authorization'], 'Bearer SECRET-' + headers['ChatGPT-Account-ID'])
        self.assertEqual(auth.read_credential_pool(provider), before)

    def test_confirmed_weekly_reset_is_pinned_and_read_back(self):
        import httpx
        import threading
        from datetime import datetime, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from uuid import UUID
        provider, pool = 'openai-codex', self.api.account_pool
        auth.write_credential_pool(provider, [dict(id=k, auth_type='oauth', access_token='fixture-' + k,
            source='manual:loopback_pkce', last_status='ok') for k in ('one', 'two')])
        before = auth.read_credential_pool(provider)
        now = int(time.time())
        def credit(key, seconds):
            return dict(id=key, expires_at=datetime.fromtimestamp(now + seconds, timezone.utc).isoformat(),
                        status='available', reset_type='codex_rate_limits', is_supported_by_plan=True)
        credits = [credit('PRIVATE-later', 900), credit('PRIVATE-first', 600)]
        def inventory(*a, **kw):
            return httpx.Response(200, json={'available_count': len(credits), 'credits': credits})
        def usage(used, deadline=now + 5000):
            return AccountUsageSnapshot(provider, 'test', datetime.now(timezone.utc), windows=(
                AccountUsageWindow('Weekly', used, datetime.fromtimestamp(deadline, timezone.utc)),),
                raw={'rate_limit': {'secondary_window': {'limit_window_seconds': 604800,
                     'used_percent': used, 'reset_at': deadline}}})
        start = threading.Thread.start
        def request(**kw):
            return self.client.post('/account-pool/reset', json={**body, **kw})
        with (patch.object(pool, '_refresh_inventory'),
              patch.object(threading.Thread, 'start', lambda th: th.run() if th.name == 'agent-model-resets' else start(th)),
              patch('agent.codex_headers.codex_account_headers', side_effect=lambda t: {'ChatGPT-Account-ID': t[8:]}),
              patch('agent.account_usage_cache.cached_account_usage', return_value=usage(75)),
              patch('agent.account_usage.fetch_account_usage', return_value=usage(75)) as fetch,
              patch('hermes_cli.auth.clear_codex_pool_quota_cooldowns') as clear,
              patch('httpx.get', side_effect=inventory) as get, patch('httpx.post') as post):
            self.client.get('/account-pool')
            view = self.client.get('/account-pool')
            self.assertNotIn('PRIVATE', view.text)
            row = next(a for a in view.json()['accounts'] if a['id'] == 'one')
            self.assertTrue(row.get('reset_offer'))
            body = dict(provider=provider, id='one', offer=row['reset_offer'], confirm=True)
            self.assertEqual(request(confirm=False).status_code, 400)
            self.assertEqual(request(provider='anthropic').status_code, 400)
            with patch.object(pool, 'management_block', return_value='Switch to default profile.'):
                self.assertEqual(request().status_code, 409)
            self.assertEqual(request(id='two').status_code, 409)
            old = credits.pop()
            self.assertEqual(request().status_code, 409)
            credits.append(old)
            # Recheck immediately before the POST, not only at the start.
            with patch.object(pool, '_reset_request', wraps=pool._reset_request) as reread:
                clock = [now]
                original = reread._mock_wraps
                def slow_read(key):
                    if reread.call_count == 2:
                        clock[0] = now + 600
                    return original(key)
                reread.side_effect = slow_read
                with patch.object(time, 'time', side_effect=lambda: clock[0]):
                    self.assertEqual(request().status_code, 409)
                    post.assert_not_called()
            fetch.return_value = usage(10, now + 604800)
            self.assertEqual(request().status_code, 409, 'do not spend an old confirmation in a different week')
            fetch.return_value = usage(0)
            self.assertEqual(request().status_code, 409)
            post.assert_not_called()
            fetch.side_effect = [usage(75), usage(0)]
            def consume(*args, **opts):
                credits.pop()
                return httpx.Response(200, json={'code': 'reset'})
            post.side_effect = consume
            res = request()
            self.assertEqual(res.status_code, 200, res.text)
            self.assertTrue(res.json()['verified'])
            self.assertNotIn('PRIVATE', res.text)
            self.assertEqual(post.call_args.args[0], 'https://chatgpt.com/backend-api/wham/rate-limit-reset-credits/consume')
            opts = post.call_args.kwargs
            self.assertEqual(opts['headers']['ChatGPT-Account-ID'], 'one')
            self.assertFalse(opts['follow_redirects'])
            self.assertEqual(opts['json']['credit_id'], 'PRIVATE-first')
            self.assertEqual(UUID(opts['json']['redeem_request_id']).version, 4)
            self.assertEqual(fetch.call_args.kwargs['api_key'], 'fixture-one')
            self.assertTrue(fetch.call_args.kwargs['read_only'])
            clear.assert_called_once_with('fixture-one')
            fetch.side_effect = None
            fetch.return_value = usage(50)
            self.assertEqual(request().status_code, 409)
            post.assert_called_once()
            fresh = next(a for a in self.client.get('/account-pool').json()['accounts'] if a['id'] == 'one')
            self.assertEqual(fresh['manual_resets']['count'], 1)
            post.side_effect = TimeoutError('PRIVATE')
            res = request(offer=fresh['reset_offer'])
            self.assertEqual(res.status_code, 409)
            self.assertNotIn('PRIVATE', res.text)
            self.assertIn('unknown', res.text)
            self.assertIn('already submitted', request(offer=fresh['reset_offer']).text)
            self.assertEqual(post.call_count, 2)
            post.side_effect = None
            post.return_value = httpx.Response(200, json={'code': 'already_redeemed'})
            credits[:] = [credit('PRIVATE-already', 900)]
            pool._reset_cache.clear()
            self.client.get('/account-pool')
            fresh = next(a for a in self.client.get('/account-pool').json()['accounts'] if a['id'] == 'one')
            self.assertFalse(request(offer=fresh['reset_offer']).json()['verified'])
            clear.assert_called_once_with('fixture-one')
            self.assertEqual(auth.read_credential_pool(provider), before)

    def test_reset_native_clear_retains_billing_but_recovers_only_measured_codex(self):
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.credential_pool import PooledCredential
        from datetime import datetime, timezone
        provider, pool = 'openai-codex', self.api.account_pool
        auth.write_credential_pool(provider, [dict(id='cleared', auth_type='oauth', access_token='fixture-clear',
            source='manual:loopback_pkce', last_status='exhausted', last_error_code=429,
            failure_reason='billing', cooldown_kind='window', last_error_reset_at=time.time() + 60)])
        self.assertEqual(auth.clear_codex_pool_quota_cooldowns('fixture-clear'), 1)
        raw = auth.read_credential_pool(provider)[0]
        self.assertEqual(raw.get('failure_reason'), 'billing')
        entry = PooledCredential.from_dict(provider, raw)
        snap = AccountUsageSnapshot(provider, 'test', datetime.now(timezone.utc), windows=(
            AccountUsageWindow('Weekly', 15, None),))
        with patch('agent.account_usage_cache.cached_account_usage', return_value=snap):
            self.assertTrue(pool._backup_for_delete(entry, time.time(), set()))
            other = PooledCredential.from_dict('anthropic', dict(raw, last_status='ok'))
            self.assertFalse(pool._backup_for_delete(other, time.time(), set()))
        with patch('agent.account_usage_cache.cached_account_usage', return_value=None):
            self.assertFalse(pool._backup_for_delete(entry, time.time(), set()))

    def test_recovered_billing_marker_is_not_a_current_account_error(self):
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from datetime import datetime, timezone
        provider = 'openai-codex'
        pool = self.api.account_pool
        auth.write_credential_pool(provider, [dict(id='recovered', auth_type='oauth',
            access_token='fixture', last_status='ok', failure_reason='billing', cooldown_kind='window',
            model_cooldowns={'other': time.time() + 600}, model_cooldown_kinds={'other': 'entitlement'})])
        before = auth.read_credential_pool(provider)
        snap = AccountUsageSnapshot(provider, 'test', datetime.now(timezone.utc), windows=(
            AccountUsageWindow('Weekly', 15, None),))
        def view(snapshot, failure=None):
            with (patch('agent.account_usage_cache.cached_account_usage', return_value=snapshot),
                  patch.object(pool, '_refresh_inventory'), patch.object(pool, '_usage_failure', return_value=failure)):
                return next(r for r in self.client.get('/account-pool').json()['accounts'] if r['provider'] == provider)
        row = view(snap)
        self.assertEqual(row['status'], 'Available')
        self.assertTrue(row['in_rotation'])
        self.assertIsNone(row['health_detail'])
        self.assertEqual(view(None)['status'], 'Unknown')
        self.assertEqual(view(snap, pool._SIGN_IN)['status'], 'Sign-in required')
        self.assertEqual(view(snap, ('Rate-Limited', None))['status'], 'Rate-Limited')
        self.assertEqual(view(snap, pool._USAGE_ERROR)['health_detail'], pool._USAGE_ERROR[1])
        from agent.credential_pool import PooledCredential
        entry = PooledCredential.from_dict(provider, before[0])
        with patch('agent.account_usage_cache.cached_account_usage', return_value=None):
            self.assertFalse(pool._backup_for_delete(entry, time.time(), set()))
        self.assertEqual(auth.read_credential_pool(provider), before)

    def test_pool_faults_override_cached_headroom_without_disclosing_errors(self):
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from datetime import datetime, timezone
        provider = 'openai-codex'
        now = time.time()
        faults = {
            'revoked': ('Sign-in required', dict(last_status='dead')),
            'expired': ('Sign-in required', dict(last_error_code=401, last_status='exhausted')),
            'grant': ('Sign-in required', dict(last_error_reason='invalid_grant')),
            'blocked': ('Suspended', dict(last_status='dead', last_error_reason='account_deactivated')),
            'disabled': ('Suspended', dict(last_error_code=403, last_error_message='Your account has been suspended. PRIVATE')),
            'forbidden': ('Error', dict(last_error_code=403, last_status='exhausted')),
            'server': ('Error', dict(last_error_code=503, last_status='exhausted')),
            'payment': ('Error', dict(last_error_code=402, last_status='exhausted')),
            'ambiguous': ('Error', dict(failure_reason='billing')),
            'bad_code': ('Error', dict(last_error_code='PRIVATE')),
            'failed': ('Error', dict(last_error_reason='PRIVATE')),
            'inconsistent': ('Error', dict(last_status='ok', last_error_code=500)),
            'auth': ('Sign-in required', dict(failure_reason='auth')),
            'suspended': ('Suspended', dict(last_error_reason='suspended')),
            'limited': ('Rate-Limited', dict(last_error_code=429, last_status='exhausted')),
            'parked': ('Parked', dict(last_error_reason='parked')),
            'missing': ('Sign-in required', dict(access_token='')),
        }
        auth.write_credential_pool(provider, [dict({'id': key, 'auth_type': 'oauth', 'access_token': 'fixture-' + key,
            'last_error_message': 'PRIVATE', 'last_status_at': now}, **state) for key, (_, state) in faults.items()])
        before = auth.read_credential_pool(provider)
        snap = AccountUsageSnapshot(provider, 'test', datetime.now(timezone.utc), windows=(
            AccountUsageWindow('Weekly', 15, None),))
        with (patch('agent.account_usage_cache.cached_account_usage', return_value=snap),
              patch.object(self.api.account_pool, '_refresh_inventory')):
            res = self.client.get('/account-pool')
        self.assertEqual(res.status_code, 200)
        self.assertNotIn('PRIVATE', res.text)
        self.assertNotIn('fixture-', res.text)
        rows = {r['id']: r for r in res.json()['accounts'] if r['provider'] == provider}
        self.assertEqual({key: r['status'] for key, r in rows.items()}, {key: v[0] for key, v in faults.items()})
        self.assertFalse(any(r['in_rotation'] for r in rows.values()))
        self.assertIn('HTTP 503', rows['server']['health_detail'])
        self.assertIn('HTTP 500', rows['inconsistent']['health_detail'])
        self.assertIn('HTTP 402', rows['payment']['health_detail'])
        self.assertIn('quota', rows['ambiguous']['health_detail'])
        self.assertIn('cause unknown', rows['failed']['health_detail'])
        self.assertEqual(auth.read_credential_pool(provider), before)

    def test_read_only_usage_failures_are_scoped_sanitized_throttled_and_recoverable(self):
        import httpx
        import json
        import threading
        from agent import account_usage_cache as cache
        provider = 'openai-codex'
        ids = ['expired', 'disabled', 'denied', 'offline', 'throttled', 'valid']
        auth.write_credential_pool(provider, [
            dict(id=k, source='manual', auth_type='oauth', base_url='https://chatgpt.com/backend-api/codex',
                 access_token='fixture-' + k) for k in ids] + [
            dict(id='custom', auth_type='oauth', access_token='fixture-private', base_url='https://custom.example'),
            dict(id='dead', auth_type='oauth', access_token='fixture-dead', last_status='dead')])
        before = auth.read_credential_pool(provider)
        def error(status, code):
            req = httpx.Request('GET', 'https://example.test/PRIVATE')
            response = httpx.Response(status, request=req, json={'error': {'code': code, 'message': 'PRIVATE'}})
            return httpx.HTTPStatusError('PRIVATE', request=req, response=response)
        good = {'rate_limit': {'primary_window': {'used_percent': 12}}}
        results = [error(401, 'invalid_token'), error(403, 'account_suspended'), error(403, 'forbidden'),
                   httpx.ReadTimeout('PRIVATE'), error(429, 'throttled'), good]
        pool = self.api.account_pool
        def read():
            accounts = pool.inventory(self.home, [], None)['accounts']
            self.assertNotIn('PRIVATE', json.dumps(accounts))
            self.assertNotIn('fixture-', json.dumps(accounts))
            return {r['id']: r for r in accounts if r['provider'] == provider}
        with (patch.object(pool.ClaudeLogins, 'detached', return_value=None),
              patch.object(threading.Thread, 'start', lambda thread: thread.run()),
              patch('agent.account_usage._get_json', side_effect=results) as fetch,
              patch('agent.account_usage.resolve_codex_runtime_credentials') as resolve,
              patch.dict(cache._last_try, clear=True)):
            read()
            rows = read()
            self.assertEqual(fetch.call_count, len(ids))
            resolve.assert_not_called()
            self.assertEqual([rows[k]['status'] for k in ids],
                             ['Sign-in required', 'Suspended', 'Error', 'Error', 'Unknown', 'Available'])
            self.assertIn('throttled', rows['throttled']['health_detail'])
            self.assertEqual([k for k, r in rows.items() if r['in_rotation']], ['valid'])
            self.assertEqual(rows['custom']['status'], 'Unknown')
            cache._last_try.clear()
            fetch.side_effect = None
            fetch.return_value = good
            read()
            recovered = read()
            self.assertEqual(recovered['expired']['status'], 'Available')
            self.assertEqual(recovered['throttled']['status'], 'Unknown')
            self.assertEqual(fetch.call_count, 2 * len(ids) - 1)  # Honor native Retry-After.
        self.assertEqual(auth.read_credential_pool(provider), before)

    def test_codex_limit_keeps_current_quota_windows_visible(self):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        provider = 'openai-codex'
        auth.write_credential_pool(provider, [dict(id='seat', auth_type='oauth', access_token='fixture-key')])
        now = datetime.now(timezone.utc)
        session_reset = now + timedelta(hours=2)
        week_reset = now + timedelta(days=3)
        limit = {'allowed': False, 'limit_reached': True}
        for session_used, week_used in [(100, 38), (20, 100), (None, 100)]:
            windows = [AccountUsageWindow('Weekly', week_used, week_reset)]
            if session_used is not None:
                windows.append(AccountUsageWindow('Session', session_used, session_reset))
            snap = AccountUsageSnapshot(provider, 'test', now, windows=tuple(windows), raw={'rate_limit': limit})
            with (self.subTest(session_used=session_used, week_used=week_used),
                  patch.object(self.api.account_pool, '_refresh_inventory'),
                  patch('agent.account_usage_cache.cached_account_usage', return_value=snap)):
                row = self.client.get('/account-pool').json()['accounts'][0]
                self.assertEqual(row['status'], 'Rate-Limited')
                self.assertFalse(row['in_rotation'])
                self.assertEqual(row['session'], None if session_used is None else
                                 {'remaining': 100 - session_used, 'reset_at': session_reset.timestamp()})
                self.assertEqual(row['weekly'], {'remaining': 100 - week_used, 'reset_at': week_reset.timestamp()})
                self.assertEqual(row['usage_at'], now.timestamp())

    def test_current_usage_denials_are_not_headroom_or_a_change_to_native_policy(self):
        from datetime import datetime, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.credential_pool import PooledCredential
        provider = 'openai-codex'
        entry = PooledCredential(provider, 'only', 'Only', 'oauth', 0, 'manual', 'fixture-key')
        auth.write_credential_pool(provider, [entry.to_dict()])
        pool = self.api.account_pool
        cases: list[tuple[dict, str]] = [({'unavailable_reason': 'PRIVATE'}, 'Error'),
                 ({'raw': {'rate_limit': {'allowed': False, 'limit_reached': True}}}, 'Rate-Limited'),
                 ({'raw': {'rate_limit': {'allowed': False}}}, 'Error'),
                 ({'raw': {'error': {'code': 'account_deactivated', 'message': 'PRIVATE'}}}, 'Suspended')]
        for fields, status in cases:
            snap = AccountUsageSnapshot(provider, 'test', datetime.now(timezone.utc), windows=(
                AccountUsageWindow('Session', 10, None),), **fields)
            with (self.subTest(status=status), patch.object(pool, '_refresh_inventory'),
                  patch('agent.account_usage_cache.cached_account_usage', return_value=snap)):
                res = self.client.get('/account-pool')
                self.assertNotIn('PRIVATE', res.text)
                row = res.json()['accounts'][0]
                self.assertEqual(row['status'], status)
                self.assertFalse(row['in_rotation'])
                if status != 'Rate-Limited':
                    self.assertIsNone(row['session'])
                    self.assertIsNone(row['usage_at'])
                self.assertTrue(pool._usable(entry, time.time(), set()))
                self.assertEqual(pool.rank_available([entry], 'model'), [entry])

    def test_inventory_falls_back_to_native_refresh_without_diagnostic_hooks(self):
        from agent import account_usage_cache as cache
        provider = 'openai-codex'
        auth.write_credential_pool(provider, [dict(id='seat', auth_type='oauth', access_token='fixture-key')])
        with (patch.object(cache, '_refresh_claimed', None),
              patch.object(cache, 'refresh_account_usage_entries_async') as native,
              patch.object(self.api.account_pool.ClaudeLogins, 'detached', return_value=None)):
            row = self.api.account_pool.inventory(self.home, [], None)['accounts'][0]
        self.assertEqual(row['status'], 'Unknown')
        native.assert_called_once()

    def test_unmeasured_account_config_uses_native_priority_not_alphabetical_id(self):
        provider = 'test-provider'
        auth.write_credential_pool(provider, [
            {'id': key, 'label': key, 'source': 'manual', 'priority': i, 'access_token': 'fixture-' + key}
            for key, i in [('alpha', 1), ('zulu', 0)]])
        rows = self.client.get('/account-pool').json()['accounts']
        self.assertEqual([r['id'] for r in rows if r['provider'] == provider], ['zulu', 'alpha'])

    def test_pending_refresh_stops_when_agent_model_is_disabled(self):
        pool = self.api.account_pool
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: []\n', encoding='utf-8')
        with patch.object(pool, '_prioritize_provider') as update:
            pool._after_refresh([], self.home, 'openai-codex')
        update.assert_not_called()

    def test_warm_refresh_wins_over_stale_foreground_order(self):
        import threading
        from agent.credential_pool import PooledCredential
        pool = self.api.account_pool
        provider = 'openai-codex'
        self.home.joinpath('config.yaml').write_text('plugins:\n  enabled: [agent-model]\n', encoding='utf-8')
        plugin_dir = self.home / 'plugins' / 'agent-model'
        plugin_dir.mkdir(parents=True)
        shutil.copy(PATH.parents[1] / 'plugin.yaml', plugin_dir)
        entries = [PooledCredential(provider, key, key, 'oauth', i, 'manual', 'fixture-' + key)
                   for i, key in enumerate(('fresh', 'stale'))]
        auth.write_credential_pool(provider, [e.to_dict() for e in entries])
        release, finished = threading.Event(), threading.Event()
        worker = threading.Thread(target=release.wait, args=(5,))
        worker.start()
        def reading(entry, now, requests, **kwargs):
            requests.append({})
            # Complete the refresh just as the foreground finishes its stale ranking.
            preferred = 'fresh' if release.is_set() else 'stale'
            if entry.id == 'stale' and len(requests) == 1 and not release.is_set():
                release.set()
                finished.wait(0.5)
            return {'remaining': 90 if entry.id == preferred else 30, 'reset_at': None}, None, now, False
        callback = pool._after_refresh
        def completed(*args):
            try:
                callback(*args)
            finally:
                finished.set()
        with patch.object(pool, '_quota_for_entry', side_effect=reading), \
                patch.object(pool, '_after_refresh', side_effect=completed), \
                patch('agent.account_usage_cache.refresh_account_usage_entries_async', return_value=[worker]):
            pool.prioritize_shared('requested')
            self.assertTrue(finished.wait(3))
        self.assertEqual([r['id'] for r in auth.read_credential_pool(provider)], ['fresh', 'stale'])

    def test_new_conversation_session_reserve(self):
        from types import SimpleNamespace
        pool = self.api.account_pool
        def choose(left, other, exhausted=False):
            entries = [SimpleNamespace(id=id_, provider='anthropic') for id_ in ('fast', 'slow')]
            def snapshot(entry, *args, **kwargs):
                fast = entry.id == 'fast'
                remaining = left if fast else other
                session = None if remaining is None else {'remaining': remaining, 'reset_at': None}
                return {'remaining': 90 if fast else 30, 'reset_at': None}, session, 1, exhausted and not fast
            with patch.object(pool, '_quota_for_entry', side_effect=snapshot):
                return [e.id for e in pool.rank_available(entries, 'claude-sonnet-5')]
        self.assertEqual(choose(14.99, 60), ['slow', 'fast'])
        self.assertEqual(choose(4, 9), ['slow', 'fast'])
        self.assertEqual(choose(15, 70), ['fast', 'slow'])
        self.assertEqual(choose(9, 9), ['fast', 'slow'])
        self.assertEqual(choose(8, None), ['fast', 'slow'])
        self.assertEqual(choose(3, 60, exhausted=True), ['fast', 'slow'])

    def test_account_alias_is_display_only_and_resets_by_exact_id(self):
        for provider in ('openrouter', 'test-provider'):
            auth.write_credential_pool(provider, [
                {'id': name, 'label': 'Original', 'source': 'manual', 'access_token': 'fixture-' + name}
                for name in ('a', 'b')])
        old = auth.read_credential_pool('openrouter')
        path = '/account-pool/alias'
        body = {'id': 'a', 'provider': 'openrouter', 'alias': '  Studio  '}
        for bad in (None, 12, 'test\nname', 'x' * 65):
            self.assertEqual(self.client.post(path, json={**body, 'alias': bad}).status_code, 400)
        self.assertEqual(self.client.post(path, json={**body, 'id': '1'}).status_code, 404)
        self.assertEqual(self.client.post(path, json=body).status_code, 200)
        def rows():
            return {(r['provider'], r['id']): (r['label'], r.get('alias'))
                    for r in self.client.get('/account-pool').json()['accounts']}
        result = rows()
        self.assertEqual(result['openrouter', 'a'], ('Original', 'Studio'))
        self.assertEqual(result['openrouter', 'b'], ('Original', None))
        self.assertEqual(result['test-provider', 'a'], ('Original', None))
        self.assertEqual(self.client.post(path, json={**body, 'alias': ''}).status_code, 200)
        self.assertEqual(rows()['openrouter', 'a'], ('Original', None))
        self.assertEqual(old, auth.read_credential_pool('openrouter'))

    def test_account_tokens_roll_by_tracker_label_not_alias_or_profile(self):
        import json
        now = 1900000800
        label = 'work@example.test'
        self.home.joinpath('account-pool.json').write_text('{"mask_emails": true}', encoding='utf-8')
        for provider in ('openrouter', 'other'):
            auth.write_credential_pool(provider, [
                {'id': id_, 'label': name, 'source': 'manual', 'access_token': 'fixture-' + id_}
                for id_, name in [('a', label), ('b', 'Studio'), ('c', 'Duplicate'), ('d', 'Duplicate')]])
        self.client.post('/account-pool/alias', json={'provider': 'openrouter', 'id': 'a', 'alias': 'Studio'})
        path = self.home / 'account-pool-tokens.json'
        def inventory():
            with patch.object(self.api.account_pool.time, 'time', return_value=now):
                res = self.client.get('/account-pool')
            self.assertEqual(res.status_code, 200, res.text)
            self.assertNotIn(label, res.text)
            return {(r['provider'], r['id']): r.get('tokens') for r in res.json()['accounts']}
        self.assertIsNone(inventory()['openrouter', 'a'])
        recent = {str(now - 900): [80000, 4000, 9000, 300, 2], str(now - 86400): [100, 10],
                  str(now - 86400 * 7): [500, 100], str(now - 86400 * 8): [800, 900],
                  str(now + 900): [5000, 1000], 'bad': [0, 10], str(now): [None, 9]}
        data = {'version': 2, 'bucket': 900, 'counts': {
            'openrouter': {label: {'default': {'m1': recent, 'm2': {str(now): [10, 20]}},
                                   'alpha': {'m1': {str(now): [60, 10]}}},
                           'Studio': {'alpha': {'m1': {str(now - 172800): [11, 2]}}},
                           'Duplicate': {'alpha': {'m1': {str(now): [13, 9]}}}},
            'other': {label: {'default': {'m1': {str(now): [20, 1]}}}}},
            'buckets': {'openrouter': {label: {str(now - 172800): [200, 1]}}},
            'sessions': {'openrouter': {'default': {'sid': {'m1': recent}}}}}
        path.write_text(json.dumps(data), encoding='utf-8')
        rows = inventory()
        self.assertEqual(rows['openrouter', 'a'], {'last_24_hours': 84210, 'last_7_days': 85011})
        self.assertEqual(rows['openrouter', 'b'], {'last_24_hours': 0, 'last_7_days': 13})
        self.assertIsNone(rows['openrouter', 'c'])
        self.assertIsNone(rows['openrouter', 'd'])
        self.assertEqual(rows['other', 'a'], {'last_24_hours': 21, 'last_7_days': 21})
        path.write_text('{bad', encoding='utf-8')
        self.assertIsNone(inventory()['openrouter', 'a'])

    def test_live_assignments_without_tracker_and_after_compression(self):
        import json
        now = time.time()
        profile = self.home / 'profiles' / 'worker'
        profile.mkdir(parents=True)
        (profile / 'config.yaml').write_text('{}', encoding='utf-8')
        def save_pool(ids):
            auth.write_credential_pool('openrouter', [
                {'id': ident, 'label': 'same', 'source': 'manual', 'access_token': 'fixture-' + ident}
                for ident in ids])
        save_pool(['single'])
        with closing(sqlite3.connect(profile / 'state.db')) as db, db:
            db.executescript("""
                CREATE TABLE session_turn_leases(conversation_id TEXT, expires_at REAL);
                CREATE TABLE sessions(id TEXT, parent_session_id TEXT, end_reason TEXT, billing_provider TEXT,
                                      model TEXT, started_at REAL, last_activity_at REAL);
                CREATE TABLE session_model_usage(session_id TEXT, billing_provider TEXT, model TEXT,
                                                 task TEXT, last_seen REAL);
                INSERT INTO sessions VALUES ('root', NULL, 'compression', 'old', 'old-model', 1, 1),
                    ('child', 'root', NULL, 'old', 'old-model', 2, 2),
                    ('fork', 'child', NULL, 'other', 'not-live', 3, 3),
                    ('second', NULL, NULL, 'openrouter', 'other-model', 4, 4);
                INSERT INTO session_model_usage VALUES ('child', 'openrouter', 'live-model', '', 5),
                    ('child', 'openrouter', 'ignore-aux', 'summary', 6);
            """)
            db.executemany('INSERT INTO session_turn_leases VALUES (?, ?)', [('root', now+60), ('second', now+60)])
        def active():
            result = self.client.get('/activity').json()
            self.assertEqual(result['current']['worker']['model'], 'live-model')
            return {a['model']: a for a in result['assignments']}
        def inventory():
            return {a['id']: a for a in self.client.get('/account-pool').json()['accounts']}
        self.assertEqual(set(active()), {'live-model', 'other-model'})
        self.assertEqual(active()['live-model']['id'], 'single')
        self.assertTrue(active()['live-model']['inferred'])
        self.assertEqual(inventory()['single']['status'], 'Unknown')
        self.assertEqual([b['model'] for b in inventory()['single']['bots']], ['live-model', 'other-model'])
        save_pool(['single', 'another'])
        self.assertIsNone(active()['live-model']['id'])
        self.assertEqual(active()['live-model'].get('unconfirmed_reason'), 'tracker_off')
        self.assertFalse(any(a['bots'] for a in inventory().values()))
        def record(sid, ident, ts):
            return dict(session_id=sid, account_id=ident, profile='worker', provider='openrouter',
                        last_seen=ts, model='before-switch')
        (self.home / 'account-pool-sessions.json').write_text(json.dumps({'sessions': {
            'a': record('root', 'single', now-30), 'b': record('child', 'another', now-5),
            'c': record('fork', 'single', now), 'd': record('second', 'single', now-3600)}}), encoding='utf-8')
        self.assertEqual(active()['live-model']['id'], 'another')
        self.assertIsNone(active()['other-model']['id'])
        self.assertEqual(inventory()['another']['bots'], [{'name': 'worker', 'model': 'live-model'}])
        self.assertEqual(inventory()['single']['bots'], [])
        with closing(sqlite3.connect(profile / 'state.db')) as db, db:
            db.execute('DELETE FROM session_turn_leases')
        self.assertEqual(self.client.get('/activity').json()['running'], [])
        self.assertFalse(any(a['bots'] for a in inventory().values()))

    def test_claude_borrowed_usage_and_rotation(self):
        from datetime import datetime, timedelta, timezone
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from agent.account_usage_cache import remember_account_usage, _identity_id_for
        from agent.credential_pool import PooledCredential
        from agent.credential_persistence import fingerprint_secret_value
        from hermes_constants import get_hermes_home
        worker = self.home / 'profiles' / 'worker'
        worker.mkdir(parents=True)
        (worker / 'config.yaml').write_text('model: {provider: anthropic}', encoding='utf-8')
        entry = PooledCredential('anthropic', 'seat', 'Seat', 'oauth', 0, 'claude_code', 'synthetic-claude')
        auth.write_credential_pool('anthropic', [{'id': 'seat', 'label': 'Seat', 'auth_type': 'oauth',
            'source': 'claude_code', 'secret_fingerprint': fingerprint_secret_value(entry.access_token)}])
        now = datetime.now(timezone.utc)
        windows = (AccountUsageWindow('Current week', 21, now + timedelta(days=3)),
                   AccountUsageWindow('Current session', 35, now + timedelta(hours=2)))
        remember_account_usage('anthropic', AccountUsageSnapshot('anthropic', 'test', now, windows=windows),
                               identity_id=_identity_id_for('anthropic', entry))
        def snapshot():
            return [entry] if Path(get_hermes_home()).resolve() == worker.resolve() else []
        previous = auth.read_credential_pool('anthropic')
        with (patch('agent.allowance.anthropic.anthropic_usage_rows', side_effect=snapshot),
              patch.object(self.api.account_pool, '_refresh_inventory') as refresh):
            res = self.client.get('/account-pool')
            self.assertNotIn('synthetic-claude', res.text)
            row = res.json()['accounts'][0]
            self.assertTrue(row['weekly'])
            self.assertEqual((row['weekly']['remaining'], row['session']['remaining']), (79, 65))
            self.assertTrue(row['in_rotation'])
            self.assertEqual(len(refresh.call_args.args[0]), 1)
            refresh.reset_mock()
            entry.access_token = 'different-grant'
            row = self.client.get('/account-pool').json()['accounts'][0]
            self.assertIsNone(row['session'])
            self.assertFalse(row['in_rotation'])
            refresh.assert_not_called()
        self.assertEqual(auth.read_credential_pool('anthropic'), previous)

    def test_native_claude_fallback_requires_a_matching_visible_login(self):
        import json
        from agent.credential_pool import PooledCredential
        from hermes_constants import get_hermes_home
        worker = self.home / 'profiles' / 'worker'
        worker.mkdir(parents=True)
        (worker / 'config.yaml').write_text('model: {provider: openai-codex}', encoding='utf-8')
        with closing(sqlite3.connect(worker / 'state.db')) as db, db:
            db.executescript("""
                CREATE TABLE session_turn_leases(conversation_id TEXT, expires_at REAL);
                CREATE TABLE sessions(id TEXT, parent_session_id TEXT, end_reason TEXT, billing_provider TEXT,
                                      model TEXT, started_at REAL, last_activity_at REAL, model_config TEXT);
                CREATE TABLE session_model_usage(session_id TEXT, billing_provider TEXT, model TEXT,
                                                 task TEXT, last_seen REAL);
            """)
            for sid, host in [('live', 'api.anthropic.com'), ('custom', 'custom.example'), ('idle', 'api.anthropic.com')]:
                cfg = {'_context_route': {'provider': 'anthropic', 'model': sid, 'base_url': 'https://' + host}}
                db.execute("INSERT INTO sessions VALUES (?, NULL, NULL, 'anthropic', ?, 1, 1, ?)",
                           (sid, sid, json.dumps(cfg)))
                db.execute('INSERT INTO session_turn_leases VALUES (?, ?)', (sid, time.time()+60))
                if sid != 'idle':
                    db.execute("INSERT INTO session_model_usage VALUES (?, 'anthropic', ?, '', 2)", (sid, sid))
        entry = PooledCredential('anthropic', 'borrowed', 'Claude Code', 'oauth', 0, 'claude_code', 'fixture-login')
        def rows():
            return [entry] if Path(get_hermes_home()) == self.home else []
        def assignments():
            res = self.client.get('/activity')
            self.assertNotIn('fixture-login', res.text)
            self.assertNotIn('https://', res.text)
            self.assertEqual(set(res.json()['current']['worker']), {'provider', 'model'})
            return {a['model']: a for a in res.json()['assignments']}
        with (patch('agent.allowance.anthropic.anthropic_usage_rows', side_effect=rows),
              patch('agent.allowance.anthropic.anthropic_usage_token', return_value='fixture-login') as preview,
              patch('agent.credential_sources.adopt_claude_code_login_enabled', return_value=True) as adopt,
              patch('hermes_cli.auth.is_source_suppressed', return_value=False) as suppressed,
              patch.object(self.api.account_pool, '_refresh_inventory')):
            live = assignments()
            self.assertEqual(live['live']['id'], 'claude-code-borrowed')
            self.assertTrue(live['live']['inferred'])
            self.assertIsNone(live['custom']['id'])
            self.assertIsNone(live['idle']['id'])
            preview.assert_called_once_with([], refresh=False)
            # Account Pool may have recorded the previous provider just before fallback.
            (self.home / 'account-pool-sessions.json').write_text(json.dumps({'sessions': {'worker:live': {
                'session_id': 'live', 'profile': 'worker', 'provider': 'openai-codex',
                'account_id': 'old', 'last_seen': time.time()}}}), encoding='utf-8')
            self.assertEqual(assignments()['live']['id'], 'claude-code-borrowed')
            row = self.client.get('/account-pool').json()['accounts'][0]
            self.assertEqual(row['bots'], [{'name': 'worker', 'model': 'live', 'inferred': True}])
            preview.return_value = 'different-login'
            self.assertIsNone(assignments()['live']['id'])
            preview.reset_mock()
            preview.return_value = 'fixture-login'
            adopt.return_value = False
            self.assertIsNone(assignments()['live']['id'])
            adopt.return_value = True
            suppressed.return_value = True
            self.assertIsNone(assignments()['live']['id'])
            preview.assert_not_called()

    def test_claude_native_fallback_without_any_pool_row(self):
        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        windows = (AccountUsageWindow('Current session', 35, now + timedelta(hours=2)),
                   AccountUsageWindow('Current week', 60, now + timedelta(days=2)))
        with (patch('agent.allowance.anthropic.anthropic_usage_rows', return_value=[]),
              patch('agent.allowance.anthropic.anthropic_usage_token', return_value='fixture-native') as preview,
              patch('agent.anthropic_credentials.read_claude_code_credentials', return_value={'accessToken': 'fixture-native'}),
              patch('agent.credential_sources.adopt_claude_code_login_enabled', return_value=True) as adopt,
              patch('hermes_cli.auth.is_source_suppressed', return_value=False) as suppressed,
              patch.object(self.api.account_pool, '_refresh_inventory') as refresh,
              patch('agent.account_usage_cache.cached_account_usage', return_value=AccountUsageSnapshot('anthropic', 'test', now, windows=windows))):
            res = self.client.get('/account-pool')
            self.assertNotIn('fixture-native', res.text)
            self.assertEqual(len(res.json()['accounts']), 1)
            row = res.json()['accounts'][0]
            self.assertTrue(row['read_only'])
            self.assertEqual((row['session']['remaining'], row['weekly']['remaining']), (65, 40))
            preview.assert_called_once_with([], refresh=False)
            self.assertEqual(refresh.call_args.args[0][0]['provider'], 'anthropic')
            refresh.reset_mock()
            preview.return_value = 'not-claude-code'
            self.assertEqual(self.client.get('/account-pool').json()['accounts'], [])
            preview.return_value = 'fixture-native'
            suppressed.return_value = True
            self.assertEqual(self.client.get('/account-pool').json()['accounts'], [])
            suppressed.return_value, adopt.return_value = False, False
            self.assertEqual(self.client.get('/account-pool').json()['accounts'], [])
            refresh.assert_not_called()
        self.assertFalse(auth.read_credential_pool('anthropic'))

    def test_claude_worker_only_login_visible_once_and_distinct_from_shared_accounts(self):
        from agent.credential_pool import PooledCredential
        from hermes_constants import get_hermes_home
        for name in ('worker', 'second'):
            profile = self.home / 'profiles' / name
            profile.mkdir(parents=True)
            (profile / 'config.yaml').write_text('model: {provider: anthropic}', encoding='utf-8')
            with closing(sqlite3.connect(profile / 'state.db')) as db, db:
                db.executescript("""
                    CREATE TABLE session_turn_leases(conversation_id TEXT, expires_at REAL);
                    CREATE TABLE sessions(id TEXT, parent_session_id TEXT, end_reason TEXT, billing_provider TEXT,
                                          model TEXT, started_at REAL, last_activity_at REAL);
                    INSERT INTO sessions VALUES ('active', NULL, NULL, 'anthropic', 'claude-live', 1, 1);
                """)
                db.execute("INSERT INTO session_turn_leases VALUES ('active', ?)", (time.time()+60,))
        def detached():
            profile = Path(get_hermes_home()).name
            if profile not in ('worker', 'second'):
                return []
            return [PooledCredential('anthropic', profile, 'Claude Code', 'oauth', 0, 'claude_code', 'fixture-reference')]
        with (patch('agent.allowance.anthropic.anthropic_usage_rows', side_effect=detached),
              patch.object(self.api.account_pool, '_refresh_inventory') as refresh):
            response = self.client.get('/account-pool')
            self.assertEqual(len(response.json()['accounts']), 1)
            row = response.json()['accounts'][0]
            self.assertEqual(row['status'], 'Unknown')
            self.assertTrue(row['read_only'])
            renamed = self.client.post('/account-pool/alias', json={'provider': 'anthropic', 'id': row['id'], 'alias': 'Studio'})
            self.assertEqual(renamed.status_code, 200)
            self.assertEqual(self.client.get('/account-pool').json()['accounts'][0]['alias'], 'Studio')
            self.assertFalse(row['in_rotation'])
            self.assertEqual({b['name'] for b in row['bots']}, {'worker', 'second'})
            self.assertEqual({r['id'] for r in self.client.get('/activity').json()['assignments']}, {row['id']})
            self.assertEqual(len(refresh.call_args.args[0]), 1)
            self.assertNotIn('fixture-reference', response.text)
        self.assertFalse(auth.read_credential_pool('anthropic'))

    def test_quota_hook_rotates_before_fallback_on_native_pool(self):
        from types import SimpleNamespace
        from agent.credential_pool import load_pool
        from agent.agent_runtime_helpers import recover_with_credential_pool
        from agent.error_classifier import classify_api_error, FailoverReason
        from agent.turn_api_error import recover_with_pool_unless_declined
        spec = importlib.util.spec_from_file_location('agent_model_quota_test', PATH.parents[1] / '__init__.py')
        assert spec is not None and spec.loader is not None
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        hooks = {}
        plugin.register(SimpleNamespace(register_hook=lambda name, fn: hooks.update({name: fn})))
        provider = 'openai-codex'
        model = 'primary-test'
        auth.write_credential_pool(provider, [
            {'id': name, 'source': 'manual', 'auth_type': 'oauth', 'priority': i,
             'access_token': 'fixture-' + name, 'model_cooldowns': {model: time.time()+600} if i == 1 else {}}
            for i, name in enumerate(['spent', 'limited', 'other'])])
        pool = load_pool(provider)
        first = pool.select(model=model)
        assert first is not None
        self.assertEqual(first.id, 'spent')
        changes = []
        agent = SimpleNamespace(provider=provider, model=model, _credential_pool=pool,
                                _credential_pool_entry_id=first.id, api_key=first.runtime_api_key,
                                base_url=first.runtime_base_url, _swap_credential=lambda e: changes.append(e.id))
        agent._recover_with_credential_pool = lambda **kw: recover_with_credential_pool(agent, **kw)
        class Limit(Exception):
            status_code = 429
            body = {'error': {'type': 'usage_limit_reached', 'message': 'Plan limit reached'}}
        def dispatch(name, **kwargs):
            if name != 'transform_api_error_classification' or name not in hooks:
                return []
            return [hooks[name](**kwargs)]
        with patch('hermes_cli.plugins.invoke_hook', side_effect=dispatch):
            verdict = classify_api_error(Limit('Rate limit exceeded'), provider=provider, model=model)
        self.assertEqual(verdict.reason, FailoverReason.billing)
        recovered, _ = recover_with_pool_unless_declined(agent, verdict, False, status_code=429,
                                                         error_context={'reset_at': time.time()+3600})
        self.assertTrue(recovered)
        self.assertEqual(changes, ['other'])
        self.assertEqual(agent.model, model)
        fallback = pool.choose(model='fallback-test')
        assert fallback is not None
        self.assertNotEqual(fallback.id, 'spent')
        classify = hooks['transform_api_error_classification']
        headers = {'anthropic-ratelimit-unified-representative-claim': 'five_hour',
                   'anthropic-ratelimit-unified-status': 'rejected'}
        rejected = SimpleNamespace(response=SimpleNamespace(headers=headers))
        self.assertEqual(classify(provider='anthropic', status_code=429, error=rejected)['reason'], 'billing')
        headers['anthropic-ratelimit-unified-representative-claim'] = 'seven_day_opus'
        self.assertIsNone(classify(provider='anthropic', status_code=429, error=rejected,
                                   error_code='usage_limit_reached'))
        for kwargs in (dict(provider='openrouter', status_code=429, error_code='usage_limit_reached'),
                       dict(provider='anthropic', status_code=429, error_code='rate_limit_error'),
                       dict(provider='openai-codex', status_code=400, error_code='model_not_found'),
                       dict(provider='openai-codex', status_code=503, error_code='overloaded')):
            self.assertIsNone(classify(**kwargs))

    def test_same_agent_concurrent_leases_are_not_collapsed(self):
        now = time.time()
        auth.write_credential_pool('openrouter', [{'id': 'single', 'source': 'manual', 'access_token': 'fixture'}])
        turns = [('default', {sid}, {'provider': 'openrouter', 'model': 'primary'}) for sid in ('a', 'b')]
        result = self.api.account_pool.live_assignments(self.home, {'default': self.home}, turns, now)
        self.assertEqual([r['id'] for r in result], ['single', 'single'])

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_park_capability_independent_of_signin_and_timer(self):
        self._install_companion()
        auth.write_credential_pool('openrouter', [
            {'id': key, 'label': key, 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'fixture-' + key}
            for key in ('one', 'two')])
        module = self.api._pool_backend()
        with patch.object(module, '_signin_methods', None), patch.object(module, '_timer', None):
            listing = self.client.get('/account-pool').json()
            self.assertTrue(listing.get('can_park'))
            self.assertEqual(listing['signin'], [])
            for park in (True, False):
                response = self.client.post('/account-pool/park', json={'provider': 'openrouter', 'id': 'one', 'parked': park})
                self.assertEqual(response.status_code, 200, response.text)
                rows = self.client.get('/account-pool').json()['accounts']
                row = next(r for r in rows if r['id'] == 'one')
                self.assertEqual(row['status'] == 'Parked', park)
                self.assertFalse(row['in_rotation'])  # Unparking does not verify usage.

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
        self.assertEqual(first['status'], 'Unknown')
        self.assertEqual(second['status'], 'Unknown')
        self.assertFalse(second['in_rotation'])
        self.assertEqual(first['bots'], [])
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
    def test_delete_refuses_empty_alternative(self):
        self._install_companion()
        auth.write_credential_pool('openrouter', [
            {'id': 'ready', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'fixture-key'},
            {'id': 'missing', 'source': 'env:AGENT_MODEL_UNUSED_FIXTURE', 'auth_type': 'api_key', 'access_token': ''}])
        result = self.client.post('/account-pool/delete', json={'provider': 'openrouter', 'id': 'ready', 'confirm': True})
        self.assertEqual(result.status_code, 409, result.text)
        self.assertIn('ready', [row['id'] for row in auth.read_credential_pool('openrouter')])

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_delete_codex_singleton_alias_cannot_reseed(self):
        from agent.credential_pool import load_pool
        self._install_companion()
        provider = 'openai-codex'
        tokens = {'access_token': 'fixture-owner', 'refresh_token': 'fixture-refresh'}
        auth._save_active_provider_state(provider, {'tokens': tokens})
        auth.write_credential_pool(provider, [
            {'id': 'alias', 'source': 'manual:device_code', 'auth_type': 'oauth', **tokens},
            {'id': 'other', 'source': 'manual:device_code', 'auth_type': 'oauth', 'access_token': 'fixture-other'},
            {'id': 'backup', 'source': 'manual', 'auth_type': 'oauth', 'access_token': 'fixture-backup'}])
        def remove(id_):
            result = self.client.post('/account-pool/delete', json={'provider': provider, 'id': id_, 'confirm': True})
            self.assertEqual(result.status_code, 200, result.text)
        remove('other')
        self.assertFalse(auth.is_source_suppressed(provider, 'device_code'))
        self.assertIn('alias', [e.id for e in load_pool(provider).entries()])
        remove('alias')
        self.assertTrue(auth.is_source_suppressed(provider, 'device_code'))
        self.assertEqual([e.id for e in load_pool(provider).entries()], ['backup'])

    @unittest.skipUnless(os.environ.get('ACCOUNT_POOL_TEST_PLUGIN'), 'optional real companion integration test')
    def test_delete_by_exact_id_preserves_last_usable_and_cleans_parking(self):
        self._install_companion()
        auth.write_credential_pool('openrouter', [
            {'id': id_, 'label': 'same', 'source': 'manual', 'auth_type': 'api_key', 'access_token': 'fixture-' + id_}
            for id_ in ('a1', 'a2')])
        url = '/account-pool/delete'
        row = {'provider': 'openrouter', 'id': 'a2'}
        self.assertEqual(self.client.post(url, json=row).status_code, 400)
        self.assertEqual(self.client.post(url, json={**row, 'confirm': True, 'id': '1'}).status_code, 404)
        self.assertEqual(self.client.post('/account-pool/park', json={**row, 'parked': True}).status_code, 200)
        self.assertEqual(self.client.post(url, json={**row, 'confirm': True, 'id': 'a1'}).status_code, 409)
        result = self.client.post(url, json={**row, 'confirm': True})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([e['id'] for e in auth.read_credential_pool('openrouter')], ['a1'])
        self.assertFalse(self.api._pool_backend().core._read_parked())
        self.assertEqual(self.client.post(url, json={**row, 'confirm': True}).status_code, 404)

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
