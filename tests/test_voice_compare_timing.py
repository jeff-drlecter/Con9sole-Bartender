import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts import voice_compare as compare, voice_compare_timing as timing

ROOT = Path(__file__).resolve().parents[1]
ENV = dict(IMAGE='registry.fly.io/con9sole-bartender:git-' + 'a'*40, MACHINE='123abc',
           GITHUB_SHA='b'*40, GITHUB_RUN_ID='1234', GITHUB_RUN_ATTEMPT='1',
           VOICE_COMPARE_TIMING='true', CANDIDATE='')
FRAME = b'ready\nprobe\nimport 2\nversion 1\nexchange 30\nresult\nend\n'


class TimingTests(unittest.TestCase):
    def test_cli_one_unpaired_observation(self):
        # Run the exact CLI and inline remote program against a synthetic transport.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tool = root / 'flyctl'
            (root / 'python').symlink_to(sys.executable)
            tool.write_text('#!/usr/bin/env python\n' + """
import os, shlex, sys
from pathlib import Path
assert sys.argv[1:3] == ['ssh', 'console']
assert sys.argv[-3:-1] == ['123abc', '-C']
args = shlex.split(sys.argv[-1])
assert args[:3] == ['python', '-u', '-c']
Path('one-call').touch(exist_ok=False)
os.execv(sys.executable, [sys.executable, *args[1:]])
""")
            tool.chmod(0o700)
            (root / 'core').mkdir()
            (root / 'core/__init__.py').touch()
            (root / 'core/voice_probe_ipc.py').write_text("""
import asyncio, os, secrets, sys
_GUILD = 1
def _check_runtime(running, machine, guild):
    assert running == 'a'*40 and machine == '123abc' and guild == 1
    if os.getenv('CASE') == 'stale':
        raise ValueError('private-message')
def _request(phase, candidate, running, machine, attempt, nonce):
    assert phase == 'compare' and candidate == 'b'*40 and attempt == '1234.1'
    return b'private-message'
async def _exchange(request):
    print('private-message', file=sys.stderr)
    assert request == b'private-message'
    return {'busy': 42, 'idle': 0}.get(os.getenv('CASE'))
""")
            for case in ('idle', 'busy', 'unknown', 'stale', 'premerge'):
                with self.subTest(case=case):
                    env = dict(ENV, PATH=temp, CASE=case)
                    if case == 'premerge':
                        env['CANDIDATE'] = 'c'*40
                    p = subprocess.run([sys.executable, str(ROOT / 'scripts/voice_compare.py')],
                                       cwd=temp, env=env, capture_output=True, timeout=8)
                    self.assertEqual(p.returncode, int(case not in ('idle', 'busy')), p.stderr)
                    self.assertNotIn(b'private-message', p.stdout + p.stderr)
                    self.assertNotIn(b'covered=true', p.stdout)
                    self.assertIn(b'manual_required=true', p.stdout)
                    if not p.returncode:
                        for key in ('ready', 'probe', 'remote_import', 'remote_version',
                                    'remote_exchange', 'result', 'end', 'eof', 'exit'):
                            self.assertIn(key.encode() + b'_ms=', p.stdout)
                        self.assertNotIn(b'humans=', p.stdout)
                    if case == 'stale':
                        self.assertNotIn(b'remote_exchange_ms', p.stdout)
                    marker = root / 'one-call'
                    self.assertEqual(marker.exists(), case != 'premerge')
                    marker.unlink(missing_ok=True)

    def run_child(self, frame, tail='', limit=2, success=False):
        script = f'import os, time; os.write(1, {frame!r}); ' + tail
        output = io.StringIO()
        popen = subprocess.Popen
        def launch(args, **kw):
            return popen([sys.executable, '-c', script], **kw)
        with patch.dict(os.environ, ENV, clear=True), redirect_stdout(output), \
                patch.object(timing, '_LIMIT', limit), patch.object(timing.subprocess, 'Popen', launch):
            self.assertEqual(compare.main(), int(not success))
        self.assertNotIn('private-message', output.getvalue())
        return output.getvalue()

    def test_strict_frame_and_failed_exit(self):
        for frame in (FRAME + FRAME, FRAME[:-1], FRAME + b'partial', b'private-message',
                      b'x'*257, FRAME.replace(b'import 2', b'import 99999')):
            self.assertIn('status=invalid', self.run_child(frame))
        self.assertIn('status=invalid', self.run_child(FRAME, 'raise SystemExit(9)'))
        self.run_child(FRAME.replace(b'\n', b'\r\n'), success=True)
        self.run_child(FRAME[:8], f'time.sleep(.03); os.write(1, {FRAME[8:]!r})', success=True)

    def test_timeout_distinguishes_incomplete_output_delayed_eof_and_exit(self):
        slow = 'time.sleep(10)'
        partial = self.run_child(FRAME.split(b'result')[0], slow, .5)
        self.assertIn('status=timeout', partial)
        self.assertNotIn('result_ms=', partial)
        before_eof = self.run_child(FRAME, slow, .5)
        self.assertIn('end_ms=', before_eof)
        self.assertNotIn('eof_ms=', before_eof)
        before_exit = self.run_child(FRAME, 'os.close(1); ' + slow, .5)
        self.assertIn('eof_ms=', before_exit)
        self.assertNotIn('exit_ms=', before_exit)
        self.assertIn('status=timeout', before_exit)
