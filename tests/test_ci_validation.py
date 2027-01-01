"""Run the actual PR-only validation shell with fake audit and Docker commands."""
from pathlib import Path
import os
import subprocess
import tempfile
import textwrap
import unittest


class Validation(unittest.TestCase):
    def test_both_checkout_steps_verify_pr_and_raw_merge_parents(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/python-checks.yml").read_text()
        marker = "- name: PR checkout v1 ${{ github.event.pull_request.number }} ${{ github.sha }}"
        sections = workflow.split(marker)
        self.assertEqual(len(sections), 3)
        base, head, merge = ("a" * 40, "b" * 40, "c" * 40)
        env = dict(PATH=os.environ["PATH"], BASE_SHA=base, HEAD_SHA=head, PR_NUMBER="17",
                   GITHUB_SHA=merge, GITHUB_REF="refs/pull/17/merge")
        git = f"""
git() {{
    case "$*" in
        "rev-parse HEAD") echo "{merge}";;
        "cat-file -p HEAD") printf '%s\\n' 'tree {head}' 'parent {base}' 'parent {head}' '' 'parent ignored';;
        *) return 1;;
    esac
}}
"""
        for section in sections[1:]:
            block = section.split("\n      - ", 1)[0]
            self.assertIn("if: github.event_name == 'pull_request'", block)
            for field in ("number", "head.sha", "base.sha"):
                self.assertIn("github.event.pull_request." + field, block)
            script = textwrap.dedent(block.split("run: |\n", 1)[1])
            for change in ({}, dict(PR_NUMBER="18"), dict(GITHUB_REF="refs/heads/main"),
                           dict(GITHUB_SHA=head), dict(BASE_SHA=head), dict(HEAD_SHA=merge)):
                with self.subTest(change=change):
                    result = subprocess.run(["bash", "-eo", "pipefail", "-c", git + script],
                                            env=dict(env, **change), text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode == 0, not change, result.stderr)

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
