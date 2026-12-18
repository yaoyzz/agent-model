"""Read-only projection of the shared Hermes pool and adapter for account-pool 4.x.

The companion owns parking, OAuth, tracking and the balance timer. This module never writes
credential data, changes bot routing, or runs balance from a dashboard poll.
"""
from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

COMPANION = 'account-pool'
USAGE_PROVIDERS = ('anthropic', 'openai-codex')
PROVIDER = re.compile(r'[a-z0-9][a-z0-9_.:-]{0,95}\Z')
ENTRY_ID = re.compile(r'[a-zA-Z0-9_-]{1,64}\Z')
FLOW_ID = re.compile(r'[a-zA-Z0-9_-]{16,128}\Z')
_LOAD_LOCK = threading.Lock()


@contextmanager
def home_scope(home):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(home))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def companion(root):
    """Only load the fixed integration from an enabled installed plugin, never a project copy."""
    from hermes_cli.config import load_config_readonly
    from hermes_constants import get_hermes_home

    cfg = load_config_readonly().get('plugins') or {}
    if COMPANION in (cfg.get('disabled') or []) or COMPANION not in (cfg.get('enabled') or []):
        return None
    home = Path(get_hermes_home())
    for base in dict.fromkeys((home, root)):
        directory = (base / 'plugins' / COMPANION).resolve()
        file = directory / 'dashboard' / 'plugin_api.py'
        if not file.is_file() or not file.resolve().is_relative_to(directory):
            continue
        # Match the host's module name to reuse its lock, caches and live OAuth flows.
        name = 'hermes_dashboard_plugin_account-pool'
        with _LOAD_LOCK:
            loaded = sys.modules.get(name)
            if loaded is not None:
                if Path(loaded.__file__ or '.').resolve() != file.resolve():
                    return None
                return loaded if callable(getattr(loaded, 'signin_start', None)) else None
            spec = importlib.util.spec_from_file_location(name, file)
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            try:
                spec.loader.exec_module(mod)
            except (Exception, SystemExit):
                sys.modules.pop(name, None)
                return None
            return mod if callable(getattr(mod, 'signin_start', None)) else None
    return None


def _json(path, max_bytes):
    try:
        with path.open('rb') as fh:
            raw = fh.read(max_bytes + 1)
        data = json.loads(raw) if len(raw) <= max_bytes else None
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def number(value):
    if type(value) in (int, float):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


def quota(window, now):
    used = number(window.used_percent)
    reset = window.reset_at.timestamp() if window.reset_at is not None else None
    if reset is not None and reset <= now:
        return None  # A reset isn't proof of a new, full window.
    if used is None:
        return None
    return {'remaining': round(100 - min(100, max(0, used)), 2), 'reset_at': reset}


def rank_accounts(accounts, now):
    """Weekly percentage points left per hour until reset; fall back to session headroom.

    Don't mix weekly and short-window rates. With no reset time, order by percentage within
    that window group. The stable provider/ID tiebreaker keeps polling from shuffling ties.
    """
    def key(row):
        for group, name in enumerate(('weekly', 'session')):
            q = row[name]
            if q is None:
                continue
            reset = q['reset_at']
            if reset is not None and reset > now:
                return group * 2, -q['remaining'] / max((reset - now) / 3600, 1 / 60), row['provider'], row['id']
            return group * 2 + 1, -q['remaining'], row['provider'], row['id']
        return 4, 0, row['provider'], row['id']
    return sorted(accounts, key=key)


def _tracked_bots(root, live, now):
    data = _json(root / 'account-pool-sessions.json', 8 << 20).get('sessions')
    by_account = {}
    if not isinstance(data, dict):
        return by_account
    for record in data.values():
        if not isinstance(record, dict):
            continue
        bot, session, provider, account, model = (record.get(k) for k in
                                                   ('profile', 'session_id', 'provider', 'account_id', 'model'))
        last = number(record.get('last_seen'))
        if (not all(isinstance(v, str) and v for v in (bot, session, provider, account, model))
                or last is None or not now - 1800 <= last <= now + 30 or session not in live.get(bot, ())):
            continue
        by_account.setdefault((provider, account), set()).add((bot, model[:256]))
    return {k: [{'name': b, 'model': m} for b, m in sorted(pairs)] for k, pairs in by_account.items()}


def _quota_for_entry(entry, now, requests):
    from agent.account_usage_cache import _identity_id_for, cached_account_usage, snapshot_is_stale

    if entry.provider not in USAGE_PROVIDERS or entry.auth_type != 'oauth' or not entry.runtime_api_key:
        return None, None, None, False
    # Never send a stored token to an arbitrary custom endpoint from this page.
    url = entry.runtime_base_url
    if entry.provider == 'openai-codex' and url:
        try:
            parts = urlsplit(url)
            if (parts.netloc not in ('chatgpt.com', 'chat.openai.com') or parts.scheme != 'https'
                    or parts.path.rstrip('/') not in ('/backend-api', '/backend-api/codex') or parts.query or parts.fragment):
                return None, None, None, False
        except ValueError:
            return None, None, None, False
    identity = _identity_id_for(entry.provider, entry)
    if entry.last_status != 'dead':
        requests.append({'provider': entry.provider, 'identity_id': identity, 'base_url': url,
                         'api_key': entry.runtime_api_key})
    snap = cached_account_usage(entry.provider, identity_id=identity, base_url=url)
    # Some Hermes versions also keep the per-account slot without an endpoint key.
    if snap is None and url:
        snap = cached_account_usage(entry.provider, identity_id=identity)
    if snap is None or snapshot_is_stale(snap):
        return None, None, None, False
    windows = {w.label: quota(w, now) for w in snap.windows if w.scope == 'account'}
    weekly = windows.get('Weekly') or windows.get('Current week')
    session = windows.get('Session') or windows.get('Current session')
    return weekly, session, snap.fetched_at.timestamp(), any(q and q['remaining'] <= 0 for q in windows.values())


def inventory(root, live, api):
    from agent.credential_pool import PooledCredential, _exhausted_until
    from hermes_cli.auth import read_credential_pool

    now = time.time()
    active = _tracked_bots(root, live, now)
    meta = _json(root / 'account-pool-parking.json', 1 << 20).get('parked', [])
    parked = {(r.get('_provider'), r.get('id')) for r in meta if isinstance(r, dict)
              and isinstance(r.get('_provider'), str) and isinstance(r.get('id'), str)} if isinstance(meta, list) else set()
    privacy = _json(root / 'account-pool.json', 1 << 20).get('mask_emails') is True
    requests, rows = [], []
    rotation = 'unavailable'
    with home_scope(root):
        for provider, entries in read_credential_pool().items():
            if not PROVIDER.fullmatch(provider) or not isinstance(entries, list):
                continue
            for raw in entries:
                if not isinstance(raw, dict) or not ENTRY_ID.fullmatch(str(raw.get('id', ''))):
                    continue
                entry = PooledCredential.from_dict(provider, raw)
                try:
                    weekly, session, fetched, quota_limit = _quota_for_entry(entry, now, requests)
                except (ImportError, ValueError, TypeError, OSError):
                    weekly, session, fetched, quota_limit = None, None, None, False
                key = (provider, entry.id)
                bots = active.get(key, [])
                until = _exhausted_until(entry)
                dead = entry.last_status == 'dead'
                if key in parked or entry.last_error_reason == 'parked':
                    status, reason = 'Parked', None
                elif dead or quota_limit or (until is not None and until > now):
                    status, reason = 'Rate-Limited', 'Sign-in required' if dead else None
                else:
                    status, reason = ('Active' if bots else 'Available'), None
                label = str(entry.label or entry.id)
                # Labels are metadata, but never echo an accidentally pasted credential.
                secrets = (entry.access_token, entry.refresh_token, entry.agent_key)
                if privacy and '@' in label or any(s and s in label for s in secrets):
                    label = entry.id
                rows.append({'id': entry.id, 'provider': provider, 'label': label[:128],
                             'login': 'oauth' if entry.auth_type == 'oauth' else 'api-key',
                             'status': status, 'reason': reason, 'weekly': weekly, 'session': session,
                             'cooldown_until': until if status == 'Rate-Limited' and until and until > now else None,
                             'usage_at': fetched, 'bots': bots})
        if requests:
            from agent.account_usage_cache import refresh_account_usage_entries_async
            refresh_account_usage_entries_async(requests)
        if api is not None:
            try:
                rotation = 'scheduled' if api._timer().get('active') else 'native'
            except (Exception, SystemExit):
                rotation = 'unknown'
    return {'accounts': rank_accounts(rows, now), 'rotation': rotation, 'management': api is not None,
            'signin': signin_options(api)}


def unpark(api, provider, entry_id):
    """Release the companion's park without resetting Hermes' model cooldowns.

    The 4.x unpark command uses ``reset_status``, which also clears entitlement and
    model-level rate-limit observations for the entry. Use the same locked native
    mutation and reset marker, but keep those observations when removing the park.
    """
    from agent.credential_pool_admin import _cleared_status_copy

    core = api.core
    with api._exclusive():
        parks = core._read_parked()
        keep = [p for p in parks if (p.get('_provider'), p.get('id')) != (provider, entry_id)]
        pool = core._pool(provider)
        with pool._lock:
            entry = next((e for e in pool.entries() if e.id == entry_id), None)
            if entry is None or (len(parks) == len(keep) and not core._park_mark(entry)):
                return {'ok': False}
            core._write_parked(keep)
            try:
                if core._park_mark(entry):
                    cleared = replace(_cleared_status_copy(entry), model_cooldowns=entry.model_cooldowns)
                    now = time.time()
                    week, session, _, _ = _quota_for_entry(entry, now, [])
                    waits = [q['reset_at'] for q in (week, session)
                             if q and q['remaining'] == 0 and q['reset_at'] and q['reset_at'] > now]
                    if waits:
                        cleared = replace(cleared, last_status='exhausted', last_status_at=now,
                                          last_error_code=429, last_error_reason='rate_limit_error',
                                          last_error_reset_at=max(waits))
                    pool._replace_entry(entry, cleared)
                    pool._persist(status_cleared_ids=[entry_id])
            except Exception:
                core._write_parked(parks)
                raise
        core._log(provider, 'unpark', f'Unparked account {entry_id}.')
    return {'ok': True}


def signin_options(api):
    if api is None:
        return []
    return [{'provider': p, 'methods': methods} for p in USAGE_PROVIDERS
            if (methods := [m for m in api._signin_methods(p) if m in ('browser', 'device', 'code')])]


def authorization_url(provider, url):
    """Only return provider-owned HTTPS sign-in URLs, never a child process's raw output."""
    if not isinstance(url, str) or len(url) > 8192 or any(ord(c) < 33 or c == '\\' for c in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    origins = {'anthropic': ('claude.ai', 'console.anthropic.com', 'platform.claude.com'),
               'openai-codex': ('auth.openai.com',)}
    if (parsed.scheme == 'https' and parsed.netloc in origins.get(provider, ())
            and parsed.path in ('/oauth/authorize', '/authorize', '/codex/device') and not parsed.fragment):
        return url
    return None
