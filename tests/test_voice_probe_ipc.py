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
