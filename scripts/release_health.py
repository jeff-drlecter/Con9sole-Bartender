"""Read-only, local post-update evidence for an enrolled health observer.

Prepare independently outside the witness RPC. Never accept a report from
a job, cache a negative verdict, or infer a failed release from an exception.
"""
from dataclasses import dataclass
import math
import os
from pathlib import Path
import subprocess
import sys
import time

from scripts import verify_community_runtime as community, verify_release
from scripts.automatic_release import Request
from scripts.release_dispatch import Check, _image, request_digest
from scripts.voice_observation_authority import _require, _text, _SHA

_COMMUNITY = 'verify_community_runtime'
_LIMIT = 30  # maximum lifetime of the entire batch, including preparation


@dataclass(frozen=True)
class Boot:
    machine: str
    volume: str
    image: str
    running: str
    active: str
    instance: str
    started: float
    observer: str


def _probe(name, remaining):
    # Same fixed list and same image as the supervised checks. Keep all
    # subprocess output local, including tracebacks and private diagnostics.
    subprocess.run([sys.executable, '-E', '-s', '-B', 'scripts/' + name + '.py'],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=remaining,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def prepare(current, boot, request, images, expires):
    """For one sealed request, from a protected local inventory and signed scope.

    Return a short-lived health(machine, image, binding) reader. A fresh reader is
    needed after replacement, including recovery of the previous digest.
    """
    start, wall = time.monotonic(), time.time()
    _require(__debug__ and type(boot) is Boot and type(expires) is int and wall < expires)
    _text('[a-f0-9]{1,32}', boot.machine)
    _text('vol_[a-z0-9]+', boot.volume)
    _text('[a-zA-Z0-9_-]{1,128}', boot.instance)
    _text(_SHA, boot.active)
    _text('[0-9a-f]{32}', boot.observer)
    _require(type(request) is Request and request.route == 'image'
             and (boot.volume, boot.machine) == (request.volume, request.machine)
             and request.checked_wall < boot.started <= wall)
    plan = _text('[a-f0-9]{64}', request.plan)
    expected = request_digest(request, images)
    _require((boot.image, boot.active) in (
        (_image(request.target, images['target']), request.target),
        (_image(request.previous, images['previous']), request.previous_active)))
    _require(boot.image == _image(boot.running, boot.image.split('@sha256:')[-1])
             and type(boot.started) in (int, float) and 0 < boot.started <= wall)
    checks = verify_release.CHECKS
    _require(len(checks) == len(set(checks)) == 9 and _COMMUNITY in checks)
    root = Path(os.environ.get('DRINK_DATA_DIR') or '/data').resolve(strict=True)
    limit = min(_LIMIT, expires - wall)

    def remaining():
        seen = current()
        _require(type(seen) is Boot and seen == boot and os.getenv('APP_COMMIT') == boot.running
                 and Path(os.environ.get('DRINK_DATA_DIR') or '/data').resolve(strict=True) == root)
        mono, utc = time.monotonic() - start, time.time() - wall
        _require(0 <= mono < limit and 0 <= utc < limit and abs(utc - mono) < 1 and time.time() < expires)
        return limit - max(mono, utc)

    for name in checks:
        if name != _COMMUNITY:
            _probe(name, remaining())
    remaining()

    def check_plan():
        try:
            verify_release.check_scheduled(plan, quiet=True)
        except SystemExit:
            raise ValueError('plan reconciliation required') from None

    def health(machine, image, binding):
        _require((machine, image, binding) == (boot.machine, boot.image, expected))
        remaining()
        check_plan()
        beats = []
        state = community.verify(root, os.environ, heartbeat=beats.append)
        _require(state.get('coparticipation', '').startswith('same pair'))
        (observer, began, stamp, checked), = beats
        # Only a real, observed heartbeat from this boot can support a
        # verdict. No row, previous boot, corrupt DB or future time = hold.
        _require(observer == boot.observer and type(began) in (int, float)
                 and type(stamp) in (float, int) and math.isfinite(stamp)
                 and boot.started < began <= stamp <= checked and wall <= checked <= time.time())
        _require(state.get('outcome_observer') in ('recent', 'not yet observed / unavailable'))
        passed = state['outcome_observer'] == 'recent'
        _require(passed == (checked - stamp < 120))
        check_plan()
        remaining()
        return Check(boot.running, boot.active,
                     tuple(passed if name == _COMMUNITY else True for name in checks), True)

    return health
