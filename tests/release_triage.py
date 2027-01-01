"""Offline, advisory-only queue and outcome reader. See release_triage.md."""
import json
import re
import sys
import time


def _expect(condition):
    if not condition:
        raise ValueError("incomplete or conflicting evidence")


def _fields(value, names):
    _expect(type(value) is dict and value.keys() == set(names.split()))


def _sha(value):
    _expect(type(value) is str and re.fullmatch("[0-9a-f]{40}", value) and value != "0" * 40)


def _attempt(value):
    _expect(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}\.[1-9][0-9]{0,8}", value))


def _current(record, scope, state, now):
    _fields(record, "scope state since until")
    _expect(record["scope"] == scope and record["state"] == state)
    start, end = record["since"], record["until"]
    _expect(type(start) is type(end) is int and 0 < start <= now < end)


def _queue(data, now):
    _fields(data, "scope activity ci review approval onsite")
    scope = data["scope"]
    _fields(scope, "version main round")
    version = scope["version"]
    _fields(version, "pr base head tree")
    _expect(type(version["pr"]) is str and re.fullmatch("[1-9][0-9]*", version["pr"]))
    for revision in (version["base"], version["head"], version["tree"], scope["main"]):
        _sha(revision)
    _expect(version["base"] != version["head"])
    _expect(version["tree"] not in (version["base"], version["head"], scope["main"]))
    if scope["round"] == "premerge":
        _expect(scope["main"] == version["base"])
    else:
        _attempt(scope["round"])
        _expect(scope["main"] != version["base"] and scope["round"].split(".")[1] != "1")
    # A snapshot cannot own the lock, consume a grant or start an attempt.
    _expect(data["activity"] == "unstarted")
    for key, state in (("ci", "passed"), ("review", "passed"),
                       ("approval", "unused"), ("onsite", "authorized_admin_present")):
        record = data[key]
        if record is None:
            continue
        if key in ("ci", "review"):
            # Immutable checks may be explicitly tied to a version without a time limit.
            if record == {"scope": version, "state": state, "validity": "version"}:
                continue
            _current(record, version, state, now)
        else:
            _current(record, scope, state, now)
    if data["ci"] is None or data["review"] is None:
        return "WAIT_ENGINEERING"
    if data["approval"] is None:
        return "WAIT_APPROVAL"
    if data["onsite"] is None:
        return "WAIT_ONSITE"
    return "HANDOFF_FOR_LIVE_CHECKS"


# Named summaries of the existing deploy job, including its skipped steps.
STEPS = (
    "Build release image without starting another Bot",
    "Verify existing news migration before deployment, idle state and runtime",
    "Record current image and verify persistent backup before deployment",
    "Deploy to Fly.io",
    "Verify Fly.io machine status",
    "Confirm live feature revision separately from installed image",
)


def _outcome(data):
    _fields(data, "expected job local")
    expected, job, local = data["expected"], data["job"], data["local"]
    _fields(expected, "target attempt")
    _fields(job, "name run_id run_attempt head_sha status conclusion steps")
    _expect(job["name"] == "deploy" and job["status"] == "completed")
    _expect(type(job["run_id"]) is type(job["run_attempt"]) is int)
    _fields(local, "target attempt before after observation")
    target = expected["target"]
    _sha(target)
    _attempt(expected["attempt"])
    _expect(job["head_sha"] == target == local["target"])
    _expect(f'{job["run_id"]}.{job["run_attempt"]}' == expected["attempt"] == local["attempt"])
    before, after = local["before"], local["after"]
    for reading in (before, after):
        _fields(reading, "image runtime active")
        for revision in reading.values():
            _sha(revision)
        _expect(reading["runtime"] == reading["image"])
    _expect(target not in before.values())

    steps = job["steps"]
    _expect(type(steps) is list and len(steps) == len(STEPS))
    for name, step in zip(STEPS, steps):
        _fields(step, "name status conclusion")
        _expect(step["name"] == name and step["status"] == "completed")
    build, *rest = (step["conclusion"] for step in steps)
    _expect(build in ("success", "skipped"))
    observation = local["observation"]
    ok, fail, skip = "success", "failure", "skipped"
    if job["conclusion"] == fail and before == after:
        # A failure plus an unchanged image alone might also be a rollback.
        if rest == [fail, skip, skip, skip, skip] and observation == "preflight_no_dispatch":
            return "NOT_SWITCHED_PREFLIGHT"
        if rest == [ok, ok, fail, skip, skip] and observation == "manual_no_dispatch":
            return "NOT_SWITCHED_CONFIRMATION"
    _expect(job["conclusion"] == ok and observation == "verified" and after["active"] == target)
    if build == skip:
        _expect(rest == [ok] * 5 and after["image"] == before["image"])
        return "FEATURE_SWITCHED"
    _expect(rest == [ok, ok, ok, ok, skip] and after["image"] == target)
    return "IMAGE_SWITCHED"


def _unique(pairs):
    result = dict(pairs)
    _expect(len(pairs) == len(result))
    return result


def report(raw):
    """One bounded offline snapshot. Never emit an approval or retry instruction."""
    try:
        _expect(len(raw) <= 8192)
        data = json.loads(raw, object_pairs_hook=_unique)
        _fields(data, "queue" if "queue" in data else "outcome")
        if "queue" in data:
            return _queue(data["queue"], int(time.time()))
        return _outcome(data["outcome"])
    except (ValueError, TypeError, RecursionError):
        return "HOLD_RECONCILE"


if __name__ == "__main__":
    if len(sys.argv) != 1 or sys.stdin.isatty():
        sys.exit("Pipe one sanitized JSON snapshot. See tests/release_triage.md")
    label = report(sys.stdin.buffer.read(8193))
    print("Offline advisory only:", label)
    sys.exit(2 if label == "HOLD_RECONCILE" else 0)
