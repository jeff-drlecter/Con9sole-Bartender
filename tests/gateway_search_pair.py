"""Isolated two-worker pilot. Only the test container mounts this module."""
import asyncio
from collections import Counter
from hashlib import sha256
from pathlib import Path
import signal
import sys
from unittest.mock import patch

from features.menu_search import _matches
from features.search_handoff import LANGUAGES, TERMS, WORKER, SearchHandoff
from gateway_search_peer import require

PROGRAM = Path(__file__).resolve().with_name('gateway_cached_worker.py')
CASES = len(LANGUAGES) * len(TERMS)


class Cached(SearchHandoff):
    version = 'cached-v2'

    def __init__(self, compatible=None):
        super().__init__()
        self.compatible = compatible
        self.process = None

    async def _spawn(self):
        args = [] if self.compatible is None else [str(self.compatible)]
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, '-ISB', str(PROGRAM), *args, env={}, cwd=PROGRAM.parent,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=1024)
        return self.process


class Pair:
    """Serialize the switch with in-flight IPC, never with candidate warmup."""
    def __init__(self):
        self.old = SearchHandoff()
        self.current = self.old
        self.served = Counter()
        self.local = 0
        self._admin = asyncio.Lock()
        self._routing = asyncio.Lock()
        self._closed = False

    def ready(self):
        process = self.old._worker
        return not self._closed and process is not None and process.returncode is None

    async def promote(self, candidate):
        async with self._admin:
            if not self.ready() or self.current is not self.old:
                return False
            try:
                if not await candidate.prepare():
                    return False
                async with self._routing:
                    if not self.ready() or candidate.process.returncode is not None:
                        return False
                    # A live PID is not a usable rollback target. Verify v1's
                    # pipe with a fixture after draining the in-flight request.
                    # This probe is never counted as a successful user search.
                    probe = await self.old.try_worker(TERMS[0], LANGUAGES[0])
                    if (probe != _matches(TERMS[0], LANGUAGES[0]) or not self.ready()
                            or candidate.process.returncode is not None):
                        return False
                    self.current = candidate
                    return True
            finally:
                if self.current is not candidate:
                    await candidate.close()

    async def lookup(self, text, code):
        if text not in TERMS or code not in LANGUAGES or self._closed:
            return _matches(text, code)
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            async with asyncio.timeout_at(start + .2):
                async with self._routing:
                    if self.current is not self.old:
                        worker = self.current
                        # Reserve time for fallback. A queued request with little
                        # time left may skip the candidate without discarding it.
                        if loop.time() < start + .1:
                            try:
                                async with asyncio.timeout_at(start + .1):
                                    result = await self._attempt(worker, text, code)
                            except TimeoutError:
                                result = None
                            finally:
                                if worker._worker is None:
                                    self.current = self.old
                            if result is not None:
                                return result
                    result = await self._attempt(self.old, text, code)
                    if result is not None:
                        return result
        except TimeoutError:
            pass
        self.local += 1
        return _matches(text, code)

    async def _attempt(self, worker, text, code):
        child = worker._worker
        result = await worker.try_worker(text, code)
        if result is not None:
            self.served[worker.version, child.pid] += 1
        return result

    async def close(self):
        self._closed = True
        async with self._admin, self._routing:
            try:
                if self.current is not self.old:
                    await self.current.close()
            finally:
                self.current = self.old
                await self.old.close()


async def exercise_pair(cog, forms, burst, original, peer, count, sample):
    """Drive the same SDK form via the same Gateway. Fail on silent local fallback."""
    first = sha256(WORKER.read_bytes()).hexdigest()
    second = sha256(PROGRAM.read_bytes()).hexdigest()
    require(first == 'ec1165c3612c4629cc2124197f242c648090e6fc1b3418da4dda7f5c1951b517',
            'unexpected v1 artifact')
    require(first != second, 'same worker file')
    print('PAIR_ARTIFACTS indexed-v1', first, 'cached-v2', second, flush=True)
    pair = Pair()
    cog.search_ranker = pair
    phases = 0

    async def check(opened, worker, phase):
        nonlocal phases
        before = pair.served.copy()
        child = worker._worker
        require(await burst(opened) == original, 'wrong text or actions')
        require(pair.served - before == Counter({(worker.version, child.pid): count}),
                'response attributed to wrong process')
        require(pair.old._worker is old and old.returncode is None and not pair.local,
                'old worker changed or local fallback masked a failure')
        phases += 1
        print('PAIR', phase, worker.version, 'pid', child.pid, 'verified', count, flush=True)

    try:
        require(await pair.old.prepare(), 'v1 startup')
        old = pair.old._worker
        await check(await forms(), pair.old, 'baseline')
        incompatible = Cached(0)
        require(not await pair.promote(incompatible), 'incompatible response admitted')
        require(incompatible._serial == 1 and incompatible.process.returncode is not None,
                'missing protocol rejection or child leak')
        require(pair.current is pair.old, 'v1 displaced')
        await check(await forms(), pair.old, 'incompatible-rejected')

        for fault in ('drift', 'exit', 'stall'):
            candidate = Cached(CASES + count if fault == 'drift' else None)
            opened = await forms()
            if fault == 'drift':
                # Pause the last preflight response to make overlap deterministic.
                started, release = asyncio.Event(), asyncio.Event()
                read = candidate._read

                async def wait_last(*args):
                    serial, line = await read(*args)
                    if serial == CASES:
                        started.set()
                        await release.wait()
                    return serial, line

                with patch.object(candidate, '_read', wait_last):
                    async with asyncio.TaskGroup() as tasks:
                        task = tasks.create_task(pair.promote(candidate))
                        await asyncio.wait_for(started.wait(), 2)
                        require(pair.current is pair.old, 'premature promotion')
                        await check(await forms(), pair.old, 'overlap')
                        release.set()
                    require(task.result(), 'preflight failed')
            else:
                require(await pair.promote(candidate), 're-admission failed')
            new = candidate.process
            require(old.pid != new.pid and pair.current is candidate and candidate._serial == CASES,
                    'candidate identity or coverage')
            await check(opened, candidate, 'pre-switch-form')
            if sample:
                sample()
            opened = await forms()
            arrivals = len(peer.acks)
            if fault == 'exit':
                new.kill()
                await new.wait()
            elif fault == 'stall':
                new.send_signal(signal.SIGSTOP)
            await check(opened, pair.old, fault)
            require(new.returncode is not None and pair.current is pair.old, 'failed rollback')
            require(candidate._serial == CASES + count + 1, 'repeated failed attempt')
            if fault == 'stall':
                require(len(peer.acks) > arrivals, 'no heartbeat during blocked read')
            await check(await forms(), pair.old, 'after-' + fault)
        require(phases == 12, 'cross-version phase count')
        # Destructive only to our own synthetic subprocess at the end of the trial.
        old.send_signal(signal.SIGSTOP)
        blocked = Cached()
        require(not await pair.promote(blocked), 'stalled rollback target allowed switch')
        require(blocked._serial == CASES and blocked.process.returncode is not None
                and old.returncode is not None and pair.current is pair.old, 'blocked switch cleanup')
        print('PAIR_BLOCKED stalled_v1 rejected_after', CASES, 'both_reaped', flush=True)
        print('PAIR_TOTAL submits', phases * count, 'local_fallback', pair.local,
              'v1_verified', pair.served[pair.old.version, old.pid],
              'v2_verified', sum(n for (v, _), n in pair.served.items() if v == Cached.version),
              flush=True)
    finally:
        await pair.close()
    require(old.returncode is not None, 'old child leaked')
    return phases


async def exercise_double_failure(cog, forms, burst, original, peer, count, sample):
    """Use the built-in calculation only after proving actual v2 traffic."""
    for fault in ('double-exit', 'double-stall'):
        pair = Pair()
        cog.search_ranker = pair
        candidate = Cached()
        try:
            require(await pair.old.prepare() and await pair.promote(candidate), 'pair startup')
            children = pair.old._worker, candidate.process
            require(await burst(await forms()) == original, 'v2 response')
            before = pair.served.copy()
            require(before == Counter({(candidate.version, children[1].pid): count}), 'v2 not serving')
            opened = await forms()
            arrivals = len(peer.acks)
            start = asyncio.get_running_loop().time()
            for child in children:
                child.send_signal(signal.SIGSTOP if fault == 'double-stall' else signal.SIGKILL)
            if fault == 'double-exit':
                await asyncio.gather(*(child.wait() for child in children))
            require(await burst(opened) == original, 'fallback on old forms')
            elapsed = (asyncio.get_running_loop().time() - start) * 1000
            require(all(child.returncode is not None for child in children), 'live failed worker')
            require(pair.local == count and pair.current is pair.old, 'first batch not local')
            if fault == 'double-stall':
                require(len(peer.acks) > arrivals, 'heartbeat lost during double stall')
            require(await burst(await forms()) == original, 'follow-up batch')
            require(pair.local == 2 * count and pair.served == before, 'incorrect accounting')
            # One finite rewarm attempt, after the failed processes have been reaped.
            replacement = Cached()
            require(await pair.old.prepare() and await pair.promote(replacement), 'recovery failed')
            require(await burst(await forms()) == original, 'recovery output')
            require(pair.served - before == Counter({(replacement.version, replacement.process.pid): count})
                    and pair.local == 2 * count, 'replacement not serving')
            if sample:
                sample()
            print('DOUBLE', fault, 'local', 2*count, 'restored', count,
                  'first_batch_ms %.2f' % elapsed, flush=True)
        finally:
            await pair.close()
    return 8
