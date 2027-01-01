"""Synthetic observations only. No job, access grant or deployed state is created."""
import json
import unittest
from unittest.mock import patch

import release_triage as triage


OLD, HEAD, TREE, TARGET = (c * 40 for c in "abcd")
HOLD = "HOLD_RECONCILE"
OK, FAIL, SKIP = "success", "failure", "skipped"


def queue():
    version = dict(pr="12", base=OLD, head=HEAD, tree=TREE)
    scope = dict(version=version, main=TARGET, round="123.2")

    def record(binding, state):
        return dict(scope=binding, state=state, since=10, until=20)

    return dict(scope=scope, activity="unstarted", ci=record(version, "passed"),
                review=record(version, "passed"), approval=record(scope, "unused"),
                onsite=record(scope, "authorized_admin_present"))


def outcome(steps, observation, image=OLD, active=OLD):
    expected = dict(attempt="123.2", target=TARGET)
    job = dict(name="deploy", run_id=123, run_attempt=2, head_sha=TARGET,
               status="completed", conclusion=FAIL if FAIL in steps else OK,
               steps=[dict(name=name, status="completed", conclusion=result)
                      for name, result in zip(triage.STEPS, steps, strict=True)])
    local = dict(**expected, observation=observation, before=dict(image=OLD, runtime=OLD, active=OLD),
                 after=dict(image=image, runtime=image, active=active))
    return dict(expected=expected, job=job, local=local)


def read(**snapshot):
    with patch("release_triage.time.time", return_value=15):
        return triage.report(json.dumps(snapshot))


class QueueTests(unittest.TestCase):
    def test_independent_waits_and_no_side_effects(self):
        row = queue()
        with (patch("builtins.open", side_effect=AssertionError),
              patch("socket.socket", side_effect=AssertionError),
              patch("subprocess.Popen", side_effect=AssertionError),
              patch("time.sleep", side_effect=AssertionError)):
            self.assertEqual(read(queue=row), "HANDOFF_FOR_LIVE_CHECKS")
            row["onsite"] = None
            self.assertEqual(read(queue=row), "WAIT_ONSITE")
            row["approval"] = None
            self.assertEqual(read(queue=row), "WAIT_APPROVAL")
            self.assertEqual(read(queue=dict(row, ci=None)), "WAIT_ENGINEERING")
            self.assertEqual(read(queue=dict(row, review=None)), "WAIT_ENGINEERING")

    def test_premerge_and_retry_cannot_share_approval(self):
        row = queue()
        row["scope"] = dict(row["scope"], main=OLD, round="premerge")
        self.assertEqual(read(queue=row), HOLD)
        row.update(approval=None, onsite=None)
        self.assertEqual(read(queue=row), "WAIT_APPROVAL")
        row["scope"]["main"] = TARGET
        self.assertEqual(read(queue=row), HOLD)

    def test_repeated_commit_in_place_of_tree_is_not_a_version(self):
        for commit in (OLD, HEAD, TARGET):
            row = queue()
            # All references agree but describe an impossible object type.
            row["scope"]["version"]["tree"] = commit
            self.assertEqual(read(queue=row), HOLD)

    def test_reuse_exact_version_checks_only(self):
        row = queue()
        for key in ("ci", "review"):
            row[key] = dict(scope=row["scope"]["version"], state="passed", validity="version")
        row["approval"] = row["onsite"] = None
        self.assertEqual(read(queue=row), "WAIT_APPROVAL")
        row["approval"] = dict(scope=row["scope"], state="unused", validity="version")
        self.assertEqual(read(queue=row), HOLD)
        row["approval"] = None
        row["review"]["scope"] = dict(row["scope"]["version"], pr="21")
        self.assertEqual(read(queue=row), HOLD)

    def test_incomplete_stale_or_mismatched_inputs_stop(self):
        for field in ("ci", "review", "approval", "onsite"):
            for bad in (dict(state="revoked"), dict(until=15), dict(since=16),
                        dict(until=True), dict(scope=None), dict(state="unknown")):
                with self.subTest(field=field, bad=bad):
                    row = queue()
                    row[field].update(bad)
                    self.assertEqual(read(queue=row), HOLD)
        for field, key, value in (("ci", "base", TREE), ("review", "head", OLD),
                                  ("review", "tree", OLD), ("approval", "round", "123.1"),
                                  ("onsite", "main", OLD)):
            row = queue()
            row[field]["scope"] = dict(row[field]["scope"], **{key: value})
            self.assertEqual(read(queue=row), HOLD)

    def test_does_not_suggest_a_second_attempt(self):
        for state in ("unknown", "in_flight", "completed", "unconfirmed", None):
            self.assertEqual(read(queue=dict(queue(), activity=state)), HOLD)
        row = queue()
        row["approval"]["state"] = "used"
        self.assertEqual(read(queue=row), HOLD)

    def test_ambiguous_or_first_run_is_not_a_retry(self):
        for attempt in ("123", "123.1", "123.02", "123.2 ", "0.2", None):
            row = queue()
            row["scope"]["round"] = attempt
            self.assertEqual(read(queue=row), HOLD)

    def test_no_ambiguous_or_unexpected_data(self):
        for raw in (b"", b"{}", b"[]", b"null", b"\xff",
                    b"[" * 1000, b" " * 8193):
            self.assertEqual(triage.report(raw), HOLD)
        raw = json.dumps(dict(queue=queue()))
        duplicate = raw.replace('"activity":', '"activity":"in_flight","activity":')
        with patch("release_triage.time.time", return_value=15):
            self.assertEqual(triage.report(raw), "HANDOFF_FOR_LIVE_CHECKS")
            self.assertEqual(triage.report(duplicate), HOLD)
        self.assertEqual(read(queue=queue(), outcome=None), HOLD)
        self.assertEqual(read(queue=dict(queue(), extra="ignored?")), HOLD)
        for sha in ("abc", "0" * 40, None):
            row = queue()
            row["scope"]["version"]["head"] = sha
            self.assertEqual(read(queue=row), HOLD)


class OutcomeTests(unittest.TestCase):
    def test_no_dispatch_at_different_boundaries(self):
        first = outcome([OK, FAIL, SKIP, SKIP, SKIP, SKIP], "preflight_no_dispatch")
        last = outcome([OK, OK, OK, FAIL, SKIP, SKIP], "manual_no_dispatch")
        self.assertEqual(read(outcome=first), "NOT_SWITCHED_PREFLIGHT")
        self.assertEqual(read(outcome=last), "NOT_SWITCHED_CONFIRMATION")
        for row in (first, last):
            row["local"]["observation"] = "unknown"
            self.assertEqual(read(outcome=row), HOLD)

    def test_active_feature_differs_from_installed_image(self):
        row = outcome([SKIP, OK, OK, OK, OK, OK], "verified", active=TARGET)
        self.assertEqual(read(outcome=row), "FEATURE_SWITCHED")
        row["local"]["after"]["active"] = OLD
        self.assertEqual(read(outcome=row), HOLD)
        row = outcome([OK, OK, OK, OK, OK, SKIP], "verified", TARGET, TARGET)
        self.assertEqual(read(outcome=row), "IMAGE_SWITCHED")
        row["local"]["after"]["runtime"] = OLD
        self.assertEqual(read(outcome=row), HOLD)

    def test_conflicts_never_imply_no_switch_or_safe_retry(self):
        row = outcome([OK, OK, OK, FAIL, SKIP, SKIP], "manual_no_dispatch")
        for change in (dict(run_attempt=1), dict(run_id=999), dict(head_sha=OLD),
                       dict(name="test"), dict(status="in_progress"), dict(conclusion=OK),
                       dict(steps=[]), dict(run_attempt=2.0)):
            self.assertEqual(read(outcome=dict(row, job=dict(row["job"], **change))), HOLD)
        for change in (dict(attempt="123.1"), dict(target=OLD), dict(observation="rolled_back"),
                       dict(after=dict(image=OLD, runtime=OLD, active=TARGET))):
            self.assertEqual(read(outcome=dict(row, local=dict(row["local"], **change))), HOLD)
        row["job"]["steps"][2]["name"] = triage.STEPS[0]
        self.assertEqual(read(outcome=row), HOLD)
        late = outcome([OK, OK, OK, OK, FAIL, SKIP], "manual_no_dispatch")
        self.assertEqual(read(outcome=late), HOLD)
