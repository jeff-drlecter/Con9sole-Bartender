"""Batch transport for synthetic requests only, with no production integrations.

Client jobs can run on independent hosts. The arbiter job alone accepts or
rejects writes. Batch delivery deliberately models late, missing and repeated
requests. This is not a live cross-host network or a real controller.
"""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from dr_fencing import digest, intent, require
from test_dr_fencing import HELD, Peer, approval


def client_frames(site):
    sender = [site, os.urandom(16).hex()]
    phase = 1 if site == 'primary' else 2
    # The two sites independently calculate their expected replica contents.
    before = [] if phase == 1 else [(1, 1, 'example-a')]
    return dict(sender=sender, replica=digest(before),
                write=intent(sender, phase, phase), queued=intent(sender, phase, phase+1))


def decide(primary, standby, reboot):
    for data, site in ((primary, 'primary'), (standby, 'standby'), (reboot, 'primary')):
        require(data['sender'][0] == site)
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
            require(call([other, standby['write']]) == HELD)
            require(call(approval(frozen, other, replica=standby['replica']))['epoch'] == 2)
            require(call([old, primary['queued']]) == HELD)
            require(call([restarted, reboot['write']]) == HELD)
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
    elif action == 'local':
        result = decide(client_frames('primary'),client_frames('standby'),client_frames('primary'))
    else:
        require(action in ('primary','standby'))
        result = client_frames(action)
    print(json.dumps(result, separators=(',', ':')))
