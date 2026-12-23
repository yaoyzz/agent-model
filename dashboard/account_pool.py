"""Shared Hermes pool inventory, priority and account management.

Account Pool 4.x can coordinate parking, OAuth, tracking and the balance timer. Only explicit
management actions and owner-side lifecycle hooks may change pool state.
"""
from __future__ import annotations

from hashlib import sha256
import importlib.util
import json
import math
import re
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

COMPANION = 'account-pool'
USAGE_PROVIDERS = ('anthropic', 'openai-codex')
GROK = 'grok-build'  # API keys metered by provider/budget.py, not by a provider quota
RANKED_PROVIDERS = (*USAGE_PROVIDERS, GROK)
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


def budget():
    """The spend ledger shipped with the Grok Build provider in this same package."""
    path = Path(__file__).resolve().parents[1] / 'provider' / 'budget.py'
    name = f'agent_model_budget_{path.stat().st_mtime_ns}'
    with _LOAD_LOCK:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules[name] = module
        return sys.modules[name]


def ledger(root):
    return budget().Ledger(Path(root) / 'plugin-data' / 'agent-model')


def grok_profile():
    """The installed, metered provider, or ``None``. Never another plugin using the same name."""
    from providers import get_provider_profile
    profile = get_provider_profile(GROK)
    return profile if getattr(profile, 'strict_client', False) else None


def _has_grok_profile():
    try:
        return grok_profile() is not None
    except Exception:
        return False


def _grok_windows(entry):
    """Windows that have a limit, as quota rows. Raises ``BudgetUnavailable``."""
    from hermes_constants import get_default_hermes_root
    key = (entry.runtime_api_key or '').strip()
    if not key:
        return {}
    found = ledger(get_default_hermes_root()).windows(budget().fingerprint(key))
    return {name: w for name, w in found.items() if w['limit'] is not None}


_SIGNIN = ('signin_start', 'signin_step', 'signin_cancel', '_signin_methods')
_CORE = ('_pool', '_read_parked', '_write_parked', '_hold', '_hold_until', '_park_mark', '_log')


def _admitted_dir(root):
    """The companion tree the root profile's own plugin loader enables, validated before any import.

    Uses Hermes' loader rule (``plugins.enabled`` must be a list; ``plugins.disabled`` and plugin
    identity are honoured), then checks the manifests name account-pool 4.x and its dashboard API.
    Anything unexpected disables companion integration, not the independent native controls.
    """
    from pm.plugin_declarations import read_native_manifest
    from pm.plugins_state import _enabled_from_config, read_home_selection

    root = Path(root)
    target = (root / 'plugins' / COMPANION).resolve()
    selected = _enabled_from_config(read_home_selection(root) or {}, root / 'plugins')
    if not any(tree is not None and Path(tree).resolve() == target for _name, tree in selected):
        return None
    manifest = read_native_manifest(target / 'plugin.yaml')
    if manifest.get('name') != COMPANION or not re.fullmatch(r'4\.\d+(\.\d+)?', str(manifest.get('version', ''))):
        return None
    dash = _json(target / 'dashboard' / 'manifest.json', 64 << 10)
    api = (target / 'dashboard' / 'plugin_api.py').resolve()
    if dash.get('name') != COMPANION or dash.get('api') != 'plugin_api.py' or not api.is_file() \
            or not api.is_relative_to(target):
        return None
    return api


def companion(root):
    """The enabled account-pool 4.x dashboard module of the root profile, or ``None``."""
    try:
        file = _admitted_dir(root)
    except (Exception, SystemExit):
        return None
    if file is None:
        return None
    # Match the host's module name to reuse its lock, caches and live OAuth flows.
    name = 'hermes_dashboard_plugin_account-pool'
    with _LOAD_LOCK:
        mod = sys.modules.get(name)
        if mod is not None:
            if Path(getattr(mod, '__file__', None) or '.').resolve() != file:
                return None
        else:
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
    core = getattr(mod, 'core', None)
    if not callable(getattr(mod, '_exclusive', None)) \
            or not all(callable(getattr(core, a, None)) for a in _CORE):
        return None
    return mod


def supports_signin(api):
    # OAuth and the scheduler are independent of the companion's park lock.
    return (isinstance(getattr(api, '_FLOWS', None), dict)
            and all(callable(getattr(api, attr, None)) for attr in _SIGNIN))


def management_block(root):
    """Why this request may not change the shared pool, or ``None`` when it may.

    Pool writes load credentials, and a load hydrates environment-backed sources from the active
    secret scope. Only a request bound to the root profile (home and secrets) may write the root
    pool; another profile's dashboard would mix its secrets into shared state.
    """
    try:
        import hermes_constants as hc
        from agent.secret_scope import current_secret_scope_home
        root = Path(root).resolve()
        if Path(hc.get_hermes_home()).resolve() != root:
            return 'Switch Hermes to the default profile to manage shared accounts.'
        stamp = current_secret_scope_home()
        process = getattr(hc, 'get_process_hermes_home', hc.get_hermes_home)
        if Path(stamp or process()).resolve() != root:
            return 'Switch Hermes to the default profile to manage shared accounts.'
    except (Exception, SystemExit):
        return 'Account management is unavailable in this Hermes version.'
    return None


def _json(path, max_bytes, *, strict=False):
    try:
        with path.open('rb') as fh:
            raw = fh.read(max_bytes + 1)
        data = json.loads(raw) if len(raw) <= max_bytes else None
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return None if strict else {}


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


def _window_key(q, now):
    reset = q['reset_at']
    if reset is not None and reset > now:
        return 0, -q['remaining'] / max((reset - now) / 3600, 1 / 60)
    return 1, -q['remaining']


def weekly_view(weekly, monthly, now):
    """The window that ranks an account. A monthly limit is scaled to a week so its points per hour
    compare with real weekly windows; with both limits, the one that allows less spending wins."""
    if not monthly or monthly.get('reset_at') is None:
        return weekly
    start = monthly.get('start_at')
    weeks = (monthly['reset_at'] - start) / (7 * 86400) if start is not None else 30 / 7
    scaled = {**monthly, 'remaining': monthly['remaining'] * weeks}
    if not weekly:
        return scaled
    return max(weekly, scaled, key=lambda q: _window_key(q, now))


def rank_accounts(accounts, now):
    """Weekly percentage points left per hour until reset; fall back to session headroom.

    Don't mix weekly and short-window rates. With no reset time, order by percentage within
    that window group. The stable provider/ID tiebreaker keeps polling from shuffling ties.
    """
    def key(row):
        for group, name in enumerate(('weekly', 'session')):
            q = weekly_view(row[name], row.get('monthly'), now) if name == 'weekly' else row[name]
            if q is None:
                continue
            return group, *_window_key(q, now), row['provider'], row['id']
        # No quota evidence: mirror Hermes' existing order, including ties.
        return 4, 0, row['provider'], row.get('_priority', 0)
    ranked = sorted(accounts, key=key)
    # Apply the reserve to measured, usable slots of the same provider only.
    # Keep other providers, unknown sessions and unavailable rows in place.
    slots = {}
    for i, row in enumerate(ranked):
        if row.get('in_rotation', True) and row['session']:
            slots.setdefault(row['provider'], []).append(i)
    for indices in slots.values():
        ordered = sorted((ranked[i] for i in indices),
                         key=lambda r: min(15, r['session']['remaining']), reverse=True)
        for i, row in zip(indices, ordered):
            ranked[i] = row
    return ranked


def _pool_ids(home, provider):
    """Effective persisted IDs only: never load, select or rotate a credential."""
    try:
        from hermes_cli.auth import read_credential_pool
        with home_scope(home):
            entries = read_credential_pool(provider)
            return {r['id'] for r in entries if isinstance(r, dict) and isinstance(r.get('id'), str)
                    and ENTRY_ID.fullmatch(r['id'])}
    except (ImportError, OSError, ValueError, RuntimeError):
        return set()


def live_assignments(root, homes, turns, now, claude=None):
    """Prefer a recent tracker match. Never guess from priority or model alone."""
    records = _json(root / 'account-pool-sessions.json', 8 << 20).get('sessions')
    latest = {}
    for record in records.values() if isinstance(records, dict) else ():
        if not isinstance(record, dict):
            continue
        bot, session, provider, account = (record.get(k) for k in
                                           ('profile', 'session_id', 'provider', 'account_id'))
        last = number(record.get('last_seen'))
        if (not all(isinstance(v, str) and v for v in (bot, session, provider, account))
                or last is None or not now - 1800 <= last <= now + 30):
            continue
        key = (bot, session)
        if key not in latest or last > latest[key]['last_seen']:
            latest[key] = record

    pool_ids = {}
    def ids(home, provider):
        if (home, provider) not in pool_ids:
            pool_ids[home, provider] = _pool_ids(home, provider)
        return pool_ids[home, provider]

    claude = claude or ClaudeLogins(root)
    assigned = []
    tracking = {}
    for name, sessions, route in turns:
        record = max((latest[name, sid] for sid in sessions if (name, sid) in latest),
                     key=lambda r: r['last_seen'], default={})
        provider = route.get('provider') or record.get('provider', '')
        model = route.get('model') or record.get('model')
        if not isinstance(model, str) or not model:
            continue
        entry_id = None
        inferred = False
        if PROVIDER.fullmatch(provider):
            shared = ids(root, provider)
            if record.get('provider') == provider:
                if record['account_id'] in shared:
                    entry_id = record['account_id']
            elif shared:
                # Kanban and newly started turns can lack post-request tracking.
                # Respect local profile pools; don't infer from a lone *available*
                # login in a multi-account pool (active leases can be parked).
                effective = ids(homes[name], provider)
                if len(effective) == 1 and effective <= shared:
                    entry_id = next(iter(effective))
                    inferred = True
            if provider == 'anthropic' and not shared:
                candidates = claude.view(homes[name])
                if len(candidates) == 1 and claude.borrowed(candidates[0]):
                    entry_id, inferred = claude.reference, True
                elif (not candidates and route.get('native_claude') and record.get('provider') != provider
                      and not ids(homes[name], provider) and claude.matches_fallback(homes[name], homes.values())):
                    entry_id, inferred = claude.reference, True
        # One result per lease, even if parallel workers share every visible field.
        item = {'name': name, 'provider': provider, 'id': entry_id,
                'model': model[:256], 'inferred': inferred}
        if not entry_id and PROVIDER.fullmatch(provider) and len(ids(root, provider)) > 1:
            if name not in tracking:
                try:
                    from pm.plugins_state import _enabled_from_config, read_home_selection
                    home = homes[name]
                    selected = _enabled_from_config(read_home_selection(home) or {}, home / 'plugins')
                    tracking[name] = any(key == COMPANION and tree is not None for key, tree in selected)
                except (ImportError, OSError, RuntimeError, TypeError, ValueError):
                    tracking[name] = None
            if tracking[name] is False:
                item['unconfirmed_reason'] = 'tracker_off'
        assigned.append(item)
    return assigned


def _usage_snapshot(entry, requests):
    from agent.account_usage_cache import _identity_id_for, cached_account_usage, snapshot_is_stale

    if entry.provider not in USAGE_PROVIDERS or entry.auth_type != 'oauth' or not entry.runtime_api_key.strip():
        return None, None
    # Never send a stored token to an arbitrary custom endpoint from this page.
    url = entry.runtime_base_url
    if entry.provider == 'anthropic' and url and url.rstrip('/') not in ('https://api.anthropic.com', 'https://api.anthropic.com/v1'):
        return None, None
    if entry.provider == 'openai-codex' and url:
        try:
            parts = urlsplit(url)
            if (parts.netloc not in ('chatgpt.com', 'chat.openai.com') or parts.scheme != 'https'
                    or parts.path.rstrip('/') not in ('/backend-api', '/backend-api/codex') or parts.query or parts.fragment):
                return None, None
        except ValueError:
            return None, None
    identity = _identity_id_for(entry.provider, entry)
    request = {'provider': entry.provider, 'identity_id': identity, 'base_url': url, 'api_key': entry.runtime_api_key}
    if entry.last_status != 'dead':
        requests.append(request)
    snap = cached_account_usage(entry.provider, identity_id=identity, base_url=url)
    # Some Hermes versions also keep the per-account slot without an endpoint key.
    if snap is None and url:
        snap = cached_account_usage(entry.provider, identity_id=identity)
    return (None if snapshot_is_stale(snap) else snap), request


def _quota_for_entry(entry, now, requests, *, model=None):
    if entry.provider == GROK:
        try:
            windows = _grok_windows(entry)
        except budget().BudgetUnavailable:
            return None, None, now, True  # Unmetered spending is refused, so the key cannot serve.
        return (weekly_view(windows.get('weekly'), windows.get('monthly'), now), windows.get('session'), now,
                any(w['remaining'] <= 0 for w in windows.values()))
    snapshot, _ = _usage_snapshot(entry, requests)
    return _quotas(entry, snapshot, now, model)


def _quotas(entry, snap, now, model=None):
    if snap is None:
        return None, None, None, False
    windows = {w.label: quota(w, now) for w in snap.windows if w.scope == 'account'}
    weekly = windows.get('Weekly') or windows.get('Current week')
    session = windows.get('Session') or windows.get('Current session')
    exhausted = any(q and q['remaining'] <= 0 for q in windows.values())
    # Family limits are additional caps, not a reason to bench the login on other models.
    if model and entry.provider == 'anthropic':
        for w in snap.windows:
            if w.scope != 'model' or w.label not in ('Opus week', 'Sonnet week'):
                continue
            if w.label.split()[0].lower() not in model.lower():
                continue
            family = quota(w, now)
            if family:
                exhausted |= family['remaining'] <= 0
                if weekly is None or _window_key(family, now) > _window_key(weekly, now):
                    weekly = family
    return weekly, session, snap.fetched_at.timestamp(), exhausted


def rank_available(entries, model):
    """Rank eligible candidates without changing native availability."""
    now, rows = time.time(), []
    for entry in entries:
        weekly, session, _, exhausted = _quota_for_entry(entry, now, [], model=model)
        rows.append({'entry': entry, 'weekly': weekly, 'session': session,
                     'provider': entry.provider, 'id': entry.id, 'exhausted': exhausted})
    usable = [r for r in rows if not r['exhausted'] and (r['weekly'] or r['session'])]
    unknown = [r for r in rows if not r['exhausted'] and not (r['weekly'] or r['session'])]
    # With no comparable data keep the companion's existing priority. Never remove
    # a candidate: Hermes owns endpoint filters, retries and the final admission.
    ranked = rank_accounts(usable, now)
    return [r['entry'] for r in ranked + unknown + [r for r in rows if r['exhausted']]]


def _shared_order_block(root):
    """Why the active scope may not reorder the root's shared pool, or ``None``.

    A priority update rewrites the root's existing rows with new ``priority`` values only. It
    never loads, seeds or hydrates a credential, so it needs the root's *store*, not the
    root's secret scope: callers enter ``home_scope(root)`` first, from any profile.
    """
    try:
        from hermes_constants import get_hermes_home
        if Path(get_hermes_home()).resolve() != Path(root).resolve():
            return 'The shared pool belongs to the default profile.'
    except (Exception, SystemExit):
        return 'Account priority is unavailable in this Hermes version.'
    return None


def _borrows_shared(provider):
    """Whether the active profile selects *provider* from the root's pool with ``fill_first``.

    Named profiles with no rows of their own read the root's rows through Hermes' fallback, in
    the root's order. A profile with its own logins (a private pool) is left alone, and so is
    any other selection strategy.
    """
    from agent.credential_pool import _profile_owns_pool_provider, get_pool_strategy
    return get_pool_strategy(provider) == 'fill_first' and not _profile_owns_pool_provider(provider)


def prioritize_shared(model=None):
    """Prepare fill_first at session boundaries, never from a dashboard GET.

    Runs for the default profile and for every profile that borrows the shared pool (planner,
    reviewer, Kanban workers): they all select from the root's order, so each of their
    sessions refreshes it. Keep the shared store owner and companion lock. No model pins,
    forced rotation, new scheduler, or writes on a missing/ambiguous quota reading.
    """
    from hermes_cli.config import load_config_readonly
    from hermes_constants import get_default_hermes_root, get_hermes_home

    root = Path(get_default_hermes_root()).resolve()
    home = Path(get_hermes_home()).resolve()
    # The selecting profile's route and pool ownership, read before switching to the root.
    route = load_config_readonly().get('model') or {}
    default = route.get('default') if isinstance(route, dict) else None
    providers = [p for p in RANKED_PROVIDERS if home == root or _borrows_shared(p)]
    if not providers:
        return
    # Rank and write in the root's scope: its store, its usage slots (shared with the
    # Account Config page) and its companion. A profile-scoped write would fork the pool.
    with home_scope(root):
        if _shared_order_block(root):
            return
        api = companion(root)
        # Other agents and fallback routes can use a different provider from the
        # dashboard owner. Prepare each independently. Native selection still filters
        # the resulting order by the exact requested model and endpoint at pick time.
        for provider in providers:
            with _priority_locks[provider]:
                _latest_model[root, provider] = model or default
                _prioritize_provider(root, api, provider, model or default, home=home)


# Native usage refreshes run serially in a background worker. A later session
# can request a different family before that worker completes.
# Serialize snapshot, ranking and commit even when no companion is enabled.
# A late refresh must read the order *after* any foreground write, including
# when the fresh ranking would otherwise be a no-op against the old order.
_priority_locks = {provider: threading.Lock() for provider in RANKED_PROVIDERS}
_latest_model = {}


def _after_refresh(threads, root, provider, home=None):
    import logging
    try:
        for worker in threads:
            worker.join(timeout=90)
            if worker.is_alive():
                return
        # Started inside home_scope(root): this copied context is the root's.
        if _shared_order_block(root):
            return
        from pm.plugins_state import _enabled_from_config, read_home_selection
        # Stop once Agent Model is disabled where the request came from (and at the root).
        for scope in dict.fromkeys(Path(h) for h in (root, home or root)):
            enabled = _enabled_from_config(read_home_selection(scope) or {}, scope / 'plugins')
            if any(name == 'agent-model' and tree is not None for name, tree in enabled):
                break
        else:
            return
        with _priority_locks[provider]:
            model = _latest_model.get((root, provider))
            _prioritize_provider(root, companion(root), provider, model, refresh=False)
    except (Exception, SystemExit) as exc:
        logging.getLogger(__name__).debug('Deferred priority unchanged (%s)', type(exc).__name__)


def _prioritize_provider(root, api, provider, model, *, refresh=True, home=None):
    from agent.account_usage_cache import refresh_account_usage_entries_async
    from agent.credential_pool import PooledCredential, get_pool_strategy
    from agent.credential_pool_selection import eligible_pool_entries
    from hermes_cli.auth import read_credential_pool

    if get_pool_strategy(provider) != 'fill_first':
        return
    raw = read_credential_pool(provider)
    if len(raw) < 2:
        return
    entries = [PooledCredential.from_dict(provider, r) for r in raw]
    candidates = sorted(eligible_pool_entries(entries, model=model), key=lambda e: e.priority)
    if len(candidates) < 2:
        return
    if refresh:
        requests = []
        now = time.time()
        cold = [_quota_for_entry(e, now, requests, model=model)[2] is None for e in candidates]
        threads = refresh_account_usage_entries_async(requests) if requests else []
        if threads and any(cold):
            threads[0].join(timeout=0.6)
        if any(worker.is_alive() for worker in threads):
            # One completion per native batch, not a timer. Re-read the pool
            # in the initiating context; don't capture rows or credentials.
            threading.Thread(target=copy_context().run, args=(_after_refresh, threads, root, provider, home),
                             name='agent-model-priority', daemon=True).start()
            if any(cold):
                return
    # Account Pool is optional. Never load/seed a pool or import a disabled
    # companion just to order existing rows. Take locks in management order.
    from hermes_cli.auth import _auth_store_lock, write_credential_pool
    with api._exclusive() if api is not None else nullcontext():
        if _shared_order_block(root) or get_pool_strategy(provider) != 'fill_first':
            return
        parked = (api.core._read_parked() if api is not None else
                  _json(root / 'account-pool-parking.json', 1 << 20).get('parked', []))
        parks = {r.get('id') for r in parked if isinstance(r, dict) and r.get('_provider') == provider}
        rows = [e for e in candidates if e.id not in parks and e.last_error_reason != 'parked'
                and not (api is not None and api.core._park_mark(e))]
        if len(rows) < 2:
            return
        ranked = rank_available(rows, model)
        if rows == ranked:
            return
        # One atomic priority update. Keep non-candidates in their slots and
        # retain all raw fields, including cooldowns and provider extensions.
        by_id = {r['id']: r for r in raw}
        if len(by_id) != len(raw) or not all(by_id):
            return
        order = iter(e.id for e in ranked)
        ids = {e.id for e in rows}
        target = [next(order) if e.id in ids else e.id for e in sorted(entries, key=lambda e: e.priority)]
        with _auth_store_lock(timeout_seconds=0.5):
            if _shared_order_block(root) or read_credential_pool(provider) != raw:
                return  # A concurrent update wins; use the next event instead.
            write_credential_pool(provider, [dict(by_id[key], priority=i) for i, key in enumerate(target)])


def _account_tokens(root, now):
    """Tracked input + output per (provider, original label), by bucket start.

    The companion aggregates every profile/model into `counts` and mirrors calls
    in `sessions`. Never add the mirror, cached tokens, or quota percentages.
    """
    data = _json(root / 'account-pool-tokens.json', 32 << 20)
    day, week = now - 86400, now - 7 * 86400
    totals = {}

    def items(node):
        return node.items() if isinstance(node, dict) else ()

    def add(key, slots):
        for stamp, counts in items(slots):
            if not (stamp.isascii() and stamp.isdigit() and len(stamp) <= 12
                    and isinstance(counts, list) and len(counts) >= 2
                    and all(type(v) is int and v >= 0 for v in counts[:2])):
                continue
            start = int(stamp)
            if start > now:
                continue
            if key not in totals:
                totals[key] = {'last_24_hours': 0, 'last_7_days': 0}
            amount = counts[0] + counts[1]
            if start >= day:
                totals[key]['last_24_hours'] += amount
            if start >= week:
                totals[key]['last_7_days'] += amount

    for provider, labels in items(data.get('counts')):
        for label, profiles in items(labels):
            for _, models in items(profiles):
                for _, slots in items(models):
                    add((provider, label), slots)
    # Older trackers can still append separate legacy buckets alongside v2.
    for provider, labels in items(data.get('buckets')):
        for label, slots in items(labels):
            add((provider, label), slots)
    return totals


class ClaudeLogins:
    """Per-request, detached views. Never seed a pool or export a borrowed secret.

    Claude Code is a machine login. The root can have only its fingerprint or
    no row at all when only workers use Anthropic. Hermes' allowance reader
    enforces configuration, adoption and suppression for each home.
    """
    reference = 'claude-code-borrowed'

    def __init__(self, root):
        self.root = root
        self._views = {}
        self._failed = set()

    def view(self, home):
        if home not in self._views:
            try:
                from agent.allowance.anthropic import anthropic_usage_rows
                with home_scope(home):
                    self._views[home] = anthropic_usage_rows()
            except (OSError, ValueError, RuntimeError, ImportError):
                self._failed.add(home)
                self._views[home] = []
        return self._views[home]

    @staticmethod
    def borrowed(entry):
        return (entry.provider == 'anthropic' and entry.source == 'claude_code'
                and entry.auth_type == 'oauth' and entry.last_status != 'dead'
                and bool(entry.runtime_api_key) and (not entry.runtime_base_url or
                entry.runtime_base_url.rstrip('/') in ('https://api.anthropic.com', 'https://api.anthropic.com/v1')))

    def detached(self, homes):
        for home in homes:
            for candidate in self.view(home):
                if self.borrowed(candidate):
                    return replace(candidate, id=self.reference)
        # Native inference may use Claude Code directly, leaving no pool row
        # in any profile. Only project the root's verified, read-only login.
        if self.view(self.root) or self.root in self._failed:
            return None
        try:
            from agent.allowance.anthropic import anthropic_usage_token
            from agent.anthropic_credentials import read_claude_code_credentials
            from agent.credential_pool import PooledCredential
            from agent.credential_sources import adopt_claude_code_login_enabled
            from hermes_cli.auth import is_source_suppressed
            with home_scope(self.root):
                if not adopt_claude_code_login_enabled() or is_source_suppressed('anthropic', 'claude_code'):
                    return None
                token = anthropic_usage_token([], refresh=False)
                if token and token == (read_claude_code_credentials() or {}).get('accessToken'):
                    return PooledCredential('anthropic', self.reference, 'Claude Code', 'oauth', 0,
                                            'claude_code', token)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            pass
        return None

    def matches_fallback(self, home, homes):
        """Match a worker's native fallback only to an already visible Claude Code login."""
        rows = self.view(home)
        if rows or home in self._failed:
            return False
        try:
            from agent.allowance.anthropic import anthropic_usage_token
            from agent.credential_sources import adopt_claude_code_login_enabled
            from hermes_cli.auth import is_source_suppressed
            visible = self.detached(homes)
            if visible is None:
                return False
            with home_scope(home):
                if not adopt_claude_code_login_enabled() or is_source_suppressed('anthropic', 'claude_code'):
                    return False
                # No login selection, refresh, persistence or cross-profile use.
                return anthropic_usage_token(rows, refresh=False) == visible.runtime_api_key
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            return False

    def hydrate(self, entry, raw, homes):
        if (entry.provider != 'anthropic' or entry.source != 'claude_code' or entry.runtime_api_key
                or entry.last_status == 'dead' or not raw.get('secret_fingerprint')):
            return entry
        from agent.credential_persistence import fingerprint_secret_value
        for home in homes:
            for candidate in self.view(home):
                if (candidate.id == entry.id and self.borrowed(candidate)
                        and fingerprint_secret_value(candidate.runtime_api_key) == raw['secret_fingerprint']):
                    return replace(entry, access_token=candidate.runtime_api_key)
        return entry


_SIGN_IN = ('Sign-in required', 'Sign in again to verify this login.')
_SUSPENDED = ('Suspended', 'The provider reports a suspended or disabled account. Contact support.')
_RATE_LIMITED = ('Rate-Limited', None)
_UNKNOWN = ('Unknown', 'No current account usage data.')
_USAGE_ERROR = ('Error', 'The usage check failed. Try again later.')


def _diagnosis(code, *signals):
    """Recognize explicit provider signals only; never return free text from a failure."""
    hints = [s[:1024].lower().replace('_', ' ').replace('-', ' ') for s in signals if isinstance(s, str)]
    if any(s in ('suspended', 'banned', 'deactivated') or re.search(
            r'\b(?:account|user|organization|workspace) (?:has been |is |was )?'
            r'(?:suspended|deactivated|disabled|banned)\b', s) for s in hints):
        return _SUSPENDED
    if str(code) == '401' or any(s in ('auth', 'unauthorized') or re.search(
            r'\b(?:invalid (?:grant|token)|token (?:invalidated|revoked|expired)|refresh token reused|'
            r'authentication error|unauthorized client|login required)\b', s) for s in hints):
        return _SIGN_IN
    if str(code) == '403':
        return 'Error', 'The provider denied access. Check account permissions.'
    return None


# Hermes' batch helper records that a refresh failed, not why. Use the same
# automatic read-only fetch, claim, backoff and failure clock on dashboard
# refreshes, with on_error to retain only a fixed diagnosis for that attempt.
_usage_faults = {}


def _fetch_diagnosis(exc):
    response = getattr(exc, 'response', None)
    status = getattr(response, 'status_code', None)
    try:
        payload = response.json() if response is not None else None
    except (ValueError, RuntimeError, AttributeError):
        payload = None
    return _payload_diagnosis(status, payload)


def _payload_diagnosis(status, payload, reason=None):
    signals = [reason]
    if isinstance(payload, dict):
        for part in (payload, payload.get('error'), payload.get('detail')):
            if isinstance(part, dict):
                signals.extend(part.get(k) for k in ('code', 'type', 'message'))
            elif isinstance(part, str):
                signals.append(part)
    return _diagnosis(status, *signals) or _USAGE_ERROR


def _diagnostics_supported(cache):
    hooks = ('_key', '_claim_refresh', '_refresh_claimed', '_release_refresh')
    state = ('_lock', '_failed', '_rate_limited_until', 'SNAPSHOT_STALE_AFTER_S')
    return all(callable(getattr(cache, k, None)) for k in hooks) and all(hasattr(cache, k) for k in state)


def _reset_credits(payload, now):
    """Only confirmed, unspent Codex credits. Never confuse quota windows with credits."""
    from datetime import datetime

    if not isinstance(payload, dict) or not isinstance(payload.get('credits'), list):
        return ()
    count = payload.get('available_count')
    if type(count) is not int or count <= 0:
        return ()
    valid = {}
    for item in payload['credits']:
        if (not isinstance(item, dict) or item.get('status') != 'available'
                or item.get('is_supported_by_plan') is False or item.get('redeemed_at') or item.get('redeem_started_at')
                or not isinstance(item.get('id'), str) or not item['id']):
            continue
        try:
            dt = datetime.fromisoformat(item['expires_at'].replace('Z', '+00:00'))
            if dt.tzinfo is not None and dt.timestamp() > now:
                eligible = item.get('reset_type') == 'codex_rate_limits' and item.get('is_supported_by_plan') is True
                valid[item['id']] = (dt.timestamp(), eligible)
        except (AttributeError, KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
    return tuple((ts, key, eligible) for key, (ts, eligible) in sorted(valid.items(), key=lambda pair: (pair[1][0], pair[0]))[:count])


def _reset_expiries(payload, now):
    return tuple(ts for ts, _, _ in _reset_credits(payload, now))


_CREDITS_URL = 'https://chatgpt.com/backend-api/wham/rate-limit-reset-credits'
_reset_lock = threading.Lock()
_reset_cache = {}
_reset_pending = set()


def _reset_headers(request):
    if not request or request['provider'] != 'openai-codex':
        return None
    try:
        from agent.codex_headers import codex_account_headers
        token = request['api_key']
        headers = codex_account_headers(token)
        if token and headers.get('ChatGPT-Account-ID'):
            return {**headers, 'Authorization': 'Bearer ' + token, 'User-Agent': 'codex-cli'}
    except (ImportError, ValueError, TypeError, AttributeError, RuntimeError):
        pass
    return None


def _read_credits(headers):
    import httpx
    response = httpx.get(_CREDITS_URL, headers=headers, timeout=6, follow_redirects=False)
    if response.status_code != 200:
        raise ValueError('Credit inventory unavailable')
    data = response.json()
    if (not isinstance(data, dict) or type(data.get('available_count')) is not int
            or not isinstance(data.get('credits'), list)):
        raise ValueError('Invalid credit inventory')
    return _reset_credits(data, time.time())


def _digest(*parts):
    return sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def _summaries(credits):
    # Never keep credit IDs in the cache or send them to either renderer.
    return tuple((ts, _digest(cid) if eligible else None) for ts, cid, eligible in credits)


def _offer(entry_id, headers, summary, week):
    if not summary[1] or not week or week[0] <= 0 or week[1] <= time.time() + 30:
        return None
    return _digest(entry_id, headers['ChatGPT-Account-ID'], summary, week[1])


def _manual_resets(request, entry_id, now, due, snap):
    headers = _reset_headers(request)
    if not headers:
        return None, None
    key = sha256(request['api_key'].encode()).digest()
    with _reset_lock:
        until, summaries = _reset_cache.get(key, (0, ()))
        clock = time.monotonic()
        if until <= clock and key not in _reset_pending:
            due[key] = headers
        if until + 30 <= clock:
            return None, None
    active = [item for item in summaries if item[0] > now]
    if not active:
        return None, None
    return {'count': len(active), 'expires_at': active[0][0]}, _offer(entry_id, headers, active[0], _week(snap))


def _refresh_resets(due):
    # Claim only after the inventory was built, rechecking for concurrent polls.
    with _reset_lock:
        clock = time.monotonic()
        due = {key: headers for key, headers in due.items()
               if key not in _reset_pending and _reset_cache.get(key, (0, ()))[0] <= clock}
        if not due:
            return
        _reset_pending.update(due)

    def refresh():
        for key, headers in due.items():
            expiries = ()
            try:
                expiries = _summaries(_read_credits(headers))
            except Exception:
                pass  # Optional GET: no provider errors or account identifiers in the UI/log.
            with _reset_lock:
                if len(_reset_cache) >= 512 and key not in _reset_cache:
                    _reset_cache.pop(next(iter(_reset_cache)))
                _reset_cache[key] = (time.monotonic() + 120, expiries)
                _reset_pending.discard(key)

    try:
        threading.Thread(target=refresh, daemon=True, name='agent-model-resets').start()
    except RuntimeError:
        with _reset_lock:
            _reset_pending.difference_update(due)


def _reset_request(entry_id):
    from agent.credential_pool import PooledCredential
    from hermes_cli.auth import read_credential_pool
    provider = 'openai-codex'
    rows = [r for r in read_credential_pool(provider) if r.get('id') == entry_id]
    if len(rows) != 1:
        return None
    entry = PooledCredential.from_dict(provider, rows[0])
    if entry.last_status in ('dead', 'suspended') or entry.last_error_reason == 'parked':
        return None
    return _usage_snapshot(entry, [])[1]  # Enforces OAuth and official endpoints.


def _live_week(request):
    from agent.account_usage import fetch_account_usage
    return _week(fetch_account_usage(**request, read_only=True))


def _week(snap):
    if not snap or snap.unavailable_reason or not isinstance(snap.raw, dict) or snap.raw.get('error'):
        return None
    limit = snap.raw.get('rate_limit')
    if not isinstance(limit, dict):
        return None
    for key in ('primary_window', 'secondary_window'):
        window = limit.get(key)
        if not isinstance(window, dict) or window.get('limit_window_seconds') != 604800:
            continue
        deadline, used = number(window.get('reset_at')), number(window.get('used_percent'))
        if deadline and deadline > time.time() and used is not None and 0 <= used <= 100:
            return used, deadline
    return None


def reset_weekly(root, entry_id, offer, directory):
    """Consume only the reviewed credit. Never substitute a new credit or retry a POST."""
    import httpx
    import uuid
    from hermes_cli.auth import clear_codex_pool_quota_cooldowns

    if management_block(root):
        return 'restricted'
    request = _reset_request(entry_id)
    headers = _reset_headers(request)
    if not headers:
        return 'changed'
    key = sha256(request['api_key'].encode()).digest()
    with _reset_lock:
        if key in _reset_pending:
            return 'busy'
        _reset_pending.add(key)
        _reset_cache.pop(key, None)
    summaries = ()
    try:
        week = _live_week(request)
        if not week or week[0] <= 0:
            return 'no_week'
        credits = _read_credits(headers)
        summaries = _summaries(credits)
        if not credits or _offer(entry_id, headers, summaries[0], week) != offer:
            return 'changed'
        expiry, credit_id, _ = credits[0]
        if _reset_request(entry_id) != request or expiry <= time.time():
            return 'changed'
        # Cross-process, single-attempt receipt. Even a lost HTTP reply must not
        # let another window (or a restart) submit a new UUID for this credit.
        directory.mkdir(parents=True, exist_ok=True)
        receipt = directory / (_digest(credit_id) + '.json')
        attempt = str(uuid.uuid4())
        try:
            with receipt.open('x', encoding='utf-8') as file:
                json.dump({'request': attempt, 'expires_at': expiry}, file)
        except FileExistsError:
            return 'attempted'
        summaries = ()
        code = None
        try:
            # Don't race natural renewal or expiry while the provider processes the request.
            if min(expiry, week[1]) <= time.time() + 30:
                receipt.unlink()
                return 'changed'
            response = httpx.post(_CREDITS_URL + '/consume', headers=headers, timeout=15,
                                  follow_redirects=False, json={'credit_id': credit_id, 'redeem_request_id': attempt})
            code = response.json().get('code') if response.status_code == 200 else None
            if code not in ('reset', 'already_redeemed', 'no_credit', 'nothing_to_reset'):
                return 'unconfirmed'
            _write_json(receipt, {'request': attempt, 'expires_at': expiry, 'outcome': code})
            if code in ('no_credit', 'nothing_to_reset'):
                receipt.unlink()
                return code
            if code == 'reset':
                clear_codex_pool_quota_cooldowns(request['api_key'])
            after = _live_week(request)
            remaining = _read_credits(headers)
            summaries = _summaries(remaining)
            verified = (code == 'reset' and after is not None and after[0] < week[0]
                        and all(c[1] != credit_id for c in remaining))
            return {'outcome': code, 'verified': verified}
        except Exception:
            if code in ('reset', 'already_redeemed'):
                return {'outcome': code, 'verified': False}
            return 'unconfirmed'
    finally:
        with _reset_lock:
            if summaries:
                _reset_cache[key] = (time.monotonic() + 120, summaries)
            _reset_pending.discard(key)


def _refresh_inventory(requests):
    from agent import account_usage_cache as cache

    if not _diagnostics_supported(cache):
        cache.refresh_account_usage_entries_async(requests)
        return
    due = []
    for request in requests:
        key = cache._key(request['provider'], request['identity_id'], request['base_url'])
        if cache._claim_refresh(key, time.monotonic()):
            due.append((key, request))
    if not due:
        return

    def refresh():
        try:
            for key, request in due:
                faults = []
                try:
                    cache._refresh_claimed(request['provider'], key, base_url=request['base_url'],
                                           api_key=request['api_key'], identity_id=request['identity_id'],
                                           read_only=True, on_error=lambda exc: faults.append(_fetch_diagnosis(exc)))
                except Exception:
                    faults.append(_USAGE_ERROR)
                with cache._lock:
                    _usage_faults.pop(key, None)
                    if faults and key in cache._failed:
                        if len(_usage_faults) >= 512:
                            _usage_faults.pop(next(iter(_usage_faults)))
                        _usage_faults[key] = (cache._failed[key], faults[0])
        finally:
            for key, _ in due:
                cache._release_refresh(key)

    try:
        threading.Thread(target=copy_context().run, args=(refresh,), daemon=True, name='agent-model-usage').start()
    except RuntimeError:
        for key, _ in due:
            cache._release_refresh(key)


def _usage_failure(request, snap):
    if request is None:
        return None
    if snap is not None:
        raw = snap.raw if isinstance(snap.raw, dict) else {}
        if snap.unavailable_reason or raw.get('error'):
            return _payload_diagnosis(None, raw, snap.unavailable_reason)
        limit = raw.get('rate_limit')
        if isinstance(limit, dict):
            if limit.get('limit_reached') is True:
                return _RATE_LIMITED
            if limit.get('allowed') is False:
                return 'Error', 'The provider reports that usage is not allowed.'
    from agent import account_usage_cache as cache

    if not _diagnostics_supported(cache):
        return None
    key = cache._key(request['provider'], request['identity_id'], request['base_url'])
    with cache._lock:
        failed = cache._failed.get(key)
        if failed is None:
            return None
        if cache._rate_limited_until.get(key, 0) > time.monotonic():
            return 'Unknown', 'Usage checks are throttled. Account quota is unverified.'
        stamp, diagnosis = _usage_faults.get(key, (None, None))
        if time.monotonic() - failed <= cache.SNAPSHOT_STALE_AFTER_S:
            return diagnosis if failed == stamp else _UNKNOWN
    return _UNKNOWN


def _account_health(entry, parked, until, now, quota_limit, measured, bots, failure, *, for_delete=False):
    """Project health without altering native selection. Deletion uses the stricter backup check."""
    if parked or entry.last_error_reason == 'parked':
        return 'Parked', None
    code = entry.last_error_code
    # Hermes can retain the previous quota classification after marking a login OK.
    # account_limit() maps spent usage windows to 'billing' for rotation. Ignore
    # that tag for a deletion backup only with fresh, positive quota evidence.
    reason = entry.extra.get('failure_reason')
    if entry.last_status == 'ok' and (reason == 'rate_limit' or (reason == 'billing' and not for_delete)):
        reason = None
    # Native Codex quota clearing sets last_status to None but leaves old extras.
    if (entry.provider == 'openai-codex' and entry.last_status in (None, 'ok')
            and not (code or entry.last_error_message or entry.last_error_reason)
            and measured and not failure and reason in ('rate_limit', 'billing')):
        reason = None
    signals = (entry.last_error_reason, entry.last_error_message, reason)
    diagnosis = _diagnosis(code, *signals)
    if _SUSPENDED in (diagnosis, failure) or entry.last_status == 'suspended':
        return _SUSPENDED
    if entry.last_status == 'dead' or not entry.runtime_api_key.strip() or _SIGN_IN in (diagnosis, failure):
        return _SIGN_IN if entry.auth_type == 'oauth' else ('Error', 'Check the API key or credential source.')
    if diagnosis:
        return diagnosis
    cooling = until is not None and until > now
    paused = cooling or (until is None and entry.last_status == 'exhausted')
    if paused and (code is None or str(code) == '429'):
        return 'Rate-Limited', None
    if paused or (entry.last_status != 'exhausted' and (
            entry.last_status not in (None, '', 'ok') or code or any(signals))):
        # Only disclose a validated HTTP status, never provider text or arbitrary codes.
        if re.fullmatch(r'[45][0-9]{2}', str(code)):
            if str(code).startswith('5'):
                return 'Error', f'Hermes recorded HTTP {code} (server error). Retry later.'
            if str(code) == '402':
                return 'Error', 'Hermes recorded HTTP 402. Check plan limits and billing.'
            return 'Error', f'Hermes recorded HTTP {code}. Check the failed request.'
        if reason == 'billing':
            return 'Error', 'Hermes recorded a quota or billing issue. Check plan limits.'
        return 'Error', 'Hermes recorded a failure; cause unknown. Check the agent log.'
    if quota_limit:
        return 'Rate-Limited', None
    if failure:
        return failure
    if not measured:
        return _UNKNOWN
    return ('Active' if bots else 'Available'), None


def inventory(root, live, api, block=None, *, homes=(), claude=None):
    from agent.credential_persistence import is_borrowed_credential_source
    from agent.credential_pool import PooledCredential, _exhausted_until
    from hermes_cli.auth import read_credential_pool

    now = time.time()
    active = {}
    for item in live:
        if item['id']:
            bot = {'name': item['name'], 'model': item['model']}
            if item['inferred']:
                bot['inferred'] = True
            active.setdefault((item['provider'], item['id']), []).append(bot)
    tokens = _account_tokens(root, now)
    matched = {}
    meta = _json(root / 'account-pool-parking.json', 1 << 20).get('parked', [])
    parked = {(r.get('_provider'), r.get('id')) for r in meta if isinstance(r, dict)
              and isinstance(r.get('_provider'), str) and isinstance(r.get('id'), str)} if isinstance(meta, list) else set()
    privacy = _json(root / 'account-pool.json', 1 << 20).get('mask_emails') is True
    requests, rows, reset_due = [], [], {}
    rotation = 'native'
    with home_scope(root):
        claude = claude or ClaudeLogins(root)
        pools = dict(read_credential_pool())
        detached = None
        if not pools.get('anthropic'):
            detached = claude.detached(homes or (root,))
            if detached:
                pools['anthropic'] = [{'id': claude.reference}]
        for provider, entries in pools.items():
            if not PROVIDER.fullmatch(provider) or not isinstance(entries, list):
                continue
            for raw in entries:
                if not isinstance(raw, dict) or not ENTRY_ID.fullmatch(str(raw.get('id', ''))):
                    continue
                borrowed = provider == 'anthropic' and detached is not None
                entry = detached if borrowed else PooledCredential.from_dict(provider, raw)
                if api is None and is_borrowed_credential_source(entry.source, provider):
                    borrowed = True
                snap = request = monthly = None
                metered = provider == GROK
                try:
                    entry = claude.hydrate(entry, raw, homes or (root,))
                    snap, request = _usage_snapshot(entry, requests)
                    failure = _usage_failure(request, snap)
                    # Codex reports spent limits in a successful usage response. Keep its
                    # current windows for display without clearing the rotation block.
                    show_quota = not failure or (provider == 'openai-codex' and failure == _RATE_LIMITED)
                    weekly, session, fetched, quota_limit = _quotas(entry, snap if show_quota else None, now)
                    if metered:
                        failure = None
                        windows = _grok_windows(entry)
                        weekly, session, monthly = (windows.get(k) for k in ('weekly', 'session', 'monthly'))
                        fetched = now
                        quota_limit = any(w['remaining'] <= 0 for w in windows.values())
                except (ImportError, ValueError, TypeError, OSError, RuntimeError, AttributeError):
                    weekly, session, fetched, quota_limit = None, None, None, False
                    failure = _USAGE_ERROR
                key = (provider, entry.id)
                bots = active.get(key, [])
                until = _exhausted_until(entry)
                status, reason = _account_health(entry, key in parked, until, now, quota_limit,
                                                 weekly or session or metered, bots, failure)
                if metered and quota_limit and status == 'Rate-Limited':
                    spent = [k for k, w in windows.items() if w['remaining'] <= 0]
                    reason = 'Your ' + ' and '.join({'session': '5-hour'}.get(k, k) for k in spent) + ' limit is reached.'
                label = str(entry.label or entry.id)
                # Tracker labels are not unique IDs. Suppress both totals on a
                # collision instead of charging the same calls to two accounts.
                tracker_key = (provider, label)
                usage = tokens.get(tracker_key)
                if tracker_key in matched:
                    matched[tracker_key]['tokens'] = usage = None
                # Labels are metadata, but never echo an accidentally pasted credential.
                secrets = (entry.access_token, entry.refresh_token, entry.agent_key)
                if privacy and '@' in label or any(s and s in label for s in secrets):
                    label = entry.id
                resets = offer = None
                if block is None and entry.last_status != 'dead':
                    resets, offer = _manual_resets(request, entry.id, now, reset_due, snap)
                if status not in ('Active', 'Available', 'Rate-Limited', 'Unknown'):
                    offer = None
                rows.append({'id': entry.id, 'provider': provider, 'label': label[:128], '_priority': entry.priority,
                             'login': 'oauth' if entry.auth_type == 'oauth' else 'api-key',
                             'read_only': borrowed,
                             'can_delete': not borrowed and block is None and (
                                 api is not None or _independent_login(entry, parked)),
                             'in_rotation': status in ('Available', 'Active'),
                             'status': status, 'reason': reason, 'health_detail': reason,
                             'weekly': weekly, 'session': session, 'monthly': monthly,
                             'can_limit': metered and block is None,
                             'manual_resets': resets, 'reset_offer': offer,
                             'cooldown_until': until if status == 'Rate-Limited' and until and until > now else None,
                             'usage_at': fetched, 'bots': bots, 'tokens': usage})
                matched[tracker_key] = rows[-1]
        if reset_due:
            _refresh_resets(reset_due)
        if requests:
            _refresh_inventory(requests)
        if api is not None:
            try:
                rotation = 'scheduled' if api._timer().get('active') else 'native'
            except (Exception, SystemExit):
                rotation = 'unknown'
    managed = api is not None and block is None
    accounts = rank_accounts(rows, now)
    for row in accounts:
        row.pop('_priority')
    return {'accounts': accounts, 'rotation': rotation, 'management': managed,
            'can_park': block is None,
            'can_add_key': block is None and _has_grok_profile(),
            'management_note': block,
            'signin': signin_options(api) if managed and supports_signin(api) else []}


def standings(root, homes=()):
    """Inventory rows plus the weekly window each account is ranked by. Read-only."""
    now = time.time()
    rows = inventory(root, [], None, 'Read-only.', homes=homes)['accounts']
    return [{**row, 'ranked_week': weekly_view(row['weekly'], row.get('monthly'), now)} for row in rows]


def has_api_key():
    from hermes_cli.auth import read_credential_pool
    return any(isinstance(r, dict) for r in read_credential_pool(GROK))


# ---- park / unpark -------------------------------------------------------------------------------

# Non-secret account-wide cooldown fields saved while a park overrides them.
_HELD_FIELDS = ('last_status_at', 'last_error_code', 'last_error_reason', 'last_error_reset_at')
_HELD_EXTRA = ('failure_reason', 'cooldown_kind')


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding='utf-8')
    tmp.replace(path)


def _usable(entry, now, parked):
    """Selectable right now for at least some model: signed in, not parked, no account-wide cooldown
    and no exhausted quota window. Model-scoped cooldowns don't make a whole account unusable."""
    from agent.credential_pool import _exhausted_until

    if not (entry.runtime_api_key or '').strip():
        return False  # A missing env-backed secret leaves a metadata-only row.
    if entry.last_status == 'dead' or (entry.provider, entry.id) in parked or entry.last_error_reason == 'parked':
        return False
    until = _exhausted_until(entry)
    if until is not None and until > now:
        return False
    try:
        return not _quota_for_entry(entry, now, [])[3]
    except (ImportError, ValueError, TypeError, OSError):
        return True


def _pooled_keys():
    from hermes_cli.auth import read_credential_pool
    keys = (r.get('access_token') for r in read_credential_pool(GROK) if isinstance(r, dict))
    return {key.strip() for key in keys if isinstance(key, str) and key.strip()}


def pooled_key(entry_id):
    from hermes_cli.auth import read_credential_pool
    row = next((r for r in read_credential_pool(GROK) if isinstance(r, dict) and r.get('id') == entry_id), {})
    return str(row.get('access_token') or '').strip() or None


def share_keys(homes, keys):
    """Drop the copies of shared *keys* that profiles hold, so those profiles read the shared pool again.

    Hermes copies the whole pool into a profile when a key hits a limit there. The copy keeps its own
    cooldown and hides later changes to the shared pool. Keys that exist only in a profile stay.
    """
    from agent.credential_pool import _profile_owns_pool_provider
    from hermes_cli.auth import _auth_store_lock, read_credential_pool, write_credential_pool
    for home in homes:
        with home_scope(home):
            if not (Path(home) / 'auth.json').is_file() or not _profile_owns_pool_provider(GROK):
                continue
            with _auth_store_lock():
                rows = [r for r in read_credential_pool(GROK) if isinstance(r, dict)]
                copies = [r for r in rows if str(r.get('access_token') or '').strip() in keys]
                if copies:
                    write_credential_pool(GROK, [r for r in rows if r not in copies],
                                          removed_ids=[r.get('id') for r in copies])


def sweep_keys(root, homes):
    """Undo what an agent that was running during a change wrote back from memory: a deleted key, or
    the cooldown of a limit that has since been raised. Cheap when nothing was ever deleted or limited."""
    book = ledger(root)
    if not book.path.is_file():
        return
    retired, mark = book.retired(), budget().fingerprint
    with home_scope(root):
        shared = _pooled_keys()
    gone = {key for key in shared if mark(key) in retired}
    if gone:
        share_keys([root], gone)
    for home in homes:
        if home == root or not (Path(home) / 'auth.json').is_file():
            continue
        with home_scope(home):
            from agent.credential_pool import _profile_owns_pool_provider
            from hermes_cli.auth import read_credential_pool
            rows = read_credential_pool(GROK) if _profile_owns_pool_provider(GROK) else []
        stale = set()
        for row in rows:
            key = str(row.get('access_token') or '').strip() if isinstance(row, dict) else ''
            if key and (mark(key) in retired or (
                    key in shared and row.get('last_error_reason') == 'grok_limit_reached'
                    and all(w['remaining'] is None or w['remaining'] > 0 for w in book.windows(mark(key)).values()))):
                stale.add(key)
        if stale:
            share_keys([home], stale)


def add_api_key(root, label, key, limits, homes=()):
    """Verify, then store one Grok Build key in the shared pool. Limits are saved first, so the key
    is never usable without them. Returns an error code or ``None``."""
    from uuid import uuid4

    from agent.credential_pool import PooledCredential, load_pool
    from hermes_cli.auth import read_credential_pool

    profile = grok_profile()
    if profile is None:
        return 'no-provider'
    if any((r.get('access_token') or '').strip() == key for r in read_credential_pool(GROK) if isinstance(r, dict)):
        return 'duplicate'
    if not profile.fetch_models(api_key=key, timeout=30):
        return 'rejected'
    ledger(root).set_limits(budget().fingerprint(key), limits)
    ledger(root).retire(budget().fingerprint(key), False)
    entry_id = uuid4().hex[:6]
    load_pool(GROK).add_entry(PooledCredential(
        provider=GROK, id=entry_id, label=label, auth_type='api_key', priority=0, source='manual',
        access_token=key, base_url=profile.base_url))
    share_keys([h for h in homes if h != root], _pooled_keys())
    return None if any(r.get('id') == entry_id for r in read_credential_pool(GROK)) else 'conflict'


def set_api_limits(root, entry_id, limits, homes=()):
    """Change one key's limits and lift the cooldown our own limit caused, never a provider's."""
    from agent.credential_pool import PooledCredential, load_pool
    from hermes_cli.auth import read_credential_pool

    raw = next((r for r in read_credential_pool(GROK) if isinstance(r, dict) and r.get('id') == entry_id), None)
    if raw is None:
        return 'missing'
    entry = PooledCredential.from_dict(GROK, raw)
    if not (entry.runtime_api_key or '').strip():
        return 'missing'
    ledger(root).set_limits(budget().fingerprint(entry.runtime_api_key), limits)
    if entry.last_status == 'exhausted' and entry.last_error_reason == 'grok_limit_reached':
        load_pool(GROK).reset_status(entry_id)
    share_keys([h for h in homes if h != root], {entry.runtime_api_key.strip()})
    return None


def _codex_aliases(entry, entries):
    """Only a matching grant can own the canonical device_code seeder.

    A manual add may mirror the singleton under a different ID. A shared label,
    email, or source alone is not evidence of the same login.
    """
    from hermes_cli.auth import get_provider_auth_state

    if entry.provider != 'openai-codex' or entry.source not in ('device_code', 'manual:device_code'):
        return set()
    tokens = (get_provider_auth_state(entry.provider) or {}).get('tokens') or {}
    field = 'refresh_token' if tokens.get('refresh_token') else 'access_token'
    grant = tokens.get(field)
    if not grant or getattr(entry, field) != grant:
        return set()
    return {e.id for e in entries if e.source in ('device_code', 'manual:device_code')
            and getattr(e, field) == grant}


def _independent_login(entry, parked):
    # OAuth browser adds are separate logins, not aliases of the shared device_code
    # grant. Never use this path for a seeder, external credential or companion hold.
    return (entry.source in ('manual', 'manual:loopback_pkce') and
            (entry.provider, entry.id) not in parked and entry.last_error_reason != 'parked')


def _backup_for_delete(entry, now, parked):
    # A failed login can still have a nonempty token and a saved 'ok' status.
    # Never rely on such a row to justify deleting a working alternative.
    if not _usable(entry, now, parked):
        return False
    snap, request = _usage_snapshot(entry, [])
    failure = _usage_failure(request, snap)
    weekly, session, _, exhausted = _quotas(entry, snap, now)
    measured = not failure and bool(weekly or session)
    status, _ = _account_health(entry, False, None, now, exhausted, measured, [], failure, for_delete=True)
    return status not in ('Sign-in required', 'Suspended', 'Rate-Limited', 'Error')


def delete_independent_login(root, provider, entry_id):
    """Remove one persisted manual entry when the optional companion isn't loaded."""
    from agent.credential_pool import PooledCredential
    from hermes_cli.auth import _auth_store_lock, read_credential_pool, write_credential_pool

    if management_block(root):
        return 'restricted'
    with _auth_store_lock():
        raw = read_credential_pool(provider)
        ids = [r['id'] for r in raw]
        if entry_id not in ids:
            return 'missing'
        if len(set(ids)) != len(ids):
            return 'conflict'
        meta = _json(root / 'account-pool-parking.json', 1 << 20)
        parked = {(p.get('_provider'), p.get('id')) for p in meta.get('parked', [])}
        entries = [PooledCredential.from_dict(provider, r) for r in raw]
        target = entries[ids.index(entry_id)]
        if not _independent_login(target, parked):
            return 'restricted'
        now = time.time()
        if provider != GROK and _usable(target, now, parked) and not any(
                e.id != entry_id and _backup_for_delete(e, now, parked) for e in entries):
            return 'last'
        keep = [r for r in raw if r['id'] != entry_id]
        write_credential_pool(provider, keep, removed_ids=[entry_id])
        if [r['id'] for r in read_credential_pool(provider)] != [r['id'] for r in keep]:
            return 'conflict'
    return None


def delete_account(api, provider, entry_id, held_path):
    """Remove the confirmed shared login, including its exact singleton mirror. Never treat a stale ID as a label/index,
    or erase credentials in another application or the user's environment."""
    from agent.credential_sources import find_removal_step
    from hermes_cli.auth import read_credential_pool, suppress_credential_source

    core = api.core
    with api._exclusive():
        if not any(r.get('id') == entry_id for r in read_credential_pool(provider) if isinstance(r, dict)):
            return 'missing'
        pool = core._pool(provider)
        parks = core._read_parked()
        listed = {(p.get('_provider'), p.get('id')) for p in parks}
        with pool._lock:
            entries = pool.entries()
            matches = [e for e in entries if e.id == entry_id]
            if len(matches) != 1 or pool.provider != provider:
                return 'missing'
            entry = matches[0]
            aliases = _codex_aliases(entry, entries)
            targets = aliases | {entry_id}
            now = time.time()
            if provider != GROK and any(e.id in targets and _usable(e, now, listed) for e in entries) and not any(
                    e.id not in targets and _backup_for_delete(e, now, listed) for e in entries):
                return 'last'
            # Suppress only an actual seed source, never every manual login.
            if aliases:
                suppress_credential_source(provider, 'device_code')
            elif not entry.source.startswith('manual:') and find_removal_step(provider, entry.source):
                suppress_credential_source(provider, entry.source)
            for target in targets:
                index = next((i for i, e in enumerate(pool.entries(), 1) if e.id == target), None)
                if index is None:
                    return 'conflict'
                removed = pool.remove_index(index)
                if not removed or removed.id != target:
                    return 'conflict'
        if any(r.get('id') in targets for r in read_credential_pool(provider)):
            return 'conflict'
        keep = [p for p in parks if p.get('_provider') != provider or p.get('id') not in targets]
        if len(keep) != len(parks):
            core._write_parked(keep)
        held = _json(held_path, 1 << 20)
        keys = {f'{provider}:{target}' for target in targets}
        if keys.intersection(held):
            _write_json(held_path, {k: v for k, v in held.items() if k not in keys})
        core._log(provider, 'remove', 'Removed a shared account from Agent Model.')
    return None


def _save_cooldown(entry, now, held_path, held):
    from agent.credential_pool import _exhausted_until
    key = f'{entry.provider}:{entry.id}'
    until = _exhausted_until(entry)
    if until is not None and until > now:
        held[key] = {
            **{k: getattr(entry, k, None) for k in _HELD_FIELDS},
            'last_error_reset_at': until,
            'extra': {k: entry.extra[k] for k in _HELD_EXTRA if isinstance(entry.extra.get(k), (str, int, float))}}
    elif key in held:
        del held[key]  # Previous hold was released outside Agent Model.
    else:
        return
    _write_json(held_path, held)


def _released_entry(entry, prior, now):
    """Restore a running cooldown or clear just the park, never model limits or entitlement benches."""
    from dataclasses import fields
    from agent.credential_pool_admin import _cleared_status_copy

    waits = []
    prior = prior if isinstance(prior, dict) else {}
    if number(prior.get('last_error_reset_at')) and prior['last_error_reset_at'] > now:
        waits.append(prior['last_error_reset_at'])
    week, session, _, _ = _quota_for_entry(entry, now, [])
    waits += [q['reset_at'] for q in (week, session)
              if q and q['remaining'] <= 0 and q['reset_at'] and q['reset_at'] > now]
    if waits:
        # A newer status time wins Hermes' recency merge; no reset marker is written.
        extra = {k: v for k, v in entry.extra.items() if k not in _HELD_EXTRA}
        saved = prior.get('extra') or {}
        extra.update({k: saved[k] for k in _HELD_EXTRA if k in saved})
        return replace(entry, last_status='exhausted', last_status_at=now,
                       last_error_code=prior.get('last_error_code') or 429,
                       last_error_reason=prior.get('last_error_reason') or 'rate_limit_error',
                       last_error_message=None, last_error_reset_at=max(waits), extra=extra)
    names = {f.name for f in fields(entry)}
    model_state = {k: getattr(entry, k) for k in ('model_cooldowns', 'model_cooldown_kinds') if k in names}
    return replace(_cleared_status_copy(entry), **model_state)


def _native_park(provider, entry_id, held_path, parked):
    """Edit only persisted status under the native lock. Never seed, refresh or rotate credentials."""
    from agent.credential_persistence import is_borrowed_credential_source
    from agent.credential_pool import PooledCredential
    from hermes_cli.auth import _auth_store_lock, read_credential_pool, write_credential_pool
    from hermes_constants import get_default_hermes_root

    root = Path(get_default_hermes_root())
    if management_block(root):
        return {'ok': False, 'error': 'scope'}
    with _auth_store_lock():
        raw = read_credential_pool(provider)
        ids = [r['id'] for r in raw]
        if entry_id not in ids:
            return {'ok': False, 'error': 'missing'}
        if len(set(ids)) != len(ids):
            return {'ok': False, 'error': 'conflict'}
        entries = [PooledCredential.from_dict(provider, r) for r in raw]
        index = ids.index(entry_id)
        entry = entries[index]
        if is_borrowed_credential_source(entry.source, provider) or (
                parked and entry.last_status in ('dead', 'suspended')):
            return {'ok': False, 'error': 'unavailable'}
        marked = entry.last_status == 'exhausted' and entry.last_error_reason == 'parked'
        # Keep the optional 4.x list in sync: a later balance releases any unlisted park.
        path = root / 'account-pool-parking.json'
        meta = _json(path, 1 << 20) if path.exists() else {'version': 4, 'parked': []}
        parks = meta.get('parked')
        if meta.get('version', 4) != 4 or not isinstance(parks, list):
            return {'ok': False, 'error': 'conflict'}
        listed = {(p['_provider'], p['id']) for p in parks}
        keep = [p for p in parks if (p['_provider'], p['id']) != (provider, entry_id)]
        now = time.time()
        key = f'{provider}:{entry_id}'
        held = _json(held_path, 1 << 20, strict=True) if held_path.exists() else {}
        if held is None or (key in held and not isinstance(held[key], dict)):
            return {'ok': False, 'error': 'conflict'}
        cleared = None
        if parked:
            if marked and (provider, entry_id) in listed:
                return {'ok': True}
            if _usable(entry, now, listed) and not any(
                    e.id != entry_id and _backup_for_delete(e, now, listed) for e in entries):
                return {'ok': False, 'error': 'last'}
            if not marked:
                _save_cooldown(entry, now, held_path, held)
            keep.append({'_provider': provider, 'id': entry_id, 'label': entry_id,
                         '_by': 'agent-model', '_parked_at': now})
            # No renewal timer. A 429 or quota-shaped message would let the Codex probe lift the hold.
            raw[index] = dict(raw[index], last_status='exhausted', last_status_at=now,
                              last_error_code=None, last_error_message=None, last_error_reason='parked',
                              last_error_reset_at=4070908800.0)  # 2099-01-01 UTC
        elif marked:
            released = _released_entry(entry, held.get(key), now)
            # Patch status only: serializing an entire hydrated entry can drop opaque fields.
            row = raw[index].copy()
            for field in ('last_status', 'last_error_message', 'status_cleared_at', *_HELD_FIELDS):
                row[field] = getattr(released, field)
            for field in _HELD_EXTRA:
                if field in released.extra:
                    row[field] = released.extra[field]
                else:
                    row.pop(field, None)
            raw[index] = row
            if released.last_status is None:
                cleared = [entry_id]  # Otherwise the recency merge puts the park back.
        elif len(keep) == len(parks):
            return {'ok': False, 'error': 'not-parked'}
        _write_json(path, dict(meta, parked=keep))
        try:
            if parked or marked:  # Never clear a newer failure that displaced a hold.
                write_credential_pool(provider, raw, status_cleared_ids=cleared)
                if read_credential_pool(provider) != raw:
                    _write_json(path, meta)
                    return {'ok': False, 'error': 'conflict'}
        except Exception:
            _write_json(path, meta)
            raise
        if not parked and key in held:
            del held[key]
            _write_json(held_path, held)
    return {'ok': True}


def park(api, provider, entry_id, held_path):
    """Park through Hermes, coordinating with the admitted 4.x companion when present.

    The account-wide cooldown the park overrides is kept in ``held_path`` (no secrets) so unpark can
    restore it. Returns ``{'ok': bool, 'error': str}``.
    """
    if api is None:
        return _native_park(provider, entry_id, held_path, True)
    core = api.core
    with api._exclusive():
        parks = core._read_parked()
        listed = {(p.get('_provider'), p.get('id')) for p in parks}
        pool = core._pool(provider)
        with pool._lock:
            entries = pool.entries()
            entry = next((e for e in entries if e.id == entry_id), None)
            if entry is None:
                return {'ok': False, 'error': 'missing'}
            if (provider, entry_id) in listed or core._park_mark(entry):
                return {'ok': True}
            now = time.time()
            if _usable(entry, now, listed) and not any(
                    e.id != entry_id and _usable(e, now, listed) for e in entries):
                return {'ok': False, 'error': 'last'}
            _save_cooldown(entry, now, held_path, _json(held_path, 1 << 20))
            item = {'_provider': provider, 'id': entry_id, 'label': entry.label, '_parked_at': now,
                    '_parked_at_h': time.strftime('%Y-%m-%d %H:%M'), '_by': 'agent-model'}
            core._write_parked(parks + [item])  # list first: balance re-applies any park it lists
            if not core._hold(pool, entry_id, core._hold_until(item)):
                core._write_parked(parks)
                return {'ok': False, 'error': 'hold'}
        core._log(provider, 'park', f'Parked account {entry_id} from Agent Model.')
    return {'ok': True}


def unpark(api, provider, entry_id, held_path):
    """Release a park, keeping model cooldowns and their kinds, and restoring an account-wide cooldown
    that is still running (saved at park time, or an exhausted quota window seen since).

    account-pool 4.x unpark uses ``reset_status``, which also wipes entitlement benches and
    model rate limits; this uses the same locked pool mutation without losing them.
    """
    if api is None:
        return _native_park(provider, entry_id, held_path, False)

    core = api.core
    key = f'{provider}:{entry_id}'
    with api._exclusive():
        parks = core._read_parked()
        keep = [p for p in parks if (p.get('_provider'), p.get('id')) != (provider, entry_id)]
        pool = core._pool(provider)
        with pool._lock:
            entry = next((e for e in pool.entries() if e.id == entry_id), None)
            if entry is None or (len(parks) == len(keep) and not core._park_mark(entry)):
                return {'ok': False, 'error': 'missing' if entry is None else 'not-parked'}
            held = _json(held_path, 1 << 20)
            core._write_parked(keep)
            try:
                if core._park_mark(entry):
                    released = _released_entry(entry, held.get(key), time.time())
                    pool._replace_entry(entry, released)
                    if released.last_status is None:
                        pool._persist(status_cleared_ids=[entry_id])
                    else:
                        pool._persist()
            except Exception:
                core._write_parked(parks)
                raise
            if key in held:
                held.pop(key)
                _write_json(held_path, held)
        core._log(provider, 'unpark', f'Unparked account {entry_id} from Agent Model.')
    return {'ok': True}


# ---- sign-in ------------------------------------------------------------------------------------

_SIGNIN_LOCK = threading.Lock()


def _suppressed(provider):
    from hermes_cli.auth import suppressed_credential_sources
    return sorted(suppressed_credential_sources(provider))


def reconcile_signins(api, root, path):
    """Re-suppress credential sources a cancelled, failed or abandoned sign-in un-suppressed.

    ``hermes auth add`` clears every suppression for its provider before it authorizes. A pending
    record (source names only) lives in ``path`` until the flow succeeds, so this also repairs
    state after a dashboard restart.
    """
    from hermes_cli.auth import is_source_suppressed, suppress_credential_source

    with _SIGNIN_LOCK:
        pending = _json(path, 1 << 20)
        if not pending:
            return
        expire = getattr(api, '_expire_flows', None)
        if callable(expire):
            expire()
        stale = {fid: rec for fid, rec in pending.items() if fid not in api._FLOWS}
        if not stale:
            return
        with home_scope(root):
            for rec in stale.values():
                provider = rec.get('provider') if isinstance(rec, dict) else None
                if not isinstance(provider, str) or not PROVIDER.fullmatch(provider):
                    continue
                for src in rec.get('suppressed') or ():
                    if isinstance(src, str) and not is_source_suppressed(provider, src):
                        suppress_credential_source(provider, src)
        _write_json(path, {k: v for k, v in pending.items() if k not in stale})


def signin_start(api, root, path, provider, method, label):
    """One dashboard sign-in at a time; snapshot suppressions before ``hermes auth add`` clears them."""
    reconcile_signins(api, root, path)
    with _SIGNIN_LOCK:
        expire = getattr(api, '_expire_flows', None)
        if callable(expire):
            expire()
        if api._FLOWS:
            return None
        with home_scope(root):
            before = _suppressed(provider)
        try:
            result = api.signin_start({'mode': 'add', 'provider': provider, 'method': method, 'target': label})
        except BaseException:
            # A relay may have started (and un-suppressed) before failing; put the markers back.
            from hermes_cli.auth import is_source_suppressed, suppress_credential_source
            with home_scope(root):
                for src in before:
                    if not is_source_suppressed(provider, src):
                        suppress_credential_source(provider, src)
            raise
        fid = result.get('flow')
        if isinstance(fid, str) and FLOW_ID.fullmatch(fid):
            pending = _json(path, 1 << 20)
            pending[fid] = {'provider': provider, 'suppressed': before, 'created': time.time()}
            _write_json(path, pending)
        return result


def signin_step(api, root, path, fid, code):
    with _SIGNIN_LOCK:
        flow = api._FLOWS.get(fid)
        if flow is not None:
            # account-pool 4.x completes with the first pool row missing from its pre-login snapshot.
            # Rows another sign-in added meanwhile carry another label: put them in the snapshot so
            # this flow can't verify or delete them.
            try:
                with api._exclusive():
                    foreign = {e.id for e in api.core._pool(flow['provider']).entries()
                               if e.id not in flow['before'] and e.label != flow['label']}
                    flow['before'] |= foreign
            except (Exception, SystemExit):
                return {'status': 'pending'}
        result = api.signin_step({'flow': fid, 'code': code})
        if result.get('status') == 'done':
            pending = _json(path, 1 << 20)
            if pending.pop(fid, None) is not None:
                _write_json(path, pending)
    if result.get('status') != 'pending':
        reconcile_signins(api, root, path)
    return result


def signin_cancel(api, root, path, fid):
    api.signin_cancel({'flow': fid})
    reconcile_signins(api, root, path)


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
