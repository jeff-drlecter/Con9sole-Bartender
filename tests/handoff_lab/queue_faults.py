"""Real loopback TCP faults. One SQLite queue, one SDK client and one channel per phase."""
import asyncio
from collections import Counter
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timedelta
import errno
from functools import partial
from pathlib import Path
import socket
import subprocess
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
from effects import Effects, GUILD, JOINED
from limits import inspect, require
from restore import existing

CHANNEL = proof.CHANNEL
ROUTE = proof.ROUTE
WIRE = ContextVar('wire')
DUE = datetime.fromisoformat(JOINED) + timedelta(hours=24)
WIDTH = 4


def key(member):
    return GUILD, member, JOINED, 1000 + member


def original(member):
    return f'https://discord.com/channels/{GUILD}/{CHANNEL}/{1000+member}'


def body(member):
    return f'<@{member}>\n-# [打開歡迎卡]({original(member)})'


def capture(path, row, now):
    # Only this client's first, unambiguously pre-HTTP refusal gets a slot.
    # The slot survives sender exit and can be consumed only once.
    with closing(existing(path)) as db, db:
        db.execute("""INSERT OR IGNORE INTO refused
                   SELECT guild,member,joined,message,?,0 FROM welcome_reminder
                   WHERE (guild,member,joined,message)=(?,?,?,?) AND state='reserved'""",
                   (now + 5, *row))


def claim(q, now):
    with closing(existing(q.STATS_DB)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        # Only the queue owner invokes the production eligibility path. No
        # database lock or member lock is held while waiting out a refusal.
        row = db.execute("""SELECT w.guild,w.member,w.joined,w.message
            FROM welcome_reminder w LEFT JOIN refused r USING(guild,member,joined,message)
            WHERE w.guild=? AND w.joined<=? AND (w.state='waiting' OR
               (w.state='needs_review' AND r.used=0 AND r.due<=?))
            ORDER BY w.joined,w.member LIMIT 1""",
                         (GUILD, q._key(q._utcnow() - q.DELAY), now)).fetchone()
        if not row:
            return None
        db.execute("""UPDATE refused SET used=1
                   WHERE (guild,member,joined,message)=(?,?,?,?)""", row)
        db.execute("""UPDATE welcome_reminder SET state='checking'
                   WHERE (guild,member,joined,message)=(?,?,?,?)""", row)
        return q.Welcome(*row)


def states(path):
    with closing(existing(path)) as db:
        return dict(db.execute('SELECT member,state FROM welcome_reminder'))


def trace_for(base, cold_phase):
    trace = aiohttp.TraceConfig()

    async def start(session, ctx, params):
        budget = WIRE.get()
        budget['attempts'] += 1
        if budget['attempts'] != 1 or params.method != 'POST' or str(params.url) != base + ROUTE:
            raise TimeoutError('no replay or other route')

    async def headers(session, ctx, params):
        WIRE.get()['headers'] += 1

    async def connecting(session, ctx, params):
        WIRE.get()['connections'] += 1

    async def redirect(session, ctx, params):
        raise TimeoutError('no redirect')

    async def connected(session, ctx, params):
        raise RuntimeError('unexpected listener in refusal test')

    if cold_phase:
        trace.on_connection_create_end.append(connected)
    trace.on_request_start.append(start)
    trace.on_connection_create_start.append(connecting)
    trace.on_request_headers_sent.append(headers)
    trace.on_request_redirect.append(redirect)
    return trace


class Queue(Effects):
    def __init__(self, folder, base, cold_phase):
        super().__init__(HERE.parents[2], folder)
        self.now = 0
        self.q._utcnow = lambda: DUE + timedelta(seconds=self.now)
        self.ineligible = set()
        self.refusals = Counter()
        self.headers = Counter()
        self.timeouts = set()
        self.errors = []
        self.worker = self.queue()
        self.client = discord.Client(intents=discord.Intents.none(), http_trace=trace_for(base, cold_phase))
        conn = self.client._connection
        conn.create_message = proof.checked_parser(conn.create_message)
        guild = discord.Guild(data=dict(id=str(GUILD), roles=[], name='lab',
                              channels=[dict(id=str(CHANNEL), name='fixture', type=0, position=0)]), state=conn)
        conn._add_guild(guild)
        self.channel = guild.get_channel(CHANNEL)
        self.port = int(base.rsplit(':', 1)[1])
        self.seed([4])
        with closing(existing(self.q.STATS_DB)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS refused(guild,member,joined,message,due,used,
                       PRIMARY KEY(guild,member,joined,message))""")

    async def prepare(self, bot, member, joined, message):
        require((GUILD, member, self.q._key(joined), message) == key(member), 'wrong key')
        if member in self.ineligible:
            return None
        target = SimpleNamespace(guild=self.channel.guild, id=CHANNEL, send=partial(self.send, member))
        return target, body(member), None

    async def send(self, member, *args, **kwargs):
        budget = dict(attempts=0, connections=0, headers=0)
        token = WIRE.set(budget)
        try:
            msg = await self.channel.send(*args, **kwargs)
            require(msg.author.id == proof.BOT and msg.author.bot and msg.webhook_id is None
                    and msg.type == discord.MessageType.default and msg.guild.id == GUILD
                    and msg.channel.id == CHANNEL and msg.content == body(member)
                    and msg.nonce == f'c9wr:{1000+member}' and msg.id > 1000+member
                    and [m.id for m in msg.mentions] == [member]
                    and not msg.mention_everyone and not msg.raw_role_mentions, 'wrong confirmation')
        except aiohttp.ClientConnectorError as exc:
            if (type(exc) is aiohttp.ClientConnectorError and exc.os_error.errno == errno.ECONNREFUSED
                    and exc.host == '127.0.0.1' and exc.port == self.port
                    and budget == dict(attempts=1, connections=1, headers=0)):
                self.refusals[member] += 1
                if self.protect:
                    capture(self.q.STATS_DB, key(member), self.now)
            raise
        except (aiohttp.ClientConnectionError, TimeoutError):
            raise
        except Exception as exc:
            self.errors.append(exc)
            raise
        finally:
            self.headers[member] += budget['headers']
            WIRE.reset(token)

    async def drain(self, width=WIDTH, *, timeout=6, protect=True, first_started=None):
        self.protect = protect

        async def consume(index):
            if index and first_started is not None:
                await asyncio.wait_for(first_started.wait(), 3)
            while (row := await asyncio.to_thread(claim, self.q, self.now)) is not None:
                try:
                    await asyncio.wait_for(
                        self.worker._deliver(row, datetime.fromisoformat(row.joined)), timeout)
                except TimeoutError:
                    self.timeouts.add(row.member)
                    self.q._transition(row, 'reserved', 'needs_review')
                finally:
                    self.q._transition(row, 'checking', 'skipped')

        await asyncio.gather(*(consume(i) for i in range(width)))
        if self.errors:
            raise self.errors[0]

    def private_link(self, actor, row, *, current, can_view):
        # Synthetic pull-only fallback, never sends or marks the reminder confirmed.
        if (type(actor) is not int or can_view is not True or row != current or row != key(actor)
                or actor in self.ineligible or self.now >= 30):
            return None
        with closing(existing(self.q.STATS_DB)) as db:
            if db.execute("""SELECT 1 FROM welcome_reminder w
                WHERE (guild,member,joined,message)=(?,?,?,?) AND state='needs_review'
                AND NOT EXISTS (SELECT 1 FROM refused r WHERE
                (r.guild,r.member,r.joined,r.message)=(w.guild,w.member,w.joined,w.message)
                AND used=0)""", row).fetchone():
                return original(actor)
        return None


async def cold(lab):
    # Refuse a fresh TCP handshake. No HTTP request is allowed in this phase.
    await lab.drain()
    lab.now = 1
    lab.seed([1])
    await lab.drain(protect=False)
    lab.seed([2, 3])
    await lab.drain()
    lab.now = 5
    await lab.drain()
    require(lab.refusals == Counter({1: 1, 2: 1, 3: 1, 4: 2}) and not lab.headers.total(),
            'expected five real connector refusals before HTTP')
    require(set(states(lab.q.STATS_DB).values()) == {'needs_review'}, 'premature success')
    print('QUEUE cold refused', lab.refusals.total(), 'http_headers', lab.headers.total(), flush=True)


class Receiver:
    def __init__(self):
        self.posts, self.created = Counter(), Counter()
        self.release, self.entered, self.done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.hold, self.peers = set(), set()

    async def receive(self, request):
        data = await request.json()
        member, = data['allowed_mentions']['users']
        self.posts[member] += 1
        require(data['content'] == body(member) and data['nonce'] == f'c9wr:{member+1000}'
                and data['enforce_nonce'] is True
                and data['allowed_mentions'] == {'users': [member], 'parse': []}, 'wrong audience')
        if member != 6:
            self.created[member] += 1
        if member in (6, 7):
            # Same observed disconnect after full request, opposite server outcomes.
            request.transport.abort()
            return web.Response()
        if member in self.hold:
            if self.hold <= self.created.keys():
                self.entered.set()
            await self.release.wait()
        if self.peers and self.peers <= self.created.keys():
            self.done.set()
        msg = dict(id=str(5000+member), nonce=data['nonce'], guild_id=str(GUILD),
                   channel_id=str(CHANNEL), author=proof.user(proof.BOT, True), content=data['content'],
                   mentions=[proof.user(member)], mention_everyone=False, mention_roles=[],
                   type=0, embeds=[], attachments=[], tts=False, pinned=False, flags=0)
        # One shared synthetic bucket with spare capacity. Do not change
        # or bypass SDK throttling.
        return proof.json_reply(msg, headers={'X-RateLimit-Limit': '100',
                                'X-RateLimit-Remaining': str(100-self.posts.total()),
                                'X-RateLimit-Reset-After': '60'})


async def line(lab, http, start, width, *, saturate=False):
    hold = width if saturate else 1
    http.hold = set(range(start, start+hold))
    http.peers = set(range(start+hold, start+hold+12))
    http.entered.clear()
    http.done.clear()
    http.release.clear()
    lab.seed(sorted(http.hold | http.peers))
    begin = time.monotonic()
    task = asyncio.create_task(lab.drain(width, timeout=0.6 if saturate else 6,
                                        first_started=None if saturate else http.entered))
    try:
        await asyncio.wait_for(http.entered.wait(), 3)
        if width == 1:
            # Leave the head blocked and give the serial worker a scheduling turn.
            await asyncio.sleep(0.05)
        else:
            await asyncio.wait_for(http.done.wait(), 4)
            await asyncio.wait_for(task if saturate else wait_commits(lab, http.peers), 1)
        elapsed = round((time.monotonic()-begin)*1000, 2)
        snapshot = states(lab.q.STATS_DB)
        passed = sum(snapshot[m] == 'sent' for m in http.peers)
        expected = 'needs_review' if saturate else 'reserved'
        require(all(snapshot[m] == expected for m in http.hold), 'hold missing')
        require(passed == (0 if width == 1 else 12), 'queue blocked')
        require(not http.release.is_set(), 'early release')
    finally:
        http.release.set()
        await task
    after = states(lab.q.STATS_DB)
    require(all(after[m] == 'sent' for m in http.peers), 'peers unfinished')
    require(all(after[m] == ('needs_review' if saturate else 'sent') for m in http.hold), 'head state')
    print('QUEUE line workers', width, 'held', hold, 'peers_done_before_release', passed,
          'timed_out', len(lab.timeouts & http.hold), 'snapshot_ms', elapsed, flush=True)


async def wait_commits(lab, peers):
    while True:
        snapshot = states(lab.q.STATS_DB)
        if all(snapshot[m] == 'sent' for m in peers):
            return
        await asyncio.sleep(0.01)


async def warm(lab, http):
    path = lab.q.STATS_DB
    lab.now = 6
    lab.ineligible.add(3)
    lab.seed([1, 2, 3, 4])
    await lab.drain()
    require(states(path) == {1: 'needs_review', 2: 'sent', 3: 'skipped', 4: 'needs_review'}
            and http.posts == {2: 1}, 'retry budget or revocation')
    lab.seed([6, 7])
    await lab.drain()
    require(all(states(path)[m] == 'needs_review' for m in (6, 7))
            and not http.created[6] and http.created[7] == 1, 'ambiguous disconnect')
    require(lab.private_link(6, key(6), current=key(6), can_view=True) == original(6), 'lost fallback')
    for actor, row, current, access in [
            (7, key(6), key(6), True), (6, key(6), key(6), None), (6, key(6), key(6), False),
            (6, key(6), (*key(6)[:3], 2006), True), (6, key(6), (72, *key(6)[1:]), True),
            (2, key(2), key(2), True), (3, key(3), key(3), True)]:
        require(lab.private_link(actor, row, current=current, can_view=access) is None,
                'unrelated fallback')
    require(states(path)[6] == 'needs_review' and http.posts[6] == 1, 'pull altered push state')
    lab.ineligible.add(6)
    require(lab.private_link(6, key(6), current=key(6), can_view=True) is None, 'revoked fallback')
    await line(lab, http, 10, 1)
    await line(lab, http, 30, WIDTH)
    await line(lab, http, 50, WIDTH, saturate=True)
    lab.now = 30
    require(lab.private_link(7, key(7), current=key(7), can_view=True) is None, 'expired fallback')
    before = states(path)
    lab.seed(list(before))
    await lab.drain()
    require(states(path) == before and lab.timeouts == set(range(50, 54)), 'replay or timeout')
    expected = {2, 6, 7, *range(10, 23), *range(30, 43), *range(50, 66)}
    require(lab.headers == http.posts == Counter(expected)
            and http.created == Counter(expected - {6}), 'missing or repeated wire effect')
    require({m for m, s in before.items() if s == 'sent'} == expected - {6, 7, 50, 51, 52, 53},
            'false confirmation')
    print('QUEUE_RESULT workers', WIDTH, 'rows', len(before), 'posts', http.posts.total(),
          'created', http.created.total(), 'confirmed', list(before.values()).count('sent'),
          'duplicates 0 false_confirmations 0 refused_recovered 1 ambiguous_disconnects 2',
          'pull_only 1', flush=True)


async def phase(folder, port, http=None):
    base = f'http://127.0.0.1:{port}'
    with patch.object(discord.http.Route, 'BASE', base):
        lab = Queue(folder, base, http is None)
        require(lab.client.http.token is None and discord.__version__ == '2.7.1', 'unexpected client')
        lab.client.http._global_over = asyncio.Event()
        lab.client.http._global_over.set()
        async with aiohttp.ClientSession(trace_configs=[lab.client.http.http_trace], trust_env=False) as session:
            lab.client.http._HTTPClient__session = session
            if http is None:
                await cold(lab)
            else:
                await warm(lab, http)


async def run():
    with tempfile.TemporaryDirectory(prefix='queue-tcp-') as tmp, socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        # macOS can silently drop SYNs to bound, non-listening ports.
        # Use a closed port there with a fail-closed connection-end guard.
        if sys.platform == 'darwin':
            sock.close()
        subprocess.run([sys.executable, '-IB', str(HERE), 'cold', str(port)], cwd=tmp,
                       stdin=subprocess.DEVNULL, env={'LANG': 'C.UTF-8'}, check=True, timeout=10)
        http = Receiver()
        app = web.Application()
        app.router.add_post(ROUTE, http.receive)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            if sys.platform == 'darwin':
                await web.TCPSite(runner, '127.0.0.1', port).start()
            else:
                await web.SockSite(runner, sock).start()
            await phase(Path(tmp), port, http)
        finally:
            await runner.cleanup()


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'cold':
        require(Path.cwd().name.startswith('queue-tcp-') and 0 < int(sys.argv[2]) < 65536,
                'isolated child only')
        asyncio.run(phase(Path.cwd(), int(sys.argv[2])))
    elif sys.argv[1:] in (['linux'], ['local']):
        if sys.argv[1] == 'linux':
            inspect()
        asyncio.run(run())
        if sys.argv[1] == 'linux':
            inspect()
    else:
        raise SystemExit('Select local or linux')
