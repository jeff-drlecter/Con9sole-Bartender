import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import parallel_checks, preflight_release, verify


class Checks(unittest.TestCase):
    def test_modules_stay_together_and_execution_must_match(self):
        a = unittest.TestSuite([unittest.FunctionTestCase(lambda: None)] * 2)
        b = unittest.TestSuite([unittest.FunctionTestCase(lambda: None)])
        left, right = parallel_checks.split(unittest.TestSuite([b, a]))
        self.assertEqual(list(left), [a])
        self.assertEqual(list(right), [b])
        expected = ["a", "b"]
        self.assertEqual(parallel_checks.validate((expected, ["a"]), (expected, ["b"])), 2)
        for other, actual in ((expected, []), (expected, ["a"]), (expected, ["a", "b"]),
                              (["b"], ["b"])):
            with self.assertRaises(ValueError):
                parallel_checks.validate((expected, ["a"]), (other, actual))
        with self.assertRaises(ValueError):
            parallel_checks.validate(([], []), ([], []))

    def test_separate_expensive_release_modules_without_losing_any_tests(self):
        def module(name):
            case = unittest.FunctionTestCase(lambda: None)
            case.id = lambda: name + '.case'
            return unittest.TestSuite([case])
        suite = unittest.TestSuite([module('test_voice_cutover'), module('test_other'),
                                    module('test_resident_release')])
        left, right = parallel_checks.split(suite)
        expected = list(parallel_checks.ids(suite))
        first, second = list(parallel_checks.ids(left)), list(parallel_checks.ids(right))
        self.assertEqual(parallel_checks.validate((expected, first), (expected, second)), 3)
        self.assertIn('test_voice_cutover.case', second)
        self.assertIn('test_resident_release.case', first)

        for names in (
            ['test_voice_cutover', 'test_other', 'test_voice_observation_link',
             'test_resident_release', 'test_voice_machine_observation',
             'test_voice_fence', 'test_voice_observation_authority'],
            ['test_resident_release', 'test_voice_machine_observation', 'test_voice_cutover',
             'test_voice_observation_link', 'test_other',
             'test_voice_observation_authority', 'test_voice_fence'],
        ):
            names.extend(("test_release_admission", "test_release_control", "test_scheduled_release"))
            suite = unittest.TestSuite(module(name) for name in names)
            expected = list(parallel_checks.ids(suite))
            first, second = [list(parallel_checks.ids(g)) for g in parallel_checks.split(suite)]
            self.assertEqual(parallel_checks.validate((expected, first), (expected, second)), len(names))
            cutover = first if 'test_voice_cutover.case' in first else second
            for name in ('test_release_admission', 'test_release_control',
                         'test_voice_observation_link', 'test_scheduled_release'):
                self.assertIn(name + '.case', cutover)
            heavy = second if 'test_voice_cutover.case' in first else first
            for name in ('test_voice_machine_observation', 'test_resident_release',
                         'test_voice_fence', 'test_voice_observation_authority'):
                self.assertIn(name + '.case', heavy)

    def test_development_map_falls_back_on_shared_or_unmapped_changes(self):
        index = verify.module_index()
        known = ["cogs/bot_health.py", "tests/test_resource_health.py"]
        self.assertEqual(set(verify.select_tests(known, index)), set(verify.SUITES["health"]))
        for shared in ("core/permissions.py", "tests/deleted.py", "cogs/new.py", "Dockerfile"):
            self.assertEqual(verify.select_tests(known + [shared], index), ())
        self.assertEqual(verify.select_tests([], index), ())

    def test_deletion_with_surviving_test_forces_full_suite(self):
        with patch.object(verify.subprocess, "check_output", side_effect=[
                b"base", b"M\0tests/test_resource_health.py\0D\0cogs/bot_health.py\0"]):
            self.assertEqual(verify.changed_paths(), [])
        with patch.object(verify.subprocess, "check_output", side_effect=[
                b"base", b"M\0cogs/bot_health.py\0", b"tests/test_resource_health.py\0"]):
            self.assertEqual(verify.changed_paths(), ["cogs/bot_health.py", "tests/test_resource_health.py"])

    def test_candidate_preflight_uses_one_session_and_stops_at_first_failure(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/fly-deploy.yml").read_text()
        section = workflow.split("Verify existing news migration before deployment")[1]
        first, last = section.split("Record current image and verify persistent backup")
        self.assertIn('checks="$(python scripts/preflight_release.py)"', first)
        self.assertEqual(first.count("flyctl ssh console"), 1)
        self.assertLess(last.index("preflight_command --require-idle"), last.index("flyctl deploy --image"))
        names = ["inspect_round_readiness", "verify_community_runtime", "verify_news_category_state"]
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for i, name in enumerate(names):
                flags = ["--require-idle"] if i == 0 else []
                (directory / (name + ".py")).write_text(
                    f"import os, sys\nassert sys.argv[1:] == {flags!r}\n"
                    "print(\"quote's \\u2605\")\n"
                    f"sys.exit(1 if os.environ['FAIL'] == {name!r} else 0)")
            command = shlex.split(preflight_release.command(directory))
            self.assertEqual(command[:2], ["python", "-c"])
            for i, fail in enumerate(names + [""]):
                result = subprocess.run([sys.executable, *command[1:]], cwd=tmp,
                                        capture_output=True, text=True, env=dict(os.environ, FAIL=fail))
                self.assertEqual(result.returncode, int(bool(fail)), result.stderr)
                self.assertEqual([line.split()[1] for line in result.stdout.splitlines()
                                  if line.startswith("Passed ")], names[:i])
                if fail:
                    self.assertIn(fail + " failed", result.stderr)
                    for later in names[i + 1:]:
                        self.assertNotIn(later, result.stdout)
