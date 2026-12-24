"""Exercise the checked-out readers against synthetic gateway state only."""
import asyncio
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from core import voice_probe_ipc as ipc
from scripts.nas_lab.recovery import require


async def _pairs(folder):
    running, machine = 'a' * 40, '932abc'
    state = dict(humans=0, revision=1)

    async def read():
        return state['humans']

    async def observe(attempt, expected, phase='preflight'):
        challenge = 'e' if phase == 'preflight' else 'f'
        frame = ipc.pair_request(phase, 'b' * 40, running, machine, str(attempt), 'd' * 32, challenge * 32)
        try:
            count = await ipc._exchange(frame)
        except asyncio.IncompleteReadError as exc:
            require(not exc.partial, 'partial IPC reply')
            count = None
        require(count == expected, 'unexpected synthetic observation')

    endpoint = folder / 'probe.sock'
    with patch.object(ipc, '_PATH', endpoint), patch.dict('os.environ', APP_COMMIT=running, FLY_MACHINE_ID=machine):
        service = await ipc.start_probe(read, running=running, machine=machine, guild_id=ipc._GUILD,
                                        revision=lambda: state['revision'])
        try:
            await observe(1, 0)
            await observe(1, 0, 'after-backup')
            await observe(1, None, 'after-backup')
            state['humans'] = 1
            await observe(2, 1)
            state['humans'] = 0
            await observe(2, None, 'after-backup')
            await observe(3, 0)
            state['revision'] += 2
            await observe(3, None, 'after-backup')
            await observe(4, 0)
            state['humans'] = 2
            await observe(4, 2, 'after-backup')
        finally:
            await service.close()
    require(not endpoint.exists(), 'endpoint not removed')


def readers():
    tests = str(Path(__file__).resolve().parents[2] / 'tests')
    with patch.object(sys, 'path', [tests, *sys.path]):
        import test_gateway_reader
        import test_live_voice

        counts = {}
        for module in (test_gateway_reader, test_live_voice):
            suite = unittest.defaultTestLoader.loadTestsFromModule(module)
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
            require(result.testsRun and result.wasSuccessful() and not result.skipped, module.__name__)
            counts[module.__name__] = result.testsRun
        return counts


def verify(folder):
    counts = readers()
    asyncio.run(_pairs(folder))
    return dict(readers=counts, ipc='idle/busy/replay/revision/busy_after_backup')
