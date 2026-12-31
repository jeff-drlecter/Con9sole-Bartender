"""Minimal projection of public GitHub responses, exclusively for isolated replay."""
from copy import deepcopy

from .publisher import BASE, audit

RUN_PATH = 'actions/runs/52839947607'
JOB_PATH = 'actions/jobs/163570759100'
DEPLOY_PATH = 'deployments/8969558474'
STATUS_PATH = DEPLOY_PATH + '/statuses'
RELEASE = '151805a516c223358eb7eaabcbd97c17d5cebc4c'
ACCOUNT = dict(id=232558228, login='jeff-drlecter')
REPOSITORY = dict(id=1057886080, full_name='jeff-drlecter/Con9sole-Bartender',
                  owner=dict(id=232558228))
RECORDS = {
    RUN_PATH: dict(id=52839947607, run_attempt=1, workflow_id=195784690,
                   path='.github/workflows/fly-deploy.yml', event='push', head_branch='main',
                   head_sha=RELEASE, conclusion='success', actor=ACCOUNT,
                   triggering_actor=ACCOUNT.copy(), repository=REPOSITORY,
                   head_repository=deepcopy(REPOSITORY)),
    'commits/' + RELEASE: dict(sha=RELEASE, commit=dict(verification=dict(verified=True, reason='valid'))),
    JOB_PATH: dict(id=163570759100, run_id=52839947607, run_attempt=1, head_sha=RELEASE,
                   name='deploy', conclusion='success'),
    DEPLOY_PATH: dict(id=8969558474, environment='production', task='deploy', ref='main', sha=RELEASE,
                      creator=dict(id=232558228), performed_via_github_app=dict(id=15368)),
    STATUS_PATH: [dict(state='success', environment='production', creator=dict(id=232558228),
                       log_url='https://github.com/jeff-drlecter/Con9sole-Bartender/actions/runs/52839947607/job/163570759100')],
}


def replay():
    if audit(RECORDS.get, BASE) != ('jeff-drlecter', 52839947607, RELEASE):
        raise AssertionError('publisher mismatch')
    cases = [
        (RUN_PATH, ('actor', 'id'), 1), (RUN_PATH, ('triggering_actor', 'id'), 1),
        (RUN_PATH, ('repository', 'owner', 'id'), 1), (RUN_PATH, ('head_repository', 'id'), 1),
        (RUN_PATH, ('workflow_id',), 1), (RUN_PATH, ('path',), 'other.yml'),
        (RUN_PATH, ('head_branch',), 'other'), (RUN_PATH, ('event',), 'pull_request'),
        (RUN_PATH, ('run_attempt',), 2), (RUN_PATH, ('head_sha',), '0' * 40),
        ('commits/' + RELEASE, ('commit', 'verification', 'verified'), False),
        (JOB_PATH, ('run_id',), 1), (JOB_PATH, ('conclusion',), 'failure'),
        (DEPLOY_PATH, ('creator', 'id'), 1), (DEPLOY_PATH, ('performed_via_github_app', 'id'), 1),
        (DEPLOY_PATH, ('environment',), 'staging'), (DEPLOY_PATH, ('sha',), '0' * 40),
        (STATUS_PATH, (0, 'log_url'), 'unrelated'), (STATUS_PATH, (0, 'state'), 'inactive'),
    ]
    for path, keys, wrong in cases:
        records = deepcopy(RECORDS)
        row = records[path]
        for key in keys[:-1]:
            row = row[key]
        row[keys[-1]] = wrong
        try:
            audit(records.get, BASE)
        except ValueError:
            continue
        raise AssertionError('inconsistent evidence accepted')
    return len(cases)
