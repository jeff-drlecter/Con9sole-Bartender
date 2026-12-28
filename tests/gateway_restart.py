"""External loopback peer and bounded supervisor. Only kills its own fixture groups."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import json
import math
import os
import signal
import socket
import sys
import tempfile
from time import monotonic

from aiohttp import web

from gateway_search_peer import Peer, require
from gateway_search_trial import memory


async def cleanup_group(pid, *, force=True):
    # The child starts a new session. Never send a signal to our own group.
    require(pid > 1 and pid != os.getpgrp(), 'invalid owner group')
    try:
        if force:
            os.killpg(pid, signal.SIGKILL)
        async with asyncio.timeout(3):
            while True:
                await asyncio.sleep(.01)
                try:
                    os.killpg(pid, 0)
                except PermissionError:
                    # A group being reaped may still exist. Never treat EPERM
                    # as evidence that it is gone; time out if it persists.
                    continue
    except ProcessLookupError:
        return


def accept_offer(folder, iid, form, payload):
    """Alternative: a single surviving sender owns the claim and a volatile reply."""
    with closing(sqlite3.connect(Path(folder) / 'synthetic.sqlite3')) as db, db:
        if not db.execute('INSERT OR IGNORE INTO attempts VALUES (?)', (iid,)).rowcount:
            return None
        require(db.execute('DELETE FROM forms WHERE form=? AND actor=?',
                           (form, '100')).rowcount == 1, 'offer without matching form')
    return iid, payload


class Watch:
    def __init__(self, folder, limited):
        self.folder, self.limited = folder, limited
        self.live = None
        self.groups = set()
        self.connections = []
        self.replies = {}
        self.pending = None
        self.seq = 0
        self.padding = []
        self.overlap = False

    async def accept(self, request):
        if self.live is not None:
            self.overlap = True
            raise web.HTTPConflict()
        peer = self.live = Peer()
        self.connections.append(peer)
        try:
            return await peer.accept(request)
        finally:
            self.live = None

    async def next_record(self, kind):
        async with asyncio.timeout(6):
            raw = await self.owner.stdout.readline()
        require(raw, 'owner closed unexpectedly')
        tag, *values = json.loads(raw)
        require(tag == kind, f'expected {kind}, got {tag}')
        if kind == 'reply':
            iid, payload = values
            self.record(iid, payload)
        return values

    def record(self, iid, payload):
        require(iid not in self.replies, 'duplicate reply observed')
        self.replies[iid] = payload

    async def send(self, iid, data):
        self.seq += 1
        actor = dict(user=dict(id='100', username='fixture', avatar=None, discriminator='0'),
                     roles=['2'], joined_at=None, flags=0)
        message = dict(id=iid, type=5 if 'components' in data else 3, application_id='99',
                       version=1, attachment_size_limit=1024, token='fixture-' + iid,
                       guild_id='1', member=actor, data=data)
        if getattr(self, 'with_lookup', False):
            actor.update(joined_at='2023-11-14T22:13:20.000000+00:00', permissions='1024')
            message.update(channel_id='72', channel=dict(id='72', type=0, name='fixture',
                                                        position=0, permission_overwrites=[]))
        await self.live.socket.send_json(dict(op=0, t='INTERACTION_CREATE', s=self.seq, d=message))

    async def open(self, iid):
        await self.send(iid, dict(component_type=2, custom_id='bartender:quick:menu_search'))
        key, payload = await self.next_record('reply')
        require(key == iid and payload['type'] == 9, 'missing form')
        form = payload['data']
        row, = form['components']
        field = row['component'] if 'component' in row else row['components'][0]
        value = dict(type=4, custom_id=field['custom_id'], value='公會')
        return dict(custom_id=form['custom_id'], components=[dict(type=1, components=[value])])

    async def result(self, iid):
        key, payload = await self.next_record('reply')
        body = payload['data']
        require(key == iid and payload['type'] == 4 and '公會' in body['content']
                and body['flags'] & 64 and not body['allowed_mentions']['parse'], 'unsafe result')
        return monotonic()

    async def start(self, port, fault):
        require(self.live is None, 'prior connection still active')
        self.owner = await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-m', 'gateway_restart_owner', str(port), fault,
            env={'PYTHONPATH': 'tests', 'DRINK_DATA_DIR': self.folder},
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, start_new_session=True)
        self.groups.add(self.owner.pid)
        require(await self.next_record('connected') == [self.owner.pid], 'wrong owner')
        if self.limited and not self.padding:
            current = memory()
            self.padding = [b'X' * 1024**2 for _ in range(max(0, math.ceil(180-current)))]
            require(memory() >= 175, 'insufficient load')
        old, new = await self.next_record('ready')
        require(old != new and all(os.getpgid(p) == self.owner.pid for p in (old, new)),
                'workers outside the test group')
        if self.limited:
            memory()
        return old, new

    async def heartbeat(self):
        peer = self.live
        async with asyncio.timeout(1):
            while peer.last_sequence != self.seq or len(peer.arrivals) < 2:
                await asyncio.sleep(.002)
        require(peer.valid, 'heartbeat protocol')

    async def restart_on_exit(self, port, owner):
        # Exactly one automatic restart per run. The test driver owns fault injection.
        require(await owner.wait() == -signal.SIGKILL, 'unexpected exit status')
        await cleanup_group(owner.pid)
        self.groups.remove(owner.pid)
        async with asyncio.timeout(2):
            while self.live is not None:
                await asyncio.sleep(.002)
        require(not await owner.stdout.read(), 'unexpected response before restart')
        if self.pending is not None:
            # Only the independent sender can finish this already claimed job.
            # The original owner is gone and no replay has yet been requested.
            self.record(*self.pending)
            self.pending = None
        await self.start(port, 'normal')

    async def exercise(self, port, fault):
        old_pid, _ = await self.start(port, fault)
        owner = self.owner
        form = await self.open('100000000000000001')
        await self.heartbeat()
        iid = '100000000000000002'
        await self.send(iid, form)
        if fault == 'accepted-no-ack':
            await self.result(iid)
        if fault == 'separate-sender':
            key, name, payload = await self.next_record('offer')
            body = payload['data']
            require(key == iid and name == form['custom_id'] and payload['type'] == 4
                    and '公會' in body['content'] and body['flags'] & 64
                    and not body['allowed_mentions']['parse'], 'invalid offer')
            self.pending = accept_offer(self.folder, iid, name, payload)
            require(self.pending is not None and iid not in self.replies, 'claim failed')
            require(accept_offer(self.folder, iid, name, payload) is None, 'duplicate offer')
        require(await self.next_record('interrupt') == [fault, iid], 'wrong crash window')
        async with asyncio.TaskGroup() as group:
            group.create_task(self.restart_on_exit(port, owner))
            # Leave a stopped child behind to exercise orphan cleanup.
            require(os.getpgid(old_pid) == owner.pid, 'wrong fixture group')
            os.kill(old_pid, signal.SIGSTOP)
            start = monotonic()
            owner.kill()
        ready = monotonic()
        require(self.owner.pid != owner.pid and len(self.connections) == 2 and not self.overlap,
                'restart overlapped or did not replace owner')
        if fault == 'separate-sender':
            require(self.replies.get(iid) == payload, 'pending job lost')
        # An explicit redelivery from the test peer, not a promise by Discord.
        await self.send(iid, form)
        if fault == 'before-claim':
            await self.result(iid)
        else:
            require(await self.next_record('suppressed') == [iid], 'unexpected resend')
        await self.send(iid, form)
        require(await self.next_record('suppressed') == [iid], 'repeat not suppressed')
        fresh = await self.open('100000000000000003')
        new_id = '100000000000000004'
        await self.send(new_id, fresh)
        finish = await self.result(new_id)
        await self.heartbeat()
        require(finish - start < 5, 'restart deadline')
        require((iid in self.replies) == (fault != 'claimed-unsent'), 'wrong recovery status')
        await self.live.socket.close()
        require(await self.owner.wait() == 0 and not await self.owner.stdout.read(), 'unexpected replay')
        require(not self.overlap and len(self.connections) == 2, 'additional connections')
        await cleanup_group(self.owner.pid, force=False)
        self.groups.remove(self.owner.pid)
        print('RESTART', fault, 'old_pid', owner.pid, 'new_pid', self.owner.pid,
              'connections 2 overlap 0 old_group_gone 1 restarts 1 duplicate 0',
              'interrupted_replies', int(iid in self.replies),
              'ready_ms %.2f fresh_result_ms %.2f' % ((ready-start)*1000, (finish-start)*1000),
              flush=True)

    async def run(self, fault):
        app = web.Application()
        app.router.add_get('/', self.accept)
        runner = web.AppRunner(app, shutdown_timeout=1, access_log=None)
        await runner.setup()
        sock = socket.socket()
        self.owner = None
        try:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            await web.SockSite(runner, sock).start()
            async with asyncio.timeout(17):
                await self.exercise(port, fault)
        finally:
            try:
                if self.owner is not None and self.owner.returncode is None:
                    self.owner.kill()
                    await self.owner.wait()
                for group in self.groups:
                    await cleanup_group(group)
            finally:
                await runner.cleanup()
                sock.close()
                self.padding.clear()


async def main(limited):
    for fault in ('before-claim', 'accepted-no-ack', 'claimed-unsent', 'separate-sender'):
        with tempfile.TemporaryDirectory() as folder:
            await Watch(folder, limited).run(fault)
    if limited:
        memory()


if __name__ == '__main__':
    asyncio.run(main(limited=sys.argv[1:] == ['--limited']))
