import io
import os
from pathlib import Path
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from scripts import voice_compare as compare
from core import voice_probe_ipc as ipc


ENV = dict(IMAGE='registry.fly.io/con9sole-bartender:git-' + 'a' * 40,
           MACHINE='123abc', GITHUB_SHA='b' * 40, GITHUB_RUN_ID='24555656001', GITHUB_RUN_ATTEMPT='2')


class CompareTests(unittest.TestCase):
    def test_binding_both_entry_points(self):
        for phase, candidate in [('premerge', 'c' * 40), ('compare', '')]:
            args = compare.command(ENV | dict(CANDIDATE=candidate))
            self.assertEqual(args[5:8], ['--machine', ENV['MACHINE'], '-C'])
            self.assertEqual(args[-1], f'python -m core.voice_probe_ipc --phase {phase} '
                             f'--candidate {candidate or ENV["GITHUB_SHA"]} --running {"a"*40} '
                             '--machine 123abc --attempt 24555656001.2')
            request = ipc._request(*args[-1].split()[4::2], 'd' * 32)
            self.assertLess(len(request) + 21, ipc._LIMIT)

    def test_refuse_unverified_arguments(self):
        for key, value in (('MACHINE', '123\n'), ('CANDIDATE', 'a' * 40 + ' -x'),
                           ('IMAGE', 'registry.fly.io/other:git-' + 'a' * 40),
                           ('GITHUB_SHA', '0' * 40), ('GITHUB_RUN_ID', ''), ('GITHUB_RUN_ATTEMPT', '00')):
            with self.assertRaises(ValueError):
                compare.command(ENV | {key: value})

    def run_case(self, response, expected, elapsed=4):
        buf = io.StringIO()
        error = response if isinstance(response, Exception) else None
        with patch.dict(os.environ, ENV, clear=True), redirect_stdout(buf), \
                patch.object(compare.time, 'monotonic', side_effect=[0, elapsed]), \
                patch.object(compare.subprocess, 'run', side_effect=error,
                             return_value=subprocess.CompletedProcess([], 0, response)) as run:
            self.assertEqual(compare.main(), int(expected is None))
            run.assert_called_once_with(compare.command(ENV), capture_output=True, check=True, timeout=15)
        status = 'covered=false humans=unknown' if expected is None else f'covered=true humans={expected}'
        self.assertEqual(buf.getvalue(), f'Voice comparison (Beta) {status} manual_required=true\n')

    def test_observation_never_grants_permission(self):
        zero = b'{"covered":true,"humans":0}\n'
        self.run_case(zero, 0)
        self.run_case(b'{"covered":true,"humans":5}\r\n', 5)
        self.run_case(zero, None, 15)
        for value in (zero + zero, b'', b'{"covered":true,"humans":false}', b'private' + zero,
                      b'{"covered":false,"humans":null}', subprocess.TimeoutExpired('private', 15),
                      subprocess.CalledProcessError(1, 'private', zero)):
            self.run_case(value, None)

    def test_preserve_existing_inspection_first(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/round-readiness.yml').read_text()
        self.assertLess(workflow.index('inspect_round_readiness.py'), workflow.index('scripts/voice_compare.py'))
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn('environment: production', workflow)
        self.assertNotIn('flyctl deploy', workflow)
        self.assertNotIn('schedule:', workflow)
