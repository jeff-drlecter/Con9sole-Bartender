"""Compare one-shot delivery with and without bounded deferral and delayed evidence.

One synthetic reminder per isolated directory. A loopback receiver survives
two independent sender interpreters. Clock ticks and readiness are fixtures.
"""
import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import socket
import sys
import tempfile
from unittest.mock import patch

import aiohttp
from aiohttp import web
import discord

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import discord_proof as proof
from discord_proof import CHANNEL, GUILD, MEMBER, NONCE, ROW, ROUTE
from limits import inspect, require
from restore import existing

# Simulation seconds since the first due time, not production settings.
MAX_WAIT = 30
CHECK_AFTER = 5


class Sender(proof.Trial):
    async def prepare(self, bot, member, joined, message):
        if not self.eligible:
            return None
        return await super().prepare(bot, member, joined, message)


def dispatch_ready(path, now, blocked_until, enabled):
    """One queued item. Wait outside all locks and only before reservation."""
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS pause_until (id INTEGER PRIMARY KEY, stamp INTEGER)')
        db.execute("""INSERT INTO pause_until VALUES (1,?)
                      ON CONFLICT(id) DO UPDATE SET stamp=max(stamp,excluded.stamp)""",
                   (blocked_until if enabled else 0,))
        until = db.execute('SELECT stamp FROM pause_until WHERE id=1').fetchone()[0]
        if now >= MAX_WAIT:
            db.execute("""UPDATE welcome_reminder SET state='skipped'
                          WHERE (guild,member,joined,message)=(?,?,?,?) AND state='waiting'""", ROW)
            return False
        return now >= until


def reserve_lookup(path, now, max_reads):
    """Consume a read slot before GET. Never use a negative result to authorize POST."""
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        ids = db.execute("""SELECT created FROM pending_lookup
                            WHERE (guild,member,joined,message)=(?,?,?,?)""", ROW).fetchall()
        if len(ids) != 1 or db.execute('SELECT 1 FROM proofs').fetchone():
            return None
        db.execute("""CREATE TABLE IF NOT EXISTS reads
                   (created INTEGER PRIMARY KEY, remaining INTEGER, due INTEGER)""")
        key = ids[0][0]
        db.execute('INSERT OR IGNORE INTO reads VALUES (?,?,0)', (key, max_reads))
        # A crash defaults to stopping. Only a transient failure allows a later read.
        return db.execute("""UPDATE reads SET remaining=remaining-1,due=NULL
                             WHERE created=? AND remaining>0 AND due<=?
                             RETURNING created""", (key, now)).fetchone()


async def lookup(channel, path, now, enabled):
    if proof.state(path) != 'needs_review':
        return
    row = reserve_lookup(path, now, 2 if enabled else 1)
    if not row:
        return
    key, = row
    try:
        msg = await channel.fetch_message(key)
    except (discord.Forbidden, discord.NotFound, proof.InvalidDestination):
        return
    except (TimeoutError, discord.DiscordServerError):
        with closing(existing(path)) as db, db:
            db.execute('UPDATE reads SET due=? WHERE created=?', (now + CHECK_AFTER, key))
    else:
        proof.observe(path, msg, known_id=key)


def ingest(conn, path, payload):
    # Accept events only for a submitted reminder. No lookup by nonce or history scan.
    if (proof.state(path) not in ('needs_review', 'sent')
            or payload.get('guild_id') != str(GUILD) or payload.get('channel_id') != str(CHANNEL)):
        return
    parsed = []
    conn.dispatch = lambda event, msg: parsed.append(msg) if event == 'message' else None
    conn.parse_message_create(deepcopy(payload))
    require(len(parsed) == 1, 'expected a parsed Gateway event')
    proof.observe(path, parsed[0])


def settle(path):
    # A late event must not supersede a different previously captured message ID.
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        ids = db.execute('SELECT created FROM proofs WHERE (guild,member,joined,message)=(?,?,?,?)',
                         ROW).fetchall()
        saved = db.execute('SELECT created FROM pending_lookup WHERE (guild,member,joined,message)=(?,?,?,?)',
                           ROW).fetchall()
        state = 'sent' if len(ids) == 1 and (not saved or saved == ids) else 'needs_review'
        db.execute("""UPDATE welcome_reminder SET state=?
                   WHERE (guild,member,joined,message)=(?,?,?,?)
                   AND state IN ('reserved','needs_review','sent')""", (state, *ROW))


async def run_sender(base, path, now, blocked_until, eligible, enabled, events, capture):
    lab = Sender(HERE.parents[2], path)
    lab.guarded, lab.eligible = True, eligible
    # Fault injection only at the existing trial's boundary after saving a response ID.
    lab.http = proof.LocalHTTP('stored-id' if capture else 'ok')
    lab.q._utcnow = lambda: datetime.fromisoformat(proof.JOINED) + lab.q.DELAY + timedelta(seconds=now)
    lab.seed([MEMBER])
    dbpath = lab.q.STATS_DB
    with closing(existing(dbpath)) as db, db:
        for table in ('proofs', 'pending_lookup'):
            db.execute(f"""CREATE TABLE IF NOT EXISTS {table}(guild,member,joined,message,created,
                       PRIMARY KEY(guild,member,joined,message,created))""")
    trace = proof.trace_for(base, lab.http)
    reads = 0

    async def one_get(session, context, params):
        nonlocal reads
        if params.method == 'GET':
            reads += 1
            if reads > 1:
                raise TimeoutError('one lookup per wake')

    trace.on_request_start.append(one_get)
    client = discord.Client(intents=discord.Intents.none(), http_trace=trace)
    require(client.http.token is None and discord.__version__ == '2.7.1', 'unexpected client')
    conn = client._connection
    conn.create_message = proof.checked_parser(conn.create_message)
    guild = discord.Guild(data=dict(id=str(GUILD), roles=[], name='lab',
                          channels=[dict(id=str(CHANNEL), name='fixture', type=0, position=0)]), state=conn)
    conn._add_guild(guild)
    lab.channel = guild.get_channel(CHANNEL)
    client.http._global_over = asyncio.Event()
    client.http._global_over.set()
    async with aiohttp.ClientSession(trace_configs=[trace], trust_env=False) as session:
        client.http._HTTPClient__session = session
        # Competing workers and duplicate scheduling share storage.
        if dispatch_ready(dbpath, now, blocked_until, enabled):
            await asyncio.gather(*(lab.queue().process_next() for _ in range(3)))
        if hasattr(lab, 'unexpected'):
            raise lab.unexpected
        if enabled:
            for event in events:
                ingest(conn, dbpath, event)
        if eligible:
            await lookup(lab.channel, dbpath, now, enabled)
        settle(dbpath)
        lab.seed([MEMBER])
        settle(dbpath)
        return proof.state(dbpath)


class Receiver(proof.LocalHTTP):
    """The same fault schedule runs against both strategies."""
    async def respond(self, request):
        if request.method == 'GET' and self.case in ('late-get', 'get-outage'):
            if not self.gets or self.case == 'get-outage':
                self.gets.append(request.path)
                return proof.json_reply({}, status=503)
        if request.method == 'POST' and self.case in ('late-get', 'get-outage'):
            with patch.object(self, 'case', 'stored-id'):
                return await super().respond(request)
        return await super().respond(request)


async def wake(folder, port, **data):
    child = await asyncio.create_subprocess_exec(
        sys.executable, '-IB', str(HERE), 'sender', cwd=folder,
        env={'LANG': 'C.UTF-8'}, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        output, _ = await asyncio.wait_for(child.communicate(json.dumps([port, data]).encode()), 9)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    require(child.returncode == 0, 'sender failed')
    return output.decode().strip()


# Timeline, initial HTTP behaviour, delayed HTTP behaviour, expected final
# classification. Only DEFER cases have visible advance warnings.
CASES = {
    'known-limit': ('rate-limit', 'ok', 'sent'),
    'known-outage': ('not-accepted', 'ok', 'sent'),
    'healthy': ('ok', 'ok', 'sent'),
    'unexpected-limit': ('rate-limit', 'ok', 'needs_review'),
    'unknown-outage': ('not-accepted', 'ok', 'needs_review'),
    'redirect': ('redirect', 'ok', 'needs_review'),
    'late-event': ('guarded-expired', 'ok', 'sent'),
    'lost-event': ('guarded-expired', 'ok', 'needs_review'),
    'bad-event': ('guarded-expired', 'ok', 'needs_review'),
    'conflict': ('guarded-expired', 'ok', 'needs_review'),
    'late-get': ('late-get', 'ok', 'sent'),
    'get-outage': ('get-outage', 'get-outage', 'needs_review'),
    'denied': ('403', 'ok', 'needs_review'),
    'deleted': ('404', 'ok', 'needs_review'),
    'wrong-id': ('wrong-id', 'ok', 'needs_review'),
    'id-conflict': ('404', 'ok', 'needs_review'),
    'revoked': ('rate-limit', 'ok', 'skipped'),
    'expired': ('rate-limit', 'ok', 'skipped'),
}
PAIRS = ('known-limit', 'known-outage', 'healthy', 'unexpected-limit', 'unknown-outage',
         'redirect', 'late-event', 'late-get', 'lost-event')
DEFER = ('known-limit', 'known-outage', 'revoked', 'expired')
CAPTURE = ('late-get', 'get-outage', 'denied', 'deleted', 'wrong-id', 'id-conflict')


async def scenario(case, enabled):
    first, last, expected = CASES[case]
    http = Receiver(first)
    app = web.Application()
    app.router.add_route('*', '/{tail:.*}', http.respond)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    sock = socket.socket()
    try:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        await web.SockSite(runner, sock).start()
        with tempfile.TemporaryDirectory(prefix='single-submit-') as tmp:
            async def step(now, events=()):
                return await wake(tmp, port, now=now, enabled=enabled,
                                  blocked_until=10 if now == 0 and case in DEFER else 0,
                                  eligible=not (now and case == 'revoked'),
                                  events=events, capture=case in CAPTURE)

            before = await step(0)
            if enabled and case in DEFER:
                require(before == 'waiting' and not http.posts, 'early submit')
                require(await step(4) == 'waiting' and not http.posts, 'restart forgot pause')
            events = []
            if case in ('late-event', 'bad-event', 'conflict', 'id-conflict'):
                msg = deepcopy(http.created[0])
                if case == 'bad-event':
                    msg['nonce'] = 'unrelated'
                if case == 'id-conflict':
                    msg['id'] = '2001'
                events = [msg, msg]
                if case == 'conflict':
                    events.append(dict(msg, id='2001'))
            if case == 'late-get' and enabled:
                require(await step(2) == 'needs_review' and len(http.gets) == 1, 'early read')
            http.case = last
            after = await step(MAX_WAIT if case == 'expired' else 10, events)
            if case in ('get-outage', 'denied', 'late-event', 'id-conflict'):
                require(await step(20, events) == after, 'restart changed decision')
    finally:
        await runner.cleanup()
        sock.close()

    if not enabled and case in ('known-limit', 'known-outage', 'late-event', 'late-get'):
        expected = 'needs_review'
    accepted = case not in ('unexpected-limit', 'unknown-outage', 'redirect', 'revoked', 'expired')
    if not enabled and case in DEFER:
        accepted = False
    gets = (2 if enabled and case in ('get-outage', 'late-get') else 1) if case in CAPTURE else 0
    require(http.gets == [ROUTE + '/2000'] * gets, f'unexpected lookup count or target for {case}')
    require(len(http.posts) == int(case not in ('revoked', 'expired')), 'wrong submit count')
    require(all(p['nonce'] == NONCE and p['enforce_nonce'] is True and p['content'] == proof.BODY
                and p['allowed_mentions'] == {'parse': [], 'users': [MEMBER]} for p in http.posts),
            'changed reminder or audience')
    require(len(http.created) == int(accepted), 'unexpected creation count')
    require(after == expected and (after != 'sent' or accepted), 'incorrect receipt')
    print('SINGLE', case, 'strategy', 'defer' if enabled else 'control', 'post', len(http.posts),
          'created', len(http.created), 'get', gets, 'before', before, 'after', after, flush=True)
    return len(http.created), int(after == 'sent')


async def compare():
    totals = []
    for enabled in (False, True):
        paired = [await scenario(case, enabled) for case in PAIRS]
        totals.extend(map(sum, zip(*paired)))
    for case in sorted(CASES.keys() - set(PAIRS)):
        await scenario(case, True)
    require(totals == [4, 1, 6, 5], 'paired result drift')
    print('SINGLE_RESULT pairs', len(PAIRS), 'guarded', len(CASES), 'control_created', totals[0],
          'control_confirmed', totals[1], 'defer_created', totals[2], 'defer_confirmed', totals[3],
          'duplicates 0 false_confirmations 0', flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['sender']:
        port, data = json.load(sys.stdin)
        require(type(port) is int and 0 < port < 65536, 'invalid loopback port')
        folder = Path.cwd()
        require(folder.name.startswith('single-submit-'), 'require isolated working directory')
        base = f'http://127.0.0.1:{port}'
        with patch.object(discord.http.Route, 'BASE', base):
            print(asyncio.run(run_sender(base, folder, **data)))
    elif sys.argv[1:] in (['linux'], ['local']):
        if sys.argv[1] == 'linux':
            inspect()
        asyncio.run(compare())
        if sys.argv[1] == 'linux':
            inspect()
    else:
        raise SystemExit('Select local or linux')
