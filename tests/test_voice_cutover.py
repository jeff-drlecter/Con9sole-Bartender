"""Run the ordinary Actions shell through the real CLI, socket and Gateway reader.

Only synthetic state, a temporary Unix socket and a private PATH with fake Fly.
"""
import asyncio
import hashlib
import json
import sqlite3
import os
from pathlib import Path
import shutil
import shlex
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from core import voice_probe_ipc as ipc
from scripts import voice_cutover as gate
import test_live_voice
from test_voice_confirmation import admin_fixture, report
from test_gateway_reader import fixture


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/fly-deploy.yml').read_text()
MACHINE = '123abc'
SHA = 'b' * 40
IMAGE = 'registry.fly.io/con9sole-bartender:git-'
ENV = dict(MACHINE=MACHINE, IMAGE=IMAGE + 'a'*40, GITHUB_SHA=SHA, RESIDENT_ROUTE='image',
           GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='2', REQUEST='ordinary')

# Stub unrelated checks, backup and observer. Do not replace the guard or deploy line.
BOOK = b'{"schema":2,"plans":{}}'
SNAPSHOT = hashlib.sha256(BOOK).hexdigest()
STUB = """
python() {
  case "$1 $2" in
    '-m scripts.voice_cutover')
      if [[ -n "$LATE" ]]; then
        command python -B -c 'from scripts import voice_cutover as g
import os, sys
clock = g.monotonic
def delayed(*args, **kwargs):
    start = original(*args, **kwargs)
    if args[0] == "after-backup":
        g.monotonic = lambda: clock() + g.REPLY_WINDOW
    return start
original = g.check
g.check = delayed
g.run(os.environ, sys.argv[1:])' "${@:3}"
      else
        command python -B "$@"
      fi ;;
    'scripts/measure_deploy_gap.py '*) : ;;
    'scripts/preflight_release.py --compare') echo "$SNAPSHOT" ;;
    '-m scripts.emergency_voice_release')
        if [[ "$3" == cutover ]]; then
            echo scheduled_check=none > "$RUNNER_TEMP/plan-preflight.log"
            command python -B -c 'import os, sys
from scripts import emergency_voice_release as gate
gate.prepare = lambda *args: "fixture"
gate.dispatch(os.environ, {}, None, sys.argv[1:])' "${@:4}"
        else
            echo emergency
        fi ;;
    *) echo fixture ;;
  esac
}
"""

REMOTE = r"""
from pathlib import Path
import os, sys, shlex
# Only the actual socket child below needs the IPC module. Importing it
# in every fake flyctl invocation also starts loading asyncio for status.
args = sys.argv[1:]
def record(name):
    with open('trace', 'a') as out:
        print(name, file=out)

if args[:2] == ['deploy', '--image']:
    record('deploy')
    assert args[2].endswith('git-' + os.environ['GITHUB_SHA'])
    assert args[6] == os.environ['MACHINE']
    sys.exit(1 if os.getenv('FAIL_DEPLOY') else 0)
if args[0] == 'status':
    sys.exit(0)
persisted = shlex.split(args[-1])[-2:-1] == ['--match-plans']
if args[:2] == ['ssh','console'] and ('--machine' not in args or persisted):
    name = 'persisted' if persisted else 'precheck'
    target = ['--machine', os.environ['MACHINE']] if name == 'persisted' else []
    assert args[2:-1] == ['--app', 'con9sole-bartender', *target, '-C']
    record(name)
    sys.exit(1 if name == 'persisted' and os.getenv('BUSY') else 0)
import json, subprocess
remote = shlex.split(args[-1])
if remote[:2] == ['/bin/sh', '-c']:
    from features.resident_package import encode
    assert remote[3:5] == ['resident', '/usr/local/bin/resident-sender']
    assert remote[5] == 'a'*40
    record('feature')
    active = encode(dict(image=remote[5], active=os.environ['GITHUB_SHA'])).decode()
    print(json.dumps({'stdout': active + '\nguard-exited-zero\n'}))
    sys.exit(0)
if remote[8] == 'manual':
    assert args[:-1] == ['ssh','console','--app','con9sole-bartender','--machine',os.environ['MACHINE'],'--quiet','-C']
else:
    assert args[:-1] == ['machine','exec','--app','con9sole-bartender','--json','--timeout','5',os.environ['MACHINE']]
assert remote[:3] == ['python', '-u', '-c']
# Run the actual exit wrapper and guard. Only redirect /app and the IPC socket.
assert "cwd='/app'" in remote[3]
wrapper = remote[3].replace("cwd='/app'", "cwd='.'")
# The fixture injects local socket bindings after the original digest check.
bootstrap = Path('socket_fixture.py').read_text()
wrapper = wrapper.replace('child = subprocess.run(', 'payload = ' + repr(bootstrap) + ' + payload\nchild = subprocess.run(')
child = subprocess.run([sys.executable, '-u', '-c', wrapper, *remote[4:]], capture_output=True)
if remote[8] == 'manual':
    sys.stdout.buffer.write(child.stdout)
    sys.stderr.buffer.write(child.stderr)
    sys.exit(child.returncode)
data = {'stdout': child.stdout.decode()}
if child.returncode:
    data['exit_code'] = child.returncode
if child.stderr:
    data['stderr'] = child.stderr.decode()
print(json.dumps(data))
"""

SOCKET_FIXTURE = r"""
import sys, os
from pathlib import Path
from core import voice_probe_ipc as ipc
remote = sys.argv
def record(name):
    with open('trace', 'a') as out:
        print(name, file=out)
phase = remote[3] if len(remote) > 3 else None
if phase == 'after-backup':
    record('persisted')
    assert remote[1] == (Path(os.environ['PYTHONPATH']) / 'scripts/inspect_round_readiness.py').read_text()
ipc._PATH = Path.cwd() / 'voice' / 'probe.sock'
ipc._UID = os.geteuid()
if sys.platform != 'linux':
    ipc._peer_uid = lambda writer: ipc._UID
original = ipc.main
def probe(fields):
    assert fields[:2] == ['--pair', phase]
    record(phase)
    if os.getenv('MISSING'):
        return 0
    if os.getenv('V1'):
        print('{"covered":true,"humans":0}')
        return 0
    return original(fields)
ipc.main = probe

"""


def step(name):
    body = WORKFLOW.split('- name: ' + name, 1)[1].split('\n      - name:', 1)[0]
    if name != 'Record current image':
        for value in ('MACHINE: ${{ steps.existing.outputs.machine }}',
                      'IMAGE: ${{ steps.existing.outputs.rollback_image }}',
                      'REQUEST: ${{ steps.request.outputs.mode }}'):
            if value not in body:
                raise AssertionError(value)
    shell = textwrap.dedent(body.split('run: |\n', 1)[1])
    return STUB + shell.replace('${{ steps.existing.outputs.machine }}', MACHINE)


class CutoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        for name in ('tee', 'mv', 'date'):
            (self.root / name).symlink_to(shutil.which(name))
        (self.root / 'cogs').mkdir()
        (self.root / 'squad_plans.json').write_bytes(BOOK)
        (self.root / 'squad_cards.json').write_text('{"sessions":{}}')
        with sqlite3.connect(self.root / 'community_stats.sqlite3') as db:
            db.executescript("CREATE TABLE squad_interest_delivery(session_id TEXT,users TEXT,state TEXT);"
                             "CREATE TABLE squad_ended_sessions(session_id TEXT); CREATE TABLE squad_card_posts(state TEXT);")
        # A symlink outside the venv loses the installed PlanBook dependencies.
        python = self.root / 'python'
        python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        python.chmod(0o700)
        (self.root / 'fake.py').write_text(REMOTE)
        (self.root / 'socket_fixture.py').write_text(SOCKET_FIXTURE)
        fly = self.root / 'flyctl'
        fly.write_text('#!/bin/sh\nexec python -B fake.py "$@"\n')
        fly.chmod(0o700)
        self.enterContext(patch.object(ipc, '_PATH', self.root / 'voice' / 'probe.sock'))
        self.enterContext(patch.object(ipc, '_UID', os.geteuid()))
        self.enterContext(patch.dict(os.environ, APP_COMMIT='a'*40, FLY_MACHINE_ID=MACHINE))
        if sys.platform != 'linux':
            self.enterContext(patch.object(socket, 'SO_PEERCRED', 17, create=True))
            self.enterContext(patch.object(ipc, '_peer_uid', return_value=os.geteuid()))
        self.gateway = test_live_voice.LiveVoiceTests()
        await self.gateway.asyncSetUp()
        self.monitor = self.gateway.monitor
        probe = await ipc.start_probe(self.monitor.read_count, revision=self.monitor.current_revision,
                                      running='a'*40, machine=MACHINE, guild_id=ipc._GUILD)
        self.probe = probe
        self.addAsyncCleanup(probe.close)

    async def shell(self, name='Deploy to Fly.io', **options):
        env = dict(ENV, SNAPSHOT=SNAPSHOT, DRINK_DATA_DIR=str(self.root), PYTHONPATH=str(ROOT), PATH=str(self.root), RUNNER_TEMP=str(self.root),
                   GITHUB_STEP_SUMMARY=str(self.root / 'summary'), APP_COMMIT='a'*40,
                   FLY_MACHINE_ID=MACHINE) | options
        task = asyncio.create_task(asyncio.to_thread(
            subprocess.run, ['/bin/bash', '-e', '-c', step(name)],
            cwd=self.root, env=env, capture_output=True, timeout=15))
        if name == 'Deploy to Fly.io' and not options.get('NO_CLICK'):
            while not task.done():
                if self.probe.pending_manual() is not None:
                    cog, inter = admin_fixture(self.probe)
                    view = await report(cog, inter)
                    if view is not None:
                        await view.children[0].callback(inter)
                        break
                await asyncio.wait([task], timeout=.02)
        return await task

    def trace(self):
        return (self.root / 'trace').read_text().splitlines()

    async def begin(self, **options):
        for name in ('Verify existing news migration', 'Record current image'):
            result = await self.shell(name, **options)
            self.assertEqual(result.returncode, 0, result.stderr)

    async def test_unconfirmed_report_never_runs_final_or_deploy(self):
        await self.begin()
        with patch.object(ipc, 'MANUAL_WAIT', .15):
            result = await self.shell(NO_CLICK='1')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.trace().count('manual'), 1)
        self.assertNotEqual((await self.shell()).returncode, 0)
        self.assertNotIn('after-backup', self.trace())
        self.assertNotIn('deploy', self.trace())

    async def test_delayed_transport_cannot_use_up_the_report_deadline(self):
        # Model delay after a real click but before the final probe starts.
        # No clock comparison across hosts. Reserve the full 5 seconds even
        # if the reply could reach the local guard in less time.
        real = self.probe.sample
        async def delayed(request):
            if b' after-backup ' in request:
                self.assertIsNotNone(self.probe.confirmed)
                with patch.object(ipc, 'monotonic', return_value=self.probe.confirmed + 10):
                    return await real(request)
            return await real(request)
        self.probe.sample = delayed
        await self.begin()
        result = await self.shell()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('after-backup', self.trace())
        self.assertNotIn('deploy', self.trace())

    async def test_bar_feature_waits_for_real_button_without_image_fallback(self):
        # Only stub Git package selection. Use the workflow exec line, release
        # function, manual socket, command callback, guard and fake transport.
        wrapper = self.root / 'python'
        script = wrapper.read_text()
        inject = '''if [ "$1 $2" = "-m scripts.resident_release" ]; then
  shift 2
  exec PYEXE -B -c 'import sys
from scripts import resident_release as r
r.plan = lambda env: b"fixture"
r.main(sys.argv[1:])' "$@"
fi
'''.replace('PYEXE', shlex.quote(sys.executable))
        wrapper.write_text(script.replace('#!/bin/sh\n', '#!/bin/sh\n' + inject))
        original = self.probe.sample
        async def delayed(request):
            if b' after-backup ' in request:
                with patch.object(ipc, 'monotonic', return_value=self.probe.confirmed + 12):
                    return await original(request)
            return await original(request)
        for attempt, click in [('3', False), ('4', True), ('5', True)]:
            self.probe.sample = delayed if attempt == '4' else original
            options = dict(RESIDENT_ROUTE='feature', GITHUB_RUN_ATTEMPT=attempt)
            await self.begin(**options)
            with patch.object(ipc, 'MANUAL_WAIT', 4 if click else .15):
                result = await self.shell(NO_CLICK='' if click else '1', **options)
            self.assertEqual(result.returncode == 0, attempt == '5', result.stderr)
            self.assertNotIn('deploy', self.trace())
            self.assertEqual(self.trace().count('feature'), int(attempt == '5'))
            self.assertEqual(self.trace().count('after-backup'), int(attempt) - 3)
        self.assertEqual(self.trace()[-4:], ['manual', 'persisted', 'after-backup', 'feature'])

    async def test_stable_only_once_across_processes(self):
        await self.begin()
        first, second = await asyncio.gather(self.shell(), self.shell())
        self.assertEqual(sorted([first.returncode, second.returncode]), [0, 1],
                         (first.stderr, second.stderr))
        self.assertEqual(self.trace().count('deploy'), 1)
        self.assertEqual(self.trace().count('after-backup'), 1)
        self.assertEqual(self.trace().count('persisted'), 1)
        self.assertTrue((self.root / 'voice-123.2' / 'observe').exists())
        self.assertEqual(self.trace().count('manual'), 1)
        self.assertLess(self.trace().index('preflight'), self.trace().index('manual'))
        self.assertLess(self.trace().index('manual'), self.trace().index('persisted'))
        self.assertLess(self.trace().index('persisted'), self.trace().index('after-backup'))

    def future_plan_snapshot(self):
        import time
        from features.squad_plans import PlanBook
        from features.plan_delivery import options
        file = self.root / 'squad_plans.json'
        book = PlanBook(file)
        p = book.create(guild=2, channel=3, owner=4, game='TFT', mode='Duo',
                        start=int(time.time())+7200, party=1, capacity=4,
                        assembly_host=True, delivery_options=options(1,4))
        book.publish(p['id'], 5)
        return hashlib.sha256(file.read_bytes()).hexdigest()

    async def test_future_plan_rejected_inside_probe_on_first_install(self):
        expected = self.future_plan_snapshot()
        await self.begin()
        result = await self.shell(SNAPSHOT=expected)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'persisted_blocked', result.stderr)
        self.assertNotIn('after-backup', self.trace())
        self.assertNotIn('deploy', self.trace())

    async def test_future_plan_checked_inside_paired_probe(self):
        (self.root / 'scripts').mkdir()
        policy = Path('scripts/scheduled_restart.version')
        shutil.copyfile(ROOT / policy, self.root / policy)
        expected = self.future_plan_snapshot()
        await self.begin()
        result = await self.shell(SNAPSHOT=expected)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.trace().count('deploy'), 1)
        self.assertLess(self.trace().index('persisted'), self.trace().index('after-backup'))

    async def test_final_busy_even_after_successful_click(self):
        await self.begin()
        original = self.probe.sample
        async def occupied(request):
            if b' after-backup ' in request:
                self.gateway.guild._voice_states.update(fixture((12, 102))._voice_states)
                self.gateway.guild._voice_states[12].channel = self.gateway.guild.get_channel(102)
            return await original(request)
        self.probe.sample = occupied
        result = await self.shell()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'occupied', result.stderr)
        self.assertEqual(self.trace()[-1], 'after-backup')
        self.assertNotIn('deploy', self.trace())

    async def test_observed_busy_success_is_a_stop(self):
        await self.begin()
        self.gateway.guild._voice_states.update(fixture((12, 102))._voice_states)
        # Use a valid stage state bound to this guild, without advancing the revision.
        self.gateway.guild._voice_states[12].channel = self.gateway.guild.get_channel(102)
        self.assertEqual(await self.monitor.read_count(), 1)
        result = await self.shell()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.trace()[-1], 'manual')
        self.assertNotIn('after-backup', self.trace())
        self.assertNotIn('deploy', self.trace())

    async def test_changes_between_checks(self):
        for attempt, case in enumerate(('join-leave', 'resync', 'disconnect', 'unknown', 'late',
                                        'pending', 'missing', 'v1', 'busy', 'changed', 'queued',
                                        'expired', 'wrong-run', 'wrong-attempt', 'wrong-runtime'), 1):
            with self.subTest(case=case):
                options = dict(GITHUB_RUN_ATTEMPT=str(attempt))
                await self.gateway.connect()
                await self.begin(**options)
                if case == 'join-leave':
                    self.gateway.guild._voice_states.update(fixture((12, 101))._voice_states)
                    for channel in (101, None):
                        if channel is None:
                            self.gateway.guild._voice_states.clear()
                        await self.gateway.event('VOICE_STATE_UPDATE',
                                                 dict(guild_id=1, user_id=12, channel_id=channel))
                if case in ('resync', 'disconnect'):
                    self.monitor.dispatch('disconnect')
                    if case == 'resync':
                        await self.gateway.connect()
                if case == 'unknown':
                    self.monitor.baseline = None
                if case == 'pending':
                    self.monitor.pending = ('test', asyncio.get_running_loop().create_future())
                if case == 'queued':
                    self.gateway.client.ws.socket._reader.feed_data('waiting', 7)
                if case in ('missing', 'v1', 'busy', 'late'):
                    options[case.upper()] = '1'
                if case == 'busy':
                    (self.root / 'squad_cards.json').write_text('{"sessions":{"1":{}}}')
                if case == 'changed':
                    options['GITHUB_SHA'] = 'c'*40
                if case == 'wrong-run':
                    options['GITHUB_RUN_ID'] = '456'
                if case == 'wrong-attempt':
                    options['GITHUB_RUN_ATTEMPT'] = '999'
                if case == 'wrong-runtime':
                    options['IMAGE'] = IMAGE + 'd'*40
                if case == 'expired':
                    receipt = self.root / f'voice-123.{attempt}' / 'first'
                    data, stamp = receipt.read_text().rsplit(' ', 1)
                    receipt.write_text(f'{data} {float(stamp) - gate.PAIR_WINDOW}')
                self.assertNotEqual((await self.shell(**options)).returncode, 0)
                self.assertNotIn('deploy', self.trace())
                if case == 'late':
                    self.assertEqual(self.trace()[-1], 'after-backup')
                    self.assertNotEqual((await self.shell(GITHUB_RUN_ATTEMPT=str(attempt))).returncode, 0)
                    self.assertNotIn('deploy', self.trace())
                (self.root / 'squad_cards.json').write_text('{"sessions":{}}')
                self.monitor.pending = None

    async def test_persisted_rejection_never_starts_probe_or_observer(self):
        for attempt, case in enumerate(('fingerprint', 'pending', 'voice', 'missing', 'bad_digest'), 1):
            with self.subTest(case=case):
                options = dict(GITHUB_RUN_ATTEMPT=str(attempt))
                await self.begin(**options)
                if case == 'fingerprint':
                    options['SNAPSHOT'] = 'a' * 64
                if case == 'bad_digest':
                    options['SNAPSHOT'] = 'not-a-digest'
                if case == 'pending':
                    with sqlite3.connect(self.root / 'community_stats.sqlite3') as db:
                        db.execute("INSERT INTO squad_card_posts VALUES ('uncertain')")
                cards = self.root / 'squad_cards.json'
                if case == 'voice':
                    cards.write_text('{"sessions":{"1":{}}}')
                if case == 'missing':
                    cards.unlink()
                result = await self.shell(**options)
                self.assertNotEqual(result.returncode, 0)
                reason = {'bad_digest': b'invalid_snapshot', 'fingerprint': b'plans_changed',
                          'missing': b'persisted_unavailable'}.get(case, b'persisted_blocked')
                self.assertIn(reason, result.stderr)
                self.assertNotIn('after-backup', self.trace())
                self.assertNotIn('deploy', self.trace())
                directory = self.root / f'voice-123.{attempt}'
                self.assertFalse((directory / 'observe').exists())
                self.assertTrue((directory / 'consumed').exists())
                cards.write_text('{"sessions":{}}')
                with sqlite3.connect(self.root / 'community_stats.sqlite3') as db:
                    db.execute("DELETE FROM squad_card_posts")
                self.assertNotEqual((await self.shell(**options)).returncode, 0)


    async def test_no_replay_after_uncertain_update(self):
        await self.begin()
        self.assertNotEqual((await self.shell(FAIL_DEPLOY='1')).returncode, 0)
        self.assertNotEqual((await self.shell()).returncode, 0)
        self.assertEqual(self.trace().count('deploy'), 1)

    async def test_a_b_a_new_runner_cannot_rearm_used_attempt(self):
        await self.begin()
        self.assertEqual((await self.shell()).returncode, 0)
        await self.begin(GITHUB_RUN_ID='456')
        # Repeat run A in two new processes with a separate, empty runner disk.
        other = self.root / 'other'
        other.mkdir()
        response = await self.shell('Verify existing news migration', RUNNER_TEMP=str(other))
        self.assertNotEqual(response.returncode, 0)
        self.assertEqual(self.trace()[-1], 'preflight')
        self.assertNotEqual((await self.shell(RUNNER_TEMP=str(other))).returncode, 0)
        self.assertEqual(self.trace().count('deploy'), 1)

    async def test_separate_emergency_path_keeps_persisted_check(self):
        await self.begin(REQUEST='emergency')
        self.assertNotEqual((await self.shell(REQUEST='emergency', BUSY='1')).returncode, 0)
        self.assertEqual(self.trace(), ['precheck', 'precheck', 'persisted'])

    async def test_preflight_with_old_probe_stops_before_backup(self):
        self.assertNotEqual((await self.shell('Verify existing news migration', V1='1')).returncode, 0)
        self.assertEqual(self.trace(), ['precheck', 'preflight'])


class ResponseTests(unittest.TestCase):
    def test_exec_waits_for_guard_and_verifies_whole_command(self):
        with tempfile.TemporaryDirectory() as root:
            for case in ('ok', 'changed', 'bad_source', 'stderr', 'nonzero'):
                with self.subTest(case=case):
                    body = "print('frame')"
                    if case == 'nonzero':
                        body += '; raise SystemExit(1)'
                    if case == 'stderr':
                        body += "; import sys; print('private', file=sys.stderr)"
                    source = (ROOT / 'scripts/inspect_round_readiness.py').read_text()
                    cmd = gate._command(MACHINE, body, source, 'example')
                    self.assertNotIn(source, cmd[-1])
                    argv = shlex.split(cmd[-1])
                    if case == 'changed':
                        argv[-1] = 'modified'
                    if case == 'bad_source':
                        argv[-2] = 'invalid'
                    argv[3] = argv[3].replace("cwd='/app'", "cwd='.'")
                    result = subprocess.run([sys.executable, *argv[1:]], cwd=root,
                                            capture_output=True, timeout=5)
                    if case == 'ok':
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, b'frame\nguard-exited-zero\n')
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, b'')

    def test_invalid_final_reply_never_executes(self):
        args = ['after-backup', SNAPSHOT, 'flyctl', 'deploy', '--image', IMAGE + SHA, '--ha=false',
                '--update-only', '--only-machines', MACHINE, '--strategy', 'rolling']
        for case in ('late', 'expired', 'timeout', 'nonzero', 'double', 'busy', 'attempt',
                     'running', 'candidate', 'machine', 'phase', 'challenge', 'ticket'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                def result(cmd, **kwargs):
                    fields = shlex.split(cmd[-1])[8:]
                    if fields[0] == 'manual':
                        body = b'ready\nprobe 0\n' + ipc.pair_request(*fields) + b' 0\nend 12000\nguard-exited-zero\n'
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({'stdout': body.decode()}).encode(), b'')
                    if case == 'timeout':
                        raise subprocess.TimeoutExpired('fixture', 5)
                    if case == 'nonzero':
                        return subprocess.CompletedProcess(cmd, 1, b'ready\nprobe 0\n')
                    answer = ipc.pair_request(*fields) + (b' 1\n' if case == 'busy' else b' 0\n')
                    if case == 'double':
                        answer *= 2
                    positions = dict(phase=0, candidate=1, running=2, machine=3, attempt=4,
                                     ticket=5, challenge=6)
                    if case in positions:
                        answer = answer.replace(fields[positions[case]].encode(), b'wrong')
                    raw = b'ready\nprobe 20\n' + answer + b'end 123\nguard-exited-zero\n'
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({'stdout': raw.decode()}).encode(), b'')

                root = Path(directory) / 'voice-123.2'
                root.mkdir()
                (root / 'first').write_text(' '.join((*gate.identity(ENV), 'c'*32, '0')))
                ticks = [1, 1, 2, 2, 2, 2 + gate.REPLY_WINDOW, 8] if case == 'late' else [1, 1, 2, 2, 2, 3, 3]
                if case == 'expired':
                    ticks = [gate.PAIR_WINDOW]
                with patch.object(gate, 'monotonic', side_effect=ticks), \
                        patch.object(gate.subprocess, 'run', side_effect=result), \
                        patch.object(gate.os, 'execvp') as send:
                    with self.assertRaises((ValueError, subprocess.SubprocessError)):
                        gate.run(dict(ENV, RUNNER_TEMP=directory), args)
                    send.assert_not_called()

    def test_transport_failure_never_retries_or_relays_output(self):
        context = gate.identity(ENV)
        for reason, outcome in [
                ('exec_timeout', subprocess.TimeoutExpired('private command', 5, output=b'private')),
                ('exec_transport_failed', subprocess.CompletedProcess([], 1, b'private', b'private')),
                ('exec_transport_failed', subprocess.CompletedProcess([], 0, b'{}', b'private'))]:
            with patch.object(gate.subprocess, 'run', side_effect=[outcome]) as invoke:
                with self.assertRaisesRegex(gate.Hold, '^' + reason + '$'):
                    gate.check('after-backup', context, 'e'*32, SNAPSHOT)
                self.assertEqual(invoke.call_count, 1)
                self.assertEqual(invoke.call_args.kwargs['timeout'], 5)

    def test_manual_ssh_is_bounded_and_never_falls_back(self):
        for outcome in (subprocess.TimeoutExpired('fixture', 95),
                        subprocess.CompletedProcess([], 1, b'', b''),
                        subprocess.CompletedProcess([], 0, b'{}', b'warning'),
                        subprocess.CompletedProcess([], 0, b'{}', b'')):
            with patch.object(gate.subprocess, 'run', side_effect=[outcome]) as invoke:
                with self.assertRaises(gate.Hold):
                    gate.check('manual', gate.identity(ENV), 'e'*32)
                self.assertEqual(invoke.call_count, 1)
                self.assertEqual(invoke.call_args.kwargs['timeout'], 95)
                self.assertEqual(invoke.call_args.args[0][1:-1], [
                    'ssh', 'console', '--app', 'con9sole-bartender', '--machine', MACHINE, '--quiet', '-C'])

    def test_successful_cli_is_not_a_successful_remote_exit(self):
        def unpack(data):
            return gate._unpack(subprocess.CompletedProcess([], 0, data, b''))
        content = 'frame\nguard-exited-zero\n'
        for extra in ({}, {'exit_code': 0, 'stderr': ''}):
            self.assertEqual(unpack(json.dumps(dict(stdout=content, **extra)).encode()), b'frame\n')
        for extra in ({'exit_code': value} for value in (False, 0.0, None, '0', 1, 137)):
            self.assertRaises(gate.Hold, unpack, json.dumps(dict(stdout=content, **extra)).encode())
        for obj in ({'stdout': content, 'stderr': 'private'}, {'stdout': content, 'extra': 0},
                    {'stdout': content[:-1]}, {'stdout': 'frame\n'}, {'stdout': []}, None, 1):
            self.assertRaises(gate.Hold, unpack, json.dumps(obj).encode())
        for raw in (b'{"stdout":"bad","stdout":"guard-exited-zero\\n"}', b'{}{}', b'x'*4097, b'\xff'):
            self.assertRaises(gate.Hold, unpack, raw)

    def test_exact_reply_required_even_on_zero_exit(self):
        expected = b'v2 fixture'
        good = b'ready\nprobe 22\n' + expected + b' 0\nend 45\n'
        self.assertEqual(gate._reply(good.replace(b'\n', b'\r\n'), expected), (22, 45))
        for bad in (good*2, good+b'other', good[:-1], good.replace(b'ready\n', b''),
                    good.replace(b' 0\n', b' 00\n'), good.replace(b'probe', b'unknown')):
            with self.assertRaises(gate.Hold):
                gate._reply(bad, expected)
