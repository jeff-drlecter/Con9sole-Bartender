"""Both sender and Watch die. Only synthetic SQLite and a prebuilt static card survive."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import monotonic

from gateway_full_budget import loaded, offline, sandbox
from gateway_sender import confirm, exchange, fingerprint
from gateway_supervisor_trial import check, generation

IID = '100000000000000002'
WINDOW = 1.5


async def template():
    # Compile the public menu fixture once, BEFORE any fault case or user form.
    from discord.webhook.async_ import async_context
    from gateway_search_peer import loopback
    from gateway_search_trial import Responses, add_members

    async with loaded() as (bot, _):
        callbacks = Responses()
        ctx = async_context.set(callbacks)
        try:
            actor = add_members(bot)[0]
            async with loopback(bot) as (peer, _, _):
                form = await callbacks.open(peer, actor)
                await callbacks.submit(peer, actor, form, '公會')
                result, = [p for p in callbacks.sent.values() if p['type'] == 4]
                print(json.dumps(result), flush=True)
        finally:
            async_context.reset(ctx)


class ColdSender:
    """Only the fixed local actor, guild, interaction and template are eligible."""
    def __init__(self, db, card, clock=monotonic):
        self.db, self.card, self.clock = db, card, clock

    def retain(self, started, job):
        iid, form, payload = job
        body = payload['data']
        check(iid == IID and payload == self.card and payload['type'] == 4
              and body['flags'] == 64 and body['allowed_mentions'] == {'parse': []}
              and '公會' in body['content'] and '<#' not in body['content']
              and 'https:' not in body['content'], 'not the synthetic private template')
        check(self.db.execute("SELECT 1 FROM forms WHERE form=? AND actor='100'",
                              (form,)).fetchone(), 'wrong actor')
        check(0 <= self.clock() - started < WINDOW, 'late offer')
        # An orphaned recipe cannot authorize a send. stage() must also commit the
        # attempt and job after consuming this same form in the Watch process.
        digest = fingerprint(*job)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS recipe
                (iid TEXT PRIMARY KEY, form TEXT, started REAL, binding TEXT)""")
            self.db.execute('INSERT INTO recipe VALUES (?,?,?,?)',
                            (iid, form, started, fingerprint(iid, started, digest)))
        return 'stored'

    def record(self):
        # The supervisor can die before either DDL statement. A partial
        # initialization is not a job. Let unrelated SQLite errors propagate.
        if self.db.execute("""SELECT count(*) FROM sqlite_master
                WHERE type='table' AND name IN ('recipe','jobs','forms','attempts')"""
                           ).fetchone() != (4,):
            return None
        row = self.db.execute("""SELECT r.form, r.started, r.binding, j.digest, j.state
            FROM recipe r JOIN jobs j USING(iid) JOIN attempts a USING(iid)
            WHERE r.iid=? AND NOT EXISTS(SELECT 1 FROM forms f WHERE f.form=r.form)""",
                              (IID,)).fetchone()
        if not row:
            return None
        form, started, binding, digest, state = row
        if (digest != fingerprint(IID, form, self.card)
                or binding != fingerprint(IID, started, digest)):
            return None
        return form, started, digest, state

    def pending(self):
        row = self.record()
        if row and 0 <= self.clock() - row[1] < WINDOW:
            return row[2:]
        return None

    def advance(self, states, target):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.pending()
            if not row or row[1] not in states:
                return False
            return self.db.execute('UPDATE jobs SET state=? WHERE iid=? AND digest=? AND state=?',
                                   (target, IID, *row)).rowcount == 1

    def reserve(self):
        return 'armed' if self.advance(('queued',), 'reserved') else 'held'

    def fence(self):
        # A reservation is revocable. Only the final committed transition permits I/O.
        return 'fenced' if self.advance(('queued', 'reserved'), 'uncertain') else 'held'

    def dispatch(self, transport):
        if self.fence() != 'fenced':
            return 'held'
        row = self.pending()
        if not row or row[1] != 'uncertain':
            return 'held'
        try:
            ack = transport(IID, self.card, row[0])
        except (TimeoutError, OSError, EOFError):
            return 'uncertain'
        return 'confirmed' if confirm(self.db, IID, row[0], ack) else 'uncertain'


def sender(root):
    check((root / 'supervisor-fixture').is_file(), 'missing fixture')
    with closing(sqlite3.connect(root / 'synthetic.sqlite3', timeout=.2)) as db:
        relay = ColdSender(db, json.loads((root / 'template.json').read_text()))

        def submit(iid, payload, digest):
            return exchange('submit', iid, payload, digest)

        for line in sys.stdin:
            tag, *args = json.loads(line)
            if tag == 'retain':
                result = relay.retain(*args[0])
            elif tag == 'reserve':
                result = relay.reserve()
            elif tag == 'fence':
                result = relay.fence()
            elif tag == 'dispatch':
                result = relay.dispatch(submit)
            else:
                raise AssertionError('unknown command')
            print(json.dumps(['status', result]), flush=True)


async def put(process, value):
    process.stdin.write(json.dumps(value).encode() + b'\n')
    await process.stdin.drain()


class Wire:
    """Pass commands through. Receiver observations never enter the replacement sender."""
    def __init__(self, process, lost_ack=False):
        self.process = process
        self.lost_ack = lost_ack
        self.arrivals = []
        self.observation = None

    async def drive(self, watch, restarting):
        while True:
            line = await watch.stdout.readline()
            tag, *data = json.loads(line)
            if tag == 'checkpoint':
                check(not restarting, 'wrong checkpoint')
                return data
            if tag == 'drained':
                check(restarting, 'unexpected drain')
                self.drain = data
                await put(watch, 'continue')
                return
            if tag == 'retain':
                check(not restarting and self.observation is None, 'unexpected offer')
                (started, job), = data
                self.observation = started, fingerprint(*job)
                del job
            if restarting:
                check([tag, *data] == ['dispatch'], 'recovery was given an old envelope')
            await put(self.process, [tag, *data])
            del line, data
            frame = json.loads(await self.process.stdout.readline())
            if frame[0] == 'submit':
                check(tag == 'dispatch', 'unrequested submission')
                self.arrivals.append((monotonic(), frame[1:]))
                # Synthetic endpoint has no dedup or history API. ACK binds the
                # actual received frame to the job in the disposable store.
                if self.lost_ack:
                    await put(self.process, None)
                else:
                    await put(self.process, ['accepted', frame[1], frame[3]])
                frame = json.loads(await self.process.stdout.readline())
            check(frame[0] == 'status', 'unexpected extra reply')
            await put(watch, frame[1])


@asynccontextmanager
async def relay_process(folder, lost_ack=False):
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-m', 'gateway_cold_relay', 'sender', env=sandbox(folder),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        yield Wire(process, lost_ack)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        process.stdin.close()
        check(not await process.stdout.read(), 'unobserved submission')


async def trial(card, fault, expected):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / 'supervisor-fixture').touch()
        (root / 'template.json').write_text(card)
        async with relay_process(root, fault == 'accepted-no-ack') as first:
            old, start, form, shape = await generation(
                root, 'reserved' if fault == 'expired' else fault, first, partner=first.process)
        # Expire a real window without moving the clock or resetting the deadline.
        if fault == 'expired':
            await asyncio.sleep(WINDOW)
        async with relay_process(root) as replacement:
            check(replacement.process.pid != first.process.pid, 'sender not replaced')
            new, finish, replayed, fresh_shape = await generation(root, fault, replacement, form)
            replacement.process.stdin.close()
            check(await replacement.process.wait() == 0, 'replacement sender failed')
        check(fresh_shape == shape and old != new and finish-start < 5, 'restart budget')
        check((first.observation is None) == (fault == 'before-claim'), 'unexpected retention')
        started, digest = first.observation or (None, None)
        prior = len(first.arrivals)
        automatic = len(replacement.arrivals)
        check((prior, automatic, replayed) == expected[:3], 'lost or duplicate submission')
        check(replacement.drain == ['confirmed' if automatic else 'held', 'held'], 'bad drain')
        for when, frame in first.arrivals + replacement.arrivals:
            check(0 <= when-started < WINDOW and frame == [IID, json.loads(card), digest],
                  'late or changed result')
        with closing(sqlite3.connect(root / 'synthetic.sqlite3')) as db:
            if expected[3] is None:
                tables = set(db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                                           AND name IN ('recipe','jobs')"""))
                check(tables == ({('recipe',)} if fault == 'retained' else set()), 'wrong boundary')
            else:
                check(db.execute('SELECT state FROM jobs').fetchall() == [(expected[3],)], 'bad job')
            check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                  and db.execute('SELECT count(*) FROM attempts').fetchone() == (4,)
                  and db.execute('SELECT count(*) FROM forms').fetchone() == (0,),
                  'wrong recovered journal')
        if fault in ('fenced', 'accepted-no-ack', 'confirmed', 'expired'):
            await verify_lookup(root, fault)
        elapsed = round(1000*(replacement.arrivals[0][0]-started), 2) if automatic else 'n/a'
        print('COLD', fault, 'both_killed 1 prior', prior, 'automatic', automatic,
              'auto_ms', elapsed, 'duplicate 0 replayed', replayed, 'state', expected[3],
              'fresh 1 recovery_ms %.2f' % (1000*(finish-start)), flush=True)


async def verify_lookup(root, fault):
    from gateway_full_budget import cpu, sample
    path = root / 'synthetic.sqlite3'
    before = path.read_bytes()
    start, used = monotonic(), cpu()
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-m', 'gateway_private_lookup', env=sandbox(root),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(12):
            raw, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    check(proc.returncode == 0 and path.read_bytes() == before, 'lookup failed or journal changed')
    result = json.loads(raw.splitlines()[-1])
    expected = int(fault != 'confirmed')
    check(result['edits'] == result['controls'] == result['returns'] == expected and result['new_messages'] == 0
          and result['replays'] == 2 * expected,
          'wrong lookup result')
    sample('lookup_' + fault, start, used)
    print('LOOKUP', fault, json.dumps(result, sort_keys=True), 'journal_unchanged 1', flush=True)


async def run():
    with tempfile.TemporaryDirectory() as tmp:
        builder = await asyncio.create_subprocess_exec(
            sys.executable, '-B', '-m', 'gateway_cold_relay', 'template', env=sandbox(tmp),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
        raw, _ = await builder.communicate()
        check(builder.returncode == 0, 'fixture build failed')
        card = json.dumps(json.loads(raw))
    cases = {'before-claim': (0, 0, 1, None), 'retained': (0, 0, 1, None),
             'claimed-unsent': (0, 1, 0, 'confirmed'), 'reserved': (0, 1, 0, 'confirmed'),
             'fenced': (0, 0, 0, 'uncertain'), 'accepted-no-ack': (1, 0, 0, 'uncertain'),
             'confirmed': (1, 0, 0, 'confirmed'), 'expired': (0, 0, 0, 'reserved')}
    for fault, expected in cases.items():
        await trial(card, fault, expected)


if __name__ == '__main__':
    sys.addaudithook(offline)
    if sys.argv[1:2] == ['sender']:
        sender(Path(os.environ['DRINK_DATA_DIR']))
    elif sys.argv[1:2] == ['template']:
        asyncio.run(template())
    else:
        asyncio.run(run())
