"""Offline process-manager fixture. The Watch supervisor, owner and both workers are disposable."""
import asyncio
from contextlib import closing, suppress
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
from time import monotonic

from gateway_full_budget import loaded, offline, sandbox, sample, cpu
from gateway_sender import PrivateRelay, exchange, fingerprint, stage


def check(ok, reason):
    if not ok:
        raise AssertionError(reason)


def locked(file):
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


async def full_owner(folder, port, fault):
    from discord.webhook.async_ import async_context
    from gateway_restart_owner import Receipts, emit
    from gateway_search_pair import Pair, Cached
    from gateway_search_peer import connect
    from gateway_search_trial import add_members

    route = Pair()
    with closing(sqlite3.connect(folder / 'synthetic.sqlite3')) as db:
        adapter = Receipts(db, fault)
        ctx = async_context.set(adapter)
        try:
            async with loaded() as (bot, fingerprint):
                add_members(bot)
                menu = bot.get_cog('Menu')
                menu.search_ranker = route
                parser = adapter.install(bot, menu)
                if fault == 'separate-sender' and (folder / 'template.json').is_file():
                    from gateway_private_lookup import capture
                    parser = capture(db, parser)
                async with connect(bot, port, parser) as (_, receiver):
                    emit('connected', os.getpid(), fingerprint)
                    check(await route.old.prepare() and await route.promote(Cached()), 'worker startup')
                    emit('ready', route.old._worker.pid, route.current._worker.pid)
                    await receiver
        finally:
            await route.close()
            async_context.reset(ctx)


async def supervisor(folder, fault, recovery, lease):
    from gateway_restart import Watch
    from gateway_restart_owner import emit

    class Supervisor(Watch):
        with_lookup = (folder / 'template.json').is_file()

        async def exercise(self, port, _):
            check(os.getpgrp() == os.getpid(), 'not a private process group')
            adapter_fault = 'before-claim' if fault == 'before-claim' else 'separate-sender'
            self.owner = await asyncio.create_subprocess_exec(
                sys.executable, '-B', '-m', 'gateway_supervisor_trial', 'owner', str(port),
                'normal' if recovery else adapter_fault, pass_fds=(lease.fileno(),),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                env=sandbox(self.folder))
            owner, shape = await self.next_record('connected')
            check(owner == self.owner.pid and shape.startswith('FULL extensions '), 'owner identity')
            workers = await self.next_record('ready')
            check(len(set(workers)) == 2 and all(os.getpgid(p) == os.getpid()
                  for p in [self.owner.pid, *workers]), 'child escaped fixture')
            iid = '100000000000000002'
            if not recovery:
                form = await self.open('100000000000000001')
                await self.heartbeat()
                started = monotonic()
                await self.send(iid, form)
                if adapter_fault == 'separate-sender':
                    job = await self.next_record('offer')
                    check(job[:2] == [iid, form['custom_id']], 'wrong offer')
                    # Prepare a volatile envelope or a static template binding
                    # before accepting responsibility for the form in SQLite.
                    envelope = [started, job]
                    check(exchange('retain', envelope) == 'stored', 'missing result binding')
                    if fault != 'retained':
                        with closing(sqlite3.connect(folder / 'synthetic.sqlite3')) as db:
                            db.execute('CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT)')
                            check(stage(db, *job), 'failed to stage')
                    if fault in ('reserved', 'accepted-no-ack', 'fenced', 'confirmed'):
                        check(exchange('reserve') == 'armed', 'failed fence')
                    if fault == 'fenced':
                        check(exchange('fence') == 'fenced', 'failed dispatch boundary')
                    if fault in ('accepted-no-ack', 'confirmed'):
                        expected = 'confirmed' if fault == 'confirmed' else 'uncertain'
                        check(exchange('dispatch') == expected, 'unexpected ACK')
                check(await self.next_record('interrupt') == [adapter_fault, iid], 'fault location')
                # The worst case is an unresponsive orphan still holding the exclusive lease.
                self.owner.send_signal(signal.SIGSTOP)
                emit('checkpoint', self.owner.pid, form, shape)
                await asyncio.Event().wait()
            # The external peer explicitly redelivers the original synthetic submission.
            form = json.loads(sys.stdin.readline())
            await self.send(iid, form)
            if fault in ('before-claim', 'retained'):
                await self.result(iid)
            else:
                check(await self.next_record('suppressed') == [iid], 'ambiguous request replay')
            await self.send(iid, form)
            check(await self.next_record('suppressed') == [iid], 'duplicate reply')
            fresh = await self.open('100000000000000003')
            await self.send('100000000000000004', fresh)
            await self.result('100000000000000004')
            await self.heartbeat()
            emit('recovered', self.owner.pid, int(iid in self.replies), shape)
            await self.live.socket.close()
            check(await self.owner.wait() == 0 and not await self.owner.stdout.read(), 'late write')

    await Supervisor(str(folder), False).run(fault)


async def gone(group):
    async with asyncio.timeout(3):
        while True:
            try:
                os.killpg(group, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                # A just-killed group can remain visible until reaped on macOS.
                pass
            await asyncio.sleep(.01)


def resume():
    # Startup path, before SDK imports and before the peer can replay a form.
    state = exchange('dispatch')
    again = exchange('dispatch')
    check(exchange('drained', state, again) == 'continue', 'invalid drain')


class Mailbox:
    """Surviving volatile buffer and synthetic receiver. Count every submission."""
    def __init__(self, db):
        self.db, self.relay = db, None
        self.arrivals = []

    async def drive(self, process, restarting):
        async def put(value):
            process.stdin.write(json.dumps(value).encode() + b'\n')
            await process.stdin.drain()

        def receive(iid, payload):
            # Deliberately no receiver-side deduplication or history query.
            age = monotonic() - self.started
            self.arrivals.append((restarting, age))
            check([iid, payload] == [self.original[0], self.original[2]] and 0 <= age < 1.5,
                  'wrong or late response')
            return ['accepted', iid, fingerprint(*self.original)] if restarting else None

        while True:
            line = await process.stdout.readline()
            check(line, 'supervisor exited without evidence')
            tag, *data = json.loads(line)
            if tag == 'retain':
                check(not restarting and self.relay is None, 'duplicate retention')
                (self.started, self.original), = data
                iid, _, payload = self.original
                body = payload['data']
                check(0 <= monotonic() - self.started < 1.5 and iid == '100000000000000002'
                      and payload['type'] == 4 and body['flags'] == 64 and '公會' in body['content']
                      and body['allowed_mentions'] == {'parse': []}, 'invalid private offer')
                self.relay = PrivateRelay(self.db, self.started, self.original)
                await put('stored')
            elif tag == 'reserve':
                check(not restarting and self.relay.reserve(), 'unexpected reservation')
                await put('armed')
            elif tag == 'dispatch':
                await put(self.relay.deliver(receive) if self.relay else 'missing')
            elif tag == 'drained':
                check(restarting, 'unexpected drain')
                self.drain = data
                await put('continue')
                return
            else:
                check(tag == 'checkpoint' and not restarting, 'unexpected frame')
                return data


async def generation(folder, fault, mailbox, replay=None, *, partner=None):
    start, used = monotonic(), cpu()
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-m', 'gateway_supervisor_trial', 'child', fault,
        'first' if replay is None else 'restart', start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        env=sandbox(folder))
    group = process.pid
    stopped = False
    check(group > 1 and group != os.getpgrp(), 'wrong process group')
    try:
        async with asyncio.timeout(14):
            checkpoint = await mailbox.drive(process, replay is not None)
            if replay is not None:
                # Only now can the synthetic peer try to replay the interaction.
                process.stdin.write(json.dumps(replay).encode() + b'\n')
                await process.stdin.drain()
                event, owner, *details = json.loads(await process.stdout.readline())
            else:
                owner, form, fingerprint = checkpoint
            observed = monotonic()
            sample(fault + ('_restart' if replay else '_first'), start, used)
            if replay is not None:
                check(event == 'recovered' and await process.wait() == 0
                      and not await process.stdout.read(), 'restart failed')
                stopped = True
                await gone(group)
                return owner, observed, details[0], details[1]
            check(os.getpgid(owner) == group, 'wrong owner')
            if partner is not None:
                # No wait or recovery between the two kills.
                partner.kill()
            process.kill()
            if partner is not None:
                check(await partner.wait() == -signal.SIGKILL and not await partner.stdout.read(),
                      'relay survived or emitted extra traffic')
            check(await process.wait() == -signal.SIGKILL, 'supervisor survived')
            with (folder / 'lease').open('rb') as lock:
                check(not locked(lock), 'orphan failed to fence replacement')
            check(os.getpgid(owner) == group, 'lost group ownership')
            os.killpg(group, signal.SIGKILL)
            stopped = True
            await gone(group)
            with (folder / 'lease').open('rb') as lock:
                check(locked(lock), 'lease still held')
            return owner, observed, form, fingerprint
    except BaseException:
        if not stopped:
            with suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        await process.wait()
        raise


async def run():
    cases = {'before-claim': ('missing', 'missing', None),
             'claimed-unsent': ('confirmed', 'held', 'confirmed'),
             'reserved': ('confirmed', 'held', 'confirmed'),
             'accepted-no-ack': ('held', 'held', 'uncertain')}
    for fault, (first, again, expected) in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'supervisor-fixture').touch()
            with closing(sqlite3.connect(folder / 'synthetic.sqlite3')) as journal:
                mailbox = Mailbox(journal)
                old, start, form, shape = await generation(folder, fault, mailbox)
                new, finish, after, fresh_shape = await generation(folder, fault, mailbox, form)
            check(fresh_shape == shape, 'module set changed')
            check(new != old and finish - start < 5, 'restart budget')
            before = sum(not resumed for resumed, _ in mailbox.arrivals)
            automatic = len(mailbox.arrivals) - before
            check(mailbox.drain == [first, again] and before == int(fault == 'accepted-no-ack')
                  and automatic == int(fault in ('claimed-unsent', 'reserved'))
                  and after == int(fault == 'before-claim'),
                  'missing or repeated response')
            with closing(sqlite3.connect(folder / 'synthetic.sqlite3')) as db:
                if expected:
                    check(db.execute('SELECT state FROM jobs').fetchall() == [(expected,)], 'bad state')
                check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                      and db.execute('SELECT count(*) FROM attempts').fetchone() == (4,)
                      and db.execute('SELECT count(*) FROM forms').fetchone() == (0,), 'invalid journal')
            print('SUPERVISOR', fault, shape, 'crash 1 orphan_blocked 1 group_reaped 1 restart 1',
                  'prior_received', before, 'automatic', automatic, 'redelivery_received', after,
                  'auto_ms', round(mailbox.arrivals[0][1]*1000, 2) if automatic else 'n/a',
                  'fresh 1 duplicate 0',
                  'recovery_ms %.2f' % (1000 * (finish-start)), flush=True)


if __name__ == '__main__':
    sys.addaudithook(offline)
    if sys.argv[1:2] == ['owner']:
        root = Path(os.environ['DRINK_DATA_DIR'])
        check((root / 'supervisor-fixture').is_file(), 'missing fixture')
        asyncio.run(full_owner(root, int(sys.argv[2]), sys.argv[3]))
    elif sys.argv[1:2] == ['child']:
        root = Path(os.environ['DRINK_DATA_DIR'])
        check((root / 'supervisor-fixture').is_file(), 'missing fixture')
        with (root / 'lease').open('a+b') as lease:
            check(locked(lease), 'already running')
            if sys.argv[3] == 'restart':
                resume()
            asyncio.run(supervisor(root, sys.argv[2], sys.argv[3] == 'restart', lease))
    else:
        asyncio.run(run())
