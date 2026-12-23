"""An agent whose rule can use Grok Build gets the provider without the user installing it."""
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from test_grok_accounts import GROK, GrokHome


class GrokReadyTests(GrokHome):
    def setUp(self):
        super().setUp()
        self.ready = self.api.grok_ready
        self.calls, self.problem = [], ''
        for name in ('planner', 'reviewer'):
            home = self.home / 'profiles' / name
            home.mkdir(parents=True)
            (home / 'config.yaml').write_text('plugins:\n  enabled: []\n', encoding='utf-8')

        def cli(profile, args, root):
            self.assertEqual(Path(root), self.home)
            self.calls.append((profile, args))
            if self.problem:
                return False, self.problem
            self.copy(profile)
            return True, ''
        catalogs = {'anthropic': ['claude-opus-5-6'], GROK: ['claude-opus-5-6', 'grok-4.7']}
        for item in (patch.object(self.ready, 'run_cli', side_effect=cli),
                     patch.object(self.ready, 'source', return_value=('file:///fixture', 'a' * 40)),
                     patch.object(self.api, '_route_catalogs', return_value=catalogs)):
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.ready.wait)

    def copy(self, profile):
        import shutil
        home = self.home if profile == 'default' else self.home / 'profiles' / profile
        shutil.copytree(self.ready.PROVIDER, home / 'plugins' / GROK, dirs_exist_ok=True)

    def assign(self, provider, model, bot='planner'):
        self.client.post('/rules', json={'name': model, 'primary': {'provider': provider, 'model': model}})
        rule = next(r['id'] for r in self.client.get('/state').json()['rules'] if r['name'] == model)
        self.client.post('/assign', json={'bot': bot, 'rule_id': rule})
        self.ready.wait()

    def status(self, bot='planner'):
        return self.client.get('/agent-model').json()['bots'][bot]

    def test_applying_a_grok_rule_installs_the_provider_for_that_agent_only(self):
        self.assign(GROK, 'grok-4.7')
        self.assertEqual(self.calls, [('planner', ['plugins', 'install', 'file:///fixture', '--ref', 'a' * 40,
                                                   '--enable', '--yes-deps'])])
        self.assertTrue(self.ready.is_ready(self.home / 'profiles' / 'planner'))
        self.assign(GROK, 'grok-4.7')
        self.assertEqual(len(self.calls), 1, 'a ready agent is not reinstalled')

    def test_a_login_rule_installs_it_once_a_key_can_serve_the_model(self):
        self.assign('anthropic', 'claude-opus-5-6')
        self.assertEqual(self.calls, [], 'no key, so Grok Build is not an option yet')
        self.assertEqual(self.add().status_code, 200)
        self.ready.wait()
        self.assertEqual([c[0] for c in self.calls], ['planner'])

    def test_a_rule_grok_cannot_serve_installs_nothing(self):
        self.add()
        self.assign('nous', 'hermes-5')
        self.assertEqual(self.calls, [])

    def test_an_older_copy_is_replaced(self):
        self.copy('planner')
        (self.home / 'profiles' / 'planner' / 'plugins' / GROK / 'budget.py').write_text('old', encoding='utf-8')
        self.assign(GROK, 'grok-4.7')
        self.assertIn('--force', self.calls[0][1])
        self.assertTrue(self.ready.is_ready(self.home / 'profiles' / 'planner'))

    def test_a_failed_install_is_shown_and_can_be_retried(self):
        self.problem = 'no network'
        with patch.object(self.api.profile_enable, 'status', return_value={'status': 'active', 'revision': None}):
            self.assign(GROK, 'grok-4.7')
            self.assertEqual({k: self.status()[k] for k in ('status', 'job', 'error')},
                             {'status': 'grok', 'job': 'failed', 'error': 'no network'})
            self.assertEqual(self.status('reviewer')['status'], 'active')
            self.problem = ''
            self.client.post('/agent-model/enable', json={'bots': ['planner']})
            self.ready.wait()
            self.assertEqual(self.status()['status'], 'active')


class SourceTests(GrokHome):
    def test_an_install_targets_the_home_it_was_queued_for(self):
        """A queued job must not follow a later change of the process environment to another home."""
        enable = self.api.profile_enable
        with patch.object(enable.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 0, '', '')
            enable.run_cli('planner', ['plugins', 'list'], self.home / 'queued-for')
        self.assertEqual(run.call_args.kwargs['env']['HERMES_HOME'], str(self.home / 'queued-for'))

    def test_the_packaged_provider_is_served_as_one_unmodified_commit(self):
        ready = self.api.grok_ready
        url, sha = ready.source(self.home / 'plugin-data')
        self.assertEqual((url, sha), ready.source(self.home / 'plugin-data'), 'unchanged files keep their commit')
        clone = self.home / 'clone'
        git = ready._git_executable()
        subprocess.run([git, '-c', 'core.autocrlf=true', 'clone', '-q', url, str(clone)], check=True, capture_output=True)
        head = subprocess.run([git, '-C', str(clone), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True)
        self.assertEqual(head.stdout.strip(), sha)
        self.assertEqual(ready._digests(clone).items() & ready._digests(ready.PROVIDER).items(),
                         ready._digests(ready.PROVIDER).items())


if __name__ == '__main__':
    unittest.main()
