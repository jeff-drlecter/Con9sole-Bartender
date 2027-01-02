"""Synthetic public GitHub evidence and actual inline Fly gates, with no network."""
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from scripts.emergency_voice_release import REPO, authorize, prepare
from scripts.inspect_round_readiness import inspect, require_idle
from scripts.preflight_release import command, compare

ROOT = Path(__file__).resolve().parents[1]
HEAD, MAIN, PREVIOUS = ('a' * 40, 'b' * 40, 'c' * 40)


class EmergencyVoice(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ID='42', REVIEW_ENVIRONMENT_ID='19',
                        GITHUB_SHA=MAIN, GITHUB_REF_PROTECTED='true', GITHUB_RUN_ATTEMPT='1',
                        GITHUB_REF='refs/heads/main', GITHUB_REPOSITORY=REPO,
                        GITHUB_STEP_SUMMARY=str(self.root / 'audit'))
        self.inputs = dict(emergency_voice='true', incident_pr='17', reviewed_head=HEAD,
                           release_commit=MAIN, incident_reason='修正跨區搬房')
        self.review = dict(state='approved', user=dict(id=232558228, login='jeff-drlecter'),
                           environments=[dict(name='emergency-voice', id=19)], comment=f'VOICE 42 17 {HEAD} {MAIN} 修正跨區搬房')
        repo = dict(full_name=REPO)
        self.pull = dict(number=17, merged=True, base=dict(ref='main', repo=repo),
                         head=dict(sha=HEAD, repo=repo), merge_commit_sha=MAIN)
        self.ci = dict(event='pull_request', status='completed', conclusion='success',
                       head_repository=repo, head_sha=HEAD, id=29, pull_requests=[
                           dict(number=17, head=dict(sha=HEAD), base=dict(ref='main', sha=PREVIOUS))])
        self.api = {
            'environments/emergency-voice': dict(id=19, name='emergency-voice',
                deployment_branch_policy=dict(protected_branches=True, custom_branch_policies=False),
                protection_rules=[dict(type='required_reviewers', reviewers=[
                    dict(type='User', reviewer=dict(self.review['user']))])]),
            'actions/runs/42/approvals': [self.review],
            'actions/runs/29/jobs': dict(total_count=2, jobs=[
                dict(name=name, conclusion='success') for name in ('validate', 'runtime-python')]),
            'pulls/17': self.pull,
            'git/commits/' + MAIN: dict(sha=MAIN, tree=dict(sha=HEAD), parents=[dict(sha=PREVIOUS)]),
            'git/commits/' + HEAD: dict(sha=HEAD, tree=dict(sha=HEAD)),
            f'actions/workflows/python-checks.yml/runs?event=pull_request&head_sha={HEAD}&per_page=1':
                dict(workflow_runs=[self.ci]),
            'git/ref/heads/main': dict(object=dict(sha=MAIN)),
        }

    def stage(self, stage):
        return prepare(stage, self.env, self.inputs, self.root, self.api.__getitem__)

    def test_policy_before_review_and_binding_at_each_stage(self):
        key = 'environments/emergency-voice'
        gate = self.api[key]
        self.assertEqual(prepare('policy', self.env, self.inputs, self.root, {key:gate}.__getitem__), '19')
        self.assertIn('VOICE run 42', self.stage('review'))
        for bad in [dict(gate, protection_rules=[]), dict(gate, name='production'),
                    dict(gate, deployment_branch_policy=None),
                    dict(gate, protection_rules=[dict(type='required_reviewers', reviewers=[
                        dict(type='User', reviewer=dict(id=10, login='other'))])])]:
            self.api[key] = bad
            with self.assertRaises(ValueError):
                self.stage('policy')
        self.api[key] = gate
        for stage in ('review', 'request', 'preflight', 'cutover'):
            for target, field, bad in [
                    (self.env, 'REVIEW_ENVIRONMENT_ID', ''),
                    (self.review, 'comment', self.review['comment'].replace('42 ', '41 ')),
                    (self.review, 'comment', self.review['comment'].replace(HEAD, PREVIOUS)),
                    (self.review['environments'][0], 'name', 'production'),
                    (self.review['environments'][0], 'id', 20),
                    (gate, 'id', 20),
                    (self.api, 'actions/runs/42/approvals', [])]:
                old, target[field] = target[field], bad
                with self.subTest(stage=stage, field=field), self.assertRaises(ValueError):
                    self.stage(stage)
                target[field] = old
        del self.api[key]
        with self.assertRaises(KeyError):
            self.stage('policy')

    def test_normal_entrypoint_without_approval_or_fly(self):
        path = self.root / 'event'
        for event, inputs in [('push', {}), ('workflow_dispatch', dict(emergency_voice='false'))]:
            path.write_text(json.dumps(dict(inputs=inputs)))
            result = subprocess.run([sys.executable, '-B', '-m', 'scripts.emergency_voice_release', 'request'],
                                    cwd=ROOT, env=dict(GITHUB_EVENT_PATH=str(path), GITHUB_EVENT_NAME=event),
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual((result.returncode, result.stdout.strip()), (0, 'ordinary'))
            for stage in ('policy', 'review', 'preflight', 'cutover'):
                with self.assertRaises(ValueError):
                    prepare(stage, dict(GITHUB_EVENT_NAME=event), inputs, self.root, self.fail)

    def test_only_explicit_first_protected_dispatch_with_matching_approval(self):
        self.assertEqual(self.stage('request'), 'emergency')
        for event, fields in [('push', {}), ('workflow_dispatch', {}),
                              ('workflow_dispatch', dict(emergency_voice='false', incident_pr=''))]:
            self.assertIsNone(authorize(dict(GITHUB_EVENT_NAME=event), fields, self.fail))
        cases = [
            (self.env, dict(GITHUB_EVENT_NAME='push', GITHUB_REF='refs/heads/other',
                            GITHUB_REF_PROTECTED='false', GITHUB_RUN_ATTEMPT='2', GITHUB_REPOSITORY='a/b')),
            (self.inputs, dict(emergency_voice='false', incident_pr='0', reviewed_head=MAIN,
                               release_commit=PREVIOUS, incident_reason='issue\n# injected')),
            (self.review, dict(state='rejected', comment='approved', environments=[dict(name='test')])),
            (self.review['user'], dict(id=10, login='other')),
            (self.pull, dict(number=18, merged=False, merge_commit_sha=HEAD)),
            (self.pull['head'], dict(sha=MAIN)), (self.pull['base'], dict(ref='test')),
            (self.api['git/commits/' + HEAD]['tree'], dict(sha=PREVIOUS)),
            (self.api['git/ref/heads/main']['object'], dict(sha=PREVIOUS)),
            (self.ci, dict(head_sha=MAIN, conclusion='failure', status='queued', pull_requests=[])),
            (self.ci['pull_requests'][0], dict(number=18)),
            (self.ci['pull_requests'][0]['base'], dict(ref='different', sha=MAIN)),
            (self.api, {'actions/runs/42/approvals': []}),
            (self.api['actions/runs/29/jobs']['jobs'][0], dict(conclusion='skipped', name='other')),
        ]
        for target, changes in cases:
            for key, bad in changes.items():
                old, target[key] = target[key], bad
                with self.subTest(key=key), self.assertRaises(ValueError):
                    self.stage('request')
                target[key] = old
        for key in self.inputs:
            with self.subTest(missing=key), self.assertRaises((ValueError, KeyError)):
                authorize(self.env, {k:v for k,v in self.inputs.items() if k != key}, self.api.__getitem__)
        with self.assertRaises(OSError):
            authorize(self.env, self.inputs, lambda _: (_ for _ in ()).throw(OSError()))

    def stores(self):
        (self.root / 'cogs').mkdir()
        self.cards = self.root / 'squad_cards.json'
        self.session = dict(id='d' * 32, started=100, destination=20, participants={'77': 'PRIVATE'})
        self.cards.write_text(json.dumps(dict(sessions={'15': self.session})))
        self.book = self.root / 'squad_plans.json'
        self.book.write_text('{"schema":2,"plans":{}}')
        self.stats = self.root / 'community_stats.sqlite3'
        with sqlite3.connect(self.stats) as db:
            db.executescript("""
            CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT,origins TEXT,
                                                  message_id INTEGER,scope TEXT,batch INTEGER);
            CREATE TABLE squad_ended_sessions(session_id TEXT);
            CREATE TABLE squad_closed_notices(session_id TEXT,scope TEXT,batch INTEGER,message_id INTEGER,compact INTEGER);
            CREATE TABLE squad_card_posts(state TEXT);
            """)
        script = 'inspect_round_readiness.py'
        (self.root / script).write_bytes((ROOT / 'scripts' / script).read_bytes())
        for check in ('verify_community_runtime', 'verify_news_category_state'):
            (self.root / (check+'.py')).write_text(f'print("{check}")')

    def remote(self, cmd, *args, commit=PREVIOUS):
        return subprocess.run([sys.executable, *shlex.split(cmd)[1:], *args],
                              env=dict(DRINK_DATA_DIR=str(self.root), PATH=os.environ['PATH'], APP_COMMIT=commit,
                                       PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1'),
                              cwd=self.root, capture_output=True, text=True)

    def test_actual_ssh_payloads_backup_and_races(self):
        self.stores()
        before = self.cards.read_bytes()
        ordinary = self.remote(command(self.root, record_plans=True))
        self.assertNotEqual(ordinary.returncode, 0)
        self.assertIn('persisted_active_voice_sessions_present', ordinary.stderr)
        first = self.remote(self.stage('preflight'))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('WARNING:', first.stdout)
        self.assertIn('Passed verify_news_category_state', first.stdout)
        backup = self.remote('python', '-c', (ROOT / 'scripts/backup_runtime.py').read_text(), MAIN)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        snapshot = compare(first.stdout, backup.stdout)
        final = self.stage('cutover')
        args = ('--require-idle', '--match-plans', snapshot)
        last = self.remote(final, *args)
        self.assertEqual(last.returncode, 0, last.stderr)
        self.assertIn('WARNING:', last.stdout)
        self.assertEqual(self.cards.read_bytes(), before)
        audit = (self.root / 'audit').read_text()
        for text in [HEAD, MAIN, PREVIOUS, '修正跨區搬房', 'run 42', 'PR 17', 'cutover', 'preflight']:
            self.assertIn(text, audit)
        self.assertNotIn('PRIVATE', first.stdout + last.stdout + audit)
        self.assertNotEqual(self.remote(final, *args, commit=MAIN).returncode, 0)
        self.assertNotEqual(self.remote(final, *args[:-1], '0'*64).returncode, 0)
        self.api['actions/runs/42/approvals'] = []
        with self.assertRaises(ValueError):
            self.stage('cutover')
        with sqlite3.connect(self.stats) as db:
            db.execute("INSERT INTO squad_interest_delivery VALUES ('s','[]','pending','{}',NULL,'x',1)")
        self.assertNotEqual(self.remote(final, *args).returncode, 0)

    def test_strict_flags_no_stacked_exemptions(self):
        self.stores()
        result = inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True)
        for key in result:
            if key.endswith('_present'):
                for value in (None, 1, 'true', True):
                    if key == 'persisted_active_voice_sessions_present' and value is True:
                        continue
                    with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                        require_idle({**result, key:value, 'resumable_instant_only':True},
                                     preserve_instant=True, emergency=True)
                with self.assertRaises(ValueError):
                    require_idle({k:v for k,v in result.items() if k != key}, preserve_instant=True, emergency=True)
        for key in ('inspection', 'notification_store', 'legacy_activity_state', 'voice_records_verified',
                    'plan_snapshot', 'receipt_origin_column'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                require_idle({**result, key:''}, preserve_instant=True, emergency=True)

    def test_malformed_trailing_session_unknown_delivery_and_missing_store(self):
        self.stores()
        for row in ({}, None, self.session, dict(self.session, id='e'*32, ended=False)):
            self.cards.write_text(json.dumps(dict(sessions={'15':self.session, '16':row})))
            with self.assertRaises(ValueError):
                inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True)
        for field, state in [('voice_invite', 'revoking'), ('voice_invite', 'uncertain'),
                             ('voice_invite', 'requested'), ('voice_cleanup', 'pending'),
                             ('voice_scope_cleanup', 'deferred')]:
            row = {**self.session, field:dict(state=state)}
            self.cards.write_text(json.dumps(dict(sessions={'15':row})))
            with self.assertRaises(ValueError):
                inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True)
        self.cards.write_text('{"sessions":{},"voice_invite_cleanup_pending":{"pending":{}}}')
        with self.assertRaises(ValueError):
            inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True)
        self.cards.write_text('{"sessions":{}}')
        with sqlite3.connect(self.stats) as db:
            db.execute("INSERT INTO squad_card_posts VALUES('new_state')")
        self.assertNotEqual(self.remote(self.stage('preflight')).returncode, 0)
        self.cards.unlink()
        with sqlite3.connect(self.stats) as db:
            db.execute('DELETE FROM squad_card_posts')
        self.assertNotEqual(self.remote(self.stage('preflight')).returncode, 0)

    def test_active_invite_is_not_idle_voice_even_before_revocation_is_recorded(self):
        self.stores()
        payload = self.stage('preflight')
        for changes in ({}, {'ended':120}, {'scope_stopped':True}):
            invite = dict(state='active')
            if changes:
                invite.update(code='PRIVATE', expires=9999999999, voice=16, creator=1,
                              scope_stopped=changes.get('scope_stopped', False))
            other = dict(self.session, id='e'*32, voice_invite=invite, ended=changes.get('ended'))
            self.cards.write_text(json.dumps(dict(sessions={'15':self.session, '16':other})))
            result = self.remote(payload)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('PRIVATE', result.stdout + result.stderr)
        self.cards.write_text(json.dumps(dict(sessions={'15':self.session}, community_name_updates={'a':1})))
        self.assertNotEqual(self.remote(payload).returncode, 0)

    def test_completed_delivery_only_and_no_inferred_approval(self):
        self.stores()
        from features.plan_delivery import new_delivery, options
        from features.plan_assembly_state import new_assembly
        plan = dict(id='a', status='ended', game='FC', mode='Clubs', start=1, guild=1,
                    owner=2, channel=3, party=1, capacity=None, members=[])
        def read():
            self.book.write_text(json.dumps(dict(schema=2, plans={'a':plan})))
            return inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True)
        self.assertTrue(read()['voice_records_verified'])
        plan.update(delivery=new_delivery(options(1, None)), assembly=new_assembly(False))
        self.assertTrue(read()['voice_records_verified'])
        for status in ('live', 'open', 'gathering', 'due', 'posting'):
            plan['status'] = status
            with self.assertRaises(ValueError):
                require_idle(read(), preserve_instant=True, emergency=True)
        plan['status'] = 'ended'
        for key, field, value in [('delivery', 'event', {'state':'creating'}),
                                  ('delivery', 'seen', None),
                                  ('delivery', 'notices', [{'state':'sent'}]),
                                  ('delivery', 'notices', [{'state':'sending'}]),
                                  ('assembly', 'due', {'state':'unexpected'})]:
            old, plan[key][field] = plan[key][field], value
            with self.assertRaises(ValueError):
                require_idle(read(), preserve_instant=True, emergency=True)
            plan[key][field] = old
        with sqlite3.connect(self.stats) as db:
            db.execute("INSERT INTO squad_ended_sessions VALUES ('s')")
            db.execute("INSERT INTO squad_interest_delivery VALUES ('s','[]','sent','{}',30,'x',1)")
        with self.assertRaises(ValueError):
            read()
        with sqlite3.connect(self.stats) as db:
            db.execute("INSERT INTO squad_closed_notices VALUES ('s','x',1,30,1)")
        self.assertTrue(read()['voice_records_verified'])

    def test_workflow_production_sequence(self):
        workflow = (ROOT / '.github/workflows/fly-deploy.yml').read_text()
        self.assertIn('environment: production', workflow)
        self.assertIn('default: false', workflow)
        gates, deploy = workflow.split('\n  deploy:\n')
        self.assertNotIn('secrets.', gates)
        self.assertNotIn('flyctl', gates)
        self.assertNotIn('environment: production', gates)
        self.assertIn('environment: emergency-voice', gates)
        self.assertIn('needs: emergency_policy', gates)
        self.assertIn('emergency_voice_release review', gates)
        self.assertIn('needs: [emergency_policy, emergency_review, admission]', deploy)
        self.assertIn("needs.emergency_policy.result == 'skipped' && needs.emergency_review.result == 'skipped'", deploy)
        self.assertIn("needs.emergency_policy.result == 'success' && needs.emergency_review.result == 'success'", deploy)
        self.assertNotIn('environment: emergency-voice', deploy)
        self.assertNotIn('${{ inputs.', workflow)
        self.assertEqual(workflow.count('REQUEST: ${{ steps.request.outputs.mode }}'), 2)
        self.assertEqual(workflow.count('flyctl deploy --image'), 1)
        tokens = ['python scripts/verify.py all', 'emergency_voice_release request', 'release_machine.py',
                  'emergency_voice_release preflight', 'backup_runtime.py', 'emergency_voice_release cutover',
                  'preflight_release.py --compare', '--require-idle --match-plans', 'measure_deploy_gap.py',
                  'flyctl deploy --image', 'Verify Fly.io machine status', 'verify_release.py', 'Report recovery']
        offsets = [workflow.index(token) for token in tokens]
        self.assertEqual(offsets, sorted(offsets))
