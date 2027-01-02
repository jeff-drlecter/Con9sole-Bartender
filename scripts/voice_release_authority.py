"""Host-only checks for a separately issued, single-use observation mandate.

Never issue a grant, read a deployment credential, or authorize a cutover here.
The issuer is independent of the checkout, observation signer and GitHub job.
"""
from dataclasses import asdict, dataclass
import json
import time

from core.voice_probe_ipc import PAIR_WINDOW
from scripts import voice_fence as lock
from scripts import voice_machine_observation as machine
from scripts import voice_observation_identity as identity
from scripts import voice_observation_readback as readback
from scripts import voice_workload as github
from scripts.voice_observation_authority import REPO, _ID, _SHA, _require, _text, _verify_signature

_PURPOSE = 'con9sole.machine-observation.approval.v1'
_API = 'https://api.github.com/repos/' + REPO


def _repo(repo):
    _require(repo['id'] == int(github._ID) and repo['full_name'] == REPO
             and repo['owner']['id'] == int(github._OWNER) and repo['private'] is False)


def _approved_range(target, running, active, commits):
    _require(type(commits) is tuple and 1 <= len(commits) <= 8)
    for sha in commits:
        _text(_SHA, sha)
    _require(len(set(commits)) == len(commits) and running not in commits
             and commits[-1] == target and active in (running, *commits[:-1]))


def _read_github(fields, commits, ci_attempt):
    """The array on a CI run can be empty. Verify the actual merged PR independently."""
    target = fields['target']
    base = commits[-2] if len(commits) > 1 else fields['running']
    pr = github._public_json(_API + '/pulls/' + str(fields['pr']))
    _require(pr['number'] == fields['pr'] and pr['merged'] is True and pr['state'] == 'closed'
             and pr['merge_commit_sha'] == target and pr['head']['sha'] == fields['head']
             and pr['base']['ref'] == 'main' and pr['base']['sha'] == base)
    ci = github._public_json(_API + '/actions/runs/' + str(fields['ci']))
    for repo in (pr['head']['repo'], pr['base']['repo'], ci['repository'], ci['head_repository']):
        _repo(repo)
    _require(ci['id'] == fields['ci'] and ci['run_attempt'] == ci_attempt
             and ci['workflow_id'] == 310528668 and ci['path'] == '.github/workflows/python-checks.yml'
             and ci['event'] == 'pull_request' and ci['head_sha'] == fields['head']
             and ci['status'] == 'completed' and ci['conclusion'] == 'success')
    links = ci['pull_requests']
    _require(type(links) is list and len(links) <= 1)
    if links:
        link = links[0]
        _require(link['number'] == fields['pr'] and link['head']['sha'] == fields['head']
                 and link['base']['ref'] == 'main' and link['base']['sha'] == base
                 and link['head']['repo']['id'] == link['base']['repo']['id'] == int(github._ID))
    # Read the mutable main tip last, after checking the immutable ancestry.
    expected = fields['running']
    for sha in commits:
        if sha == target:
            branch = github._public_json(_API + '/branches/main')
            _require(branch['name'] == 'main' and branch['protected'] is True)
            current = branch['commit']
        else:
            current = github._public_json(_API + '/git/commits/' + sha)
        _require(current['sha'] == sha and current['parents'][0]['sha'] == expected)
        expected = sha


def _material():
    root = identity._folder(False)
    # Pin comes from the separate installation boundary, never the signed document.
    return (identity._public(root.parent/'machine-approver.pub'),
            readback._read(root/'machine-approval.json', 8192),
            readback._read(root/'machine-approval.sig', 1024))


def _payload(state, grant, commits, ci_attempt):
    fields = lock.intent(state.release)
    _approved_range(fields['target'], fields['running'], fields['active'], commits)
    _require(type(ci_attempt) is int and ci_attempt > 0)
    data = dict(purpose=_PURPOSE, grant=asdict(grant), release=fields,
                policy=machine._policy(), premerge=state.premerge, prerelease=state.prerelease,
                commits=commits, ci_attempt=ci_attempt)
    return json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


@dataclass(frozen=True)
class Mandate:
    grant: lock.Grant
    commits: tuple
    ci_attempt: int
    material: tuple

    def check(self, state):
        machine.require_evidence(state)
        key, raw, _ = self.material
        _require(_material() == self.material and key != identity.installation().public_key)
        _require(self.grant.issued <= time.time() < self.grant.expires)
        _require(raw == _payload(state, self.grant, self.commits, self.ci_attempt))

    def live(self, state):
        self.check(state)
        _read_github(lock.intent(state.release), self.commits, self.ci_attempt)
        self.check(state)


def read(state):
    """Fail before requesting a claim if the protected grant or live GitHub evidence is absent."""
    machine.require_evidence(state)
    source = _material()
    key, raw, signature = source
    _require(key != identity.installation().public_key)
    _verify_signature(key, _PURPOSE, raw, signature)
    row = json.loads(raw, object_pairs_hook=readback._unique)
    grant = lock.Grant(**row['grant'])
    _text(_ID, grant.generation)
    _text(_ID, grant.approval)
    _require(type(grant.epoch) is int and grant.epoch > 0 and grant.scope == lock.scope(state.release)
             and type(grant.issued) is int and type(grant.expires) is int
             and grant.issued <= time.time() < grant.expires <= grant.issued + PAIR_WINDOW)
    _require(type(row['commits']) is list)
    mandate = Mandate(grant, tuple(row['commits']), row['ci_attempt'], source)
    mandate.live(state)
    return mandate
