"""Kill real sender processes. The mock receiver counts every frame without dedup."""
import asyncio
from contextlib import asynccontextmanager, closing
import json
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
from time import monotonic

from gateway_restart import Watch, cleanup_group
from gateway_search_peer import require
from gateway_search_trial import memory
from gateway_sender import fingerprint, stage

PROGRAM = Path(__file__).resolve().with_name('gateway_sender.py')


async def put(process, value):
    process.stdin.write(json.dumps(value).encode() + b'\n')
    await process.stdin.drain()


async def read(process, tag, iid):
    data = json.loads(await process.stdout.readline())
    require(data[:2] == [tag, iid], 'unexpected sender event')
    return data[2:]


@asynccontextmanager
async def sender(folder, job):
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-ISB', str(PROGRAM), cwd=folder, env={},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        await put(process, job)
        await read(process, 'ready', job[0])
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        process.stdin.close()
        require(not await process.stdout.read(), 'unexpected additional submission')


class SenderWatch(Watch):
    cases = ('queued', 'reserved', 'dropped', 'lost-ack', 'wrong-ack', 'late', 'confirmed', 'fresh')

    async def exercise(self, port, fault):
        await self.start(port, 'separate-sender')
        with closing(sqlite3.connect(Path(self.folder) / 'synthetic.sqlite3')) as db:
            db.execute('CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT)')
            for index, case in enumerate(self.cases):
                form = await self.open(str(100000000000000001 + 2*index))
                iid = str(100000000000000002 + 2*index)
                self.started = monotonic()
                await self.send(iid, form)
                job = await self.next_record('offer')
                key, name, payload = job
                body = payload['data']
                require(key == iid and name == form['custom_id'] and payload['type'] == 4
                        and '公會' in body['content'] and body['flags'] & 64
                        and not body['allowed_mentions']['parse'], 'invalid offer')
                require(await self.next_record('interrupt') == ['separate-sender', iid], 'owner')
                require(stage(db, *job) and not stage(db, *job), 'bad enqueue')
                await self.interrupt_sender(db, job, case)
                await self.send(iid, form)
                require(await self.next_record('suppressed') == [iid], 'owner replayed')
            await self.heartbeat()
        await self.live.socket.close()
        require(await self.owner.wait() == 0 and not await self.owner.stdout.read(), 'owner errors')
        await cleanup_group(self.owner.pid, force=False)
        self.groups.remove(self.owner.pid)
        require(len(self.connections) == 1 and not self.overlap, 'gateway changed')

    async def interrupt_sender(self, db, job, case):
        iid, name, payload = job
        digest = fingerprint(*job)
        submitted, received = [], []

        async def submit(process):
            await put(process, 'continue')
            frame, = await read(process, 'submit', iid)
            submitted.append(frame)
            require(frame == payload, 'changed response')
            return frame

        async def ack(process, valid=True):
            await put(process, ['accepted', iid if valid else 'wrong-id', digest])
            require(await read(process, 'settled', iid) == [valid], 'unexpected acknowledgement')

        async with sender(self.folder, job) as first:
            if self.limited and case == 'queued':
                memory()
            if case != 'queued':
                await put(first, 'continue')
                await read(first, 'reserved', iid)
                if case != 'reserved':
                    frame = await submit(first)
                    if case not in ('dropped', 'late'):
                        received.append(frame)
                    if case in ('confirmed', 'fresh', 'wrong-ack'):
                        await ack(first, case != 'wrong-ack')
            start = monotonic()
            if case != 'fresh':
                first.kill()
                require(await first.wait() == -signal.SIGKILL, 'sender survived')
            else:
                await put(first, 'done')
                require(await first.wait() == 0, 'fresh request failed')

        def state():
            return db.execute('SELECT state FROM jobs WHERE iid=?', (iid,)).fetchone()[0]

        prior = state()
        # The surviving supervisor resubmits the same in-memory job. Only the
        # sender's committed state, never receiver telemetry, determines eligibility.
        for attempt in range(2):
            async with sender(self.folder, job) as replacement:
                require(replacement.pid != first.pid, 'sender not replaced')
                await put(replacement, 'continue')
                if case == 'queued' and attempt == 0:
                    await read(replacement, 'reserved', iid)
                    received.append(await submit(replacement))
                    await ack(replacement)
                    await put(replacement, 'done')
                else:
                    await read(replacement, 'held', iid)
                require(await replacement.wait() == 0, 'bad recovery exit')
        if case == 'late':
            received.extend(submitted)
        expected = 'confirmed' if case in ('queued', 'confirmed', 'fresh') else 'uncertain'
        require(state() == expected, 'incorrect final state')
        require(len(submitted) == (0 if case == 'reserved' else 1), 'submit count')
        require(len(received) == (0 if case in ('reserved', 'dropped') else 1), 'receipt count')
        print('SENDER', case, 'before', prior, 'after', state(), 'submitted', len(submitted),
              'received', len(received), 'two_rechecks_ms %.2f' % ((monotonic()-start)*1000), flush=True)


async def main(limited):
    with tempfile.TemporaryDirectory() as folder:
        await SenderWatch(folder, limited).run('sender')
    if limited:
        memory()


if __name__ == '__main__':
    asyncio.run(main(limited=sys.argv[1:] == ['--limited']))
