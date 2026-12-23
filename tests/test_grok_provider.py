import asyncio
import json
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from cursor_sdk import _bridge as sdk_bridge
except ImportError:
    sdk_bridge = None

ROOT = Path(__file__).parents[1]


def load():
    """Import the provider the way Hermes does: as a package at an arbitrary module name."""
    import providers
    name = 'grok_build_under_test'
    for key in [k for k in sys.modules if k.split('.')[0] == name]:
        del sys.modules[key]
    registered = []
    spec = importlib.util.spec_from_file_location(name, ROOT / 'provider' / '__init__.py',
                                                  submodule_search_locations=[str(ROOT / 'provider')])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with patch.object(providers, 'register_provider', registered.append):
        spec.loader.exec_module(module)
    return module, registered


TOOLS = [{'type': 'function', 'function': {'name': 'read_file', 'parameters': {'type': 'object'}}}]
SCHEMA = {'type': 'json_schema', 'json_schema': {'schema': {'type': 'object'}}}
LONG = [{'role': 'user', 'content': 'hello ' * 20_000}]
ANNOUNCES = "I'll read the file now."  # The transport retries a promised action that made no tool call.


def usage(prompt=1_000_000, output=0, cached=0):
    return SimpleNamespace(input_tokens=prompt, output_tokens=output, cache_read_tokens=cached,
                           cache_write_tokens=0, reasoning_tokens=0)


class Run:
    """One SDK run. ``wait`` may be a result or an exception."""

    def __init__(self, result='done', used=None, events=(), status='FINISHED', wait=None, **fields):
        self.events, self.usage = events, None
        self.outcome = wait or SimpleNamespace(status=status, result=result, usage=used, **fields)

    def stream(self):
        return iter(self.events)

    def wait(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def cancel(self):
        pass


def text(words):
    return SimpleNamespace(type='assistant', message=SimpleNamespace(content=[SimpleNamespace(text='word ' * words)]))


class ProviderTests(unittest.TestCase):
    """Everything below the SDK is real; only ``agent.send`` is replaced."""

    def setUp(self):
        self.module, self.registered = load()
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sdk = self.module.client
        self.sends, self.runs = 0, []

        def send(*_a, **_k):
            self.sends += 1
            run = self.runs.pop(0)
            if isinstance(run, BaseException):
                raise run
            return run
        agent = SimpleNamespace(send=send, close=lambda: None)
        for item in (patch.object(self.module, '_root', return_value=self.root),
                     patch.object(self.sdk, '_home_key', return_value=str(self.root)),
                     patch.object(self.sdk.CursorSDKClient, '_create_agent', side_effect=lambda **k: agent)):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.sdk._reset_session_registry)
        self.profile = self.registered[0]
        self.ledger = self.module.ledger()
        self.key = self.module.budget.fingerprint('fixture-key')

    def client(self):
        return self.profile.create_client(api_key='fixture-key', base_url='https://api.cursor.com')

    def spent(self):
        return self.ledger.spent(self.key)['weekly']

    def ask(self, *runs, stream=False, model='claude-opus-5-6', messages=LONG, **kw):
        """Send one request; return (dollars recorded, error)."""
        self.runs[:], before, error = runs, self.spent(), None
        try:
            reply = self.client().chat.completions.create(model=model, messages=messages, stream=stream, **kw)
            self.reply = list(reply) if stream else reply
        except Exception as exc:
            error = exc
        return round(self.spent() - before, 6), error

    def estimate(self, model='claude-opus-5-6', messages=LONG):
        return self.module._estimate(model, self.module._prompt_tokens({'messages': messages}))

    def test_registers_one_strict_profile_so_a_broken_client_never_goes_unmetered(self):
        self.assertEqual([p.name for p in self.registered], ['grok-build'])
        self.assertTrue(self.profile.strict_client)
        self.assertEqual(self.profile.env_vars, ('GROK_BUILD_API_KEY',))

    def test_hermes_never_picks_the_key_for_side_tasks_on_its_own(self):
        self.assertTrue(self.profile.ambient_credentials)
        # Hermes treats a pooled key as configured, so the only way out of its automatic side-task
        # chain is to name no side-task model.
        self.assertFalse(self.profile.default_aux_model)

    @unittest.skipUnless(sdk_bridge, 'cursor-sdk is not installed')
    def test_the_sdk_helper_process_can_start_on_this_system(self):
        """cursor-sdk 1.7.0 selects on a pipe, which Windows refuses (WinError 10038)."""
        import subprocess
        lines = ['starting' + chr(10), 'cursor-sdk-bridge rea', 'dy ' + json.dumps({'url': 'x'}) + chr(10)]
        code = f'import sys, time; [(sys.stderr.write(s), sys.stderr.flush(), time.sleep(.3)) for s in {lines!r}]; time.sleep(5)'
        process = subprocess.Popen([sys.executable, '-c', code], stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        with patch.dict(sys.modules, {'cursor_sdk': sys.modules.get('cursor_sdk') or SimpleNamespace(_bridge=sdk_bridge)}):
            self.module._support_windows()
            self.module._support_windows()
        self.assertEqual(sdk_bridge._read_discovery(process, 10), {'url': 'x'})

    def test_a_reply_is_metered_at_list_price(self):
        for stream in (False, True):
            spent, error = self.ask(Run(used=usage(1_000_000, 100_000, cached=500_000)), stream=stream)
            self.assertIsNone(error)
            self.assertAlmostEqual(spent, 0.5 * 4 + 0.5 * 0.2 + 0.1 * 20)

    def test_an_async_stream_is_metered_too(self):
        async def run():
            stream = await self.client().chat.completions.create(model='claude-opus-5-6', messages=LONG, stream=True)
            return [c async for c in stream]
        self.runs[:] = [Run(used=usage())]
        self.assertTrue(asyncio.run(run()))
        self.assertAlmostEqual(self.spent(), 4)

    def test_a_billed_run_is_charged_even_when_its_reply_is_rejected(self):
        billed = usage(1_000_000, 100_000)
        for stream in (False, True):
            for run in (Run(used=billed, structured_output=None),
                        Run(used=billed, status='ERROR', error_code='structured_output_schema_mismatch',
                            error_message='mismatch')):
                spent, error = self.ask(run, response_format=SCHEMA, stream=stream)
                self.assertIsNotNone(error)
                self.assertGreaterEqual(spent, 6, f'stream={stream}: {error}')

    def test_a_broken_result_keeps_the_estimate(self):
        spent, error = self.ask(Run(wait=json.JSONDecodeError('bad', '', 0)))
        self.assertIsNotNone(error)
        self.assertGreaterEqual(spent, self.estimate())

    def test_every_run_of_a_retried_turn_is_charged(self):
        billed = usage(1_000_000, 100_000)
        for stream in (False, True):
            spent, error = self.ask(*[Run(ANNOUNCES, billed)] * 3, tools=TOOLS, stream=stream)
            self.assertEqual(error.error_code, 'cursor_plan_only')
            self.assertAlmostEqual(spent, 18)
            denied = self.sdk.CursorSDKRunError('denied', status_code=403)
            self.assertAlmostEqual(self.ask(Run(ANNOUNCES, billed), denied, tools=TOOLS, stream=stream)[0], 6)

    def test_limits_are_checked_again_before_each_retry(self):
        self.ledger.set_limits(self.key, {'weekly': 7})
        self.sends = 0
        spent, error = self.ask(*[Run(ANNOUNCES, usage(1_000_000, 150_000))] * 3, tools=TOOLS)
        self.assertEqual((self.sends, error.error_code), (1, 'grok_limit_reached'))
        self.assertAlmostEqual(spent, 7)

    def test_an_empty_usage_record_is_not_a_free_run(self):
        for used in (usage(0, 0), SimpleNamespace(renamed_tokens=5)):
            self.assertGreaterEqual(self.ask(Run(used=used))[0], self.estimate())

    def test_a_closed_stream_is_charged_for_what_it_already_wrote(self):
        hello = [{'role': 'user', 'content': 'hi'}]
        self.runs[:] = [Run(events=[text(2_000)] * 40)]
        stream = self.client().chat.completions.create(model='claude-opus-5-6', messages=hello, stream=True)
        for _ in range(39):
            next(stream)
        self.assertGreater(self.spent(), 1, 'other agents must see the spend while the reply is still streaming')
        stream.close()
        self.assertGreater(self.spent(), 39 * 2_000 * 20 / 1e6)

    def test_a_stopped_run_is_charged_for_thinking_and_unfinished_tool_calls(self):
        """Neither reaches the caller as text, but both are billed output."""
        def broken(*events):
            def stream():
                yield from events
                raise ConnectionError('dropped')
            run = Run()
            run.stream = stream
            return run
        hello = [{'role': 'user', 'content': 'hi'}]
        thinking = SimpleNamespace(type='thinking', text='word ' * 60_000)
        self.assertGreater(self.ask(broken(thinking), messages=hello)[0], 1)
        # A growing call is reported repeatedly under one id: count its size once.
        partial = [SimpleNamespace(type='tool_call', call_id='c', name='write', status='running', args={'text': 'a' * n})
                   for n in (100_000, 200_000)]
        spent = self.ask(broken(*partial), messages=hello, tools=TOOLS)[0]
        self.assertTrue(0.8 < spent < 1.5, spent)
        turns = [SimpleNamespace(type='usage', usage=usage(200_000))] * 5
        self.assertGreaterEqual(self.ask(broken(*turns), messages=hello)[0], 4)
        self.assertGreater(self.ask(broken(*turns, thinking), messages=hello)[0], 5)

    def test_other_agents_see_the_cost_of_thinking_while_it_runs(self):
        seen = []
        def stream():
            yield SimpleNamespace(type='thinking', text='word ' * 60_000)
            seen.append(self.spent())
        run = Run(used=usage(10, 10))
        run.stream = stream
        spent, error = self.ask(run, messages=[{'role': 'user', 'content': 'hi'}])
        self.assertIsNone(error)
        self.assertGreater(seen[0], 1)
        self.assertLess(spent, 0.01, 'a finished run is settled at its reported usage')

    def test_a_refused_connection_or_rate_limit_is_free_but_an_unclear_failure_is_not(self):
        refused = RuntimeError('network')
        refused.__cause__ = ConnectionRefusedError()
        limited = self.sdk.CursorSDKRunError('slow down', status_code=429)
        for exc, free in ((refused, True), (limited, True),
                          (self.sdk.CursorSDKRunError('busy', status_code=503), False)):
            self.runs[:], before = [exc], self.spent()
            with self.assertRaises(Exception):
                self.client().chat.completions.create(model='claude-opus-5-6', messages=LONG)
            self.assertEqual(self.spent() == before, free, repr(exc))

    def test_an_unread_stream_costs_nothing(self):
        self.client().chat.completions.create(model='claude-opus-5-6', messages=LONG, stream=True).close()
        self.assertEqual((self.spent(), self.sends), (0, 0))

    def test_only_a_request_that_never_ran_is_free(self):
        error = self.sdk.CursorSDKRunError
        self.assertEqual(self.ask(error('denied', status_code=401))[0], 0)
        self.assertGreaterEqual(self.ask(error('dropped', status_code=502))[0], self.estimate())
        self.assertGreaterEqual(self.ask(ValueError('unclear'))[0], self.estimate())
        with patch.object(self.sdk.CursorSDKClient, '_create_agent', side_effect=error('bad', status_code=400)):
            self.assertEqual(self.ask()[0], 0)

    def test_a_large_prompt_is_priced_as_long_context_without_a_per_turn_report(self):
        self.assertAlmostEqual(self.ask(Run(used=usage(400_000)), model='gpt-6.2-sol')[0], 1.6)

    def test_estimates_do_not_undercount_chinese_or_bill_an_image_as_text(self):
        count = lambda content: self.module._prompt_tokens({'messages': [{'role': 'user', 'content': content}]})
        self.assertGreaterEqual(count('\u6c49' * 100_000), 100_000)
        image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'A' * 4_000_000}}
        self.assertTrue(1_000 < count([image]) < 20_000)

    def test_a_reached_limit_stops_the_request_before_it_is_sent(self):
        self.ledger.set_limits(self.key, {'weekly': 1})
        self.ledger.settle(self.ledger.admit(self.key, 'x'), cost=1)
        for stream in (False, True):
            _, error = self.ask(stream=stream)
            self.assertIn('weekly', str(error))
            self.assertNotIn('fixture-key', repr(error.body))
        self.assertEqual(self.sends, 0)

    def test_hermes_reads_a_reached_limit_as_spent_until_its_reset(self):
        from agent.agent_runtime_helpers import extract_api_error_context
        self.ledger.set_limits(self.key, {'monthly': 1})
        self.ledger.settle(self.ledger.admit(self.key, 'x'), cost=1)
        _, error = self.ask()
        with patch.object(self.module, '_all_keys_capped', return_value=True):
            verdict = self.profile.classify_api_error(error)
        self.assertEqual(verdict['reason'], 'billing')
        self.assertTrue(verdict['should_fallback'] and verdict['should_rotate_credential'])
        self.assertFalse(verdict['retryable'])
        self.assertAlmostEqual(float(extract_api_error_context(error)['reset_at']),
                               self.ledger.windows(self.key)['monthly']['reset_at'], delta=1)

    def test_a_reached_limit_never_rotates_into_a_key_without_a_limit(self):
        from hermes_cli import auth
        self.ledger.set_limits(self.key, {'weekly': 1})
        self.ledger.settle(self.ledger.admit(self.key, 'x'), cost=1)
        _, error = self.ask()
        rows = [{'id': 'a', 'access_token': 'fixture-key'}, {'id': 'b', 'access_token': 'other-key'}]
        with patch.object(auth, 'read_credential_pool', return_value=rows):
            for limits, rotates in (({}, False), ({'session': 5}, False), ({'monthly': 5}, True)):
                self.ledger.set_limits(self.module.budget.fingerprint('other-key'), limits)
                verdict = self.profile.classify_api_error(error)
                self.assertEqual((verdict['should_rotate_credential'], verdict['should_fallback']), (rotates, True))
        with patch.object(auth, 'read_credential_pool', side_effect=OSError):
            self.assertFalse(self.profile.classify_api_error(error)['should_rotate_credential'])

    def test_one_oversized_request_does_not_retire_a_key_with_money_left(self):
        self.ledger.set_limits(self.key, {'weekly': 0.1})
        spent, error = self.ask()
        self.assertEqual((spent, self.sends), (0, 0))
        verdict = self.profile.classify_api_error(error)
        self.assertEqual((verdict['should_rotate_credential'], verdict['should_fallback']), (False, True))
        self.assertIn('left', str(error))
        self.assertIsNone(self.ask(Run(used=usage(10)), messages=[{'role': 'user', 'content': 'hi'}])[1])

    def test_an_unreadable_ledger_blocks_spending(self):
        self.ledger.dir.mkdir(parents=True, exist_ok=True)
        self.ledger.limits_path.write_text('{broken', encoding='utf-8')
        with self.assertRaises(self.sdk.CursorSDKRunError):
            self.client().chat.completions.create(model='grok-4.7', messages=[])
        self.assertEqual(self.sends, 0)

    def test_usage_command_shows_limited_windows_only(self):
        self.ledger.set_limits(self.key, {'weekly': 50, 'monthly': 200})
        self.ledger.settle(self.ledger.admit(self.key, 'x'), cost=20)
        snap = self.profile.fetch_account_usage(api_key='fixture-key')
        self.assertEqual({w.label: w.used_percent for w in snap.windows}, {'Weekly': 40, 'Monthly': 10})
        self.assertIn('$20.00 of $200.00', ' '.join(w.detail or '' for w in snap.windows))


if __name__ == '__main__':
    unittest.main()
