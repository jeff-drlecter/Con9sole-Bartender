"""Cross-version readiness, in-flight work and resource ownership."""
import asyncio
import signal
import unittest
from unittest.mock import patch

from features.menu_search import _matches
from features.search_handoff import LANGUAGES, TERMS
from gateway_search_pair import CASES, Cached, Pair


class PairTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pair = Pair()
        self.addAsyncCleanup(self.pair.close)
        self.assertTrue(await self.pair.old.prepare())
        self.old = self.pair.old._worker

    async def test_admission_rejects_last_probe_and_reaps_child(self):
        candidate = Cached(CASES - 1)
        self.assertFalse(await self.pair.promote(candidate))
        self.assertEqual(candidate._serial, CASES)
        self.assertIsNotNone(candidate.process.returncode)
        self.assertIs(self.pair.current, self.pair.old)
        self.assertEqual(await self.pair.lookup('IG', 'tw'), _matches('IG', 'tw'))
        self.assertEqual(self.pair.served[('indexed-v1', self.old.pid)], 1)

    async def test_cutover_waits_for_inflight_then_drains_on_close(self):
        pair = self.pair
        candidate = Cached()
        prepared, committing = asyncio.Event(), asyncio.Event()
        pending, release = asyncio.Event(), asyncio.Event()
        prepare = candidate.prepare
        read = pair.old._read

        async def notify():
            result = await prepare()
            prepared.set()
            await pending.wait()
            committing.set()
            return result

        async def hold(*args):
            reply = await read(*args)
            pending.set()
            await release.wait()
            return reply

        with patch.object(candidate, 'prepare', notify), patch.object(pair.old, '_read', hold):
            async with asyncio.TaskGroup() as group:
                promote = group.create_task(pair.promote(candidate))
                # Take process startup out of the 200 ms query deadline.
                await asyncio.wait_for(prepared.wait(), 4)
                # Simulate a query already on the old pipe before activation.
                result = group.create_task(pair.lookup('IG', 'hk'))
                await asyncio.wait_for(committing.wait(), 1)
                self.assertFalse(promote.done())
                self.assertIs(pair.current, pair.old)
                release.set()
        self.assertEqual(result.result(), _matches('IG', 'hk'))
        self.assertEqual(pair.served[('indexed-v1', self.old.pid)], 1)
        self.assertTrue(promote.result())
        for code in LANGUAGES:
            for text in TERMS:
                self.assertEqual(await pair.lookup(text, code), _matches(text, code))
        self.assertEqual(pair.served[('cached-v2', candidate.process.pid)], CASES)
        self.assertEqual(pair.local, 0)
        await pair.close()
        self.assertIsNotNone(candidate.process.returncode)
        self.assertIsNotNone(self.old.returncode)
        self.assertFalse(await pair.promote(Cached()))

    async def test_cancel_warmup_preserves_v1(self):
        candidate = Cached()
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.Event().wait()

        with patch.object(candidate, '_read', hold):
            task = asyncio.create_task(self.pair.promote(candidate))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(candidate.process.returncode)
        self.assertIs(self.pair.current, self.pair.old)
        self.assertIsNone(self.old.returncode)
        self.assertTrue(await self.pair.promote(Cached()))

    async def test_no_rollback_target_no_promotion(self):
        candidate = Cached()
        self.old.kill()
        await self.old.wait()
        self.assertFalse(await self.pair.promote(candidate))
        self.assertIsNone(candidate.process)
        self.assertEqual(await self.pair.lookup('IG', 'hk'), _matches('IG', 'hk'))
        self.assertEqual(self.pair.local, 1)

    async def test_concurrent_promotion_and_unlisted_input(self):
        candidates = Cached(), Cached()
        results = await asyncio.gather(*(self.pair.promote(c) for c in candidates))
        self.assertEqual(sorted(results), [False, True])
        self.assertIsNone(candidates[results.index(False)].process)
        with patch.object(self.pair, '_attempt', side_effect=AssertionError('unexpected IPC')):
            self.assertEqual(await self.pair.lookup('private input', 'tw'), _matches('private input', 'tw'))
        self.assertEqual(self.pair.served.total(), 0)

    async def test_stalled_rollback_target_cannot_be_promoted_over(self):
        candidate = Cached()
        self.old.send_signal(signal.SIGSTOP)
        self.assertFalse(await self.pair.promote(candidate))
        self.assertEqual(candidate._serial, CASES)
        self.assertIsNotNone(candidate.process.returncode)
        self.assertIsNotNone(self.old.returncode)
        self.assertIs(self.pair.current, self.pair.old)
        self.assertEqual(self.pair.served.total(), 0)
        self.assertEqual(await self.pair.lookup('IG', 'tw'), _matches('IG', 'tw'))
        self.assertEqual(self.pair.local, 1)
