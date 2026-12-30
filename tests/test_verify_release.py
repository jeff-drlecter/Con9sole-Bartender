"""Exercise the actual workflow command against a synthetic remote filesystem."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import verify_release

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
EXPECTED = (
    "news_category_state", "rss_sandbox", "rss_public", "store_sources",
    "helper_sandbox", "community_runtime", "runtime_identity", "member_hints", "stream_alerts",
)


class VerifyReleaseTests(unittest.TestCase):
    def test_order_and_packaged_scripts(self):
        self.assertEqual(verify_release.CHECKS, tuple(f"verify_{name}" for name in EXPECTED))
        for name in verify_release.CHECKS:
            self.assertTrue((ROOT / "scripts" / (name + ".py")).is_file(), name)

    def simulate(self, actual=SHA, fail="", expected=SHA, *, plans=None, after=None):
        workflow = (ROOT / ".github/workflows/fly-deploy.yml").read_text()
        post = workflow.split("- name: Verify Fly.io machine status", 1)[1]
        post = post.split("\n      - ", 1)[0]
        self.assertEqual(post.count("flyctl ssh console"), 1)
        self.assertLess(post.index("scripts/release_machine.py"), post.index("flyctl ssh console"))
        # Feed the very same -C string to a fake Fly CLI. No host credentials or network.
        command = post[post.index('scheduled="$(python'):].strip()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "scripts"
            scripts.mkdir()
            (scripts / "verify_release.py").write_bytes((ROOT / "scripts/verify_release.py").read_bytes())
            (scripts / "preflight_release.py").write_bytes((ROOT / "scripts/preflight_release.py").read_bytes())
            digest = hashlib.sha256(plans or b"{}").hexdigest()
            marker = "none" if plans is None else digest
            (root / "plan-preflight.log").write_text(f"checked_plans={digest}\nscheduled_check={marker}\n")
            (root / "plan-backup.log").write_text(f"checked_plans={digest}\n")
            if after is not None:
                (root / "squad_plans.json").write_bytes(after)
            for name in verify_release.CHECKS:
                (scripts / (name + ".py")).write_text(
                    "from pathlib import Path\nimport os\n"
                    "name = Path(__file__).stem\n"
                    "with open('trace', 'a') as f: print(name, file=f)\n"
                    "if os.environ['FAIL'] == name: raise SystemExit(17)\n"
                )
            (root / "python").symlink_to(sys.executable)
            cli = root / "flyctl"
            cli.write_text(
                "#!/bin/sh\n"
                'test "$1 $2 $3 $4 $5" = "ssh console --app con9sole-bartender -C" || exit 91\n'
                'test "$#" = 6 || exit 92\n'
                'exec sh -ec "$6"\n'
            )
            cli.chmod(0o700)
            result = subprocess.run(
                ["sh", "-ec", command], cwd=root, text=True, capture_output=True, timeout=20,
                env={"DRINK_DATA_DIR": tmp, "RUNNER_TEMP": tmp, "PATH": f"{tmp}:/usr/bin:/bin", "APP_COMMIT": actual, "GITHUB_SHA": expected, "FAIL": fail},
            )
            file = root / "squad_plans.json"
            self.assertEqual(file.read_bytes() if file.exists() else None, after)
            trace = root / "trace"
            return result, tuple(trace.read_text().splitlines()) if trace.exists() else ()

    def test_one_session_runs_each_check_once(self):
        result, trace = self.simulate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(trace, verify_release.CHECKS)
        self.assertIn(f"runtime_commit={SHA}", result.stdout)
        self.assertEqual(result.stdout.count("Passed verify_"), 9)

    def test_scheduled_readback_uses_backed_up_digest_and_never_overwrites(self):
        before = b'{"schema":2,"plans":{"private-fixture":{}}}'
        result, trace = self.simulate(plans=before, after=before)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Scheduled plan book matches verified backup", result.stdout)
        self.assertEqual(trace, verify_release.CHECKS)
        for changed in (None, b'{"schema":2,"plans":{}}'):
            result, trace = self.simulate(plans=before, after=changed)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("private-fixture", result.stdout + result.stderr)
            self.assertEqual(trace, verify_release.CHECKS)

    def test_wrong_or_malformed_revision_stops_before_any_check(self):
        for actual, expected in (("b" * 40, SHA), ("invalid", "invalid")):
            result, trace = self.simulate(actual, expected=expected)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Unexpected runtime commit", result.stderr)
            self.assertFalse(trace)

    def test_failure_stops_and_names_the_failed_check(self):
        result, trace = self.simulate(fail="verify_rss_public")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("verify_rss_public failed (exit 17", result.stderr)
        self.assertEqual(trace, verify_release.CHECKS[:3])
