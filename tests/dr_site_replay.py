"""Batch transport for synthetic requests only, with no production integrations.

Client jobs can run on independent hosts. The arbiter job alone accepts or
rejects writes. Batch delivery deliberately models late, missing and repeated
requests. This is not a live cross-host network or a real controller.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory

from dr_fencing import digest, intent, require
from test_dr_fencing import HELD, Peer, approval


def boot_marker(raw):
    """Only fingerprint a complete canonical nonzero Linux boot UUID."""
    require(re.fullmatch(rb'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\n?', raw))
    value = raw.rstrip(b'\n')
    require(value != b'00000000-0000-0000-0000-000000000000')
    return hashlib.sha256(value).hexdigest()


def check_boots(values):
    require(len(values) == len(set(values)) == 4)
    invalid = {hashlib.sha256(s).hexdigest() for s in (b'', b'\n')}
    require(all(re.fullmatch('[0-9a-f]{64}', v) and v not in invalid for v in values))


def frames(site, boot):
    sender = [site, boot]
    phase = 1 if site == 'primary' else 2
    # The two sites independently calculate their expected replica contents.
    before = [] if phase == 1 else [(1, 1, 'example-a')]
    return dict(sender=sender, replica=digest(before),
                write=intent(sender, phase, phase), queued=intent(sender, phase, phase+1))


def client_frames(site):
    return frames(site, os.urandom(16).hex())


def disconnected_primary():
    """Retain only intents actually produced before losing the private link."""
    with TemporaryDirectory(prefix='fence-') as d:
        peer = Peer(Path(d), 'primary')
        try:
            result = dict(sender=peer.hello, replica=digest([]),
                          write=peer.ask(dict(epoch=1, event=1)),
                          queued=peer.ask(dict(epoch=1, event=2)))
            require(peer.process.poll() is None)
            peer.link.shutdown(socket.SHUT_RDWR)
            try:
                peer.ask(dict(epoch=1, event=3))
            except OSError:
                pass
            else:
                raise AssertionError('lost link still usable')
            require(peer.process.wait(timeout=3) == 0)
            return result
        finally:
            peer.close()


def decide(primary, standby, reboot):
    for data, site in ((primary, 'primary'), (standby, 'standby'), (reboot, 'primary')):
        # A malformed packet being rejected does not exercise a stale writer.
        require(isinstance(data, dict) and type(data.get('sender')) is list)
        sender = data['sender']
        require(len(sender) == 2 and sender[0] == site and isinstance(sender[1], str)
                and re.fullmatch('[0-9a-f]{32}', sender[1]))
        require(digest(data) == digest(frames(site, sender[1])))
    require(len({data['sender'][1] for data in (primary, standby, reboot)}) == 3)
    old, other, restarted = (s['sender'] for s in (primary, standby, reboot))
    with TemporaryDirectory(prefix='fence-') as d:
        arbiter = Peer(Path(d), 'new')
        try:
            call = arbiter.ask
            require(call(approval(arbiter.hello, old, replica=primary['replica']))['epoch'] == 1)
            require(call([old, primary['write']]) == {'result':'applied', 'event':1})
            frozen = call([None, {'action':'status'}])
            require(call(approval(frozen, other, stopped=None)) == HELD)
            require(call(approval(frozen, other, restart_blocked=None)) == HELD)
            require(call([other, standby['write']]) == HELD)
            require(call([restarted, reboot['queued']]) == HELD)
            require(call([restarted, primary['queued']]) == HELD)
            require(call([None, {'action':'status'}]) == frozen)
            require(call(approval(frozen, other, replica=standby['replica']))['epoch'] == 2)
            require(call([old, primary['queued']]) == HELD)
            require(call([restarted, reboot['queued']]) == HELD)
            require(call([restarted, primary['queued']]) == HELD)
            require(call([None, {'action':'status'}])['checkpoint'] == frozen['checkpoint'])
            require(call([other, standby['write']]) == {'result':'applied', 'event':2})
            require(call([other, standby['write']]) == {'result':'duplicate', 'event':2})
            end = call([None, {'action':'status'}])
            require(end['entries'] == end['credits'] == end['notices'] == 2)
            require(end['checkpoint'] == digest([(1,1,'example-a'),(2,1,'example-a')]))
            return {'records':2, 'simulated_notices':2, 'duplicate_effects':0,
                    'old_and_restarted_blocked':True, 'real_dispatches':0}
        finally:
            arbiter.close()


if __name__ == '__main__':
    action, = sys.argv[1:]
    if action == 'decide':
        result = decide(*(json.loads(os.environ[k]) for k in ('PRIMARY','STANDBY','REBOOT')))
    elif action == 'boot':
        print(boot_marker(Path('/proc/sys/kernel/random/boot_id').read_bytes()))
        sys.exit(0)
    elif action == 'check-boots':
        check_boots(os.environ['BOOTS'].split())
        print('distinct_linux_boots=4')
        sys.exit(0)
    elif action == 'disconnect':
        result = disconnected_primary()
    elif action == 'local':
        result = decide(client_frames('primary'),client_frames('standby'),client_frames('primary'))
    else:
        require(action in ('primary','standby'))
        result = client_frames(action)
    print(json.dumps(result, separators=(',', ':')))
