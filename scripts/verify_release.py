"""Run the post-deploy checks in one Fly session, one Python process per check."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


CHECKS = (
    "verify_news_category_state",
    "verify_rss_sandbox",
    "verify_rss_public",
    "verify_store_sources",
    "verify_helper_sandbox",
    "verify_community_runtime",
    "verify_runtime_identity",
    "verify_member_hints",
    "verify_stream_alerts",
)


def check_scheduled(expected, *, quiet=False):
    if expected == "none":
        return
    if not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise SystemExit("Invalid scheduled plan evidence")
    root = Path(os.getenv("DRINK_DATA_DIR") or "/data").resolve(strict=True)
    path = (root / "squad_plans.json").resolve(strict=True)
    path.relative_to(root)
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected:
        raise SystemExit("Plan book changed after cutover. Reconcile before further release; do not overwrite.")
    book = json.loads(payload)
    if 'fc_choices_v1' in book:
        # The Fly workflow runs the verifier inline from the image workdir.
        if '__file__' in globals() and Path(__file__).resolve().parent.name == 'scripts':
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from features.plan_position_store import load
        try:
            load(path, book, time.time(), margin=0)
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            raise SystemExit('Private position reconciliation required') from None
    if not quiet:
        print("Scheduled plan book matches verified backup", flush=True)


def main(expected, scheduled):
    if not re.fullmatch(r"[0-9a-f]{40}", expected) or os.environ.get("APP_COMMIT") != expected:
        raise SystemExit("Unexpected runtime commit")
    print(f"runtime_commit={expected}", flush=True)
    for check in CHECKS:
        started = time.monotonic()
        print(f"Starting {check}", flush=True)
        result = subprocess.run([sys.executable, f"scripts/{check}.py"])
        elapsed = time.monotonic() - started
        if result.returncode:
            raise SystemExit(f"{check} failed (exit {result.returncode}, {elapsed:.1f}s)")
        print(f"Passed {check} ({elapsed:.1f}s)", flush=True)
    check_scheduled(scheduled)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Expected runtime and plan evidence")
    main(*sys.argv[1:])
