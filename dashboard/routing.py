"""Choose between providers that serve the same model.

A rule names one model. When a subscription login and a Grok Build API key can both serve it, the
provider whose best account has the most weekly headroom per hour goes first and the other backs it
up. The rule itself never changes: only the route written to an agent's config does. New sessions use
it, and so does the next message of a gateway chat that follows its profile's model.
"""
import importlib.util
import sys
from itertools import permutations
from pathlib import Path

ACCOUNTS = ('anthropic', 'openai-codex')
GROK = 'grok-build'
PROVIDERS = (*ACCOUNTS, GROK)
# A challenger must beat the provider in use by this much, or close scores would alternate.
SWITCH_MARGIN = 1.15
# The only states that prove a login cannot serve. Anything else unmeasured may be a healthy login.
UNUSABLE = ('Rate-Limited', 'Sign-in required', 'Suspended', 'Parked')


def _load(name, path):
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return module


def _canonical(model):
    path = Path(__file__).resolve().parents[1] / 'provider' / 'budget.py'
    return _load(f'agent_model_budget_{path.stat().st_mtime_ns}', path).canonical_model(model)


def _name(model):
    """Comparable model name that keeps a ``-fast`` model apart: it costs twice as much."""
    fast = str(model).split('@', 1)[0].strip().lower().endswith('-fast')
    return _canonical(model) + ('-fast' if fast else '')


def _same(a, b):
    return a['provider'] == b['provider'] and _name(a['model']) == _name(b['model'])


def twins(route, catalogs):
    """*route* first, then the same model on every other provider that lists it."""
    selected = route.get('api_provider')
    if selected == 'off' or route.get('base_url') or (not selected and route.get('provider') not in PROVIDERS):
        return [route]
    want, out = _name(route['model']), [route]
    for provider in ([selected] if selected else PROVIDERS):
        if provider == route['provider']:
            continue
        models = catalogs.get('api:' + provider if selected else provider)
        model = next((m for m in models or () if '@' not in m and _name(m) == want), None)
        if model:
            twin = {**route, 'provider': provider, 'model': model}
            twin.pop('api_provider', None)
            out.append(twin)
    return out


def _rate(row, now):
    """Weekly points left per hour, or ``None`` when the account is not measured or not selectable."""
    week = row.get('ranked_week', row.get('weekly'))
    if not row.get('in_rotation') or not week or not week.get('reset_at'):
        return None
    return week['remaining'] / max((week['reset_at'] - now) / 3600, 1 / 60)


def _key_score(rows, now):
    """Best rate of the API keys, or 0 when they must not be used automatically: Hermes can pick any
    selectable key, so a single one without a weekly or monthly limit rules them all out."""
    rates = [_rate(r, now) for r in rows if r.get('in_rotation')]
    return 0 if not rates or None in rates else max(rates)


def _login_score(rows, now):
    """``(best measured rate, complete)``. Incomplete: a login that may be healthy could not be read,
    so the rate is only a lower bound."""
    rates = [_rate(r, now) for r in rows if r.get('status') not in UNUSABLE]
    return max((r for r in rates if r is not None), default=0), bool(rows) and None not in rates


def _rule(rule, chain):
    kept = [f for f in rule.get('fallbacks') or [] if not any(_same(f, c) for c in chain)]
    return {**rule, 'primary': chain[0], 'fallbacks': [*chain[1:], *kept]}


def _rank_slot(rule, accounts, catalogs, *, now, current=None):
    """The rule with its primary on the best-ranked provider, or *rule* itself when there is no choice."""
    options = twins(rule['primary'], catalogs)
    if len(options) < 2:
        return rule
    scored = []
    for position, route in enumerate(options):
        provider = route['provider']
        rows = [r for r in accounts if r['provider'] == provider]
        if provider == GROK:
            score, complete = _key_score(rows, now), True
            if not score and route is not rule['primary']:
                continue
        elif route is not rule['primary'] and rule['primary'].get('api_provider') == provider:
            # A user-selected, unmetered provider is only an explicit backup, never a rank winner.
            if not any(r.get('login') == 'api-key' and r.get('status') not in (*UNUSABLE, 'Error') for r in rows):
                continue
            scored.append([3, 0, position, route])
            continue
        elif not rows and route is not rule['primary']:
            continue
        else:
            score, complete = _login_score(rows, now)
        score *= SWITCH_MARGIN if provider == current else 1
        # Missing data is no reason to spend money ...
        tier = 0 if not complete else 1 if score else 2
        scored.append([tier, -score, position, route])
    if len(scored) < 2:
        return rule
    known = min((item[1] for item in scored if item[3]['provider'] != GROK), default=0)
    if any(item[0] == 0 for item in scored):
        for item in scored:  # ... nor to undo a choice another process made with better data, unless
            if item[3]['provider'] == GROK == current and item[0] == 1 and item[1] <= known:
                item[0] = -1  # what is known already favours a login.
    return _rule(rule, [item[3] for item in sorted(scored, key=lambda item: item[:3])])


def routed(rule, accounts, catalogs, *, now, current=None):
    """Rank within each slot, never promoting a fallback above the default model."""
    result = _rank_slot(rule, accounts, catalogs, now=now, current=current)
    chain = [result['primary']]
    for route in result.get('fallbacks') or []:
        if route is rule['primary'] or not route.get('api_provider') or route['api_provider'] == 'off':
            chain.append(route)
            continue
        slot = _rank_slot({'primary': route}, accounts, catalogs, now=now)
        chain.extend([slot['primary'], *slot.get('fallbacks', [])])
    return {**result, 'fallbacks': chain[1:]}


def follows(cfg, rule, catalogs, matches):
    """Match slot-by-slot against the actual chain, not a product of all possible orders."""
    if matches(cfg, rule):
        return True
    raw = cfg.get('fallback_model') or []
    actual = raw if isinstance(raw, list) else [raw]
    options = twins(rule['primary'], catalogs)
    for size in range(1, len(options) + 1):
        for order in permutations(options, size):
            candidate = _rule(rule, list(order))
            prefix = list(order[1:])
            for route in candidate['fallbacks'][len(prefix):]:
                pair = twins(route, catalogs) if route.get('api_provider') else [route]
                if len(pair) == 2 and len(actual) >= len(prefix) + 2:
                    a, b = actual[len(prefix):len(prefix) + 2]
                    if isinstance(a, dict) and isinstance(b, dict):
                        match = next(([x, y] for x, y in (pair, pair[::-1])
                                      if a.get('provider') == x['provider'] and a.get('model') == x['model']
                                      and b.get('provider') == y['provider'] and b.get('model') == y['model']), None)
                        if match:
                            prefix.extend(match)
                            continue
                prefix.append(route)
            if matches(cfg, {**candidate, 'fallbacks': prefix}):
                return True
    return False
