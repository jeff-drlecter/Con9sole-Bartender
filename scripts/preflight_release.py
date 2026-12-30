"""Build one Fly SSH command using the candidate scripts, never the old image copies."""
from pathlib import Path
import re
import shlex
import sys

CHECKS = (
    ("inspect_round_readiness", ["--require-idle"]),
    ("verify_community_runtime", []),
    ("verify_news_category_state", []),
)


def command(directory, *, record_plans=False, readiness_source=None):
    checks = [(name, (directory / f"{name}.py").read_text(), flags) for name, flags in CHECKS]
    if record_plans:
        name, source, flags = checks[0]
        checks[0] = name, readiness_source if readiness_source is not None else source, [*flags, '--record-plans']
    script = f"""import subprocess, sys, time
for name, source, flags in {checks!r}:
    start = time.monotonic()
    print(f'Starting {{name}}', flush=True)
    rc = subprocess.run([sys.executable, '-c', source, *flags]).returncode
    if rc:
        raise SystemExit(f'{{name}} failed (exit {{rc}})')
    print(f'Passed {{name}} ({{time.monotonic() - start:.1f}}s)', flush=True)
"""
    return shlex.join(["python", "-c", script])


def scheduled_check(first, digest):
    markers = [line for line in first.splitlines() if line.startswith("scheduled_check=")]
    if markers == ["scheduled_check=none"]:
        return "none"
    if markers != ["scheduled_check=" + digest]:
        raise ValueError("Missing or inconsistent scheduled plan evidence")
    return digest


def compare(first, backup):
    def marker(text):
        values = [line for line in text.splitlines() if line.startswith("checked_plans=")]
        if len(values) != 1 or not re.fullmatch(r"checked_plans=[a-f0-9]{64}", values[0]):
            raise ValueError("Expected one plan snapshot per step")
        return values[0].split("=")[1]

    digest = marker(first)
    if digest != marker(backup):
        raise ValueError("Plan backup does not match preflight")
    scheduled_check(first, digest)
    return digest


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] in ("--compare", "--postcheck"):
        first = Path(sys.argv[2]).read_text()
        digest = compare(first, Path(sys.argv[3]).read_text())
        print(digest if sys.argv[1] == "--compare" else scheduled_check(first, digest))
    elif len(sys.argv) == 1:
        print(command(Path(__file__).resolve().parent, record_plans=True))
    else:
        raise SystemExit("Unexpected preflight arguments")
