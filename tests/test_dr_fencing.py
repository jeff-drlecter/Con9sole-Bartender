"""Bounded multiprocess drills against an independent synthetic committer."""
import json
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

from dr_fencing import digest, intent


HELD = {'result': 'held'}
PROGRAM = str(Path(__file__).resolve().with_name('dr_fencing.py'))


class Peer:
    """One isolated OS process and one disposable, non-listening local link."""

    def __init__(self, root, mode, checkpoint=None):
        self.link, child = socket.socketpair()
        self.link.settimeout(5)
        self.reader = self.link.makefile('rb')
        with child:
            self.process = subprocess.Popen([sys.executable, '-I', '-B', '-S', PROGRAM, mode],
                                            cwd=root, stdin=child, stdout=child, env={})
        try:
            if mode in ('new', 'recover'):
                self.send(checkpoint)
            self.hello = self.read()
        except BaseException:
            self.close()
            raise

    def send(self, body):
        self.link.sendall(json.dumps(body).encode() + b'\n')

    def read(self):
        line = self.reader.readline(8192)
        if not line:
            raise ConnectionError('closed test link')
        return json.loads(line)

    def ask(self, body):
        self.send(body)
        return self.read()

    def close(self):
        self.reader.close()
        self.link.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)

    def crash(self):
        self.process.kill()
        self.process.wait(timeout=3)
        self.close()


def approval(previous, target, **changes):
    packet = dict(action='grant', expected=previous, target=target,
                  replica=previous['checkpoint'], stopped=True, restart_blocked=True, healthy=True)
    packet.update(changes)
    return [None, packet]


class FenceDrill(unittest.TestCase):
    def open_peer(self, mode, checkpoint=None):
        root = self.root
        if mode in ('primary', 'standby'):
            root = self.root / mode
            root.mkdir(mode=0o700, exist_ok=True)
        peer = Peer(root, mode, checkpoint)
        self.addCleanup(peer.close)
        return peer

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='fence-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.authority = self.open_peer('new')
        self.a = self.open_peer('primary')
        self.b = self.open_peer('standby')
        self.assertEqual(len({p.process.pid for p in (self.a,self.b,self.authority)}),3)
        self.first = self.authority.ask(approval(self.authority.hello, self.a.hello))
        self.assertEqual(self.first['epoch'],1)

    def view(self):
        return self.authority.ask([None, {'action':'status'}])

    def commit(self, node, epoch, event, **kw):
        packet = node.ask(dict(epoch=epoch, event=event, **kw))
        return self.authority.ask([node.hello,packet])['result']

    def counts(self,n):
        observed = self.view()
        self.assertEqual((observed['entries'],observed['notices'],observed['credits']),(n,n,n))
        self.assertEqual(observed['checkpoint'],digest([(i,1,'example-a') for i in range(1,n+1)]))

    def test_partition_delayed_write_old_boot_and_failback(self):
        self.assertEqual(self.commit(self.a,1,1),'applied')
        late = self.a.ask(dict(epoch=1,event=2))
        self.a.link.shutdown(socket.SHUT_RDWR)
        with self.assertRaises(OSError):
            self.a.ask(dict(epoch=1,event=3))
        self.a.close()
        prior = self.view()
        for key in ('stopped','restart_blocked','healthy'):
            for value in (False,None,1):
                self.assertEqual(self.authority.ask(approval(prior,self.b.hello,**{key:value})),HELD)
        self.assertEqual(self.commit(self.b,2,2),'held')
        self.assertEqual(self.view(),prior)
        # Supervisor supplies independent synthetic stop and restart-block evidence.
        next_owner = self.authority.ask(approval(prior,self.b.hello))
        self.assertEqual(next_owner['epoch'],2)
        self.assertEqual(self.authority.ask([self.a.hello,late]),HELD)
        self.assertEqual(self.commit(self.b,2,2),'applied')
        reboot = self.open_peer('primary')
        self.assertEqual(self.authority.ask([reboot.hello,late]),HELD)
        self.assertEqual(self.commit(reboot,2,3),'held')
        self.assertEqual(self.authority.ask(approval(self.view(),self.a.hello)),HELD)
        self.assertEqual(self.authority.ask(approval(self.view(),reboot.hello))['epoch'],3)
        self.assertEqual(self.commit(self.b,2,3),'held')
        self.assertEqual(self.commit(reboot,3,2),'duplicate')
        self.assertEqual(self.commit(reboot,3,3),'applied')
        self.counts(3)

    def test_lost_ack_and_restart(self):
        packet = self.a.ask(dict(epoch=1,event=1))
        self.authority.send([self.a.hello,packet])
        # A reply is queued after COMMIT. Crash without consuming it.
        self.assertTrue(select.select([self.authority.link],[],[],5)[0])
        self.authority.crash()
        with self.assertRaises(OSError):
            self.authority.ask([self.a.hello,packet])
        independently_matched = dict(self.first, entries=1,notices=1,credits=1,
                                     checkpoint=digest([(1,1,'example-a')]))
        self.assertEqual(self.open_peer('recover',self.first).hello,HELD)
        self.authority = self.open_peer('recover',independently_matched)
        paused = self.authority.hello
        self.assertIsNone(paused['site'])
        self.assertEqual(self.commit(self.a,1,1),'held')
        self.assertEqual(self.commit(self.b,paused['epoch'],2),'held')
        self.assertEqual(self.authority.ask(approval(self.first,self.b.hello)),HELD)
        self.assertEqual(self.authority.ask(approval(paused,self.b.hello))['epoch'],3)
        self.assertEqual(self.commit(self.b,3,1),'duplicate')
        self.assertEqual(self.commit(self.b,3,1,amount=2),'held')
        self.assertEqual(self.commit(self.b,3,1,recipient='example-b'),'held')
        self.counts(1)

    def test_stale_handoff_and_two_claimants(self):
        self.assertEqual(self.commit(self.a,1,1),'applied')
        self.assertEqual(self.authority.ask(approval(self.first,self.b.hello)),HELD)
        before = self.view()
        mismatch = digest([(1,1,'example-b')])
        self.assertEqual(self.authority.ask(approval(before,self.b.hello,replica=mismatch)),HELD)
        second = self.open_peer('standby')
        for node in (self.b,second):
            self.authority.send(approval(before,node.hello))
        replies = [self.authority.read(),self.authority.read()]
        self.assertEqual([r.get('epoch') for r in replies],[2,None])
        self.assertEqual(self.commit(second,2,2),'held')
        self.assertEqual(self.commit(self.b,2,2),'applied')
        self.counts(2)

    def test_atomic_abort_and_separation(self):
        self.assertEqual(self.authority.ask([self.a.hello,approval(self.first,self.b.hello)[1]]),HELD)
        packet = intent(self.a.hello,1,1)
        self.assertEqual(self.authority.ask([self.b.hello,packet]),HELD)
        self.assertEqual(self.authority.ask([self.a.hello,dict(packet,abort_fixture=True)]),HELD)
        self.counts(0)
        self.assertEqual(self.commit(self.a,1,1),'applied')
        self.counts(1)

    def test_transfer_linearizes_against_a_late_commit(self):
        # The last primary write and the handoff compete against the same view.
        # If the write wins, the previous handoff approval must expire.
        old_write = self.a.ask(dict(epoch=1,event=1))
        stale_grant = approval(self.first,self.b.hello)
        self.authority.send([self.a.hello,old_write])
        self.authority.send(stale_grant)
        self.assertEqual(self.authority.read()['result'],'applied')
        self.assertEqual(self.authority.read(),HELD)
        # Opposite arrival order. Old primary is still alive, so the commit
        # barrier itself must reject queued writes independent of process exit.
        self.authority.send(approval(self.view(),self.b.hello))
        self.authority.send([self.a.hello,self.a.ask(dict(epoch=1,event=2))])
        self.assertEqual(self.authority.read()['epoch'],2)
        self.assertEqual(self.authority.read(),HELD)
        self.counts(1)
        for event in range(2,102):
            for node, epoch in ((self.a,1),(self.b,2)):
                node.send(dict(epoch=epoch, event=event))
            contenders = (self.a,self.b) if event%2 else (self.b,self.a)
            for node in contenders:
                self.authority.send([node.hello,node.read()])
            for node in contenders:
                self.assertEqual(self.authority.read()['result'],
                                 'held' if node is self.a else 'applied')
        self.counts(101)

    def test_old_primary_reboots_before_switch(self):
        self.a.crash()
        reboot=self.open_peer('primary')
        self.assertNotEqual(reboot.hello,self.a.hello)
        self.assertEqual(self.commit(reboot,1,1),'held')
        self.assertEqual(self.authority.ask([reboot.hello,intent(self.a.hello,1,1)]),HELD)
        self.counts(0)

    def test_resume_after_aborted_switch_discards_old_observation(self):
        self.assertEqual(self.commit(self.a,1,1),'applied')
        old = self.view()
        self.assertEqual(self.authority.ask(approval(old,self.b.hello,stopped=None)),HELD)
        self.assertEqual(self.commit(self.a,1,2),'applied')
        self.assertEqual(self.authority.ask(approval(old,self.b.hello)),HELD)
        self.assertEqual(self.authority.ask(approval(self.view(),self.b.hello))['epoch'],2)
        self.assertEqual(self.commit(self.a,1,3),'held')
        self.assertEqual(self.commit(self.b,2,3),'applied')
        self.counts(3)

    def test_conflicting_or_invalid_duplicate_does_not_change_state(self):
        self.assertEqual(self.commit(self.a,1,1),'applied')
        for field, value in [('event',True),('event',0),('amount',-1),
                             ('recipient','other'),('epoch',True)]:
            args = {'epoch':1,'event':1,field:value}
            self.assertEqual(self.commit(self.a,**args),'held')
        self.assertEqual(self.commit(self.a,1,1),'duplicate')
        self.counts(1)

    def test_stopped_mid_transaction(self):
        self.assertEqual(self.commit(self.a,1,1),'applied')
        committed = self.view()
        pending = dict(intent(self.a.hello,1,2),crash_fixture=True)
        self.authority.send([self.a.hello,pending])
        with self.assertRaises(ConnectionError):
            self.authority.read()
        self.assertEqual(self.authority.process.wait(timeout=3),74)
        self.authority = self.open_peer('recover',committed)
        self.counts(1)
        self.assertIsNone(self.view()['site'])
        self.assertEqual(self.commit(self.a,1,2),'held')
        self.assertEqual(self.authority.ask(approval(self.view(),self.b.hello))['epoch'],3)
        self.assertEqual(self.commit(self.b,3,2),'applied')
        self.counts(2)

    def test_second_arbiter_same_directory_does_not_reset_owner(self):
        self.assertEqual(self.open_peer('recover',self.first).hello,HELD)
        self.assertEqual(self.open_peer('new').hello,HELD)
        self.assertEqual(self.view(),self.first)
        self.assertEqual(self.commit(self.a,1,1),'applied')
        self.counts(1)

    def test_missing_corrupt_or_rolled_back_authority(self):
        file = self.root/'arbiter.sqlite'
        old = self.root/'stale'
        shutil.copyfile(file,old)
        self.assertEqual(self.commit(self.a,1,1),'applied')
        latest = self.view()
        self.authority.crash()
        file.rename(self.root/'saved')
        self.assertEqual(self.open_peer('recover',latest).hello,HELD)
        self.assertFalse(file.exists())
        file.write_bytes(b'not a database')
        self.assertEqual(self.open_peer('recover',latest).hello,HELD)
        old.replace(file)
        self.assertEqual(self.open_peer('recover',latest).hello,HELD)


class RelayEvidence(unittest.TestCase):
    def test_relay_destination_must_be_public(self):
        from dr_partition import public_endpoint, Held
        for invalid in ([], ['127.0.0.1'], ['10.0.0.1', '224.0.0.1'], ['192.0.2.1']):
            with self.assertRaises(Held):
                public_endpoint(invalid)
        self.assertEqual(public_endpoint(['127.0.0.1', '1.1.1.1']), ('1.1.1.1', 443))

    def test_synthetic_fly_start_paths_and_reconnect(self):
        from dr_partition import seed, transfer, late
        from dr_fencing import start
        from contextlib import closing
        with tempfile.TemporaryDirectory() as tmp:
            db, _ = start(Path(tmp).resolve() / 'lab.sqlite', True, None)
            with closing(db):
                seed(db)
                transfer(db)
                late(db)

    def test_relay_rejects_wrong_attempt_revision_or_incomplete_step(self):
        from dr_partition import Held, step_visible
        step = dict(name='Cut data link', status='completed', conclusion='success')
        peer = dict(run_id=9, run_attempt=2, name='loss-a', head_sha='candidate', steps=[step])

        def visible(*jobs):
            return step_visible(dict(jobs=jobs), 9, 2, 'candidate', 'loss-a', 'Cut data link')

        self.assertTrue(visible(peer))
        for jobs in ([], [dict(peer, name='wrong')], [dict(peer, steps=[])],
                     [dict(peer, steps=[dict(step, conclusion='failure')])],
                     [dict(peer, steps=[dict(step, status='in_progress')])]):
            self.assertFalse(visible(*jobs))
        for jobs in ([peer, peer], [dict(peer, run_id=8)], [dict(peer, run_attempt=1)],
                     [dict(peer, head_sha='previous')], [dict(peer, steps=[step, step])]):
            with self.assertRaises(Held):
                visible(*jobs)


class BatchEvidence(unittest.TestCase):
    def test_boot_evidence_must_be_complete_and_distinct(self):
        from dr_site_replay import boot_marker, check_boots
        from dr_fencing import Held
        import hashlib

        raw = b'12345678-1234-4123-b123-123456789ab'
        boots = [boot_marker(raw + digit) for digit in (b'1', b'2', b'3', b'4')]
        check_boots(boots)
        self.assertEqual(boot_marker(raw + b'1\n'), boots[0])
        for invalid in (b'', b'\n', raw, raw + b'z', raw + b'1\n\n', raw + b'1 extra',
                        b'00000000-0000-0000-0000-000000000000\n'):
            with self.assertRaises(Held):
                boot_marker(invalid)
        for invalid in ([], [boots[0]], ['bad'], [''], boots,
                        [hashlib.sha256(b'').hexdigest()], [hashlib.sha256(b'\n').hexdigest()]):
            with self.assertRaises(Held):
                check_boots(boots[:3] + invalid)

    def test_lost_primary_link_and_new_identity(self):
        from dr_site_replay import client_frames, decide, disconnected_primary
        old = disconnected_primary()
        outcome = decide(old, client_frames('standby'), client_frames('primary'))
        self.assertTrue(outcome['old_and_restarted_blocked'])
        self.assertEqual(outcome['duplicate_effects'], 0)

    def test_valid_and_invalid_frames(self):
        from dr_fencing import Held
        from dr_site_replay import client_frames, decide
        from copy import deepcopy

        frames = [client_frames(site) for site in ('primary','standby','primary')]
        self.assertEqual(decide(*frames), dict(records=2, simulated_notices=2, duplicate_effects=0,
                                              old_and_restarted_blocked=True, real_dispatches=0))
        for index in range(3):
            for action in ('write', 'queued'):
                source = frames[index][action]
                for invalid in ({}, dict(source, sender=frames[(index+1)%3]['sender']),
                                dict(source, epoch=9), dict(source, epoch=True),
                                dict(source, change=[9,1,'example-a']),
                                dict(source, change=[source['change'][0],2,'example-a']),
                                dict(source, change=[source['change'][0],1,'example-b']),
                                dict(source, abort_fixture=True)):
                    with self.subTest(site=index, action=action, invalid=invalid):
                        altered = deepcopy(frames)
                        altered[index][action] = invalid
                        with self.assertRaises(Held):
                            decide(*altered)
        with self.assertRaises(Held):
            decide(frames[0],frames[1],frames[0])


if __name__ == '__main__':
    unittest.main()
