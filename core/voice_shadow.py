"""Opt-in, private comparison only. Never creates backups or v2 confirmations."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import socket
import stat

from scripts import backup_runtime, inspect_round_readiness
from scripts import voice_machine_observation as machine
from scripts import voice_observation_identity as identity
from scripts.voice_observation import Restore
from scripts.voice_observation_authority import _private, _require
from scripts.voice_observation_readback import _unique


_DATA = Path('/data')
_APP = Path('/app')


def _archive(ctx, challenge, tag, name):
    # The authenticated controller may supply one basename, never a path.
    _require(type(name) is str and backup_runtime.BACKUP_NAME.fullmatch(name))
    folder = _DATA / 'release_backups' / backup_runtime.OBSERVATION_DIR / name
    _require(folder.resolve(strict=True) == folder)
    _private(folder.parent, stat.S_ISDIR)
    _require(not folder.parent.is_mount() and list(folder.parent.iterdir()) == [folder])
    _private(folder, stat.S_ISDIR)
    marker = folder / 'manifest.json'
    _private(marker, stat.S_ISREG)
    raw = marker.read_bytes()
    proof = json.loads(raw, object_pairs_hook=_unique)
    _require(proof['target_sha'] == ctx.target and proof['observation'] == tag
             and proof['ready'] is True and proof['pruned_backups'] == 0)
    snapshot, = [item['sha256'] for item in proof['files'] if item['path'] == 'squad_plans.json']
    backup_runtime.verified_backup_bytes(folder)
    _require(marker.read_bytes() == raw)
    return Restore(ctx, challenge, snapshot, True)


def _binding(probe):
    root = identity._folder(True)
    channel, _ = identity.pins(True)
    policy = identity._public(root / 'shadow-only')
    _require(policy == f'{machine._PROTOCOL} {probe.running} {probe.machine} {channel}')
    return root, channel, _private(root / 'shadow-only', stat.S_ISREG)


def _enrolled(probe):
    if not identity._BOT.exists() or not (identity._BOT / 'shadow-only').exists():
        return None
    binding = _binding(probe)
    _require(identity.transport(True)[1] == binding[1])
    _require(_DATA.resolve(strict=True) == _DATA and _APP.resolve(strict=True) == _APP)
    _require(Path(os.getenv('DRINK_DATA_DIR') or _DATA) == _DATA)
    return binding


async def start(monitor):
    probe = monitor.bot._voice_probe
    binding = await asyncio.to_thread(_enrolled, probe)
    if binding is None:
        return None
    return _Shadow(monitor, probe, binding)


class _Shadow:
    def __init__(self, monitor, probe, binding):
        self.monitor, self.probe, self.binding = monitor, probe, binding
        self.path = binding[0] / 'shadow.sock'
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.listener.setblocking(False)
            # Never replace a pre-existing endpoint, even after a crash.
            self.listener.bind(str(self.path))
            self.path.chmod(0o600)
            self.bound = _private(self.path, stat.S_ISSOCK)
            self.listener.listen(1)
            self.task = asyncio.create_task(self._serve())
        except BaseException:
            self.listener.close()
            raise

    def _inspect(self):
        state = inspect_round_readiness.inspect(_DATA, app_root=_APP, snapshot=True)
        _require(_binding(self.probe) == self.binding)
        return state

    async def _serve(self):
        loop = asyncio.get_running_loop()
        while True:
            peer, _ = await loop.sock_accept(self.listener)
            try:
                bot = self.monitor.bot
                probe = self.probe
                attempts = len(probe.attempts)
                resident = bot.resident_search
                version = resident.current if resident is not None else None

                def runtime():
                    _require(bot._voice_shadow is self and bot._voice_probe is probe
                             and not bot.is_closed() and bot.is_ready() and bot._reported_release_ready
                             and bot.resident_search is resident and len(probe.attempts) == attempts)
                    active = probe.running
                    _require(resident is not None or os.getenv('RESIDENT_SEARCH') != '1')
                    if resident is not None:
                        _require(not resident.closed and resident.current is version
                                 and not resident.admin.locked() and resident.image == probe.running
                                 and (version is None or version.process.returncode is None))
                        active = resident.active
                    return machine.Receiver(probe.running, probe.machine, active, machine._PROTOCOL, True)

            except BaseException:
                peer.close()
                raise
            # _stream owns the socket even on a failed handshake.
            await machine.receive(peer, self.monitor, runtime, self._inspect, None, read_archive=_archive)

    async def close(self):
        self.listener.close()
        self.task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await self.task
        finally:
            with suppress(FileNotFoundError):
                if _private(self.path, stat.S_ISSOCK) == self.bound:
                    self.path.unlink()
