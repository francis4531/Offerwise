"""v5.89.358: the push-to-main release pipeline stays wired together."""
import os
import subprocess
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))


class TestReleasePipeline(unittest.TestCase):

    def _wf(self, name):
        with open(os.path.join(HERE, '.github', 'workflows', name), encoding='utf-8') as f:
            return yaml.safe_load(f)

    def test_release_workflow_runs_on_main_and_moves_production(self):
        wf = self._wf('release.yml')
        self.assertEqual(wf[True]['push']['branches'], ['main'])  # yaml parses `on` as True
        self.assertEqual(wf['permissions']['contents'], 'write')
        jobs = wf['jobs']
        self.assertEqual(list(jobs), ['gate', 'promote', 'production'])
        self.assertEqual(jobs['promote']['needs'], 'gate')
        self.assertIn('promote', jobs['production']['needs'])
        steps = ' '.join(s.get('run', '') for s in jobs['promote']['steps'])
        self.assertIn('merge-base --is-ancestor origin/production HEAD', steps)
        self.assertIn('git push origin HEAD:refs/heads/production', steps)

    def test_helper_scripts_exist_and_parse(self):
        for rel in ('scripts/ci/wait_for_version.sh', 'scripts/ci/http_smoke.sh', 'scripts/ow_release.sh'):
            path = os.path.join(HERE, rel)
            self.assertTrue(os.path.exists(path), rel)
            subprocess.run(['bash', '-n', path], check=True)

    def test_render_production_deploys_the_production_branch_only(self):
        with open(os.path.join(HERE, 'render.yaml'), encoding='utf-8') as f:
            r = yaml.safe_load(f)
        by_name = {s.get('name'): s for s in r['services'] if s.get('type') == 'web'}
        self.assertEqual(by_name['offerwise']['branch'], 'production')
        self.assertTrue(by_name['offerwise'].get('autoDeploy'))
        if 'offerwise-staging' in by_name:
            self.assertFalse(by_name['offerwise-staging'].get('autoDeploy'))

    def test_release_script_pushes_main(self):
        src = open(os.path.join(HERE, 'scripts', 'ow_release.sh'), encoding='utf-8').read()
        self.assertIn('git push origin HEAD:main', src)
        self.assertNotIn('HEAD:staging', src)

    def test_ci_runs_on_main_pushes(self):
        wf = self._wf('ci.yml')
        self.assertIn('main', wf[True]['push']['branches'])

    def test_gate_checks_version_stamp_and_changelog(self):
        wf = self._wf('release.yml')
        run = ' '.join(s.get('run', '') for s in wf['jobs']['gate']['steps'])
        for needle in ('sort -V', 'static/sw.js', 'CHANGELOG.md', 'run_ci_integrity.py', 'prepackage_guard.py'):
            self.assertIn(needle, run)

    def test_gate_runs_every_suite_ci_runs(self):
        """v5.89.359: a deploy must not skip suites CI runs. .358 shipped with CI red
        because the gate ran only the unit tests."""
        wf = self._wf('release.yml')
        run = ' '.join(s.get('run', '') for s in wf['jobs']['gate']['steps'])
        self.assertIn('-m "not e2e"', run)
        self.assertIn('-m "e2e"', run)
        ci = self._wf('ci.yml')
        ci_run = ' '.join(s.get('run', '') for s in ci['jobs']['test']['steps'])
        for f in ('test_all_60_workflows.py', 'test_coverage_final.py', 'test_coverage_gaps.py',
                  'test_e2e_onboarding_drip.py', 'test_forum_scanner.py'):
            if f in ci_run:
                self.assertIn(f, run, f'{f} runs in CI but not in the release gate')


if __name__ == '__main__':
    unittest.main()
