"""Grok Build (formerly Cursor) for Hermes, with dollar limits enforced before each request.

The transport is anpicasso/hermes-cursor-provider 0.7.0 (MIT, commit d57a9c7), copied unmodified into
``hermes_cursor_provider/``. This package adds the ``grok-build`` provider name, spend metering and
the limits set in Agent Model's Account Config. It is separate from the upstream ``cursor`` provider,
which knows nothing about these limits.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import selectors
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from providers import register_provider
from providers.base import ProviderProfile

from . import budget
from .hermes_cursor_provider import client

_log = logging.getLogger(__name__)
_SEED_MODELS = ('grok-4.7', 'composer-2.5')
_LIMIT_CODE = 'grok_limit_reached'
_LEDGER_CODE = 'grok_ledger_unavailable'
_TOO_LARGE_CODE = 'grok_request_too_large'
_OUTPUT_ALLOWANCE = 2_000  # tokens reserved for a reply whose length is not known yet
_CHARS_PER_TOKEN = 3.5
_WIDE_CHAR_TOKENS = 1.5  # Chinese, Japanese and other non-ASCII text needs far more tokens per character
_IMAGE_TOKENS = 5_000
_IMAGE_DATA = re.compile(r'data:[\w.+-]+/[\w.+-]+;base64,[A-Za-z0-9+/=_-]+')


class _PipeSelector:
    """``selectors.DefaultSelector`` for one non-blocking pipe: waits a moment instead of selecting."""

    def __enter__(self):
        return self

    def __exit__(self, *_: Any) -> None:
        pass

    def register(self, *_: Any) -> None:
        pass

    def select(self, timeout: float | None = None) -> list:
        time.sleep(min(0.05, max(0.0, timeout or 0.0)))
        return []


def _support_windows() -> None:
    """Let cursor-sdk 1.7.0 start on Windows: its launcher selects on a pipe, and Windows selects only
    sockets. The loop around that call already polls, so only the wait needs replacing."""
    if os.name != 'nt':
        return
    try:
        from cursor_sdk import _bridge
    except ImportError:
        return  # The transport reports a missing SDK itself.
    if getattr(_bridge, 'selectors', None) is selectors:
        _bridge.selectors = SimpleNamespace(DefaultSelector=_PipeSelector, EVENT_READ=selectors.EVENT_READ)


def _root() -> Path:
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root())


def ledger():
    """One ledger per install: every profile spends from the same key."""
    return budget.Ledger(_root() / 'plugin-data' / 'agent-model')


def _tokens(text: str) -> int:
    wide = sum(not c.isascii() for c in text) if not text.isascii() else 0
    return math.ceil((len(text) - wide) / _CHARS_PER_TOKEN + wide * _WIDE_CHAR_TOKENS)


def _prompt_tokens(request: dict[str, Any]) -> int:
    """Upper-side size of a request before it runs."""
    content = [request.get('messages'), request.get('tools')]
    try:
        text = json.dumps(content, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(content)
    text, images = _IMAGE_DATA.subn('', text)
    return _tokens(text) + images * _IMAGE_TOKENS


def _estimate(model: Any, prompt: int, output: int = _OUTPUT_ALLOWANCE) -> float:
    return budget.cost(model, prompt_tokens=prompt, completion_tokens=output, context_tokens=prompt)


def _price(model: Any, result: Any, context: Any = None) -> float | None:
    """Cost of a finished run, or ``None`` when it did not report usable token counts."""
    usage = client._usage(client._aggregate_result([(result, context)]))
    if usage is None or usage.prompt_tokens + usage.completion_tokens <= 0:
        return None
    details = usage.prompt_tokens_details
    return budget.cost(model, prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
                       cached_tokens=details.cached_tokens, cache_write_tokens=details.cache_write_tokens,
                       context_tokens=getattr(usage, 'initial_prompt_tokens', 0) or usage.prompt_tokens)


class _WatchedRun:
    """The SDK run, remembering what the transport drops: the final result of a rejected reply, and the
    output of a run that never finishes, including thinking and tool calls that were still being written."""

    def __init__(self, run: Any, progress: Callable[[], None]) -> None:
        self._run, self._progress = run, progress
        self.result, self.turns, self.text, self.calls = None, [], 0, {}

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._run, name)
        return (lambda: self._watch(found())) if name == 'stream' else found

    def wait(self) -> Any:
        self.result = self._run.wait()
        return self.result

    @property
    def written(self) -> int:
        """Output tokens not yet covered by a turn's own usage report."""
        return self.text + sum(self.calls.values())

    def _watch(self, events: Any) -> Any:
        for event in events:
            try:
                self._count(event)
                self._progress()
            except Exception as exc:  # counting must never break a reply; the reservation stays
                _log.debug('grok-build: could not count an event (%s)', type(exc).__name__)
            yield event

    def _count(self, event: Any) -> None:
        kind = str(getattr(event, 'type', ''))
        if kind == 'thinking':
            self.text += _tokens(str(getattr(event, 'text', '') or ''))
        elif kind == 'assistant':
            for block in getattr(getattr(event, 'message', None), 'content', None) or ():
                self.text += _tokens(str(getattr(block, 'text', '') or ''))
        elif kind == 'tool_call':  # reported again under one id as its arguments grow
            call, args = str(getattr(event, 'call_id', '')), getattr(event, 'args', None)
            size = _tokens(args if isinstance(args, str) else json.dumps(args, default=str, ensure_ascii=False)) if args else 0
            self.calls[call] = max(size, self.calls.get(call, 0))
        elif kind == 'usage' and getattr(event, 'usage', None) is not None:
            self.turns.append(event.usage)
            self.text, self.calls = 0, {}


def _refused(exc: BaseException | None) -> bool:
    """Whether a send failed in a way that proves no run was created."""
    if getattr(exc, 'status_code', None) in (401, 403, 429):
        return True
    for _ in range(8):  # the SDK chains the socket error behind its own
        if exc is None or isinstance(exc, ConnectionRefusedError):
            return exc is not None
        exc = exc.__cause__ or exc.__context__
    return False


class _WatchedAgent:
    """The SDK agent, remembering whether a run was requested. Before that nothing can be billed."""

    def __init__(self, agent: Any, progress: Callable[[], None]) -> None:
        self._agent, self._progress, self.sent, self.run = agent, progress, False, None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._agent, name)

    def send(self, *args: Any, **kwargs: Any) -> Any:
        self.sent = True
        try:
            self.run = _WatchedRun(self._agent.send(*args, **kwargs), self._progress)
        except Exception as exc:
            self.sent = not _refused(exc)
            raise
        return self.run


class MeteredClient(client.CursorSDKClient):
    """Meters every SDK run on its own. One reply can take up to three runs, each of them billed."""

    def _admit(self, model: Any, estimate: float, *, reserve: bool = True) -> tuple[Any, Any]:
        book = ledger()
        try:
            return book, book.admit(budget.fingerprint(self.api_key), model, estimate=estimate, reserve=reserve)
        except budget.RequestTooLarge as exc:
            raise client.CursorSDKRunError(str(exc), status_code=429, error_code=_TOO_LARGE_CODE) from None
        except budget.LimitReached as exc:
            raise client.CursorSDKRunError(str(exc), status_code=429, error_code=_LIMIT_CODE, body={
                'error': {'code': _LIMIT_CODE, 'message': str(exc), 'resets_at': exc.reset_at}}) from None
        except budget.BudgetUnavailable as exc:
            raise client.CursorSDKRunError(str(exc), status_code=503, error_code=_LEDGER_CODE) from None

    @staticmethod
    def _record(book: Any, ticket: int, cost: float | None, *, final: bool = True) -> None:
        try:
            book.settle(ticket, cost=cost, final=final)
        except budget.BudgetUnavailable:
            _log.warning('grok-build: could not record the final cost; the estimate stays reserved')

    def _execute(self, **request: Any) -> Any:
        self._validate_request()
        model, prompt = request.get('model'), _prompt_tokens(request)
        self._admit(model, _estimate(model, prompt), reserve=False)  # Refuse before starting the SDK.
        _support_windows()
        control = request.get('control') or client._StreamControl()
        control.metered = (model, prompt)
        return (yield from super()._execute(**{**request, 'control': control}))

    def _run_agent_once(self, agent: Any, **options: Any) -> Any:
        model, prompt = options['control'].metered
        reserved = _estimate(model, prompt)
        book, ticket = self._admit(model, reserved)

        def progress() -> None:  # Let other agents see a long reply while it is still running.
            nonlocal reserved
            if (spent := self._so_far(model, prompt, watched.run)) > reserved:
                reserved = spent + _estimate(model, 0)
                self._record(book, ticket, reserved, final=False)

        watched, cost = _WatchedAgent(agent, progress), None
        try:
            value = yield from super()._run_agent_once(watched, **options)
            result, _, _, context = value
            cost = _price(model, result, context)
            if watched.run is not None and watched.run.result is None:  # Cancelled early: usage may be partial.
                cost = max(cost or 0, self._so_far(model, prompt, watched.run))
            return value
        finally:
            if cost is None:
                cost = self._unfinished(model, prompt, watched)
            self._record(book, ticket, cost)

    @staticmethod
    def _so_far(model: Any, prompt: int, run: Any) -> float:
        """Upper-side cost of a run that has not reported its total."""
        if run is None:
            return _estimate(model, prompt)
        if not run.turns:
            return _estimate(model, prompt, max(_OUTPUT_ALLOWANCE, run.written))
        turns = _price(model, SimpleNamespace(usage=client._sum_usage(run.turns)),
                       max(run.turns, key=client._prompt_size)) or 0
        return max(_estimate(model, prompt), turns + _estimate(model, 0, run.written))

    @classmethod
    def _unfinished(cls, model: Any, prompt: int, watched: _WatchedAgent) -> float:
        """A run that failed, was closed or reported nothing. It is free only if it was never requested."""
        if not watched.sent:
            return 0
        run = watched.run
        billed = _price(model, run.result) if run is not None and run.result is not None else None
        if billed is not None:
            return billed
        return max(cls._so_far(model, prompt, run), (_price(model, run) if run is not None else None) or 0)


def _all_keys_capped() -> bool:
    """Whether every pooled key has a weekly or monthly limit, so rotating cannot reach an uncapped one."""
    from hermes_cli.auth import read_credential_pool
    try:
        keys = [str(r.get('access_token') or '').strip() for r in read_credential_pool('grok-build')]
        book = ledger()
        return all(key and {'weekly', 'monthly'} & set(book.limits(budget.fingerprint(key))) for key in keys)
    except (Exception, SystemExit):
        return False


def classify_error(error: Any = None, **context: Any) -> dict[str, Any] | None:
    code = getattr(error, 'error_code', '')
    if code == _LIMIT_CODE:
        return {'reason': 'billing', 'retryable': False, 'should_rotate_credential': _all_keys_capped(),
                'should_fallback': True, 'error_context': {'quota_exhausted': True}}
    if code in (_LEDGER_CODE, _TOO_LARGE_CODE):
        return {'reason': 'billing', 'retryable': False, 'should_rotate_credential': False, 'should_fallback': True}
    return client.classify_cursor_error(error, **context)


class GrokBuildProfile(ProviderProfile):
    def create_client(self, **kwargs: Any) -> MeteredClient:
        return MeteredClient(**kwargs)

    def get_model_context_length(self, model: str) -> int | None:
        try:
            return client._context_window(model)
        except Exception:
            return None

    def fetch_models(self, *, api_key: str | None = None, base_url: str | None = None,
                     timeout: float = 8.0) -> list[str] | None:
        # Never forward the key through a caller-supplied endpoint.
        if base_url and str(base_url).rstrip('/') != client.CURSOR_API_URL:
            return None
        try:
            _support_windows()
            return client.list_cursor_models(api_key=api_key or '', timeout=timeout) or None
        except Exception as exc:
            _log.warning('Grok Build model listing failed (%s)', type(exc).__name__)
            return None

    def build_api_kwargs_extras(self, *, reasoning_config: dict | None = None,
                                **context: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        # Siblings share a cache prefix, never a mutable SDK conversation.
        scope = str(context.get('session_id') or '').strip()
        extras = {'_cursor_session_scope': scope} if scope else {}
        if reasoning_config:
            effort = 'none' if reasoning_config.get('enabled') is False else reasoning_config.get('effort')
            if effort:
                extras['reasoning_effort'] = effort
        return {}, extras

    def fetch_account_usage(self, *, base_url: str | None = None, api_key: str | None = None):
        """``/usage``: spend against the limits, from the local ledger. No network call."""
        from datetime import datetime, timezone

        from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
        if not api_key:
            return None
        labels = {'session': 'Session', 'weekly': 'Weekly', 'monthly': 'Monthly'}
        windows = ledger().windows(budget.fingerprint(api_key))
        return AccountUsageSnapshot('grok-build', 'local-ledger', datetime.now(timezone.utc), windows=tuple(
            AccountUsageWindow(labels[name], w['used_percent'],
                               datetime.fromtimestamp(w['reset_at'], timezone.utc) if w['reset_at'] else None,
                               f"${w['spent']:.2f} of ${w['limit']:.2f}")
            for name, w in windows.items() if w['limit'] is not None))


register_provider(GrokBuildProfile(
    name='grok-build',
    aliases=('grokbuild',),
    display_name='Grok Build (API key)',
    description='Grok, Claude, GPT and Gemini through a Grok Build (formerly Cursor) API key, with spend limits.',
    signup_url='https://grok.com/dashboard/api-keys',
    api_mode='chat_completions',
    base_url=client.CURSOR_API_URL,
    hostname='api.cursor.com',
    auth_type='api_key',
    # Not CURSOR_API_KEY: the upstream plugin would spend that key without these limits.
    env_vars=('GROK_BUILD_API_KEY',),
    supports_health_check=False,
    supports_model_listing=True,
    supports_vision=True,
    fallback_models=_SEED_MODELS,
    model_capabilities={m: {'supports_vision': True, 'supports_tools': True} for m in _SEED_MODELS},
    unsupported_response_formats=('json_object',),
    classify_api_error=classify_error,
    # A failed client must raise. Hermes' generic HTTP client would send requests unmetered.
    strict_client=True,
    # Side tasks must not start spending this key just because no main model is set. That is also why
    # there is no default_aux_model: Hermes treats a pooled key as configured and would pick it.
    ambient_credentials=True,
))
