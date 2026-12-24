"""Test-only inter-job signalling over the public GitHub Actions status API.

Never use a job step, a timer, or these synthetic stop flags as a real fence.
Only our data socket is isolated. The runner's own control link stays up.
"""
from contextlib import closing
import errno
from http.client import HTTPSConnection
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import sys
import time

from dr_fencing import Held, apply, digest, intent, require, start, state

HOST = 'api.github.com'
REPO = 'jeff-drlecter/Con9sole-Bartender'
CLIENTS = ('loss-a', 'loss-b')
OLD = ['primary', 'a' * 32]
NEW = ['standby', 'b' * 32]


def handoff(db, expected, proof, now):
    """Synthetic control-plane evidence only. No Fly integration or start calls."""
    for key in ('machine', 'revision', 'generation'):
        require(type(proof[key]) is type(expected[key]) and proof[key] == expected[key])
    require(proof['state'] == 'stopped' and proof['restart'] == 'no')
    require(all(proof[k] is True for k in ('start_blocked', 'deploy_blocked', 'external_fence')))
    require(type(proof['checked']) is int and type(proof['valid_until']) is int)
    require(proof['checked'] <= now < proof['valid_until'] <= proof['checked'] + 5)
    return apply(db, None, dict(action='grant', target=NEW, expected=expected['status'],
                               replica=proof['replica'], stopped=True,
                               restart_blocked=True, healthy=proof['healthy']))


def seed(db):
    before = state(db)
    require(before['entries'] == before['epoch'] == 0)
    apply(db, None, dict(action='grant', target=OLD, expected=before, replica=before['checkpoint'],
                         stopped=True, restart_blocked=True, healthy=True))
    require(apply(db, OLD, intent(OLD, 1, 1))['result'] == 'applied')


def refuse(db, sender, packet):
    try:
        apply(db, sender, packet)
    except Held:
        return
    raise AssertionError('unexpected permission')


def transfer(db):
    original = state(db)
    require(original['site'] == 'primary' and original['epoch'] == 1 and original['entries'] == 1)
    expected = dict(machine='fixture', revision='v1', generation=1, status=original)
    proof = dict(machine='fixture', revision='v1', generation=1, state='stopped', restart='no',
                 start_blocked=True, deploy_blocked=True, external_fence=True,
                 checked=100, valid_until=105, healthy=True,
                 replica=digest([(1, 1, 'example-a')]))
    cases = [dict(state='started', restart='on-failure'), dict(state='started'),
             dict(state='unknown'), dict(restart='on-failure'), dict(restart='always'),
             dict(start_blocked=False), dict(deploy_blocked=False), dict(external_fence=False),
             dict(machine='other'), dict(revision='v2'), dict(generation=2),
             dict(checked=102), dict(checked=96, valid_until=101), dict(valid_until=106),
             dict(healthy=False), dict(healthy=1), dict(replica='stale'),
             dict(replica=digest([(1, 1, 'example-b')]))]
    invalid = [dict(proof, **changes) for changes in cases]
    invalid.extend({k: v for k, v in proof.items() if k != field} for field in proof)
    for sample in invalid:
        try:
            handoff(db, expected, sample, 101)
        except (Held, KeyError):
            pass
        else:
            raise AssertionError('invalid fence accepted')
        refuse(db, NEW, intent(NEW, 2, 2))
        require(state(db) == original)
    # Only a separate, positive simulated operator proof permits a handoff.
    require(handoff(db, expected, proof, 101)['epoch'] == 2)
    require(apply(db, NEW, intent(NEW, 2, 2))['result'] == 'applied')
    print(f'synthetic_denials={len(invalid)} standby_effects_while_held=0 approved_fixture_event=2')


def late(db):
    before = state(db)
    require(before['epoch'] == 2 and before['site'] == 'standby')
    require(before['checkpoint'] == digest([(1, 1, 'example-a'), (2, 1, 'example-a')]))
    reboot = ['primary', 'c' * 32]
    refuse(db, OLD, intent(OLD, 1, 3))
    refuse(db, reboot, intent(OLD, 1, 3))
    refuse(db, reboot, intent(reboot, 2, 3))
    require(apply(db, NEW, intent(NEW, 2, 2))['result'] == 'duplicate')
    require(state(db) == before and before['entries'] == before['notices'] == 2)
    print('late_old=held restarted_old=held duplicate_effects=0 records=2 real_dispatches=0')


def step_visible(data, run, attempt, sha, name, step):
    jobs = [j for j in data['jobs'] if j['name'] == name]
    if not jobs:
        return False
    require(len(jobs) == 1)
    job = jobs[0]
    require(job['run_id'] == run and job['run_attempt'] == attempt and job['head_sha'] == sha)
    matches = [s for s in job.get('steps', []) if s['name'] == step]
    require(len(matches) <= 1)
    return bool(matches and matches[0]['status'] == 'completed' and matches[0]['conclusion'] == 'success')


def checked_peer(address):
    ip = ipaddress.ip_address(address)
    require(not (ip.is_unspecified or ip.is_loopback or ip.is_link_local or
                 ip.is_reserved or ip.is_multicast or getattr(ip, 'ipv4_mapped', None)))
    return str(ip)


def isolate(sock):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'lo\0')
    require(sock.getsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, 16).rstrip(b'\0') == b'lo')


class Relay:
    def __init__(self):
        require(os.environ['GITHUB_REPOSITORY'] == REPO and sys.platform == 'linux')
        self.run = int(os.environ['GITHUB_RUN_ID'])
        self.attempt = int(os.environ['GITHUB_RUN_ATTEMPT'])
        self.sha = os.environ['HEAD_SHA']
        require(re.fullmatch('[a-f0-9]{40}', self.sha))
        self.path = f'/repos/{REPO}/actions/runs/{self.run}/attempts/{self.attempt}/jobs'
        self.address = None

    def read(self, cut=False):
        # HTTPS, fixed public path, no auth headers, no redirects.
        # Control-plane reads use normal DNS rotation. Only the loss client
        # pins the peer from its successful TLS handshake for one recovery.
        with closing(HTTPSConnection(HOST, timeout=6)) as conn:
            if self.address is None:
                conn.connect()
            else:
                with socket.create_connection((checked_peer(self.address), 443), timeout=6) as sock:
                    conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=HOST)
                conn.auto_open = False
            remote = checked_peer(conn.sock.getpeername()[0])
            if self.address is not None:
                require(self.address == remote)
                print('recovered_same_tls_peer', flush=True)
            if cut:
                self.address = remote
            headers = {'User-Agent': 'Con9sole-DR-lab', 'Cache-Control': 'no-cache'}
            conn.request('GET', self.path, headers=headers)
            with conn.getresponse() as response:
                require(response.status == 200)
                data = json.loads(response.read(512000))
            if cut:
                # Interrupt the very same established TLS session. Do not reconnect.
                require(conn.sock is not None)
                conn.auto_open = False
                conn.sock.settimeout(3)
                isolate(conn.sock)
                try:
                    conn.request('GET', self.path, headers=headers)
                    with conn.getresponse() as reply:
                        raise AssertionError(f'isolated session replied: {reply.status}')
                except OSError as exc:
                    require(isinstance(exc, TimeoutError) or exc.errno in
                            (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT))
                    print('established_tls_interrupted', type(exc).__name__, flush=True)
            return data

    def interrupted(self):
        # The kernel confines this one data socket to loopback. No host changes.
        family = socket.AF_INET6 if ':' in self.address else socket.AF_INET
        with socket.socket(family) as sock:
            sock.settimeout(2)
            isolate(sock)
            try:
                code = sock.connect_ex((self.address, 443))
            except TimeoutError:
                code = errno.ETIMEDOUT
            require(code in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT, errno.EAGAIN))
            print(f'test_link_unreachable={code}', flush=True)

    def wait(self, peers, step, attempts=13):
        for index in range(attempts):
            data = self.read()
            if all(step_visible(data, self.run, self.attempt, self.sha, name, step) for name in peers):
                print('received', step, len(peers), flush=True)
                return
            if index+1 < attempts:
                time.sleep(4)
        raise RuntimeError('peer evidence unavailable')

    def require_outage(self):
        data = self.read()
        for name in CLIENTS:
            require(step_visible(data, self.run, self.attempt, self.sha, name, 'Cut data link'))
            job, = [j for j in data['jobs'] if j['name'] == name]
            step, = [s for s in job['steps'] if s['name'] == 'Stay disconnected']
            require(step['status'] == 'in_progress')
        print('both_clients_in_outage_phase', flush=True)


def main(mode):
    channel = Relay()
    root = Path(os.environ['RUNNER_TEMP']).resolve()
    path = root / 'synthetic-dr.sqlite'
    if mode == 'seed':
        db, _ = start(path, True, None)
        with closing(db):
            seed(db)
    elif mode == 'cut':
        channel.wait(['witness'], 'Seed ledger')
        require(step_visible(channel.read(cut=True), channel.run, channel.attempt,
                             channel.sha, 'witness', 'Seed ledger'))
        channel.interrupted()
        # Hold the destination fixed across the outage and subsequent recovery.
        (root/'lab-address').write_text(channel.address)
    elif mode in ('down', 'restore'):
        address = (root/'lab-address').read_text()
        channel.address = checked_peer(address)
        if mode == 'down':
            for _ in range(8):
                channel.interrupted()
                time.sleep(4)
            channel.interrupted()
        else:
            channel.wait(['witness'], 'Commit while disconnected', attempts=4)
    elif mode in ('transfer', 'late'):
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db:
            if mode == 'transfer':
                channel.wait(CLIENTS, 'Cut data link')
                channel.require_outage()
                transfer(db)
                channel.require_outage()
            else:
                channel.wait(CLIENTS, 'Receive committed result', attempts=22)
                late(db)
    else:
        raise ValueError(mode)


if __name__ == '__main__':
    main(sys.argv[1])
