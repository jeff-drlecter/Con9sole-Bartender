import asyncio
from dataclasses import replace
from itertools import product
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rank_lab.handoff import A, B, BASE, ROOT, Switch, decode, table

FIRST = (ROOT / 'a.rank').read_bytes()
NEXT = (ROOT / 'b.rank').read_bytes()


def sample():
    return [SimpleNamespace(score=2, path='x → y'), SimpleNamespace(score=2, path='x')]


class Domain(unittest.TestCase):
    def test_ack_before_stop_or_after_rollback_cannot_cover_a_stall(self):
        from rank_gateway_trial import pause_acks
        with self.assertRaises(AssertionError):
            pause_acks([1.0, 1.01, 1.20, 1.21], 1.01, 1.20)
        self.assertEqual(pause_acks([1.0, 1.08, 1.14, 1.21], 1.01, 1.20), 2)

    def test_all_input_symbols_and_primary_scores(self):
        a, b = table(FIRST), table(NEXT)
        for left, right in product(range(24), repeat=2):
            self.assertEqual(a[left] > a[right], left // 8 > right // 8)
            self.assertEqual(b[left] > b[right], (left // 8, -(left % 8))
                             > (right // 8, -(right % 8)))

    def test_bounds_and_bad_programs(self):
        for raw in (b'', b'score', b'score 8\n', b'score sub\n', b'depth\n',
                    b'score 4 mul depth sub\n', b'load\n', b'call\n', b'8 '*33+b'\n',
                    b'score 8 mul 8 mul 8 mul 8 mul\n', b'score 1 1 1 1 add add add add\n'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                table(raw)

    def test_permutation_and_correlation(self):
        for line in (b'4 1 0\n', b'3 0 1\n', b'3 1 1\n', b'3 1\n', b'3 2 0\n', b''):
            with self.assertRaises(ValueError):
                decode(line, 3, [1, 0], table(NEXT))


class Release(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = Switch(BASE)
        self.addAsyncCleanup(self.owner.close)

    async def test_bad_lineage_and_tamper(self):
        for receipt, raw in ((B, NEXT), (replace(A, image='0'*40), FIRST), (A, NEXT),
                             (replace(A, previous='1'*40), FIRST), (A, FIRST + b'\n')):
            with self.assertRaises(ValueError):
                await self.owner.install(receipt, raw)
            self.assertEqual(self.owner.active, BASE)
        await self.owner.install(A, FIRST)
        with self.assertRaises(ValueError):
            await self.owner.install(B, FIRST)
        self.assertEqual(self.owner.active, A.digest)

    async def test_simultaneous_install_and_replay(self):
        await self.owner.install(A, FIRST)
        results = await asyncio.gather(*(self.owner.install(B, NEXT) for _ in range(2)),
                                       return_exceptions=True)
        self.assertEqual(results.count(None), 1)
        self.assertEqual(sum(isinstance(r, ValueError) for r in results), 1)
        await self.owner.current.close()
        rows = sample()
        self.assertEqual(await self.owner.order(rows), rows)
        self.assertEqual(self.owner.active, A.digest)
        with self.assertRaises(ValueError):
            await self.owner.install(B, NEXT)

    async def test_parallel_order_and_both_workers_exit(self):
        await self.owner.install(A, FIRST)
        await self.owner.install(B, NEXT)
        cases = [sample()[::step] for step in (1, -1) * 8]
        results = await asyncio.gather(*(self.owner.order(case) for case in cases))
        for before, after in zip(cases, results):
            self.assertEqual(after, sorted(before, key=lambda row: len(row.path)))
            self.assertEqual(set(map(id, before)), set(map(id, after)))
        self.assertEqual(self.owner.fallbacks, 0)
        await self.owner.previous.close()
        await self.owner.current.close()
        self.assertIs(await self.owner.order(cases[0]), cases[0])
        self.assertEqual(self.owner.active, BASE)

    async def test_stale_old_generation_cannot_drop_new(self):
        await self.owner.install(A, FIRST)
        old = self.owner.current
        await self.owner.install(B, NEXT)
        await self.owner._discard(old)
        self.assertEqual(self.owner.active, B.digest)
        rows = sample()
        self.assertEqual(await self.owner.order(rows), rows[::-1])
        await self.owner.close()
        self.assertIs(await self.owner.order(rows), rows)

    async def test_late_failure_respects_the_pinned_request(self):
        await self.owner.install(A, FIRST)
        entered, resume = asyncio.Event(), asyncio.Event()

        async def interrupted(batch):
            entered.set()
            await resume.wait()
            raise OSError('late failure on A')

        rows = sample()
        with patch.object(self.owner.current, 'request', interrupted):
            pending = asyncio.create_task(self.owner.order(rows))
            await asyncio.wait_for(entered.wait(), 1)
            await self.owner.install(B, NEXT)
            resume.set()
            self.assertEqual(await pending, rows)
        self.assertEqual(self.owner.active, B.digest)
        self.assertEqual(await self.owner.order(rows), rows[::-1])

    async def test_rejected_stage_keeps_previous_live(self):
        await self.owner.install(A, FIRST)
        with patch('rank_lab.handoff.Generation.request', side_effect=ValueError('bad probe')):
            with self.assertRaises(ValueError):
                await self.owner.install(B, NEXT)
        self.assertEqual(self.owner.active, A.digest)
        rows = sample()
        self.assertEqual(await self.owner.order(rows), rows)
        self.assertEqual(self.owner.fallbacks, 0)

    async def test_wrong_worker_order_is_discarded(self):
        await self.owner.install(A, FIRST)
        await self.owner.install(B, NEXT)
        rows = sample()
        child = self.owner.current.proc
        with patch.object(child.stdout, 'readline', return_value=b'2 0 0\n'):
            self.assertEqual(await self.owner.order(rows), rows)
        self.assertIsNotNone(child.returncode)
        self.assertEqual(self.owner.active, A.digest)
