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
        async def exercise(self, port, _):
            check(os.getpgrp() == os.getpid(), 'not a private process group')
            self.owner = await asyncio.create_subprocess_exec(
                sys.executable, '-B', '-m', 'gateway_supervisor_trial', 'owner', str(port),
                'normal' if recovery else fault, pass_fds=(lease.fileno(),),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                env=sandbox(self.folder))
            owner, fingerprint = await self.next_record('connected')
            check(owner == self.owner.pid and fingerprint.startswith('FULL extensions '), 'owner identity')
            workers = await self.next_record('ready')
            check(len(set(workers)) == 2 and all(os.getpgid(p) == os.getpid()
                  for p in [self.owner.pid, *workers]), 'child escaped fixture')
            iid = '100000000000000002'
            if not recovery:
                form = await self.open('100000000000000001')
                await self.heartbeat()
                await self.send(iid, form)
                if fault == 'accepted-no-ack':
                    await self.result(iid)
                check(await self.next_record('interrupt') == [fault, iid], 'fault location')
                # The worst case is an unresponsive orphan still holding the exclusive lease.
                self.owner.send_signal(signal.SIGSTOP)
                emit('checkpoint', self.owner.pid, form, int(iid in self.replies), fingerprint)
                await asyncio.Event().wait()
            # The external peer explicitly redelivers the original synthetic submission.
            form = json.loads(sys.stdin.readline())
            await self.send(iid, form)
            if fault == 'before-claim':
                await self.result(iid)
            else:
                check(await self.next_record('suppressed') == [iid], 'ambiguous request replay')
            await self.send(iid, form)
            check(await self.next_record('suppressed') == [iid], 'duplicate reply')
            fresh = await self.open('100000000000000003')
            await self.send('100000000000000004', fresh)
            await self.result('100000000000000004')
            await self.heartbeat()
            emit('recovered', self.owner.pid, int(iid in self.replies), fingerprint)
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


async def generation(folder, fault, replay=None):
    # No process-manager import of the Bot. Only the test peer holds a form for replay.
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
        if replay is not None:
            process.stdin.write(json.dumps(replay).encode() + b'\n')
            await process.stdin.drain()
        async with asyncio.timeout(14):
            line = await process.stdout.readline()
            check(line, 'supervisor exited without evidence')
            event, owner, *details = json.loads(line)
            observed = monotonic()
            sample(fault + ('_restart' if replay else '_first'), start, used)
            if replay is not None:
                check(event == 'recovered' and await process.wait() == 0
                      and not await process.stdout.read(), 'restart failed')
                stopped = True
                await gone(group)
                return owner, observed, details[0], details[1]
            check(event == 'checkpoint' and os.getpgid(owner) == group, 'wrong owner')
            form, received, fingerprint = details
            process.kill()
            check(await process.wait() == -signal.SIGKILL, 'supervisor survived')
            with (folder / 'lease').open('rb') as lock:
                check(not locked(lock), 'orphan failed to fence replacement')
            check(os.getpgid(owner) == group, 'lost group ownership')
            os.killpg(group, signal.SIGKILL)
            stopped = True
            await gone(group)
            with (folder / 'lease').open('rb') as lock:
                check(locked(lock), 'lease still held')
            return owner, observed, received, form, fingerprint
    except BaseException:
        if not stopped:
            with suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        await process.wait()
        raise


async def run():
    for fault in ('before-claim', 'claimed-unsent', 'accepted-no-ack'):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / 'supervisor-fixture').touch()
            old, start, before, form, shape = await generation(folder, fault)
            new, finish, after, fresh_shape = await generation(folder, fault, form)
            check(fresh_shape == shape, 'module set changed')
            check(new != old and finish - start < 5, 'restart budget')
            check(before == int(fault == 'accepted-no-ack') and after == int(fault == 'before-claim'),
                  'missing or repeated response')
            with closing(sqlite3.connect(folder / 'synthetic.sqlite3')) as db:
                check(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
                      and db.execute('SELECT count(*) FROM attempts').fetchone() == (4,)
                      and db.execute('SELECT count(*) FROM forms').fetchone() == (0,), 'invalid journal')
            print('SUPERVISOR', fault, shape, 'crash 1 orphan_blocked 1 group_reaped 1 restart 1',
                  'prior_received', before, 'redelivery_received', after, 'fresh 1 duplicate 0',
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
            asyncio.run(supervisor(root, sys.argv[2], sys.argv[3] == 'restart', lease))
    else:
        asyncio.run(run())
