"""Run the post-deploy checks in one Fly session, one Python process per check."""
import os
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


def main(expected):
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


if __name__ == "__main__":
    main(sys.argv[1])
