"""Audit one past release from trusted public GitHub API reads. No release capability."""
from .handoff import BASE, REPO

RUN = 52839947607
JOB = 163570759100
DEPLOYMENT = 8969558474
REPOSITORY_ID = 1057886080
WORKFLOW_ID = 195784690
ACTIONS_APP = 15368
OWNER = 232558228
LOGIN = 'jeff-drlecter'
WORKFLOW = '.github/workflows/fly-deploy.yml'


def require_fields(record, **expected):
    if not isinstance(record, dict) or any(
            type(record.get(key)) is not type(value) or record[key] != value
            for key, value in expected.items()):
        raise ValueError('publisher record mismatch')


def audit(get, target):
    """get must be the trusted repo-scoped reader. Never use claims supplied by a sender."""
    if target != BASE:
        raise ValueError('evidence belongs to a different release')
    run = get(f'actions/runs/{RUN}')
    require_fields(run, id=RUN, run_attempt=1, workflow_id=WORKFLOW_ID, path=WORKFLOW,
                   event='push', head_branch='main', head_sha=BASE, conclusion='success')
    for role in ('actor', 'triggering_actor'):
        require_fields(run.get(role), id=OWNER, login=LOGIN)
    for role in ('repository', 'head_repository'):
        repo = run.get(role)
        require_fields(repo, id=REPOSITORY_ID, full_name=REPO)
        require_fields(repo.get('owner'), id=OWNER)
    commit = get(f'commits/{BASE}')
    require_fields(commit, sha=BASE)
    require_fields(commit['commit']['verification'], verified=True, reason='valid')
    job = get(f'actions/jobs/{JOB}')
    require_fields(job, id=JOB, run_id=RUN, run_attempt=1, head_sha=BASE,
                   name='deploy', conclusion='success')
    deployment = get(f'deployments/{DEPLOYMENT}')
    require_fields(deployment, id=DEPLOYMENT, environment='production', task='deploy',
                   ref='main', sha=BASE)
    require_fields(deployment.get('creator'), id=OWNER)
    require_fields(deployment.get('performed_via_github_app'), id=ACTIONS_APP)
    statuses = get(f'deployments/{DEPLOYMENT}/statuses')
    if not isinstance(statuses, list) or not statuses:
        raise ValueError('no deployment status')
    require_fields(statuses[0], state='success', environment='production',
                   log_url=f'https://github.com/{REPO}/actions/runs/{RUN}/job/{JOB}')
    require_fields(statuses[0].get('creator'), id=OWNER)
    return LOGIN, RUN, BASE
