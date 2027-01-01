"""Synthetic public GitHub evidence and actual inline Fly gates, with no network."""
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import Mock, patch

from features.plan_delivery import options
from features.squad_plans import PlanBook
from scripts.emergency_voice_release import REPO, authorize, prepare
from scripts.inspect_round_readiness import confirm_emergency_schedule, inspect, require_idle, verify_emergency_occupancy
from scripts.preflight_release import command, compare, scheduled_check
from scripts.verify_release import CHECKS

ROOT = Path(__file__).resolve().parents[1]
HEAD, MAIN, PREVIOUS = ('a' * 40, 'b' * 40, 'c' * 40)
TESTED = 'd' * 40


class EmergencyVoice(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_RUN_ID='42', REVIEW_ENVIRONMENT_ID='19',
                        GITHUB_SHA=MAIN, GITHUB_REF_PROTECTED='true', GITHUB_RUN_ATTEMPT='1', MACHINE='abcd',
                        GITHUB_REF='refs/heads/main', GITHUB_REPOSITORY=REPO,
                        GITHUB_STEP_SUMMARY=str(self.root / 'audit'))
        self.inputs = dict(emergency_voice='true', incident_pr='17', reviewed_head=HEAD,
                           release_commit=MAIN, incident_reason='修正跨區搬房')
        self.review = dict(state='approved', user=dict(id=232558228, login='jeff-drlecter'),
                           environments=[dict(name='emergency-voice', id=19)], comment=f'P0 VOICE 42 17 {HEAD} {MAIN} 修正跨區搬房')
        repo = dict(full_name=REPO)
        self.pull = dict(number=17, merged=True, state='closed', merged_at='2027-01-01T00:00:00Z',
                         base=dict(ref='main', repo=repo, sha=PREVIOUS),
                         head=dict(sha=HEAD, repo=repo), merge_commit_sha=MAIN)
        self.ci = dict(event='pull_request', status='completed', conclusion='success',
                       path='.github/workflows/python-checks.yml',
                       head_repository=repo, head_sha=HEAD, id=29, pull_requests=[
                           dict(number=17, head=dict(sha=HEAD), base=dict(ref='main', sha=PREVIOUS))])
        self.jobs = [dict(name=name, run_id=29, head_sha=HEAD, status='completed', conclusion='success',
                          steps=[dict(name=f'PR checkout v1 17 {TESTED}', status='completed', conclusion='success')])
                     for name in ('validate', 'runtime-python')]
        self.associations = f'commits/{HEAD}/pulls?per_page=2'
        self.api = {
            self.associations: [],
            'environments/emergency-voice': dict(id=19, name='emergency-voice',
                deployment_branch_policy=dict(protected_branches=True, custom_branch_policies=False),
                protection_rules=[dict(type='required_reviewers', reviewers=[
                    dict(type='User', reviewer=dict(self.review['user']))])]),
            'actions/runs/42/approvals': [self.review],
            'actions/runs/29/jobs': dict(total_count=2, jobs=self.jobs),
            'git/commits/' + TESTED: dict(sha=TESTED, tree=dict(sha=HEAD),
                                          parents=[dict(sha=PREVIOUS), dict(sha=HEAD)]),
            'pulls/17': self.pull,
            'git/commits/' + MAIN: dict(sha=MAIN, tree=dict(sha=HEAD), parents=[dict(sha=PREVIOUS)]),
            'git/commits/' + HEAD: dict(sha=HEAD, tree=dict(sha=HEAD)),
            f'actions/workflows/python-checks.yml/runs?event=pull_request&head_sha={HEAD}&per_page=1':
                dict(workflow_runs=[self.ci]),
            'git/ref/heads/main': dict(object=dict(sha=MAIN)),
        }

    def stage(self, stage):
        return prepare(stage, self.env, self.inputs, self.root, self.api.__getitem__)

    def test_empty_run_links_need_unique_merged_pr_and_both_checkouts(self):
        linked = self.pull.copy()
        del linked['merged']  # GitHub's commit association list omits this field.
        self.api[self.associations] = [linked]
        for bad in (None, [linked, linked], [dict(linked, number=18)]):
            self.ci['pull_requests'] = bad
            with self.assertRaises(ValueError):
                self.stage('request')
        self.ci['pull_requests'] = []
        self.assertEqual(self.stage('request'), 'emergency')
        self.assertIn(f'CI 29, tested {TESTED}', self.stage('review'))
        with patch.dict(self.pull, base=dict(self.pull['base'], sha=MAIN)), self.assertRaises(ValueError):
            self.stage('request')
        for bad in ([], [linked, linked], [dict(linked, state='open')], [dict(linked, merged_at=None)],
                    [dict(linked, merged=False)], [dict(linked, merged=None)],
                    [dict(linked, merge_commit_sha=HEAD)], [dict(linked, number=18)],
                    [dict(linked, head=dict(sha=HEAD, repo=dict(full_name='other/repo')))],
                    [dict(linked, base=dict(linked['base'], sha=MAIN))]):
            self.api[self.associations] = bad
            with self.assertRaises(ValueError):
                self.stage('request')
        self.api[self.associations] = [linked]
        self.jobs[1]['steps'] = []
        with self.assertRaises(ValueError):
            self.stage('request')

    def test_checkout_receipts_bind_same_run_pr_and_exact_tested_tree(self):
        tested = self.api['git/commits/' + TESTED]
        job = self.jobs[0]
        step = job['steps'][0]
        for target, field, bad in [
                (self.ci, 'path', 'other.yml'), (self.api['actions/runs/29/jobs'], 'total_count', 3),
                (job, 'run_id', 30), (job, 'head_sha', MAIN), (job, 'status', 'queued'),
                (job, 'steps', []), (job, 'steps', [step, step]), (step, 'conclusion', 'skipped'),
                (step, 'status', 'queued'), (step, 'name', f'PR checkout v1 18 {TESTED}'),
                (step, 'name', f'PR checkout v1 17 {MAIN}'), (tested, 'sha', MAIN),
                (tested, 'parents', tested['parents'][::-1]), (tested['tree'], 'sha', MAIN)]:
            old, target[field] = target[field], bad
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                self.stage('request')
            target[field] = old

    def test_policy_before_review_and_binding_at_each_stage(self):
        key = 'environments/emergency-voice'
        gate = self.api[key]
        self.assertEqual(prepare('policy', self.env, self.inputs, self.root, {key:gate}.__getitem__), '19')
        self.assertIn('P0 VOICE run 42', self.stage('review'))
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
                    (self.review, 'comment', self.review['comment'].removeprefix('P0 ')),
                    (self.review, 'comment', self.review['comment'].replace('P0 ', 'P1 ')),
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
            (self.pull, dict(number=18, merged=False, state='open', merged_at=None, merge_commit_sha=HEAD)),
            (self.pull['head'], dict(sha=MAIN)), (self.pull['base'], dict(ref='test', sha=MAIN)),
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
        self.occupied_probe()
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
        for text in [HEAD, MAIN, PREVIOUS, '修正跨區搬房', 'P0 VOICE run 42', 'PR 17', 'cutover', 'preflight']:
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

    def scheduled_call(self):
        self.stores()
        now = int(time.time())
        book = PlanBook(self.book, clock=lambda: now - 600)
        key = book.create(guild=2, channel=3, owner=10, game='TFT', mode='Duo',
                          start=now+7200, party=1, capacity=4, assembly_host=True,
                          delivery_options=options(1, 4, notices=False))['id']
        book.publish(key, 11)
        book.act(key, 20, 'join_due', generation=1)
        book.availability(key, 'available')
        book.clean(key)
        self.occupied_probe()
        return book, key

    def occupied_probe(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        for name in ('scheduled_restart.version', 'emergency_scheduled.version'):
            (scripts / name).write_bytes((ROOT / 'scripts' / name).read_bytes())
        # Substitute only the local probe transport. No Fly or Discord connection.
        probe = self.root / 'core'
        probe.mkdir()
        (probe / '__init__.py').write_text(
            f'__path__.append({str(ROOT / "core")!r})')
        (probe / 'voice_probe_ipc.py').write_text(
            'import sys, pathlib\n'
            f'assert sys.argv[1:] == {["--phase","compare","--candidate",MAIN,"--running",PREVIOUS,"--machine","abcd","--attempt","42.1"]!r}\n'
            'print(pathlib.Path("occupancy").read_text())\n')
        (self.root / 'occupancy').write_text('{"covered":true,"humans":4}')

    def test_p0_voice_only_needs_fresh_coverage_even_without_bookings(self):
        self.stores()
        self.occupied_probe()
        payload = self.stage('preflight')
        first = self.remote(payload)
        self.assertEqual(first.returncode, 0, first.stderr)
        backup = self.remote('python', '-c', (ROOT / 'scripts/backup_runtime.py').read_text(), MAIN)
        digest = compare(first.stdout, backup.stdout)
        switched = self.simulate_switch(first.stdout, backup.stdout)
        self.assertEqual(switched.returncode, 0, switched.stderr)
        marker = self.root / 'scripts' / 'emergency_scheduled.version'
        marker.unlink()
        self.assertNotEqual(self.simulate_switch(first.stdout, backup.stdout).returncode, 0)
        marker.write_bytes((ROOT/'scripts'/marker.name).read_bytes())
        for response in ('{"covered":true,"humans":0}', '{"covered":false,"humans":4}', ''):
            (self.root / 'occupancy').write_text(response)
            self.assertNotEqual(self.remote(payload).returncode, 0)
            result = self.remote(self.stage('cutover'), '--require-idle', '--match-plans', digest)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('emergency_checked=', result.stdout)
        (self.root / 'occupancy').write_text('{"covered":true,"humans":4}')
        self.cards.write_text('{"sessions":{}}')
        self.assertNotEqual(self.remote(payload).returncode, 0)
        self.assertEqual(len((self.root/'switches').read_text().splitlines()), 1)

    def simulate_switch(self, first, backup, *, elapsed_ns=None, fault=''):
        """Run the actual image switch step locally. No external tools on PATH."""
        workflow = (ROOT / '.github/workflows/fly-deploy.yml').read_text()
        body = workflow.split('- name: Deploy to Fly.io\n', 1)[1].split('\n      - name:', 1)[0]
        shell = textwrap.dedent(body.split('run: |\n', 1)[1])
        (self.root/'plan-preflight.log').write_text(first)
        (self.root/'plan-backup.log').write_text(backup)
        (self.root/'evidence').write_text(json.dumps([self.inputs, self.api]))
        (self.root/'dispatch.py').write_text("""
import json, os, sys
from pathlib import Path
from unittest.mock import Mock
from scripts import emergency_voice_release as release
inputs, api = json.loads(Path('evidence').read_text())
if os.environ['ELAPSED']:
    release.time.monotonic_ns = Mock(side_effect=[0, 1, int(os.environ['ELAPSED'])])
release.dispatch(os.environ, inputs, Path.cwd(), sys.argv[1:], api.__getitem__)
""")
        fly = self.root/'flyctl'
        fly.write_text(r"""#!/bin/bash
case "$1" in
    ssh) [[ "$2 $3 $4 $5 $6 $7" == 'console --app con9sole-bartender --machine abcd -C' ]] || exit 1
         "$PY" -c 'import shlex, subprocess, sys, os
cmd = shlex.split(sys.argv[1])
assert cmd[:2] == ["python", "-c"]
child = subprocess.run([sys.executable, *cmd[1:]], capture_output=True)
out = child.stdout
if os.environ["FAULT"] == "missing": out = b""
if os.environ["FAULT"] == "duplicate": out += out
if os.environ["FAULT"] == "stale": out = out.replace(b"42.1", b"41.1")
sys.stdout.buffer.write(out)
sys.exit(child.returncode)' "$8" ;;
    deploy) echo "$*" >> switches ;;
    *) exit 1 ;;
esac
""")
        fly.chmod(0o700)
        stubs = r"""
date() { echo simulated; }
mv() { /bin/mv "$@"; }
python() {
  case "$1" in
    -m) [[ "$2 $3" == 'scripts.emergency_voice_release cutover' ]] || return 1
        "$PY" dispatch.py "${@:4}" ;;
    scripts/preflight_release.py) "$PY" "$ROOT/$1" "${@:2}" ;;
    scripts/measure_deploy_gap.py) return 0 ;;
    *) return 1 ;;
  esac
}
"""
        env = dict(self.env, ROOT=str(ROOT), PY=sys.executable, PATH=str(self.root),
                   ELAPSED='' if elapsed_ns is None else str(elapsed_ns), FAULT=fault,
                   REQUEST='emergency', RESIDENT_ROUTE='image', RUNNER_TEMP=str(self.root),
                   DRINK_DATA_DIR=str(self.root), PYTHONPATH=str(ROOT), APP_COMMIT=PREVIOUS,
                   PYTHONDONTWRITEBYTECODE='1')
        return subprocess.run(['/bin/bash', '-e', '-c', stubs + shell.replace(
            '${{ steps.existing.outputs.machine }}', env['MACHINE'])], cwd=self.root, env=env,
            timeout=15, capture_output=True, text=True)

    def test_occupied_scheduled_full_path_and_reconciliation(self):
        book, key = self.scheduled_call()
        before = self.book.read_bytes(), self.cards.read_bytes()
        ordinary = self.remote(command(self.root, record_plans=True))
        self.assertNotEqual(ordinary.returncode, 0)
        self.assertIn('persisted_active_voice_sessions_present', ordinary.stderr)
        first = self.remote(self.stage('preflight'))
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        backup = self.remote('python', '-c', (ROOT / 'scripts/backup_runtime.py').read_text(), MAIN)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        digest = compare(first.stdout, backup.stdout)
        self.assertEqual(scheduled_check(first.stdout, digest), digest)
        copied = next(self.root.glob('release_backups/*/stores/squad_plans.json'))
        self.assertEqual(PlanBook(copied).get(key), book.get(key))
        def switch():
            return self.simulate_switch(first.stdout, backup.stdout)
        check = switch()
        self.assertEqual(check.returncode, 0, check.stderr)
        switches = self.root / 'switches'
        self.assertEqual(switches.read_text().splitlines(), [
            f'deploy --image registry.fly.io/con9sole-bartender:git-{MAIN} --ha=false '
            '--update-only --only-machines abcd --strategy rolling'])
        self.assertIn('WARNING:', check.stdout)
        self.assertNotIn('PRIVATE', first.stdout + check.stdout + backup.stdout)
        # Reopen the real plan store and run the exact postcheck with offline health stubs.
        self.assertEqual(PlanBook(self.book).get(key), book.get(key))
        for name in CHECKS:
            (self.root / 'scripts' / (name + '.py')).write_text('pass')
        def post():
            return self.remote('python', '-c', (ROOT/'scripts/verify_release.py').read_text(),
                               MAIN, digest, commit=MAIN)
        self.assertEqual(post().returncode, 0)
        self.assertEqual((self.book.read_bytes(), self.cards.read_bytes()), before)
        (self.root / 'occupancy').write_text('{"covered":false,"humans":null}')
        self.assertNotEqual(switch().returncode, 0)
        (self.root / 'occupancy').write_text('{"covered":true,"humans":4}')
        book.act(key, 20, 'join_only', generation=1)
        self.assertNotEqual(switch().returncode, 0)
        self.assertEqual(len(switches.read_text().splitlines()), 1)
        self.assertNotEqual(post().returncode, 0)

    def test_runner_rejects_late_or_ambiguous_success_before_dispatch(self):
        self.scheduled_call()
        first = self.remote(self.stage('preflight'))
        backup = self.remote('python', '-c', (ROOT / 'scripts/backup_runtime.py').read_text(), MAIN)
        for elapsed in (5_000_000_000, 5_100_000_000, -1):
            check = self.simulate_switch(first.stdout, backup.stdout, elapsed_ns=elapsed)
            self.assertNotEqual(check.returncode, 0)
            self.assertIn('inspection expired', check.stderr)
        for fault in ('missing', 'duplicate', 'stale'):
            check = self.simulate_switch(first.stdout, backup.stdout, fault=fault)
            self.assertNotEqual(check.returncode, 0)
            self.assertIn('inspection receipt', check.stderr)
        self.assertFalse((self.root / 'switches').exists())

    def test_emergency_schedule_requires_installed_policy_and_all_evidence(self):
        book, key = self.scheduled_call()
        cmd = self.stage('preflight')
        marker = self.root / 'scripts/emergency_scheduled.version'
        marker.unlink()
        self.assertNotEqual(self.remote(cmd).returncode, 0)
        marker.symlink_to(ROOT/'scripts/emergency_scheduled.version')
        self.assertNotEqual(self.remote(cmd).returncode, 0)
        marker.unlink()
        marker.write_bytes((ROOT/'scripts/emergency_scheduled.version').read_bytes())
        def state():
            return inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True)
        complete = dict(state(), emergency_occupied=True)
        require_idle(complete, preserve_instant=True, emergency=True)
        for field in complete:
            with self.subTest(missing=field):
                if field.endswith('_present') or field in (
                        'emergency_occupied', 'emergency_schedule_installed', 'plan_policy_installed',
                        'resumable_scheduled', 'resumable_instant_only', 'plan_memory_only_possible'):
                    with self.assertRaises(ValueError):
                        require_idle({k:v for k,v in complete.items() if k != field},
                                     preserve_instant=True, emergency=True)
                    with self.assertRaises(ValueError):
                        require_idle({**complete, field:not complete[field]}, preserve_instant=True, emergency=True)
        for change in (dict(dirty=True), dict(status='gathering'), dict(voice_attempt=True),
                       dict(start=int(time.time()) + 1800), dict(start=int(time.time()) + 1803),
                       dict(instant=True, origin='instant')):
            row = json.loads(self.book.read_bytes())
            row['plans'][key] = dict(book.get(key), **change)
            self.book.write_text(json.dumps(row))
            with self.subTest(change=change), self.assertRaises(ValueError):
                require_idle(dict(state(), emergency_occupied=True), preserve_instant=True, emergency=True)

    def test_emergency_live_count_is_a_separate_veto(self):
        for response in (b'{"covered":true,"humans":0}', b'{"covered":false,"humans":4}',
                         b'{"covered":true,"humans":true}', b'{}\n{}', b''):
            with self.subTest(response=response), patch('subprocess.run', return_value=Mock(stdout=response)), \
                    self.assertRaises(ValueError):
                verify_emergency_occupancy(PREVIOUS, (MAIN, 'abcd', '42.1'))
        for elapsed, change in [(5., {}), (0.5, dict(plan_snapshot='changed')),
                                (0.1, dict(pending_receipts_present=True))]:
            with patch('subprocess.run', return_value=Mock(stdout=b'{"covered":true,"humans":4}')), \
                    patch('scripts.inspect_round_readiness.inspect', return_value=change), \
                    patch('time.monotonic', side_effect=[0.,elapsed]), self.assertRaises(ValueError):
                confirm_emergency_schedule(self.root, {}, PREVIOUS, (MAIN, 'abcd', '42.1'))

    def test_strict_flags_no_stacked_exemptions(self):
        self.stores()
        self.occupied_probe()
        result = dict(inspect(self.root, {}, app_root=self.root, snapshot=True, emergency=True),
                      emergency_occupied=True)
        require_idle(result, preserve_instant=True, emergency=True)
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
        self.assertIn('needs: [emergency_policy, emergency_review]', deploy)
        self.assertIn("needs.emergency_policy.result == 'skipped' && needs.emergency_review.result == 'skipped'", deploy)
        self.assertIn("needs.emergency_policy.result == 'success' && needs.emergency_review.result == 'success'", deploy)
        self.assertNotIn('environment: emergency-voice', deploy)
        self.assertNotIn('${{ inputs.', workflow)
        self.assertEqual(workflow.count('REQUEST: ${{ steps.request.outputs.mode }}'), 2)
        self.assertEqual(workflow.count('flyctl deploy --image'), 1)
        tokens = ['python scripts/verify.py all', 'emergency_voice_release request', 'release_machine.py',
                  'emergency_voice_release preflight', 'backup_runtime.py', 'preflight_release.py --compare',
                  'emergency_voice_release cutover "$snapshot"', 'measure_deploy_gap.py',
                  'flyctl deploy --image', 'Verify Fly.io machine status', 'verify_release.py', 'Report recovery']
        offsets = [workflow.index(token) for token in tokens]
        self.assertEqual(offsets, sorted(offsets))
