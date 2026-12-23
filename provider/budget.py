"""Dollar limits for Grok Build (formerly Cursor) API keys.

Grok Build reports token counts for local SDK runs, not dollars, so each request is priced from
the published API list prices below and written to a small ledger. A limit is checked before a
request leaves this machine: the request reserves its estimated cost first, which keeps parallel
agents from all slipping under the last dollar, and is corrected once usage is known.

Pure stdlib: both the provider plugin and Agent Model's dashboard load this file. Only a
fingerprint of an API key is ever stored.
"""
import json
import math
import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

WINDOWS = ('session', 'weekly', 'monthly')
SESSION_SECONDS = 5 * 3600
MAX_LIMIT = 1_000_000

# USD per million tokens: input, cache write, cache read, output. ``None``: no separate price is
# published, so those tokens bill as input. https://docs.grok.com/build/agents-window/models-and-pricing
PRICES_AS_OF = '2026-12-23'
PRICES = {
    'composer-2-5': (0.5, None, 0.2, 2.5),
    'grok-4-5': (2, None, 0.5, 6),
    'grok-4-6': (2, None, 0.5, 6),
    'grok-4-7': (2, None, 0.5, 6),
    'claude-fable-5-2': (8, 10, 0.2, 40),
    'claude-haiku-5-5': (0.1, 0.125, 0.01, 0.5),
    'claude-opus-5-5': (4, 5, 0.2, 20),
    'claude-opus-5-6': (4, 5, 0.2, 20),
    'claude-sonnet-5-5': (2, 2.5, 0.1, 10),
    'claude-sonnet-5-6': (2, 2.5, 0.1, 10),
    'gemini-3-1-pro': (2, None, 0.2, 12),
    'gemini-3-8-flash': (0.75, None, 0.075, 3.75),
    'gemini-4-argon': (4, None, 0.2, 20),
    'gemini-4-carbon': (4, None, 0.2, 20),
    'gemini-4-hydrogen': (1.5, None, 0.075, 7.5),
    'gemini-4-neon': (3, None, 0.15, 15),
    'gemini-helium': (1.5, None, 0.075, 7.5),
    'gpt-6-astra': (10, 12.5, 1, 50),
    'gpt-6-luna': (0.1, 0.125, 0.01, 0.5),
    'gpt-6-sol': (2, 2.5, 0.2, 10),
    'gpt-6-1-sol': (2, 2.5, 0.1, 10),
    'gpt-6-1-terra': (1, 1.25, 0.05, 5),
    'gpt-6-2-astra': (8, 10, 0.4, 40),
    'gpt-6-2-sol': (2, 2.5, 0.1, 10),
    'gpt-6-3-astra': (8, 10, 0.4, 40),
    'muse-ember-1-1': (0.07, None, 0.002, 0.35),
    'muse-wonder': (4, None, 0.2, 20),
}
# (model, long context, fast) prices of Grok Build's own models. Fast is their default speed tier on
# Premium and above, so a model name that does not say ``fast=false`` is priced as Fast.
VARIANTS = {
    ('composer-2-5', False, True): (3, None, 0.5, 15),
    ('grok-4-5', False, True): (4, None, 1, 18),
    ('grok-4-6', False, True): (4, None, 1, 12),
    ('grok-4-7', False, True): (4, None, 1, 12),
    ('grok-4-7', True, False): (4, None, 1, 12),
    ('grok-4-7', True, True): (6, None, 1.5, 18),
}


# Input tokens above which a whole request bills at the long-context rate. The Grok 4.7 page omits
# its number, so use a value below its 256k standard window.
LONG_CONTEXT = {'grok-4-7': 200_000}
GPT_LONG_CONTEXT = 272_000


class LimitReached(RuntimeError):
    def __init__(self, window, reset_at, limit):
        self.window, self.reset_at, self.limit = window, reset_at, limit
        label = {'session': '5-hour', 'weekly': 'weekly', 'monthly': 'monthly'}[window]
        super().__init__(f'Your {label} Grok Build limit of ${limit:g} is reached.')


class RequestTooLarge(RuntimeError):
    """The key still has money left, but not enough for this one request."""


class BudgetUnavailable(RuntimeError):
    """Limits or ledger cannot be read. Callers must not spend."""


def fingerprint(api_key):
    return sha256(b'agent-model/grok-build\0' + api_key.strip().encode()).hexdigest()


def canonical_model(model):
    """One spelling per model across providers: no vendor prefix, parameters or dots."""
    name = str(model or '').split('@', 1)[0].strip().lower().rsplit('/', 1)[-1].replace('.', '-')
    return name.removesuffix('-fast')


def _parameters(model):
    pairs = (p.split('=', 1) for p in str(model or '').partition('@')[2].split(',') if '=' in p)
    return {k.strip().lower(): v.strip().lower() for k, v in pairs}


def is_priced(model):
    return canonical_model(model) in PRICES


def price(model, context_tokens=0):
    name, params = canonical_model(model), _parameters(model)
    # GPT models have a long-context rate; assume an unlisted model does too.
    surcharge = name.startswith('gpt-') or name not in PRICES
    long = params.get('context') == '500k' or context_tokens > LONG_CONTEXT.get(
        name, GPT_LONG_CONTEXT if surcharge else math.inf)
    if any(key[0] == name for key in VARIANTS):
        fast = params.get('fast') != 'false'
        return VARIANTS.get((name, long, fast)) or VARIANTS.get((name, False, fast)) or PRICES[name]
    # Never undercount an unlisted model or router: start from the highest published rate.
    base, write, read, out = PRICES.get(name) or tuple(max(p[i] or 0 for p in PRICES.values()) for i in range(4))
    fast = 2 if params.get('fast') == 'true' or str(model).split('@', 1)[0].strip().lower().endswith('-fast') else 1
    tokens, output = (2, 1.5) if surcharge and long else (1, 1)
    return base * fast * tokens, write and write * fast * tokens, read * fast * tokens, out * fast * output


def cost(model, *, prompt_tokens=0, cached_tokens=0, cache_write_tokens=0, completion_tokens=0, context_tokens=0):
    """USD at list price. Cached reads and writes are part of ``prompt_tokens``; ``context_tokens`` is
    the largest single prompt of the run, which selects the long-context rate."""
    base, write, read, output = price(model, context_tokens)
    prompt = max(0, prompt_tokens)
    cached = min(max(0, cached_tokens), prompt)
    written = min(max(0, cache_write_tokens), prompt - cached)
    fresh = prompt - cached - written
    return (fresh * base + written * (base if write is None else write) + cached * read
            + max(0, completion_tokens) * output) / 1_000_000


def clean_limits(raw):
    if not isinstance(raw, dict) or set(raw) - set(WINDOWS):
        raise ValueError('Limits must use session, weekly or monthly.')
    out = {}
    for name, value in raw.items():
        if value is None:
            continue
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= MAX_LIMIT:
            raise ValueError(f'The {name} limit must be a dollar amount above 0.')
        out[name] = value
    return out


def _calendar(now):
    day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    monday = day - timedelta(days=day.weekday())
    first = day.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return {'weekly': (monday.timestamp(), (monday + timedelta(days=7)).timestamp()),
            'monthly': (first.timestamp(), following.timestamp())}


class Ledger:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.limits_path = self.dir / 'grok-limits.json'
        self.path = self.dir / 'grok-spend.db'

    # -- limits --------------------------------------------------------------------------------

    def _all_limits(self):
        try:
            data = json.loads(self.limits_path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError
            return {key: clean_limits(value) for key, value in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise BudgetUnavailable('The Grok Build limits file is unreadable. Set the limits again.') from None

    def limits(self, key):
        return self._all_limits().get(key, {})

    def set_limits(self, key, raw):
        limits = clean_limits(raw)
        with self._transaction():  # serialises writers across processes
            data = self._all_limits()
            if limits:
                data[key] = limits
            else:
                data.pop(key, None)
            fd, tmp = tempfile.mkstemp(prefix='grok-limits.', suffix='.tmp', dir=self.dir)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    json.dump(data, fh, indent=1, sort_keys=True)
                os.replace(tmp, self.limits_path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        return limits

    # -- deleted keys --------------------------------------------------------------------------

    def retire(self, key, retired=True):
        """Remember a deleted key: an agent that still holds it in memory must not spend or restore it."""
        with self._transaction() as db:
            db.execute('INSERT OR IGNORE INTO retired VALUES (?)' if retired else 'DELETE FROM retired WHERE key = ?', (key,))

    def retired(self):
        with self._transaction() as db:
            return {row[0] for row in db.execute('SELECT key FROM retired')}

    # -- spend ---------------------------------------------------------------------------------

    @contextmanager
    def _transaction(self):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        except (OSError, sqlite3.Error):
            raise BudgetUnavailable('The Grok Build spend ledger is unavailable.') from None
        try:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY, key TEXT NOT NULL, '
                       'at REAL NOT NULL, model TEXT NOT NULL, micros INTEGER NOT NULL, settled INTEGER NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS spend_key_at ON spend (key, at)')
            db.execute('CREATE TABLE IF NOT EXISTS session (key TEXT PRIMARY KEY, start REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS retired (key TEXT PRIMARY KEY)')
            yield db
            db.execute('COMMIT')
        except sqlite3.Error:
            raise BudgetUnavailable('The Grok Build spend ledger is unavailable.') from None
        finally:
            db.close()  # an open transaction rolls back

    @staticmethod
    def _bounds(db, key, now):
        bounds = _calendar(now)
        row = db.execute('SELECT start FROM session WHERE key = ?', (key,)).fetchone()
        if row and row[0] <= now < row[0] + SESSION_SECONDS:
            bounds['session'] = (row[0], row[0] + SESSION_SECONDS)
        return bounds

    @staticmethod
    def _spent(db, key, bounds, settled=0):
        out = {}
        for name in WINDOWS:
            start, end = bounds.get(name, (0, 0))
            total = db.execute('SELECT COALESCE(SUM(micros), 0) FROM spend WHERE key = ? AND at >= ? AND at < ? '
                               'AND settled >= ?', (key, start, end, settled)).fetchone()[0]
            out[name] = total / 1_000_000
        return out

    def admit(self, key, model, *, estimate=0, now=None, reserve=True):
        """Reserve *estimate* dollars and return a ticket. Raises ``LimitReached`` or ``RequestTooLarge``.
        With ``reserve=False`` only check."""
        now = time.time() if now is None else now
        with self._transaction() as db:
            if db.execute('SELECT 1 FROM retired WHERE key = ?', (key,)).fetchone():
                raise BudgetUnavailable('This Grok Build key was deleted in Account Config.')
            limits = self.limits(key)
            bounds = self._bounds(db, key, now)
            spent, settled = self._spent(db, key, bounds), self._spent(db, key, bounds, settled=1)
            blocked = [LimitReached(name, bounds.get(name, (now, now + SESSION_SECONDS))[1], limit)
                       for name, limit in limits.items()
                       if settled[name] >= limit]
            if blocked:  # the last window to reopen decides when a retry can work
                raise max(blocked, key=lambda b: b.reset_at)
            left = min(((limit - spent[name], name) for name, limit in limits.items()), default=None)
            if left and estimate > left[0]:
                label = {'session': '5-hour'}.get(left[1], left[1])
                raise RequestTooLarge(f'This request may cost ${estimate:.2f}, but only ${left[0]:.2f} is left of '
                                      f'your {label} Grok Build limit.')
            if not reserve:
                return None
            if 'session' not in bounds:
                db.execute('INSERT OR REPLACE INTO session VALUES (?, ?)', (key, now))
            return db.execute('INSERT INTO spend (key, at, model, micros, settled) VALUES (?, ?, ?, ?, 0)',
                              (key, now, canonical_model(model), math.ceil(estimate * 1_000_000))).lastrowid

    def settle(self, ticket, *, cost, final=True, now=None):
        """Replace the reservation with the real cost. ``None`` (no usage reported) keeps it, and
        ``final=False`` raises it while the request is still running."""
        with self._transaction() as db:
            if cost is None:
                db.execute('UPDATE spend SET settled = 1 WHERE id = ?', (ticket,))
            else:
                db.execute('UPDATE spend SET micros = ?, settled = ? WHERE id = ?',
                           (math.ceil(round(max(0, cost) * 1_000_000, 3)), int(final), ticket))

    def spent(self, key, *, now=None):
        now = time.time() if now is None else now
        with self._transaction() as db:
            return self._spent(db, key, self._bounds(db, key, now))

    def windows(self, key, *, now=None):
        """Spend per window. ``limit``/``used_percent``/``remaining`` are ``None`` without a limit."""
        now = time.time() if now is None else now
        with self._transaction() as db:
            limits = self.limits(key)
            bounds = self._bounds(db, key, now)
            spent = self._spent(db, key, bounds)
        out = {}
        for name in WINDOWS:
            limit = limits.get(name)
            used = None if limit is None else round(min(100, spent[name] / limit * 100), 2)
            out[name] = {'spent': round(spent[name], 4), 'limit': limit, 'used_percent': used,
                         'remaining': None if used is None else round(100 - used, 2),
                         'start_at': bounds[name][0] if name in bounds else None,
                         'reset_at': bounds[name][1] if name in bounds else None}
        return out
