"""v5.89.357: the push-to-staging release pipeline stays wired together."""
import os
import subprocess
import unittest

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))


class TestReleasePipeline(unittest.TestCase):

    def _wf(self, name):
        with open(os.path.join(HERE, '.github', 'workflows', name), encoding='utf-8') as f:
            return yaml.safe_load(f)

    def test_release_workflow_runs_on_staging_and_can_write(self):
        wf = self._wf('release.yml')
        self.assertEqual(wf[True]['push']['branches'], ['staging'])  # yaml parses `on` as True
        self.assertEqual(wf['permissions']['contents'], 'write')
        jobs = wf['jobs']
        self.assertEqual(list(jobs), ['gate', 'staging', 'promote', 'production'])
        self.assertIn('staging', jobs['promote']['needs'])
        self.assertIn('promote', jobs['production']['needs'])
        steps = ' '.join(s.get('run', '') for s in jobs['promote']['steps'])
        self.assertIn('merge-base --is-ancestor origin/main HEAD', steps)
        self.assertIn('git push origin HEAD:main', steps)

    def test_helper_scripts_exist_and_parse(self):
        for rel in ('scripts/ci/wait_for_version.sh', 'scripts/ci/http_smoke.sh', 'scripts/ow_release.sh'):
            path = os.path.join(HERE, rel)
            self.assertTrue(os.path.exists(path), rel)
            subprocess.run(['bash', '-n', path], check=True)

    def test_render_services_auto_deploy_from_the_two_branches(self):
        with open(os.path.join(HERE, 'render.yaml'), encoding='utf-8') as f:
            r = yaml.safe_load(f)
        by_branch = {s.get('branch'): s for s in r['services'] if s.get('type') == 'web'}
        self.assertTrue(by_branch['main'].get('autoDeploy'))
        self.assertTrue(by_branch['staging'].get('autoDeploy'))

    def test_ci_runs_on_staging_pushes(self):
        wf = self._wf('ci.yml')
        self.assertIn('staging', wf[True]['push']['branches'])

    def test_gate_checks_version_stamp_and_changelog(self):
        wf = self._wf('release.yml')
        run = ' '.join(s.get('run', '') for s in wf['jobs']['gate']['steps'])
        for needle in ('sort -V', 'static/sw.js', 'CHANGELOG.md', 'run_ci_integrity.py', 'prepackage_guard.py'):
            self.assertIn(needle, run)


if __name__ == '__main__':
    unittest.main()
