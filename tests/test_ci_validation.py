"""Run the actual PR-only validation shell with fake audit and Docker commands."""
from pathlib import Path
import os
import subprocess
import tempfile
import textwrap
import unittest


class Validation(unittest.TestCase):
    def test_both_checks_must_succeed(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/python-checks.yml").read_text()
        section = workflow.split("- name: Audit locked dependencies and verify container security", 1)[1]
        section = section.split("\n      - ", 1)[0]
        self.assertIn("shell: bash", section)
        script = textwrap.dedent(section.split("run: |\n", 1)[1])
        stubs = """
python() {
    if [[ "$2" == pip ]]; then echo install; [[ "$FAIL" != install ]]
    elif [[ "$2" == pip_audit ]]; then echo audit; [[ "$FAIL" != audit ]]
    else echo fixture; fi
}
docker() {
    echo "$1"
    [[ "$FAIL" != "$1" ]]
}
"""
        for failure in ("", "install", "audit", "build", "run"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", stubs + script],
                                        env={"PATH": os.environ["PATH"], "FAIL": failure},
                                        cwd=tmp, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode == 0, not failure, result.stderr)
                if not failure:
                    self.assertCountEqual(result.stdout.splitlines(), [
                        "install", "audit", "fixture", "build", "run", "volume", "run", "run", "volume"])
