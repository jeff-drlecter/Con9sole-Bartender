"""Synthetic, single-machine observations only. No Discord, Fly or persistent data."""
import asyncio
import io
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, patch

from core import voice_probe_ipc as ipc


RUNNING = 'a' * 40
MACHINE = '12def123456789'
GUILD = 626378673523785731
ARGS = ['--phase', 'compare', '--candidate', 'b' * 40, '--running', RUNNING,
        '--machine', MACHINE, '--attempt', '1']


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))
        self.path = Path(root) / 'voice' / 'probe.sock'
        self.enterContext(patch.object(ipc, '_PATH', self.path))
        self.enterContext(patch.object(ipc, '_UID', os.geteuid()))
        self.enterContext(patch.dict(os.environ, APP_COMMIT=RUNNING, FLY_MACHINE_ID=MACHINE))
        if sys.platform != 'linux':
            self.enterContext(patch.object(socket, 'SO_PEERCRED', 17, create=True))
            self.enterContext(patch.object(ipc, '_peer_uid', return_value=os.geteuid()))
        self.read = AsyncMock(return_value=0)

    async def start(self, guild=GUILD):
        probe = await ipc.start_probe(self.read, running=RUNNING, machine=MACHINE, guild_id=guild)
        self.addAsyncCleanup(probe.close)
        return probe

    async def cli(self, args=ARGS, expected=None):
        out = io.StringIO()
        with redirect_stdout(out):
            code = await asyncio.to_thread(ipc.main, args)
        self.assertEqual(code, int(expected is None))
        if expected is None:
            self.assertEqual(out.getvalue(), '{"covered":false,"humans":null}\n')
        else:
            self.assertEqual(out.getvalue(), '{"covered":true,"humans":%d}\n' % expected)

    @unittest.skipUnless(sys.platform == 'linux' and os.geteuid() != 0,
                         'requires an unprivileged Linux runner for real SO_PEERCRED')
    async def test_linux_real_kernel_credentials(self):
        probe = await self.start()
        await self.cli(expected=0)
        await probe.close()
        self.assertFalse(probe.clients)
        self.assertFalse(self.path.exists())

    async def test_each_phase_observes_again_busy_is_valid(self):
        await self.start()
        self.read.side_effect = [0, 1, 2, 0]
        for phase, count in zip(('premerge', 'preflight', 'after-backup', 'compare'), (0, 1, 2, 0)):
            await self.cli(['--phase', phase, *ARGS[2:]], expected=count)
        self.assertEqual(self.read.await_count, 4)

    async def test_paired_cli_and_single_use_across_clients(self):
        probe = await ipc.start_probe(self.read, running=RUNNING, machine=MACHINE,
                                      guild_id=GUILD, revision=lambda: 3)
        self.addAsyncCleanup(probe.close)
        context = ['b'*40, RUNNING, MACHINE, '123.1', 'c'*32]
        first = ['preflight', *context, 'd'*32]
        last = ['after-backup', *context, 'e'*32]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(await asyncio.to_thread(ipc.main, ['--pair', *first]), 0)
        self.assertEqual(out.getvalue().encode(), ipc.pair_request(*first) + b' 0\n')
        async def exchange(args):
            try:
                return await ipc._exchange(ipc.pair_request(*args))
            except asyncio.IncompleteReadError:
                return None  # an invalid request closes the socket without a frame

        manual = asyncio.create_task(exchange(['manual', *context, 'f'*32]))
        async with asyncio.timeout(2):
            while probe.pending_manual() is None:
                await asyncio.sleep(.01)
        self.assertTrue(probe.confirm_manual(probe.pending_manual(), ipc.monotonic()))
        self.assertEqual(await manual, 0)
        results = await asyncio.gather(exchange(last), exchange(last))
        self.assertCountEqual(results, [0, None])
        self.assertIsNone(await exchange(first))
        self.assertEqual(self.read.await_count, 2)

    async def test_legacy_runner_cannot_skip_manual(self):
        probe = ipc._Probe(self.read, RUNNING, MACHINE, lambda: 3)
        ctx = ['b'*40, RUNNING, MACHINE, '123.1', 'c'*32]
        self.assertEqual(await probe.sample(ipc.pair_request('preflight', *ctx, 'd'*32)), 0)
        self.assertIsNone(await probe.sample(ipc.pair_request('after-backup', *ctx, 'e'*32)))
        self.assertIsNone(await probe.sample(ipc.pair_request('manual', *ctx, 'f'*32)))
        self.assertEqual(self.read.await_count, 1)

    async def test_pair_rejects_mismatch_expiry_and_unknown(self):
        first = ['preflight', 'b'*40, RUNNING, MACHINE, '123.1', 'c'*32, 'd'*32]
        last = ['after-backup', *first[1:-1], 'e'*32]
        for index, value in ((1, 'f'*40), (2, 'f'*40), (3, 'ab'), (4, '123.2'),
                             (5, 'f'*32), (6, first[-1])):
            probe = ipc._Probe(self.read, RUNNING, MACHINE, lambda: 3)
            self.assertEqual(await probe.sample(ipc.pair_request(*first)), 0)
            changed = last.copy()
            changed[index] = value
            self.assertIsNone(await probe.sample(ipc.pair_request(*changed)))
        for count, elapsed in ((1, 1), (None, 1), (False, 1), (0, ipc.PAIR_WINDOW)):
            probe = ipc._Probe(AsyncMock(return_value=count), RUNNING, MACHINE, lambda: 3)
            with patch.object(ipc, 'monotonic', return_value=0):
                await probe.sample(ipc.pair_request(*first))
            with patch.object(ipc, 'monotonic', return_value=elapsed):
                self.assertIsNone(await probe.sample(ipc.pair_request(*last)))

    async def test_attempt_capacity_never_evicts_prior_run(self):
        probe = ipc._Probe(self.read, RUNNING, MACHINE, lambda: 3)
        with patch.object(ipc, '_MAX_ATTEMPTS', 2):
            for attempt, expected in [('1.1', 0), ('2.1', 0), ('3.1', None), ('1.1', None)]:
                frame = ipc.pair_request('preflight', 'b'*40, RUNNING, MACHINE, attempt, 'c'*32, 'd'*32)
                self.assertEqual(await probe.sample(frame), expected)
        self.assertEqual(probe.attempts, {'1.1', '2.1'})
        self.assertEqual(self.read.await_count, 2)

    async def test_missing_runtime_mismatch_and_invalid_inputs(self):
        await self.cli()
        with self.assertRaises(ValueError):
            await self.start(GUILD + 1)
        await self.start()
        for i, value in ((1, 'deploy'), (3, 'x' * 40), (3, '0' * 40), (5, 'c' * 40), (7, 'beef'),
                         (9, '0'), (9, '-1'), (9, '1\n'), (0, '--attempt')):
            args = ARGS.copy()
            args[i] = value
            await self.cli(args)
        await self.cli(ARGS + ['--help'])
        with patch.dict(os.environ, APP_COMMIT='0' * 40):
            await self.cli([*ARGS[:5], '0' * 40, *ARGS[6:]])
            with self.assertRaises(ValueError):
                await ipc.start_probe(self.read, running='0' * 40, machine=MACHINE, guild_id=GUILD)
        with patch.dict(os.environ, APP_COMMIT='d' * 40):
            await self.cli()
            await self.cli([*ARGS[:5], 'd' * 40, *ARGS[6:]])
        with patch.dict(os.environ, FLY_MACHINE_ID='beef'):
            await self.cli()
            await self.cli([*ARGS[:7], 'beef', *ARGS[8:]])
        self.read.assert_not_awaited()

    async def test_identity_both_directions(self):
        await self.start()
        uid = os.geteuid()
        with patch.object(ipc, '_peer_uid', return_value=uid + 1):
            await self.cli()
        # Simulate untrusted connecting UID or a privileged local inspector.
        original = ipc._peer_uid
        for client in (uid + 1, 0):
            def peer(writer):
                return client if writer.get_extra_info('sockname') else original(writer)
            with patch.object(ipc, '_peer_uid', side_effect=peer):
                await self.cli(expected=0 if client == 0 else None)
        self.read.assert_awaited_once()

    async def test_unknown_invalid_timeout_and_private_exception(self):
        await self.start()
        self.read.side_effect = [None, False, -1, '0', RuntimeError('private')]
        for _ in range(5):
            await self.cli()

        async def slow():
            await asyncio.sleep(1)
            return 0

        self.read.side_effect = slow
        with patch.object(ipc, '_READ_TIMEOUT', 0.02):
            await self.cli()

    async def test_shutdown_cancels_inflight_observation(self):
        entered = asyncio.Event()

        async def slow():
            entered.set()
            await asyncio.sleep(1)
            return 0

        self.read.side_effect = slow
        probe = await self.start()
        task = asyncio.create_task(self.cli())
        await asyncio.wait_for(entered.wait(), 2)
        await probe.close()
        await task
        self.assertFalse(probe.clients)
        self.assertFalse(any(t.get_coro().__qualname__ == '_Probe.handle' for t in asyncio.all_tasks()))
        self.assertFalse(self.path.exists())

    async def test_stale_socket_recovered_live_socket_preserved(self):
        self.path.parent.mkdir(mode=0o700)
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.path))
            self.path.chmod(0o600)
        probe = await self.start()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(OSError):
            await self.start()
        await self.cli(expected=0)
        await probe.close()
        self.assertFalse(self.path.exists())
        await self.cli()
        await self.start()
        await self.cli(expected=0)

    async def test_unsafe_paths_and_replacement_left_untouched(self):
        self.path.parent.mkdir(mode=0o700)
        self.path.parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            await self.start()
        self.path.parent.chmod(0o700)
        marker = self.path.parent / 'marker'
        marker.write_text('preserve')
        self.path.symlink_to(marker)
        with self.assertRaises(PermissionError):
            await self.start()
        self.assertTrue(self.path.is_symlink())
        self.path.unlink()
        probe = await self.start()
        self.path.unlink()
        self.path.symlink_to(marker)
        await probe.close()
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(marker.read_text(), 'preserve')

    async def test_stale_misbound_and_invalid_replies(self):
        self.path.parent.mkdir(mode=0o700)
        seen = []

        async def fake(reader, writer):
            request = await ipc._frame(reader)
            seen.append(request)
            writer.write(reply(request) + b'\n')
            writer.close()

        server = await asyncio.start_unix_server(fake, str(self.path))
        self.path.chmod(0o600)
        async with server:
            def reply(request):
                return seen[0] + b' 0'
            await self.cli(expected=0)
            await self.cli()
            self.assertNotEqual(seen[0], seen[1])
            for position in range(8):
                def reply(request):
                    fields = request.split()
                    fields[position] = b'other'
                    return b' '.join(fields) + b' 0'
                await self.cli()
            for bad in (b'-1', b'00', b'0\nextra', b'0' * 1024):
                def reply(request):
                    return request + b' ' + bad
                await self.cli()
