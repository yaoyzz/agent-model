"""Owner-only Codex device sign-in when Account Pool is absent.

The UI supplies an email, never credentials. Poll only while the dialog is open.
Only a fresh provider response can enter the native Hermes pool.
"""
import re
import secrets
import threading
from time import monotonic as now
from uuid import uuid4

PROVIDER = 'openai-codex'
ISSUER = 'https://auth.openai.com'
PREFIX = 'codex_'
_lock = threading.Lock()
_flows = {}
_FAILED = {'status': 'error', 'final': True}


def available():
    try:
        from hermes_cli import auth_codex as native
        return all(callable(getattr(native, name, None)) for name in (
            '_codex_request_device_code', '_codex_http_client', '_codex_exchange_authorization_code'))
    except ImportError:
        return False


def start(root, email):
    from hermes_cli import auth_codex as native
    fid = PREFIX + secrets.token_hex(16)
    with _lock:
        for key in list(_flows):
            if _flows[key]['expires'] <= now():
                del _flows[key]
        if _flows:
            return None
        _flows[fid] = {'expires': now() + 900, 'root': root, 'email': email, 'busy': True}
    try:
        device = native._codex_request_device_code(ISSUER, native.CODEX_OAUTH_CLIENT_ID)
        code = device['user_code']
        if not re.fullmatch('[A-Z0-9-]{4,32}', code):
            raise ValueError('Invalid response')
        with _lock:
            _flows[fid].update(device=device, due=now() + device['interval'], busy=False)
        return {'flow': fid, 'kind': 'device', 'url': ISSUER + '/codex/device', 'user_code': code}
    except BaseException:
        cancel(root, fid)
        raise


def cancel(root, fid):
    with _lock:
        if _flows.get(fid, {}).get('root') == root:
            del _flows[fid]


def _add(email, tokens):
    from agent import credential_pool as cp
    from hermes_cli import auth, auth_codex
    access, refresh = tokens.get('access_token'), tokens.get('refresh_token')
    if not access or not refresh:
        return False
    verified = cp.label_from_token(tokens.get('id_token') or '', '') or cp.label_from_token(access, '')
    if verified.casefold() != email.casefold():
        return False
    with auth._auth_store_lock():
        rows = auth.read_credential_pool(PROVIDER)
        identity = cp._codex_principal_identity(access)
        for row in rows:
            previous = row.get('access_token') or ''
            if (previous == access or (identity and cp._codex_principal_identity(previous) == identity)
                    or cp.label_from_token(previous, '').casefold() == email.casefold()):
                return False
        entry = cp.PooledCredential(provider=PROVIDER, id=uuid4().hex[:12], label=verified,
                                    auth_type='oauth', priority=0, source='manual:device_code',
                                    access_token=access, refresh_token=refresh, last_refresh=auth._utc_now_z(),
                                    base_url=auth_codex.DEFAULT_CODEX_BASE_URL)
        pool = cp.CredentialPool(PROVIDER, [cp.PooledCredential.from_dict(PROVIDER, r) for r in rows])
        saved = pool.add_entry(entry)
        return any(r.get('id') == saved.id and r.get('access_token') == access
                   for r in auth.read_credential_pool(PROVIDER))


def step(root, fid):
    from hermes_cli import auth_codex as native
    with _lock:
        state = _flows.get(fid)
        if not state or state['root'] != root:
            return _FAILED
        if state['expires'] <= now():
            del _flows[fid]
            return _FAILED
        if state['busy'] or now() < state['due']:
            return {'status': 'pending'}
        state['busy'] = True
        device = state['device']
    try:
        # One iteration of Hermes' device poll. Do not start a background poller
        # that keeps authenticating after Cancel, unmount or profile changes.
        with native._codex_http_client(timeout=15.0) as client:
            result = client.post(ISSUER + '/api/accounts/deviceauth/token',
                                 json={k: device[k] for k in ('device_auth_id', 'user_code')})
        with _lock:
            if _flows.get(fid) is not state or state['expires'] <= now():
                _flows.pop(fid, None)
                return _FAILED
            if result.status_code in (403, 404):
                state.update(due=now() + device['interval'], busy=False)
                return {'status': 'pending'}
        if result.status_code != 200:
            cancel(root, fid)
            return _FAILED
        tokens = native._codex_exchange_authorization_code(ISSUER, native.CODEX_OAUTH_CLIENT_ID, result.json())
        with _lock:
            if _flows.pop(fid, None) is not state or state['expires'] <= now():
                return _FAILED
            return {'status': 'done'} if _add(state['email'], tokens) else _FAILED
    except (Exception, SystemExit):
        cancel(root, fid)
        return _FAILED
