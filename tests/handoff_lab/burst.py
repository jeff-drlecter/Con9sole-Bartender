"""Run the actual #406 search switch, Gateway loop and SQLite paths together."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sys
import tempfile
import time

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))
from effects import Effects, USERS
from fixture import build
from heartbeat import loopback
from limits import MIB, inspect, require
import run

EXPECTED = ('ok', 'rejected', 'not-ready', 'exited', 'wrong-id', 'wrong-result', 'timeout', 'ok')


class Burst:
    """One Gateway dispatch per request. Hold all calls at a common start barrier."""
    def __init__(self, effects, writer):
        self.writer = writer
        self.effects = effects
        self.seen = 0
        self.pending = []

    def dispatch(self, data):
        seq = data['request']
        require(seq == self.seen, 'lost or duplicate dispatch')
        self.seen += 1
        self.pending.append(asyncio.create_task(self.handle(seq, data['user'])))

    async def handle(self, seq, user):
        self.entered += 1
        if self.entered == run.N:
            self.ready.set()
        await self.ready.wait()
        # Two requests per synthetic member race for the same XP and share receipts.
        return await asyncio.to_thread(self.effects.award, user, seq % run.COUNT >= run.N)

    async def exercise(self, peer, reader, reference, trial, wave):
        self.ready = asyncio.Event()
        self.entered = 0
        self.pending.clear()
        start = time.monotonic()
        first = trial * run.COUNT + wave * run.N
        for seq in range(first, first+run.N):
            data = dict(request=seq, user=trial*USERS + seq % USERS + 1)
            await peer.socket.send_json(dict(op=0, t='LAB_ACTION', s=seq, d=data))
        await self.ready.wait()
        require(self.entered == len(self.pending) == run.N == USERS*2, 'missing concurrency')
        # The original socket protocol is ordered. Pipeline only pure search work.
        for seq in range(first, first+run.N):
            self.writer.write(f'{seq}\n'.encode())
        await self.writer.drain()
        mode = run.MODES[trial]
        end = run.COUNT if mode == 'healthy' else run.N if mode.endswith('-start') else run.FAULT
        for seq in range(first, first+run.N):
            number, paths, source, status = json.loads(await reader.readline())
            step = seq % run.COUNT
            require(number == seq and paths == reference[seq % run.N], 'incorrect search result')
            require(source == ('B' if run.N <= step < end else 'A'), 'wrong search route')
            require(status == ('ok' if step < end else EXPECTED[trial]), 'wrong fault response')
        awards = sum(await asyncio.gather(*self.pending))
        require(awards == (2*USERS if wave == 0 else 0), 'unexpected XP under replay')
        self.effects.awards += awards
        return 1000 * (time.monotonic() - start)


async def trials(peer, burst, reader, reference, linux):
    effects = burst.effects
    timings = []
    for trial, mode in enumerate(run.MODES):
        members = range(1+trial*USERS, 1+(trial+1)*USERS)
        timings.append(await burst.exercise(peer, reader, reference, trial, 0))
        pending = await effects.start(members)
        try:
            start = len(peer.acks)
            for wave in (1, 2):
                timings.append(await burst.exercise(peer, reader, reference, trial, wave))
                await effects.replay(members)
            overlap = len(peer.acks) - start
            if mode in ('stuck-start', 'stall'):
                require(overlap >= 2, 'no heartbeat progress during blocked candidate')
            require(not any(task.done() for task in pending), 'notification not in flight')
        finally:
            await effects.finish(pending)
        await effects.reopen()
        await effects.replay(members)
        for wave in (3, 4, 5):
            timings.append(await burst.exercise(peer, reader, reference, trial, wave))
        require(max(timings[-6:]) < 1500, 'wave above 1.5s lab budget')
        print('BURST', trial, mode, 'pending_at_switch', len(pending), 'acks_waves_1_2', overlap,
              'wave_max_ms %.2f' % max(timings[-6:]), flush=True)
        if linux:
            inspect()
    require(burst.seen == len(run.MODES)*run.COUNT, 'dispatch count')
    await asyncio.to_thread(effects.verify, USERS*len(run.MODES))
    print('CONCURRENT dispatched', burst.seen, 'in_flight', run.N,
          'users_per_wave', USERS, 'ledger_reopens', effects.reopens,
          'wave_p95_ms %.2f' % sorted(timings)[(95*len(timings)-1)//100], flush=True)


async def test(temp, linux):
    build(ROOT, temp)
    for module in ('community_levels.py', 'welcome_reminders.py'):
        (temp/'features'/module).write_bytes((ROOT/'features'/module).read_bytes())
    lookup = run.load(str(temp))
    reference = [lookup(*case) for case in run.CASES]
    effects = Effects(ROOT, temp)
    client, server = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=client)
    # The synchronous IPC adapter stays off the Gateway loop. B is a separate process.
    owner = asyncio.create_task(asyncio.to_thread(run.gateway, server.detach(), str(temp), lookup))
    try:
        require(json.loads(await reader.readline()) == 'ready', 'search unavailable')
        burst = Burst(effects, writer)
        if linux:
            padding = b'x' * max(0, 180*MIB - inspect())
            require(inspect() >= 175*MIB, 'insufficient synthetic pressure')
            print('CONCURRENT padding_bytes', len(padding), flush=True)
        async with loopback(burst.dispatch) as (peer, gateway, receiver):
            await trials(peer, burst, reader, reference, linux)
            await peer.check(gateway, receiver, burst.seen-1)
        if linux:
            inspect()
    finally:
        writer.close()
        await writer.wait_closed()
        # Preserve the primary failure if closing the pipe interrupts a pending read.
        if sys.exc_info()[0] is None:
            await owner
        else:
            await asyncio.gather(owner, return_exceptions=True)


if __name__ == '__main__':
    require(sys.argv[1:] in (['linux'], ['local']), 'choose linux or local')
    linux = sys.argv[1] == 'linux'
    if linux:
        inspect()
    with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(6) as pool:
        with asyncio.Runner() as runner:
            runner.get_loop().set_default_executor(pool)
            runner.run(asyncio.wait_for(test(Path(directory), linux), timeout=40))
