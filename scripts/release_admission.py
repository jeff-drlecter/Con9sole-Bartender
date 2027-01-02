"""Read-only routing before production, with one final reservation for reconciliation.

The production source is deliberately absent. A workflow output correlates
checks, never grants authority. No lock creation, release or automatic retry.
"""
from dataclasses import asdict, dataclass
import os
import sys

from scripts import resident_release, voice_fence, voice_workload
from scripts.voice_observation_authority import Evidence, _require


@dataclass(frozen=True)
class Approval:
    """From a trusted host only. The full first-parent range must be approved."""
    evidence: Evidence
    fence: voice_fence.Fence
    current_main: str
    approved_commits: tuple[str, ...]
    route: str


def _readback():
    # No production adapter enrolled. Never accept a caller-selected source,
    # a flag, an Actions input or an observation as the release approval.
    return None


def _history(fields, before, approved):
    running, target = fields['running'], fields['target']
    git = resident_release.git
    _require(git('rev-parse', 'HEAD').decode().strip() == target)
    _require(git('rev-parse', target + '^1').decode().strip() == before)
    chain = tuple(git('rev-list', '--reverse', '--first-parent',
                      running + '..' + target).decode().splitlines())
    _require(chain and chain == approved and chain[-1] == target)
    _require(git('rev-parse', chain[0] + '^1').decode().strip() == running)
    _require(fields['active'] in (running, *chain[:-1]))


def decide(stage, env, approval):
    _require(stage in ('inspect', 'check', 'route', 'backup', 'seal'))
    if approval is None:
        _require(stage == 'inspect')
        return 'ci-only'

    release = approval.evidence
    fields = voice_fence.intent(release)
    _require(env['GITHUB_REPOSITORY_ID'] == voice_workload._ID
             and env['GITHUB_REPOSITORY_OWNER_ID'] == voice_workload._OWNER
             and env['GITHUB_RUN_ATTEMPT'] == '1' and not env.get('CANDIDATE')
             and approval.current_main == fields['target'])
    for key in ('REPOSITORY', 'REF', 'REF_PROTECTED', 'EVENT_NAME', 'SHA',
                'WORKFLOW_REF', 'WORKFLOW_SHA', 'RUN_ID', 'RUN_ATTEMPT'):
        _require(env['GITHUB_' + key] == release.runner['GITHUB_' + key])
    for key in ('approval_current', 'admin_premerge', 'admin_prerelease',
                'run_current', 'range_authorized'):
        _require(release.gates[key] is True)
    before = env['RESIDENT_BEFORE']
    enabled = env['RESIDENT_ENABLED']
    route = approval.route
    _require(route in ('image', 'feature') and (route != 'feature' or fields['active'] == before))
    if stage in ('route', 'backup', 'seal'):
        _require(env['MACHINE'] == fields['machine'] and env['IMAGE'] == fields['image']
                 and env['RESIDENT_ROUTE'] == route)

    fence = approval.fence
    _require(fence.check(release) == fields)
    receipt = 'bound-' + voice_fence._digest(dict(
        grant=asdict(fence.grant), commits=approval.approved_commits, before=before,
        route=route, enabled=enabled, admin=release.admin_session))
    if stage != 'inspect':
        _require(env['BOUND_SCOPE'] == receipt)
    # Reject mismatched inputs before starting Git. Valid decisions must
    # still recompute the full history and route, then re-read the live fence.
    _history(fields, before, approval.approved_commits)
    wire = resident_release.plan(dict(release.runner, RESIDENT_BEFORE=before, RESIDENT_ENABLED=enabled))
    _require(route == ('feature' if wire is not None else 'image'))
    _require(fence.check(release) == fields)
    if stage == 'seal':
        # No second handoff even if a later step fails or loses its reply.
        # This still requires all existing cutover checks, including the Admin.
        fence.seal(release)
    return receipt


def main(args, env):
    try:
        stage, = args
        result = decide(stage, env, _readback())
    except Exception:
        print('Release admission unavailable', file=sys.stderr)
        return 1
    if stage == 'inspect':
        print(result)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:], os.environ))
