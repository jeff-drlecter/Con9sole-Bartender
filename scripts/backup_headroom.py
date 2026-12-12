"""Read-only estimate immediately after a successful backup. Never prune or deploy."""
import argparse
import json
from pathlib import Path
import shutil

from scripts.backup_runtime import BACKUP_NAME, MIN_READY_BACKUPS, verified_backup_bytes


def preview(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Expected a release backup directory")
    usage = shutil.disk_usage(directory)
    if not 0 <= usage.free <= usage.total or not usage.total:
        raise ValueError("Invalid volume statistics")
    ready = [path for path in directory.iterdir()
             if BACKUP_NAME.fullmatch(path.name) and not path.is_symlink()
             and path.is_dir() and (path / "manifest.json").is_file()]
    ready.sort(key=lambda p: (p.name[:16], (p / "manifest.json").lstat().st_mtime_ns, p.name))
    # Model a completed fresh backup plus the existing recovery floor.
    keep = MIN_READY_BACKUPS + 1
    projected = usage.free
    count = 0
    low = usage.free * 100 < usage.total * 10
    if low and len(ready) > keep:
        for path in ready[-keep:]:
            verified_backup_bytes(path)
        for path in ready[:-keep][:3]:
            projected += verified_backup_bytes(path)
            count += 1
            if projected * 100 >= usage.total * 15:
                break
    return dict(preview_only=True, total_bytes=usage.total, free_bytes=usage.free,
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
