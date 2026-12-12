"""Read-only estimate immediately after a successful backup. Never prune or deploy."""
import argparse
import json
from pathlib import Path
import shutil

from scripts.backup_runtime import completed_backups, next_limit, reserve_plan


def preview(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Expected a release backup directory")
    usage = shutil.disk_usage(directory)
    if not 0 <= usage.free <= usage.total or not usage.total:
        raise ValueError("Invalid volume statistics")
    ready = completed_backups(directory)
    limit = next_limit(directory)
    low = usage.free * 100 < usage.total * 10
    if ready:
        candidates, projected, _ = reserve_plan(directory, ready[-1], usage, limit)
    else:
        candidates, projected = [], usage.free
    count = len(candidates)
    return dict(preview_only=True, limit=limit, total_bytes=usage.total, free_bytes=usage.free,
                below_trigger=low, estimated_free_bytes=projected,
                estimated_below_trigger=projected * 100 < usage.total * 10,
                proposed_count=count, remaining_markers=len(ready) - count)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(preview(args.directory)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("Cannot verify backup inventory. No changes made.") from None
