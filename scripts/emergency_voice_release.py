"""Runner only. Resolve a single protected dispatch, never a reusable bypass flag."""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

REPO = 'jeff-drlecter/Con9sole-Bartender'
OWNER_ID = 232558228
REVIEW_ENV = 'emergency-voice'
SHA = r'[0-9a-f]{40}'
DETAILS = {'incident_pr', 'reviewed_head', 'release_commit', 'incident_reason'}


def require(condition, detail):
    if not condition:
        raise ValueError('Release held: ' + detail)


def github(path):
    # This public repository needs no extra token scopes. No credential goes on the wire.
    with urlopen(f'https://api.github.com/repos/{REPO}/{path}', timeout=10) as response:
        return json.load(response)


def policy(get):
    """Read the existing gate before GitHub can implicitly create an environment."""
    gate = get(f'environments/{REVIEW_ENV}')
    rules = [rule for rule in gate['protection_rules'] if rule['type'] == 'required_reviewers']
    require(gate['name'] == REVIEW_ENV and type(gate['id']) is int and gate['id'] > 0
            and gate['deployment_branch_policy'] == dict(protected_branches=True, custom_branch_policies=False)
            and len(rules) == 1 and len(rules[0]['reviewers']) == 1,
            'separate protected emergency environment required')
    reviewer = rules[0]['reviewers'][0]
    require(reviewer['type'] == 'User' and reviewer['reviewer']['id'] == OWNER_ID
            and reviewer['reviewer']['login'] == 'jeff-drlecter', 'expected Jeff as sole emergency reviewer')
    return gate['id']


def request_details(env, inputs):
    """Return the permitted previous commit and audit line, or None for normal releases."""
    event = env['GITHUB_EVENT_NAME']
    if event == 'push' and not inputs:
        return None
    require(event == 'workflow_dispatch' and isinstance(inputs, dict)
            and inputs.keys() <= DETAILS | {'emergency_voice'}, 'unexpected release inputs')
    if inputs.get('emergency_voice', 'false') == 'false':
        require(not any(inputs.get(k, '') != '' for k in DETAILS), 'incomplete emergency request')
        return None
    run, sha = env['GITHUB_RUN_ID'], env['GITHUB_SHA']
    require(inputs['emergency_voice'] == 'true' and env['GITHUB_REPOSITORY'] == REPO
            and env['GITHUB_REF'] == 'refs/heads/main' and env['GITHUB_REF_PROTECTED'] == 'true'
            and env['GITHUB_RUN_ATTEMPT'] == '1' and re.fullmatch('[1-9][0-9]*', run),
            'expected first dispatch on protected main')
    pr, head, reason = inputs['incident_pr'], inputs['reviewed_head'], inputs['incident_reason']
    require(re.fullmatch('[1-9][0-9]*', pr) and re.fullmatch(SHA, head)
            and re.fullmatch(SHA, sha) and sha == inputs['release_commit']
            and re.fullmatch(r'[\w .，。/-]{5,160}', reason) and reason.strip() == reason,
            'invalid PR, version or reason')

    return run, sha, pr, head, reason


def authorize(env, inputs, get=github):
    details = request_details(env, inputs)
    if not details:
        return None
    run, sha, pr, head, reason = details
    identity = policy(get)
    require(str(identity) == env.get('REVIEW_ENVIRONMENT_ID'), 'emergency environment changed')
    # Verify the actual review even if a protection rule was bypassed or changed.
    reviews = get(f'actions/runs/{run}/approvals')
    require(len(reviews) == 1, 'missing or ambiguous emergency approval')
    review = reviews[0]
    require(review['state'] == 'approved' and review['user']['id'] == OWNER_ID
            and review['user']['login'] == 'jeff-drlecter'
            and [(e.get('name'), e.get('id')) for e in review['environments']] == [(REVIEW_ENV, identity)]
            and review['comment'] == f'VOICE {run} {pr} {head} {sha} {reason}',
            'Jeff must approve this exact emergency request')
    pull = get(f'pulls/{pr}')
    require(pull['number'] == int(pr) and pull['merged'] is True and pull['base']['ref'] == 'main'
            and pull['state'] == 'closed' and pull['merged_at']
            and pull['head']['repo']['full_name'] == pull['base']['repo']['full_name'] == REPO
            and pull['head']['sha'] == head and pull['merge_commit_sha'] == sha,
            'PR does not match this release')
    merged = get(f'git/commits/{sha}')
    candidate = get(f'git/commits/{head}')
    parents = [p['sha'] for p in merged['parents']]
    require(merged['sha'] == sha and candidate['sha'] == head and len(parents) in (1, 2)
            and re.fullmatch(SHA, parents[0]) and pull['base']['sha'] == parents[0]
            and parents[1:] in ([], [head])
            and re.fullmatch(SHA, merged['tree']['sha'])
            and merged['tree']['sha'] == candidate['tree']['sha'], 'unreviewed merge contents')
    ci_id, tested = verify_ci(get, pr, head, parents[0], sha, merged['tree']['sha'])
    require(get('git/ref/heads/main')['object']['sha'] == sha, 'main moved')
    return parents[0], (f'Jeff (jeff-drlecter) approved VOICE run {run}, PR {pr}, head {head}, '
                        f'main {sha}, previous {parents[0]}, CI {ci_id}, tested {tested}, reason {reason}')


def verify_ci(get, pr, head, base, sha, tree):
    """Bind both successful job checkouts to the reviewed PR and exact release tree."""
    runs = get(f'actions/workflows/python-checks.yml/runs?event=pull_request&head_sha={head}&per_page=1')
    ci = runs['workflow_runs'][0]
    require(ci['path'] == '.github/workflows/python-checks.yml' and ci['event'] == 'pull_request'
            and ci['head_sha'] == head and ci['status'] == 'completed'
            and ci['conclusion'] == 'success' and ci['head_repository']['full_name'] == REPO,
            'exact candidate CI unverified')
    links = ci['pull_requests']
    if links == []:
        # Closed PRs may no longer appear on a run. Never override conflicting metadata.
        links = get(f'commits/{head}/pulls?per_page=2')
        require(isinstance(links, list) and len(links) == 1 and links[0]['state'] == 'closed'
                and links[0]['merged_at'] and links[0].get('merged', True) is True
                and links[0]['merge_commit_sha'] == sha
                and links[0]['head']['repo']['full_name'] == links[0]['base']['repo']['full_name'] == REPO,
                'missing or ambiguous merged PR evidence')
    require(isinstance(links, list) and len(links) == 1, 'missing or ambiguous CI association')
    linked = links[0]
    require(linked['number'] == int(pr) and linked['head']['sha'] == head
            and linked['base']['ref'] == 'main' and linked['base']['sha'] == base,
            'CI does not cover this PR and merge base')
    require(type(ci['id']) is int and ci['id'] > 0, 'invalid CI run')
    jobs = get(f'actions/runs/{ci["id"]}/jobs')
    require(jobs['total_count'] == len(jobs['jobs']), 'incomplete job evidence')
    tested = set()
    for name in ('validate', 'runtime-python'):
        matches = [j for j in jobs['jobs'] if j['name'] == name]
        require(len(matches) == 1, 'missing or duplicate CI job')
        job = matches[0]
        require(job['run_id'] == ci['id'] and job['head_sha'] == head
                and job['status'] == 'completed' and job['conclusion'] == 'success',
                'required jobs not green')
        steps = [s for s in job['steps'] if s['name'].startswith('PR checkout ')]
        require(len(steps) == 1 and steps[0]['status'] == 'completed'
                and steps[0]['conclusion'] == 'success', 'missing or ambiguous checkout evidence')
        receipt = re.fullmatch(fr'PR checkout v1 {pr} ({SHA})', steps[0]['name'])
        require(receipt, 'wrong PR checkout')
        tested.add(receipt[1])
    require(len(tested) == 1, 'different tested revisions')
    revision = tested.pop()
    commit = get(f'git/commits/{revision}')
    require(commit['sha'] == revision and [p['sha'] for p in commit['parents']] == [base, head]
            and commit['tree']['sha'] == tree, 'tested merge does not match release')
    return ci['id'], revision


def prepare(stage, env, inputs, directory, get=github):
    if stage == 'policy':
        require(request_details(env, inputs), 'expected an emergency request')
        return str(policy(get))
    approval = authorize(env, inputs, get)
    if stage == 'review':
        require(approval, 'expected an emergency approval')
        return approval[1]
    if stage == 'request':
        return 'emergency' if approval else 'ordinary'
    require(approval and stage in ('preflight', 'cutover'), 'missing emergency authorization')
    previous, audit = approval
    with open(env['GITHUB_STEP_SUMMARY'], 'a') as out:
        print(f'- {datetime.now(timezone.utc).isoformat()} {stage} verified — {audit}', file=out)
    # Bind the extra live observation to this reviewed attempt and existing machine.
    # No new remote switch, credentials, member data or user-supplied prose.
    machine = env['MACHINE']
    require(re.fullmatch('[0-9a-f]{1,32}', machine), 'invalid existing machine')
    probe = (env['GITHUB_SHA'], machine, env['GITHUB_RUN_ID'] + '.1')
    source = (f'_verified_previous_commit = {previous!r}\n'
              f'_verified_emergency_probe = {probe!r}\n'
              + (directory / 'inspect_round_readiness.py').read_text())
    if stage == 'cutover':
        return shlex.join(['python', '-c', source])
    from scripts.preflight_release import command
    return command(directory, record_plans=True, readiness_source=source)


def dispatch(env, inputs, directory, args, get=github):
    """Keep the entire final round trip and validation inside the five-second budget."""
    from scripts.preflight_release import scheduled_check
    sha, machine = env['GITHUB_SHA'], env['MACHINE']
    deploy = ['flyctl', 'deploy', '--image', f'registry.fly.io/con9sole-bartender:git-{sha}',
              '--ha=false', '--update-only', '--only-machines', machine, '--strategy', 'rolling']
    require(env['REQUEST'] == 'emergency' and env['RESIDENT_ROUTE'] == 'image'
            and args[1:] == deploy and re.fullmatch('[a-f0-9]{64}', args[0]), 'invalid emergency cutover')
    digest = args[0]
    scheduled = scheduled_check((Path(env['RUNNER_TEMP']) / 'plan-preflight.log').read_text(), digest)
    command = prepare('cutover', env, inputs, directory, get)
    expected = ':'.join((sha, machine, env['GITHUB_RUN_ID'] + '.1', digest, scheduled))
    ssh = ['flyctl', 'ssh', 'console', '--app', 'con9sole-bartender', '--machine', machine,
           '-C', f'{command} --require-idle --match-plans {digest}']
    started = time.monotonic_ns()
    try:
        reply = subprocess.run(ssh, capture_output=True, check=True, timeout=5)
    except subprocess.SubprocessError:
        raise ValueError('Release held: final emergency inspection failed') from None
    warning = 'WARNING: approved emergency release with persisted active voice. Review shutdown/ready evidence.'
    receipt = 'emergency_checked=' + expected
    output = reply.stdout.replace(b'\r\n', b'\n')
    signed_off = (receipt + '\n').encode('ascii')
    occupied = output == (warning + '\n').encode('ascii') + signed_off
    require(occupied or (scheduled == 'none' and output == signed_off),
            'invalid emergency inspection receipt')
    if occupied:
        print(warning, flush=True)
    require(0 <= time.monotonic_ns() - started < 5_000_000_000, 'emergency inspection expired')
    with open(env['GITHUB_STEP_SUMMARY'], 'a') as out:
        print(f'- Cutover requested {datetime.now(timezone.utc).isoformat()} for {sha}', file=out)
    require(0 <= time.monotonic_ns() - started < 5_000_000_000, 'emergency inspection expired')
    os.execvp(deploy[0], deploy)


if __name__ == '__main__':
    try:
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
        directory = Path(__file__).resolve().parent
        if sys.argv[1] == 'cutover':
            dispatch(os.environ, event.get('inputs', {}), directory, sys.argv[2:])
        else:
            print(prepare(sys.argv[1], os.environ, event.get('inputs', {}), directory))
    except (OSError, ValueError, LookupError, TypeError) as exc:
        raise SystemExit(str(exc) if str(exc).startswith('Release held:') else
                         'Release held: request or GitHub evidence unavailable') from None
