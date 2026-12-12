"""Build one Fly SSH command using the candidate scripts, never the old image copies."""
from pathlib import Path
import shlex

CHECKS = (
    ("inspect_round_readiness", ["--require-idle"]),
    ("verify_community_runtime", []),
    ("verify_news_category_state", []),
)


def command(directory):
    checks = [(name, (directory / f"{name}.py").read_text(), flags) for name, flags in CHECKS]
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


if __name__ == "__main__":
    print(command(Path(__file__).resolve().parent))
