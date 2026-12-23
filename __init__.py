"""Agent Model: keep native shared-pool priority ready for the next model selection."""
import logging
import threading


def prepare_accounts(*, model=None, **_):
    # Observer only: never consume a message, alter a prompt, or hold a running turn.
    try:
        from .dashboard.account_pool import prioritize_shared
        prioritize_shared(model)
    except (Exception, SystemExit) as exc:
        logging.getLogger(__name__).debug('Account priority unchanged (%s)', type(exc).__name__)
    reroute()


def reroute(**_):
    # Off the turn's thread: a changed route never affects the request being sent.
    def work():
        try:
            from .dashboard.plugin_api import reroute_agents
            reroute_agents()
        except (Exception, SystemExit) as exc:
            logging.getLogger(__name__).debug('Agent routes unchanged (%s)', type(exc).__name__)
    threading.Thread(target=work, name='agent-model-reroute', daemon=True).start()


def account_limit(*, provider=None, status_code=None, error_body=None, error_code=None, error=None, **_):
    """Route explicit exhausted allowances through Hermes' immediate pool recovery.

    A quota response can also contain generic rate-limit text. The native
    billing branch rotates in the current model before the fallback walk and
    cools the whole login, not just that model. Do not claim ordinary transient
    429s, provider overload, proxy errors or Claude family-only windows.
    """
    if provider not in ('anthropic', 'openai-codex') or status_code not in (402, 429):
        return None
    body = error_body if isinstance(error_body, dict) else {}
    detail = body.get('error', body)
    detail = detail if isinstance(detail, dict) else {}
    codes = (error_code, detail.get('code'), detail.get('type'))
    exhausted = any(code in ('usage_limit_reached', 'insufficient_quota', 'terminal_quota_exhausted')
                    for code in codes)
    if provider == 'anthropic':
        headers = getattr(getattr(error, 'response', None), 'headers', None) or {}
        window = headers.get('anthropic-ratelimit-unified-representative-claim')
        if window and window not in ('five_hour', 'seven_day'):
            return None
        exhausted |= bool(window and headers.get('anthropic-ratelimit-unified-status') == 'rejected')
    if exhausted:
        return {'reason': 'billing', 'should_rotate_credential': True, 'should_fallback': True,
                'error_context': {'quota_exhausted': True}}
    return None


def register(ctx):
    ctx.register_hook('transform_api_error_classification', account_limit)
    ctx.register_hook('on_session_open', prepare_accounts)
    ctx.register_hook('post_gateway_admission', prepare_accounts)
    ctx.register_hook('on_session_start', prepare_accounts)
    for event in ('on_session_end', 'on_kanban_dispatch_tick'):
        ctx.register_hook(event, reroute)
