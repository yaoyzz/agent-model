"""One model, several ways to pay for it: which provider a rule uses next."""
import importlib.util
import sys
import unittest
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / 'dashboard'


def load(name):
    spec = importlib.util.spec_from_file_location('routing_test_' + name, DASHBOARD / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CODEX, CLAUDE, GROK = 'openai-codex', 'anthropic', 'grok-build'
DAY = 86400
CATALOGS = {'api:' + GROK: ['claude-opus-5-6', 'gpt-6.2-sol'], CODEX: ['gpt-6.2-sol'], CLAUDE: ['claude-opus-5-6'],
            GROK: ['claude-opus-5-6', 'gpt-6.2-sol', 'grok-4.7']}


def account(provider, left, days=5, **kw):
    window = None if left is None else {'remaining': left, 'reset_at': days * DAY}
    kw.setdefault('status', 'Available' if kw.get('in_rotation', True) else 'Rate-Limited')
    return {'provider': provider, 'id': provider + str(left), 'weekly': window, 'session': None, 'monthly': None,
            'in_rotation': True, **kw}


def route(provider, model, **kw):
    return {'provider': provider, 'model': model, **kw}


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.routing = load('routing')
        self.core = load('agent_model_core')
        self.opus = {'primary': route(CLAUDE, 'claude-opus-5-6', reasoning_effort='high'),
                     'fallbacks': [route(CODEX, 'gpt-6.2-sol')]}

    def pick(self, rule, *accounts, catalogs=CATALOGS):
        out = self.routing.routed(rule, list(accounts), catalogs, now=0)
        return [r['provider'] for r in [out['primary'], *out['fallbacks']]], out

    def test_the_better_ranked_provider_serves_the_model_and_the_other_backs_it_up(self):
        order, out = self.pick(self.opus, account(CLAUDE, 20), account(GROK, 80))
        self.assertEqual(order[:2], [GROK, CLAUDE])
        self.assertEqual(out['primary'], route(GROK, 'claude-opus-5-6', reasoning_effort='high'))
        order, _ = self.pick(self.opus, account(CLAUDE, 80), account(GROK, 20))
        self.assertEqual(order[:2], [CLAUDE, GROK])

    def test_fallback_keys_are_opt_in_and_rerank_inside_their_own_slot(self):
        login = route(CODEX, 'gpt-6.2-sol', api_provider=GROK)
        other = route(CLAUDE, 'unrelated')
        rule = {'primary': dict(self.opus['primary'], api_provider='off'), 'fallbacks': [login, other]}
        for left, pair in [(5, [GROK, CODEX]), (95, [CODEX, GROK])]:
            order, result = self.pick(rule, account(CLAUDE, 1), account(CODEX, left), account(GROK, 80))
            self.assertEqual(order, [CLAUDE, *pair, CLAUDE])
            cfg = self.core.apply_rule_to_config({}, result)
            self.assertNotIn('api_provider', str(cfg))
            self.assertTrue(self.routing.follows(cfg, rule, CATALOGS, self.core.config_matches_rule))
            cfg['fallback_model'].reverse()
            self.assertFalse(self.routing.follows(cfg, rule, CATALOGS, self.core.config_matches_rule))
        for key in (account(GROK, None), account(GROK, 80, in_rotation=False)):
            self.assertEqual(self.pick(rule, account(CODEX, 2), key)[1], rule)
        self.assertEqual(self.pick(rule, account(CODEX, 2), account(GROK, 90), catalogs={})[1], rule)

    def test_multiple_linked_slots_stay_in_sync(self):
        rule = {**self.opus, 'fallbacks': [dict(self.opus['fallbacks'][0], api_provider=GROK)]}
        order, result = self.pick(rule, account(CLAUDE, 1), account(CODEX, 5), account(GROK, 80))
        self.assertEqual(order, [GROK, CLAUDE, GROK, CODEX])
        cfg = self.core.apply_rule_to_config({}, result)
        self.assertTrue(self.routing.follows(cfg, rule, CATALOGS, self.core.config_matches_rule))

    def test_model_names_match_across_spelling(self):
        rule = {'primary': route(CODEX, 'gpt-6.2-sol'), 'fallbacks': []}
        _, out = self.pick(rule, account(CODEX, 1), account(GROK, 90), catalogs={**CATALOGS, GROK: ['gpt-6-2-sol']})
        self.assertEqual(out['primary'], route(GROK, 'gpt-6-2-sol'))

    def test_an_api_rule_can_use_the_subscription_too(self):
        rule = {'primary': route(GROK, 'claude-opus-5-6'), 'fallbacks': []}
        self.assertEqual(self.pick(rule, account(CLAUDE, 90), account(GROK, 10))[0], [CLAUDE, GROK])

    def test_a_key_without_a_weekly_or_monthly_limit_is_never_chosen_automatically(self):
        self.assertEqual(self.pick(self.opus, account(CLAUDE, 1), account(GROK, None))[1], self.opus)

    def test_a_spent_key_is_dropped_and_a_spent_login_yields_to_the_key(self):
        self.assertEqual(self.pick(self.opus, account(CLAUDE, 50), account(GROK, 0, in_rotation=False))[1], self.opus)
        order, _ = self.pick(self.opus, account(CLAUDE, 0, in_rotation=False), account(GROK, 5))
        self.assertEqual(order[:2], [GROK, CLAUDE])

    def test_unknown_subscription_usage_does_not_push_work_onto_paid_credit(self):
        self.assertEqual(self.pick(self.opus, account(CLAUDE, None), account(GROK, 90))[0][:2], [CLAUDE, GROK])

    def test_a_failed_usage_check_does_not_push_work_onto_paid_credit(self):
        for status in ('Error', 'Unknown'):
            failed = account(CLAUDE, None, in_rotation=False, status=status)
            self.assertEqual(self.pick(self.opus, failed, account(GROK, 5))[0][:2], [CLAUDE, GROK], status)
            # One healthy but unmeasured login is enough, whatever its sibling has left.
            self.assertEqual(self.pick(self.opus, failed, account(CLAUDE, 1), account(GROK, 90))[0][0], CLAUDE)

    def test_a_login_missing_from_the_shared_pool_is_not_treated_as_spent(self):
        self.assertEqual(self.pick(self.opus, account(GROK, 90))[0][:2], [CLAUDE, GROK])

    def test_a_login_that_cannot_be_used_yields_to_the_key(self):
        for status in ('Rate-Limited', 'Sign-in required', 'Suspended', 'Parked'):
            order, _ = self.pick(self.opus, account(CLAUDE, None, in_rotation=False, status=status), account(GROK, 5))
            self.assertEqual(order[:2], [GROK, CLAUDE], status)

    def test_a_process_without_usage_data_keeps_the_current_choice(self):
        cold = [account(CLAUDE, None, in_rotation=False, status='Unknown'), account(GROK, 90)]
        for current in (CLAUDE, GROK):
            out = self.routing.routed(self.opus, cold, CATALOGS, now=0, current=current)
            self.assertEqual(out['primary']['provider'], current)

    def test_an_unreadable_login_does_not_hide_a_healthy_one(self):
        for status in ('Error', 'Unknown'):
            broken = account(CLAUDE, None, in_rotation=False, status=status)
            rows = [account(CLAUDE, 95), broken, account(GROK, 5)]
            out = self.routing.routed(self.opus, rows, CATALOGS, now=0, current=GROK)
            self.assertEqual(out['primary']['provider'], CLAUDE, status)

    def test_one_key_without_a_limit_disables_automatic_use(self):
        rows = account(CLAUDE, 1), account(GROK, 90), account(GROK, None)
        self.assertEqual(self.pick(self.opus, *rows)[1], self.opus)

    def test_a_standard_rule_never_becomes_the_fast_model(self):
        fast = {**CATALOGS, GROK: ['claude-opus-5-6-fast', 'claude-opus-5-6']}
        self.assertEqual(self.pick(self.opus, account(CLAUDE, 1), account(GROK, 90), catalogs=fast)[1]['primary']['model'],
                         'claude-opus-5-6')
        fast[GROK] = ['claude-opus-5-6-fast']
        self.assertEqual(self.pick(self.opus, account(CLAUDE, 1), account(GROK, 90), catalogs=fast)[1], self.opus)

    def test_rules_with_no_alternative_are_untouched(self):
        for primary in (route(GROK, 'grok-4.7'), route('nous', 'claude-opus-5-6'),
                        route(CLAUDE, 'claude-opus-5-6', base_url='https://relay.example')):
            rule = {'primary': primary, 'fallbacks': []}
            self.assertEqual(self.pick(rule, account(CLAUDE, 1), account(GROK, 90))[1], rule)

    def test_an_explicit_fallback_to_the_twin_is_not_listed_twice(self):
        rule = {'primary': route(CLAUDE, 'claude-opus-5-6'), 'fallbacks': [route(GROK, 'claude-opus-5-6')]}
        self.assertEqual(self.pick(rule, account(CLAUDE, 1), account(GROK, 90))[0], [GROK, CLAUDE])

    def test_small_differences_do_not_flip_the_choice_back_and_forth(self):
        close = (account(CLAUDE, 50), account(GROK, 52))
        for current, want in ((CLAUDE, CLAUDE), (GROK, GROK)):
            out = self.routing.routed(self.opus, list(close), CATALOGS, now=0, current=current)
            self.assertEqual(out['primary']['provider'], want)

    def test_a_routed_config_still_counts_as_following_its_rule(self):
        for accounts in ((account(CLAUDE, 1), account(GROK, 90)), (account(CLAUDE, 90), account(GROK, 1))):
            cfg = self.core.apply_rule_to_config({}, self.pick(self.opus, *accounts)[1])
            self.assertTrue(self.routing.follows(cfg, self.opus, CATALOGS, self.core.config_matches_rule))
        other = self.core.apply_rule_to_config({}, {'primary': route(GROK, 'grok-4.7'), 'fallbacks': []})
        self.assertFalse(self.routing.follows(other, self.opus, CATALOGS, self.core.config_matches_rule))


if __name__ == '__main__':
    unittest.main()
