"""Agent Model: keep native shared-pool priority ready for the next model selection."""
import logging


def prepare_accounts(*, model=None, **_):
    # Observer only: never consume a message, alter a prompt, or hold a running turn.
    try:
        from .dashboard.account_pool import prioritize_shared
        prioritize_shared(model)
    except (Exception, SystemExit) as exc:
        logging.getLogger(__name__).debug('Account priority unchanged (%s)', type(exc).__name__)


def register(ctx):
    ctx.register_hook('on_session_open', prepare_accounts)
    ctx.register_hook('post_gateway_admission', prepare_accounts)
    ctx.register_hook('on_session_start', prepare_accounts)
