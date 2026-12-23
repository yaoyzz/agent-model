import importlib.util
import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path

SOURCE = Path(__file__).parents[1] / 'provider' / 'budget.py'


def load():
    spec = importlib.util.spec_from_file_location('grok_budget_under_test', SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# A Wednesday, local time, so week and month windows are both mid-flight.
NOW = datetime(2026, 12, 16, 12, 0).timestamp()
HOUR = 3600


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.budget = load()
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ledger = self.budget.Ledger(self.dir)
        self.key = self.budget.fingerprint('fixture-key')

    def spend(self, usd, at=NOW):
        ticket = self.ledger.admit(self.key, 'grok-4.7', now=at)
        self.ledger.settle(ticket, cost=usd, now=at)

    def test_twenty_of_two_hundred_monthly_is_ten_percent(self):
        self.ledger.set_limits(self.key, {'monthly': 200})
        self.spend(20)
        monthly = self.ledger.windows(self.key, now=NOW)['monthly']
        self.assertEqual((monthly['spent'], monthly['limit'], monthly['used_percent']), (20, 200, 10))
        self.assertEqual(monthly['remaining'], 90)
        self.assertEqual(datetime.fromtimestamp(monthly['reset_at']), datetime(2027, 1, 1))

    def test_limits_are_optional_and_validated(self):
        self.assertEqual(self.ledger.limits(self.key), {})
        self.spend(500)
        self.ledger.admit(self.key, 'grok-4.7', now=NOW)  # no limit set, nothing enforced
        for bad in ({'weekly': 0}, {'weekly': -1}, {'weekly': 'ten'}, {'weekly': True},
                    {'weekly': float('nan')}, {'daily': 5}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.ledger.set_limits(self.key, bad)
        self.ledger.set_limits(self.key, {'session': 5, 'weekly': 20, 'monthly': None})
        self.assertEqual(self.ledger.limits(self.key), {'session': 5, 'weekly': 20})

    def test_each_window_blocks_until_its_own_reset(self):
        self.ledger.set_limits(self.key, {'session': 5})
        self.spend(5)
        with self.assertRaises(self.budget.LimitReached) as caught:
            self.ledger.admit(self.key, 'grok-4.7', now=NOW + HOUR)
        self.assertEqual((caught.exception.window, caught.exception.reset_at), ('session', NOW + 5 * HOUR))
        self.ledger.admit(self.key, 'grok-4.7', now=NOW + 5 * HOUR + 1)

    def test_week_starts_monday_and_ignores_older_spend(self):
        self.ledger.set_limits(self.key, {'weekly': 10})
        self.spend(9, at=datetime(2026, 12, 13, 23, 59).timestamp())  # Sunday
        self.spend(4, at=datetime(2026, 12, 14, 0, 1).timestamp())
        week = self.ledger.windows(self.key, now=NOW)['weekly']
        self.assertEqual(week['spent'], 4)
        self.assertEqual(datetime.fromtimestamp(week['reset_at']), datetime(2026, 12, 21))

    def test_concurrent_requests_cannot_all_slip_under_the_last_dollar(self):
        self.ledger.set_limits(self.key, {'weekly': 1})
        self.spend(0.9)
        results, gate = [], threading.Barrier(8)

        def call():
            gate.wait()
            try:
                results.append(self.ledger.admit(self.key, 'grok-4.7', estimate=0.08, now=NOW))
            except self.budget.RequestTooLarge:
                results.append(None)
        threads = [threading.Thread(target=call) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r is not None for r in results), 1)

    def test_money_reserved_by_running_requests_does_not_count_as_a_reached_limit(self):
        self.ledger.set_limits(self.key, {'weekly': 1})
        ticket = self.ledger.admit(self.key, 'grok-4.7', estimate=1, now=NOW)
        with self.assertRaises(self.budget.RequestTooLarge):  # refused, but not benched until next week
            self.ledger.admit(self.key, 'grok-4.7', estimate=0.1, now=NOW)
        self.ledger.settle(ticket, cost=0.2)
        self.ledger.admit(self.key, 'grok-4.7', estimate=0.1, now=NOW)

    def test_a_request_that_never_reports_usage_keeps_its_estimate(self):
        self.ledger.set_limits(self.key, {'weekly': 10})
        ticket = self.ledger.admit(self.key, 'grok-4.7', estimate=2, now=NOW)
        self.ledger.settle(ticket, cost=None, now=NOW)
        self.assertEqual(self.ledger.windows(self.key, now=NOW)['weekly']['spent'], 2)

    def test_keys_are_metered_apart_and_never_stored(self):
        other = self.budget.fingerprint('another-key')
        self.ledger.set_limits(self.key, {'weekly': 10})
        self.spend(3)
        self.assertEqual(self.ledger.spent(other, now=NOW)['weekly'], 0)
        for file in self.dir.rglob('*'):
            if file.is_file():
                self.assertNotIn(b'fixture-key', file.read_bytes())

    def test_a_deleted_key_cannot_spend_until_it_is_added_again(self):
        self.ledger.retire(self.key)
        with self.assertRaises(self.budget.BudgetUnavailable):
            self.ledger.admit(self.key, 'grok-4.7', now=NOW)
        self.assertEqual(self.ledger.retired(), {self.key})
        self.ledger.retire(self.key, False)
        self.ledger.admit(self.key, 'grok-4.7', now=NOW)

    def test_damaged_limits_fail_closed(self):
        self.ledger.set_limits(self.key, {'weekly': 10})
        self.ledger.limits_path.write_text('{broken', encoding='utf-8')
        with self.assertRaises(self.budget.BudgetUnavailable):
            self.ledger.admit(self.key, 'grok-4.7', now=NOW)

    def test_prices_split_cached_tokens_out_of_the_prompt(self):
        usage = dict(prompt_tokens=1_000_000, cached_tokens=600_000, cache_write_tokens=100_000, completion_tokens=100_000)
        # Opus 5.6: input 4, write 5, read 0.2, output 20 per million.
        self.assertAlmostEqual(self.budget.cost('claude-opus-5-6', **usage), 0.3 * 4 + 0.1 * 5 + 0.6 * 0.2 + 0.1 * 20)
        # No cache-write price is published for Grok: those tokens bill as input.
        self.assertAlmostEqual(self.budget.cost('grok-4.7@fast=false', **usage), 0.4 * 2 + 0.6 * 0.5 + 0.1 * 6)

    def test_fast_and_long_context_use_their_own_price(self):
        def out(model):
            return self.budget.cost(model, completion_tokens=1_000_000)
        self.assertEqual(out('grok-4.7@fast=true'), 12)
        self.assertEqual(out('grok-4.7@context=500k,fast=false'), 12)
        # Grok Build runs its own models Fast unless told otherwise. Never bill that as standard.
        self.assertEqual(out('grok-4.7'), 12)
        self.assertEqual(out('composer-2.5'), 15)
        self.assertEqual(out('claude-opus-5-6'), 20)
        self.assertEqual(out('claude-opus-5-6-fast'), 40)
        self.assertEqual(out('gpt-6.2-sol@fast=true'), 20)
        self.assertEqual(out('grok-4.7@context=500k,fast=true'), 18)
        self.assertEqual(out('grok-4.7@reasoning_effort=high,fast=false'), 6)

    def test_long_prompts_use_the_long_context_rate(self):
        def bill(model, context):
            return self.budget.cost(model, prompt_tokens=1_000_000, completion_tokens=1_000_000, context_tokens=context)
        self.assertEqual(bill('gpt-6.3-astra', 272_000), 8 + 40)
        self.assertEqual(bill('gpt-6.3-astra', 272_001), 16 + 60)
        self.assertEqual(bill('claude-opus-5-6', 900_000), 4 + 20)
        self.assertEqual(bill('grok-4.7@fast=false', 300_000), 4 + 12)

    def test_unknown_models_are_priced_at_the_top_rate(self):
        self.assertFalse(self.budget.is_priced('brand-new-model'))
        top = max(p[3] for p in self.budget.PRICES.values())
        self.assertEqual(self.budget.cost('brand-new-model', completion_tokens=1_000_000), top)

    def test_an_unlisted_model_still_pays_for_fast_and_long_context(self):
        top = self.budget.price('brand-new')
        self.assertEqual(self.budget.price('brand-new@fast=true'), tuple(2 * p for p in top))
        self.assertEqual(self.budget.price('brand-new', 300_000), (top[0] * 2, top[1] * 2, top[2] * 2, top[3] * 1.5))

    def test_model_family_matches_across_providers(self):
        same = self.budget.canonical_model
        self.assertEqual(same('claude-opus-5.6'), same('claude-opus-5-6@effort=max'))
        self.assertEqual(same('gpt-6.2-sol'), same('gpt-6-2-sol'))
        self.assertNotEqual(same('claude-opus-5-5'), same('claude-opus-5-6'))


if __name__ == '__main__':
    unittest.main()
