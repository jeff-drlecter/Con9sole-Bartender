"""Shared 429 gate, simulated 12-hour outage and paced backlog on loopback only."""
import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from functools import partial
import math
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from aiohttp import web
import discord

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import discord_proof as proof
from effects import GUILD
from limits import inspect, require
from queue_faults import Queue, DUE, CHANNEL, ROUTE, body, claim, states
from restore import existing

HOUR = 3600
OFFLINE = 12 * HOUR
TTL = 8 * HOUR
FIRST = 388
LIMITED = {FIRST, 650}
AMBIGUOUS = {550, 551}
NEW = range(1028, 1044)
PROBE = '/channels/73/messages/9000'
# Fixture pacing, not an assumed Discord quota.
GAP = 0.030


def schedule(member):
    return (0, 6*HOUR, 11*HOUR, OFFLINE, OFFLINE)[(member-4)//256]


def identity(member):
    joined = DUE - timedelta(days=1) + timedelta(seconds=schedule(member))
    return GUILD, member, joined.isoformat(timespec='microseconds'), 1000+member


def hold(path):
    # Persist before awaiting any body bytes. No owner on restart can infer
    # the missing deadline. A later valid response must not clear this hold.
    with closing(existing(path)) as db, db:
        require(db.execute('UPDATE gate SET pending=pending+1 WHERE id=1').rowcount == 1,
                'missing gate')


def pause(path, headers, data):
    """Fail closed on missing or conflicting global 429 metadata."""
    try:
        delays = [float(headers['Retry-After']), float(data['retry_after'])]
        valid = (data.get('global') is True and headers.get('X-RateLimit-Global') == 'true'
                 and headers.get('X-RateLimit-Scope') == 'global'
                 and type(data['retry_after']) in (int, float) and type(headers['Retry-After']) is str
                 and all(math.isfinite(d) and d > 0 for d in delays))
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        valid = False
    until = time.time() + max(delays) if valid else None
    with closing(existing(path)) as db, db:
        require(db.execute('''UPDATE gate SET deadline=max(deadline,?),pending=pending-1
                          WHERE id=1 AND pending>0''', (until,)).rowcount == 1, 'no hold')
    require(valid, 'invalid rate evidence, stop')


def remaining(path):
    with closing(existing(path)) as db:
        deadline, pending = db.execute('SELECT deadline,pending FROM gate WHERE id=1').fetchone()
    require(pending == 0, 'incomplete global response')
    require(deadline is not None and math.isfinite(deadline), 'unverified global state')
    return max(0, deadline - time.time())


def gate_checks(folder):
    # Separate disposable database. A shorter concurrent limit must never
    # shorten the existing wait. Invalid evidence latches the queue closed.
    path = folder / 'gate.sqlite3'
    path.touch()
    with closing(existing(path)) as db, db:
        db.execute('CREATE TABLE gate(id INTEGER PRIMARY KEY, deadline REAL, pending INTEGER)')
        db.execute('INSERT INTO gate VALUES(1,0,0)')
    headers = {'Retry-After': '1', 'X-RateLimit-Global': 'true', 'X-RateLimit-Scope': 'global'}
    valid = {'global': True, 'retry_after': 1.25}
    with patch.object(time, 'time', return_value=500):
        hold(path)
        hold(path)
        pause(path, headers, valid)
        try:
            remaining(path)
        except RuntimeError:
            pass
        else:
            raise AssertionError('overlapping hold lost')
        pause(path, headers, dict(valid, retry_after=0.5))
        require(remaining(path) == 1.25, 'shortened fractional window')
    cases = [({}, valid), (headers, {}), (headers, dict(valid, retry_after=-1)),
             (headers, dict(valid, retry_after=math.nan)), (headers, dict(valid, retry_after=True)),
             (headers, {'global': False, 'retry_after': 1})]
    for h, data in cases:
        with closing(existing(path)) as db, db:
            db.execute('UPDATE gate SET deadline=0')
        try:
            hold(path)
            pause(path, h, data)
        except RuntimeError:
            pass
        else:
            raise AssertionError('bad rate evidence accepted')
        hold(path)
        pause(path, headers, valid)
        try:
            remaining(path)
        except RuntimeError:
            continue
        raise AssertionError('unverified gate reopened')
    print('BACKLOG gate_overlap 1 invalid_closed', len(cases), flush=True)


class Backlog(Queue):
    def __init__(self, folder, base, offline):
        super().__init__(folder, base, offline)
        self.path = self.q.STATS_DB
        self.base = base
        self.protect = True
        self.lock = asyncio.Lock()
        self.next_post = 0
        self.observed = asyncio.Event()
        self.reading = 0
        self.parsed = asyncio.Event()
        self.parsed.set()
        self.skipped = Counter()
        self.client.http.http_trace.on_request_start.append(self.admit)
        self.client.http.http_trace.on_request_end.append(self.response)
        with closing(existing(self.path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS gate(id INTEGER PRIMARY KEY, deadline REAL, pending INTEGER)')
            db.execute('INSERT OR IGNORE INTO gate VALUES(1,0,0)')

    def enqueue(self, members):
        with closing(existing(self.path)) as db, db:
            db.executemany("""INSERT INTO welcome_reminder VALUES (?,?,?,?,'waiting')
                ON CONFLICT(guild,member,joined) DO NOTHING""", map(identity, members))

    async def wait_open(self):
        while True:
            await self.parsed.wait()
            if self.reading:
                continue
            delay = remaining(self.path)
            if not delay:
                return
            await asyncio.sleep(delay)

    async def admit(self, session, ctx, params):
        async with self.lock:
            await asyncio.sleep(max(0, self.next_post - time.monotonic()))
            await self.wait_open()
            self.next_post = time.monotonic() + GAP

    async def response(self, session, ctx, params):
        if params.response.status == 429:
            self.parsed.clear()
            self.reading += 1
            hold(self.path)
            try:
                try:
                    data = await params.response.json()
                except (ValueError, TimeoutError, aiohttp.ClientError):
                    data = {}
                pause(self.path, params.response.headers, data)
                self.observed.set()
            finally:
                self.reading -= 1
                if not self.reading:
                    self.parsed.set()

    async def prepare(self, bot, member, joined, message):
        # Production _deliver checks eligibility again after selection. All
        # roles, dates and original-card permissions here are synthetic.
        if identity(member) != (GUILD, member, self.q._key(joined), message):
            return None
        if self.now - schedule(member) >= TTL:
            self.skipped['expired'] += 1
            return None
        if member in self.ineligible:
            self.skipped['revoked'] += 1
            return None
        target = SimpleNamespace(guild=self.channel.guild, id=CHANNEL, send=partial(self.send, member))
        return target, body(member), None

    async def pump(self, width=4, stop_after=None):
        dispatched = 0

        async def worker():
            nonlocal dispatched
            while True:
                await self.wait_open()
                # One owner, bounded worker count. No transaction across await.
                if stop_after is not None and dispatched >= stop_after:
                    return
                row = claim(self.q, self.now)
                if row is None:
                    return
                dispatched += 1
                try:
                    await self.worker._deliver(row, datetime.fromisoformat(row.joined))
                finally:
                    self.q._transition(row, 'checking', 'skipped')

        await asyncio.gather(*(worker() for _ in range(width)))
        if self.errors:
            raise self.errors[0]

    async def outage(self):
        # A real refused handshake opens an outage. Simulated connectivity
        # stays down until the supervisor starts a listener and signals resume.
        await self.pump(1)
        require(self.refusals == {4: 1} and not self.headers.total(), 'unexpected wire traffic')
        for i in range(4):
            start = 4 + 256*i
            self.now = schedule(start)
            self.enqueue(range(start, start+256))
            self.enqueue(reversed(range(start, start+256)))
        require(Counter(states(self.path).values()) == {'waiting': 1023, 'needs_review': 1},
                'offline entries lost')
        print('BACKLOG offline_seconds', self.now, 'unique 1024 duplicate_inputs 1024 posts 0', flush=True)

    async def interrupt(self):
        # Persist expiry before touching the wire. The first live send gets
        # a global 429. Stop while the SDK is actually in its retry_after wait.
        task = asyncio.create_task(self.pump(1))
        await asyncio.wait_for(self.observed.wait(), 8)
        while self.client.http._global_over.is_set():
            require(not task.done() and remaining(self.path) > 0, 'SDK did not pause')
            await asyncio.sleep(0.001)
        require(states(self.path)[FIRST] == 'reserved', 'not in flight')
        require(self.skipped == {'expired': 256, 'revoked': 128}, 'eligibility mismatch')
        print('BACKLOG global_429_sdk_paused 1 persisted 1 expired', self.skipped['expired'],
              'revoked', self.skipped['revoked'], flush=True)
        os._exit(86)

    async def recover(self):
        require(remaining(self.path) > 0, 'restart must overlap global cooldown')
        # Previous owner has exited. Never infer non-delivery from a stale reservation.
        with closing(existing(self.path)) as db, db:
            changed = db.execute("""UPDATE welcome_reminder SET state='needs_review'
                                  WHERE guild=? AND state='reserved'""", (GUILD,)).rowcount
            require(changed == 1, 'expected exactly one interrupted send')
        self.enqueue(range(4, 1028))
        began = time.monotonic()

        async def other_route():
            # A different synthetic route shares the same persisted admission gate.
            await self.wait_open()
            async with aiohttp.ClientSession(trust_env=False) as session:
                async with session.get(self.base + PROBE, allow_redirects=False) as response:
                    require(response.status == 200, 'cross-route cooldown')

        await asyncio.gather(self.pump(stop_after=128), other_route())
        require(sum(self.headers.values()) == 128, 'unexpected first batch')
        self.enqueue(NEW)
        self.enqueue(NEW)
        await self.pump()
        before = states(self.path)
        self.enqueue(reversed(range(4, 1044)))
        await self.pump()
        require(before == states(self.path), 'duplicate scheduling changed results')
        for member in range(4, 1044):
            expected = ('skipped' if member < FIRST else 'needs_review'
                        if member in LIMITED | AMBIGUOUS else 'sent')
            require(before[member] == expected, 'unexpected terminal state')
        require(len(before) == 1040 and self.headers == Counter(range(FIRST+1, 1044)), 'wire mismatch')
        print('BACKLOG drained_ms', round((time.monotonic()-began)*1000, 2),
              'fresh', len(NEW), 'waiting 0 needs_review 4 confirmed 652', flush=True)


class Server:
    """External oracle survives worker loss. Never tell the sender what was accepted."""
    def __init__(self):
        self.posts = Counter()
        self.accepted = Counter()
        self.unlock = 0
        self.early = 0
        self.reads = 0
        self.seen = []

    async def receive(self, request):
        now = time.monotonic()
        if now < self.unlock:
            self.early += 1
        if request.method == 'GET':
            self.reads += 1
            return proof.json_reply({'id': '9000'})
        data = await request.json()
        member, = data['allowed_mentions']['users']
        self.posts[member] += 1
        self.seen.append(now)
        require(data['content'] == body(member) and data['nonce'] == f'c9wr:{member+1000}'
                and data['enforce_nonce'] is True
                and data['allowed_mentions'] == {'parse': [], 'users': [member]}, 'wrong audience')
        if member in LIMITED:
            delay = 4 if member == FIRST else 1
            self.unlock = now + delay
            reply = proof.json_reply({'retry_after': delay-0.1, 'global': True, 'message': 'fixture'},
                                     status=429, headers={'Via': 'lab', 'Retry-After': str(delay),
                                     'X-RateLimit-Global': 'true', 'X-RateLimit-Scope': 'global'})
            if member == FIRST:
                return reply
            slow = web.StreamResponse(status=429, headers=reply.headers)
            await slow.prepare(request)
            await asyncio.sleep(0.2)
            self.unlock = time.monotonic() + delay
            await slow.write_eof(reply.body)
            return slow
        if member != 550:
            self.accepted[member] += 1
        if member in AMBIGUOUS:
            request.transport.abort()
            return web.Response()
        msg = dict(id=str(5000+member), nonce=data['nonce'], guild_id=str(GUILD),
                   channel_id=str(CHANNEL), author=proof.user(proof.BOT, True), content=data['content'],
                   mentions=[proof.user(member)], mention_everyone=False, mention_roles=[],
                   type=0, embeds=[], attachments=[], tts=False, pinned=False, flags=0)
        return proof.json_reply(msg, headers={'X-RateLimit-Limit': '1000',
                                'X-RateLimit-Remaining': str(1000-self.posts.total()),
                                'X-RateLimit-Reset-After': '60'})


async def sender(phase, port):
    folder = Path.cwd()
    require(folder.name.startswith('backlog-') and 0 < port < 65536, 'isolated child only')
    base = f'http://127.0.0.1:{port}'
    with patch.object(discord.http.Route, 'BASE', base):
        lab = Backlog(folder, base, phase == 'outage')
        http = lab.client.http
        require(http.token is None and discord.__version__ == '2.7.1', 'unexpected SDK')
        http._global_over = asyncio.Event()
        http._global_over.set()
        async with aiohttp.ClientSession(trace_configs=[http.http_trace], trust_env=False) as session:
            http._HTTPClient__session = session
            if phase == 'outage':
                await lab.outage()
            else:
                lab.now = OFFLINE
                lab.ineligible.update(range(260, FIRST))
                if phase == 'interrupt':
                    await lab.interrupt()
                else:
                    await lab.recover()


async def run():
    with tempfile.TemporaryDirectory(prefix='backlog-') as tmp, socket.socket() as sock:
        gate_checks(Path(tmp))
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]

        async def launch(phase, expected=0):
            child = await asyncio.create_subprocess_exec(
                sys.executable, '-IB', str(HERE), phase, str(port), cwd=tmp,
                stdin=asyncio.subprocess.DEVNULL, env={'LANG': 'C.UTF-8'})
            try:
                require(await asyncio.wait_for(child.wait(), 50) == expected, phase + ' failed')
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()

        if sys.platform == 'darwin':
            sock.close()
        await launch('partial', 85)
        try:
            remaining(Path(tmp) / 'gate.sqlite3')
        except RuntimeError as exc:
            require(str(exc) == 'incomplete global response', 'wrong gate failure')
        else:
            raise AssertionError('lost hold after mid-body exit')
        print('BACKLOG interrupted_body_closed 1', flush=True)
        await launch('outage')
        server = Server()
        app = web.Application()
        app.router.add_post(ROUTE, server.receive)
        app.router.add_get(PROBE, server.receive)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            if sys.platform == 'darwin':
                await web.TCPSite(runner, '127.0.0.1', port).start()
            else:
                await web.SockSite(runner, sock).start()
            await launch('interrupt', 86)
            require(server.posts == {FIRST: 1}, 'unexpected work before exit')
            await launch('recover')
        finally:
            await runner.cleanup()
        expected = set(range(FIRST, 1044))
        require(server.posts == Counter(expected), 'wire loss or repeated submission')
        require(server.accepted == Counter(expected - LIMITED - {550}), 'acceptance mismatch')
        require(server.reads == 1 and server.early == 0, 'global cooldown ignored')
        peak = max(sum(t <= s < t+1 for s in server.seen) for t in server.seen)
        require(peak <= 40, 'backlog burst')
        print('BACKLOG_RESULT total 1040 posts', server.posts.total(), 'created', server.accepted.total(),
              'global_429 2 delayed_body_ms 200 early_requests', server.early, 'other_route', server.reads,
              'peak_posts_1s', peak, 'duplicates 0 false_confirmations 0', flush=True)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'partial':
        require(Path.cwd().name.startswith('backlog-'), 'isolated gate only')
        hold(Path.cwd() / 'gate.sqlite3')
        os._exit(85)
    elif len(sys.argv) == 3 and sys.argv[1] in ('outage', 'interrupt', 'recover'):
        asyncio.run(sender(sys.argv[1], int(sys.argv[2])))
    elif sys.argv[1:] in (['local'], ['linux']):
        if sys.argv[1] == 'linux':
            inspect()
        asyncio.run(run())
        if sys.argv[1] == 'linux':
            inspect()
    else:
        raise SystemExit('Select local or linux')
