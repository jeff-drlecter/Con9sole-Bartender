"""Exercise the real CLI, Git planner and fence with an isolated host fixture."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import release_admission as admission
import test_resident_release as resident
import test_voice_fence as ledger


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        repo = self.repo = resident.GitPlan()
        self.addCleanup(repo.doCleanups)
        repo.setUp()
        self.bind((repo.target,), 'feature', repo.base, repo.base)

    def bind(self, chain, route, active, before):
        source = ledger.inputs('1'*64)
        runner = dict(source.runner | self.repo.env, GITHUB_SHA=chain[-1], GITHUB_WORKFLOW_SHA=chain[-1])
        self.env = dict(runner, GITHUB_REPOSITORY_ID='1057886080', GITHUB_REPOSITORY_OWNER_ID='232558228',
                        RESIDENT_ROUTE=route, RESIDENT_BEFORE=before)
        release = replace(source, runner=runner, active=active,
                          gates=dict(source.gates, run_current=True, range_authorized=True))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        fence = ledger.setup(root, release)
        fence.claim(release)
        self.host = admission.Approval(release, fence, chain[-1], chain, route)

    def invoke(self, stage, host, code=0, **changes):
        out, err = StringIO(), StringIO()
        with patch.object(admission, '_readback', return_value=host), redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(admission.main([stage], self.env | changes), code, stage)
        self.assertEqual(err.getvalue(), 'Release admission unavailable\n' if code else '')
        self.assertFalse(code and out.getvalue())
        return out.getvalue().strip()

    def test_no_enrolment_or_job_input_can_release(self):
        # Even on an enrolled operator machine this fixture must stay offline.
        absent = self.host.fence.authority.path.parent/'unenrolled'/'authority.json'
        with patch.object(admission.release_control, '_INSTALL', absent):
            self.assertIsNone(admission._readback())
        self.assertEqual(self.invoke('inspect', None, APPROVED='1', BOUND_SCOPE='bound-fake'), 'ci-only')
        for stage in ('check', 'route', 'backup', 'seal'):
            self.invoke(stage, None, 1, BOUND_SCOPE='bound-fake')

    def exercise(self):
        self.env['BOUND_SCOPE'] = self.invoke('inspect', self.host)
        self.assertRegex(self.env['BOUND_SCOPE'], '^bound-[0-9a-f]{64}$')
        for stage in ('check', 'route', 'backup', 'seal'):
            self.assertEqual(self.invoke(stage, self.host), '')
        self.invoke('seal', self.host, 1)
        self.invoke('inspect', self.host, 1)

    def test_automatic_route_uses_the_same_full_history(self):
        from scripts import automatic_release as auto
        fields = dict(target=self.repo.target, running=self.repo.base, active=self.repo.base)
        self.assertEqual(auto._route(self.env, fields, (self.repo.target,)), 'feature')
        (self.repo.root/'source.py').write_text('# image change')
        target = self.repo.commit()
        self.bind((self.repo.target, target), 'image', self.repo.base, self.repo.target)
        fields['target'] = target
        with self.assertRaises(ValueError):
            auto._route(self.env, fields, (target,))
        self.assertEqual(auto._route(self.env, fields, (self.repo.target, target)), 'image')

    def test_hot_route_only_once(self):
        self.exercise()

    def test_image_requires_all_unreleased_commits_and_current_checkout(self):
        (self.repo.root/'source.py').write_text('# image change')
        target = self.repo.commit()
        self.invoke('inspect', self.host, 1)
        self.bind((self.repo.target, target), 'image', self.repo.base, self.repo.target)
        for partial in ((target,), (), (target, self.repo.target)):
            self.invoke('inspect', replace(self.host, approved_commits=partial), 1)
        self.exercise()

    def test_wrong_context_or_authority(self):
        for key in ('GITHUB_REPOSITORY_ID', 'GITHUB_REPOSITORY_OWNER_ID', 'GITHUB_WORKFLOW_REF',
                    'GITHUB_SHA', 'GITHUB_REF_PROTECTED', 'GITHUB_EVENT_NAME', 'GITHUB_RUN_ID',
                    'GITHUB_RUN_ATTEMPT', 'RESIDENT_BEFORE', 'CANDIDATE'):
            self.invoke('inspect', self.host, 1, **{key: '2'})
        self.invoke('inspect', replace(self.host, current_main=self.repo.base), 1)
        self.invoke('inspect', replace(self.host, route='image'), 1)
        self.invoke('inspect', replace(self.host, evidence=replace(self.host.evidence, active=self.repo.target)), 1)
        self.invoke('inspect', self.host, 1, RESIDENT_ENABLED='0')

    def test_revalidate_before_effects(self):
        self.env['BOUND_SCOPE'] = self.invoke('inspect', self.host)
        release = self.host.evidence
        for stage in ('check', 'route', 'backup', 'seal'):
            self.invoke(stage, self.host, 1, BOUND_SCOPE='bound-stale')
            for gate in release.gates:
                revoked = replace(release, gates=release.gates | {gate: False})
                self.invoke(stage, replace(self.host, evidence=revoked), 1)
            if stage != 'check':
                for key in ('MACHINE', 'IMAGE', 'RESIDENT_ROUTE'):
                    self.invoke(stage, self.host, 1, **{key: 'changed'})
        self.host.fence.authority.path.unlink()
        self.invoke('seal', self.host, 1)


class WorkflowTests(unittest.TestCase):
    def test_supervised_install_uses_the_existing_ordinary_path(self):
        workflow = (Path(__file__).resolve().parents[1]/'.github/workflows/fly-deploy.yml').read_text()
        self.assertNotIn('release_admission', workflow)
        self.assertNotIn('voice-attest.yml', workflow)
        self.assertIn('needs: [emergency_policy, emergency_review]', workflow)
        deploy = workflow.split('\n  deploy:\n')[1]
        steps = ['environment: production', 'concurrency:', 'scripts/verify.py all --jobs 2',
                 'scripts.emergency_voice_release request', 'scripts.voice_cutover preflight',
                 'backup_runtime.py', 'scripts/preflight_release.py --compare',
                 'scripts.voice_cutover after-backup', 'Verify Fly.io machine status']
        offsets = [deploy.index(step) for step in steps]
        self.assertEqual(offsets, sorted(offsets))

    def test_full_ci_outside_production_and_separate_emergency(self):
        folder = Path(__file__).resolve().parents[1]/'.github/workflows'
        checks = (folder/'python-checks.yml').read_text().split('\njobs:\n')[1].rstrip()
        workflow = (Path(__file__).parent/'fixtures/unenrolled-release.yml.txt').read_text()
        ci, tail = workflow.split('\n  admission:\n')
        condition = "    if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n"
        self.assertEqual(ci.count(condition), 2)
        self.assertTrue(ci.replace(condition, '').rstrip().endswith(checks))
        entry, production = tail.split('\n  deploy:\n')
        self.assertIn('needs: [runtime-python, validate]', entry)
        admission_job = entry.split('\n  emergency_policy:')[0]
        setup = ['fetch-depth: 0', 'persist-credentials: false',
                 'actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0',
                 'python-version: "3.11"',
                 'python -m pip install --disable-pip-version-check --require-hashes -r requirements.txt',
                 'python -m scripts.release_admission inspect']
        order = [admission_job.index(item) for item in setup]
        self.assertEqual(order, sorted(order))
        self.assertIn("github.ref_protected && github.run_attempt == '1'", entry)
        self.assertIn("needs.admission.result == 'success' && startsWith(needs.admission.outputs.decision, 'bound-')",
                      production)
        self.assertIn("inputs.emergency_voice && needs.admission.result == 'skipped'", production)
        self.assertNotIn('!inputs.emergency_voice', production)
        self.assertEqual(production.count("if: github.event_name == 'push'"), 4)
        actions = ['release_admission check', 'Setup Flyctl', 'release_admission route',
                   'Build release image', 'release_admission backup', 'backup_runtime.py',
                   'release_admission seal', 'Deploy to Fly.io', 'Verify Fly.io machine status']
        offsets = [production.index(action) for action in actions]
        self.assertEqual(offsets, sorted(offsets))
