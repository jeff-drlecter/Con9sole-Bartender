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


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'restore' / 'history.db'
        self.path.parent.mkdir()
        self.guard = Path(tmp.name) / 'retained'
        self.guard.mkdir()

    @property
    def witness(self):
        return self.guard / self.path.name

    async def boot(self, create=False):
        owner = await Switch.recover(BASE, self.path, witness=self.witness, create=create)
        self.addAsyncCleanup(owner.close)
        return owner

    async def reject_replay(self, owner):
        for receipt, raw in ((A, FIRST), (B, NEXT)):
            with self.assertRaises(ValueError):
                await owner.install(receipt, raw)

    async def test_source_pins_before_consumption(self):
        owner = await self.boot(True)
        for receipt in (replace(A, commit='0'*40), replace(A, repository='other/repo'),
                        replace(A, path=B.path), replace(A, digest=B.digest),
                        replace(A, image='1'*40), replace(A, previous=B.digest)):
            with self.assertRaises(ValueError):
                await owner.install(receipt, FIRST)
        with self.assertRaises(ValueError):
            await owner.install(A, NEXT)
        self.assertFalse(owner.used)
        await owner.install(A, FIRST)
        await owner.close()
        fresh = await self.boot()
        await fresh.install(B, NEXT)
        self.assertEqual(fresh.active, B.digest)

    async def test_probe_failure_survives_restart(self):
        owner = await self.boot(True)
        await owner.install(A, FIRST)
        with patch('rank_lab.handoff.Generation.request', side_effect=ValueError('rejected')):
            with self.assertRaises(ValueError):
                await owner.install(B, NEXT)
        await owner.close()
        fresh = await self.boot()
        await self.reject_replay(fresh)
        self.assertEqual(fresh.active, A.digest)

    async def test_missing_corrupt_or_mismatched_history_no_fresh_start(self):
        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            await self.boot()
        self.assertFalse(self.path.exists())
        owner = await self.boot(True)
        await owner.install(A, FIRST)
        with self.assertRaises(sqlite3.OperationalError):
            await self.boot()
        with self.assertRaises(FileExistsError):
            await self.boot(True)
        await owner.close()
        with self.assertRaises(ValueError):
            await Switch.recover('f'*40, self.path, witness=self.witness)
        pristine = self.path.read_bytes()
        for row, value in ((1, 'ok1'), (1, 'try1'), (2, 'try0'), (0, 'unrelated'), (2, None)):
            self.path.write_bytes(pristine)
            with sqlite3.connect(self.path) as db:
                if value is None:
                    db.execute('DELETE FROM history WHERE id=?', (row,))
                else:
                    db.execute('UPDATE history SET event=? WHERE id=?', (value, row))
            db.close()
            with self.assertRaises(ValueError):
                await self.boot()

    async def test_recheck_content_on_boot_and_late_retirement(self):
        owner = await self.boot(True)
        await owner.install(A, FIRST)
        await owner.install(B, NEXT)
        await owner._discard(owner.previous)
        await owner.close()
        with patch('rank_lab.handoff.ROOT', self.path.parent):
            (self.path.parent / 'b.rank').write_bytes(FIRST)
            with self.assertRaises(ValueError):
                await self.boot()
        fresh = await self.boot()
        rows = sample()
        self.assertEqual(await fresh.order(rows), rows[::-1])
        self.assertIsNone(fresh.previous)
        await fresh.current.close()
        self.assertEqual(await fresh.order(rows), rows)
        await fresh.close()
        empty = await self.boot()
        self.assertEqual(empty.active, BASE)
        await self.reject_replay(empty)

    async def test_process_exit_before_and_after_confirmation_and_after_rollback(self):
        # The parent test never opens the DB until the child has exited abruptly.
        import sys
        for phase, active in (('before', A), ('after', B), ('rollback', A)):
            self.path = self.path.with_name(phase + '.db')
            proc = await asyncio.create_subprocess_exec(
                sys.executable, '-I', '-B', str(ROOT / 'crash_trial.py'), phase, str(self.path),
                str(self.witness), env={}, stdin=asyncio.subprocess.DEVNULL)
            try:
                self.assertEqual(await asyncio.wait_for(proc.wait(), 10), 73)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            owner = await self.boot()
            self.assertEqual(owner.active, active.digest, phase)
            await self.reject_replay(owner)
            rows = sample()
            self.assertEqual(await owner.order(rows), rows[::-1] if active == B else rows)
            if active == B:
                await owner.current.close()
                self.assertEqual(await owner.order(rows), rows)
            await owner.close()
            again = await self.boot()
            self.assertEqual(again.active, A.digest)
            await self.reject_replay(again)
            await again.close()

    async def test_full_db_rollback_cannot_undo_promotion_or_retirement(self):
        from rank_lab.journal import SnapshotMismatch
        owner = await self.boot(True)
        await owner.install(A, FIRST)
        await owner.close()
        snap_a = self.path.read_bytes()
        owner = await self.boot()
        await owner.install(B, NEXT)
        await owner.close()
        snap_b = self.path.read_bytes()

        async def stale(snapshot):
            current = self.path.read_bytes()
            retained = self.witness.read_bytes()
            self.path.write_bytes(snapshot)
            with patch.object(Switch, '_start') as start:
                with self.assertRaises(SnapshotMismatch):
                    await self.boot()
                start.assert_not_called()
            self.assertEqual(retained, self.witness.read_bytes())
            self.assertEqual(snapshot, self.path.read_bytes())
            self.path.write_bytes(current)

        await stale(snap_a)
        owner = await self.boot()
        self.assertEqual(owner.active, B.digest)
        await owner.current.close()
        await owner.order(sample())
        await owner.close()
        await stale(snap_b)
        await stale(snap_a)
        good = await self.boot()
        self.assertEqual(good.active, A.digest)
        await self.reject_replay(good)

    async def test_equal_length_different_decision_and_missing_witness(self):
        import sqlite3
        from rank_lab.journal import SnapshotMismatch
        owner = await self.boot(True)
        await owner.install(A, FIRST)
        await owner.install(B, NEXT)
        await owner._discard(owner.current)
        await owner.close()
        with sqlite3.connect(self.witness) as db:
            db.execute("UPDATE tip SET digest='wrong-at-same-step'")
        db.close()
        with self.assertRaises(SnapshotMismatch):
            await self.boot()
        self.witness.rename(self.guard / 'offline')
        with self.assertRaises(sqlite3.OperationalError):
            await self.boot()
        self.assertFalse(self.witness.exists())
        with self.assertRaises(ValueError):
            await Switch.recover(BASE, self.path, witness=self.path.parent / 'nearby')

    async def test_checkpoint_write_failure_aborts_promotion(self):
        import sqlite3
        owner = await self.boot(True)
        await owner.install(A, FIRST)
        owner.journal.db.execute("""CREATE TRIGGER guard.reject_promotion BEFORE UPDATE ON tip
            WHEN new.step=4 BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            await owner.install(B, NEXT)
        self.assertTrue(owner.closed)
        await owner.close()
        fresh = await self.boot()
        self.assertEqual(fresh.active, A.digest)
        await self.reject_replay(fresh)


class Publication(unittest.TestCase):
    def test_historical_publisher_and_conflicting_records(self):
        from rank_lab.publisher_replay import replay
        self.assertEqual(replay(), 19)

    def test_draft_content_cannot_reuse_a_main_deployment(self):
        from rank_lab.handoff import SOURCE
        from rank_lab.publisher import audit
        from rank_lab.publisher_replay import RECORDS, STATUS_PATH
        with self.assertRaises(ValueError):
            audit(RECORDS.get, SOURCE)
        with self.assertRaises(ValueError):
            audit({**RECORDS, STATUS_PATH: []}.get, BASE)


class ExternalRecord(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from rank_lab.delivery import context
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fields = ('a'*40, '101', '1', '232558228', 'jeff-drlecter', '1057886080')
        self.scope = context(*self.fields)

    def test_mismatched_publisher_or_repository(self):
        from rank_lab.delivery import context
        for index, bad in enumerate(('bad', '0', '0', '42', 'different', '123')):
            fields = list(self.fields)
            fields[index] = bad
            with self.assertRaises(ValueError):
                context(*fields)

    async def test_per_version_signature_before_consumption(self):
        from rank_lab.delivery import Authority, SignedSwitch, issue
        from rank_lab.offhost import paths
        db, guard = paths(self.root)
        public, signatures = issue(self.scope)
        _, another = issue(self.scope)
        valid = Authority(self.scope, public, signatures)
        owner = await SignedSwitch.recover(BASE, db, witness=guard, create=True,
                                           authority=valid, expected=None)
        self.addAsyncCleanup(owner.close)
        for i, (receipt, raw) in enumerate(((A, FIRST), (B, NEXT))):
            for bad in (another, signatures[::-1], (b'', b'')):
                owner.authority = replace(valid, signatures=bad)
                with patch.object(Switch, '_start') as start, self.assertRaises(ValueError):
                    await owner.install(receipt, raw)
                start.assert_not_called()
                self.assertEqual(len(owner.used), i)
            owner.authority = valid
            await owner.install(receipt, raw)
            self.assertEqual(owner.active, receipt.digest)
        expected = owner.checkpoint()
        await owner.close()
        with self.assertRaises(ValueError):
            await Switch.recover(BASE, db, witness=guard)
        with self.assertRaises(ValueError):
            await SignedSwitch.recover(BASE, db, witness=guard, expected=expected,
                                       authority=replace(valid, signatures=another))

    async def test_both_files_restored_on_fresh_consumer(self):
        from rank_lab.offhost import produce, restore
        anchor, backup = await produce(self.scope, self.root / 'issuer')
        await restore(self.scope, self.root / 'consumer', anchor, backup)
        for i in range(3):
            changed = list(self.scope)
            changed[-1-i] = '2' if i != 2 else 'b'*40
            with self.assertRaises(AssertionError):
                await restore(tuple(changed), self.root / 'wrong', anchor, backup)
        with self.assertRaises(AssertionError):
            await restore(self.scope, self.root / 'missing', '', backup)

    async def test_other_issuer_cannot_supply_the_backup(self):
        from rank_lab.offhost import produce, restore
        anchor, _ = await produce(self.scope, self.root / 'first')
        _, unrelated = await produce(self.scope, self.root / 'second')
        with patch.object(Switch, '_start') as start, self.assertRaises(ValueError):
            await restore(self.scope, self.root / 'mixed', anchor, unrelated)
        start.assert_not_called()
