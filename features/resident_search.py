"""One Gateway owner. Swap one validated policy at a time without changing listeners."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import socket
import struct

from features.resident_package import ENDPOINT, MAX_BYTES, MODES, TARGETS, encode, mode_index, package, sha, unpack

WORKER = Path(__file__).with_name('resident_worker.sh')


def check_capacity():
    """Reserve 64 MiB before/after staging on a bounded cgroup or a small guest."""
    cg = Path('/sys/fs/cgroup')
    limit = cg / 'memory.max'
    bound = limit.read_text().strip() if limit.exists() else 'max'
    if bound != 'max':
        total = int(bound)
        free = total - int((cg / 'memory.current').read_text())
        swap = int((cg / 'memory.swap.current').read_text())
    else:
        info = {fields[0]: int(fields[1]) * 1024 for line in Path('/proc/meminfo').read_text().splitlines()
                if len(fields := line.split()) == 3 and fields[2] == 'kB'}
        total, free, swap = info.get('MemTotal:', 0), info.get('MemAvailable:', 0), info.get('SwapTotal:', -1)
    if not 64 * 1024**2 <= free <= total <= 256 * 1024**2 or swap != 0:
        raise ValueError('insufficient headroom')


def validate_routes(aliases):
    from features.channel_locator import _intent
    from features.menu_search import _matches
    for word, target in aliases.items():
        if _intent(word) or any(_matches(word, code) or not _matches(target, code)
                                for code in ('hk', 'tw', 'neutral')):
            raise ValueError('ambiguous menu route')


async def feature_mode(interaction, name):
    """Only the feature name selects a slot. The worker never sees the interaction."""
    resident = getattr(getattr(interaction, 'client', None), 'resident_search', None)
    if isinstance(resident, ResidentSearch):
        return await resident.resolve('', feature=name)
    return 'standard'


async def retire(process):
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


@dataclass
class Version:
    revision: str
    aliases: dict
    modes: dict
    process: asyncio.subprocess.Process
    serial: int = 0

    async def resolve(self, term, feature=None):
        # Slot zero probes liveness. Other slots use disjoint indices, so user
        # search text can never name a policy or be written to the pipe.
        if feature is not None:
            slot = 1 + list(MODES).index(feature)
            expected = self.modes[feature]
            value = mode_index(feature, expected)
        else:
            slot = 1 + len(MODES) + list(self.aliases).index(term) if term in self.aliases else 0
            expected = self.aliases.get(term)
            value = TARGETS.index(expected) if expected else -1
        self.serial += 1
        self.process.stdin.write(f'{self.serial} {slot}\n'.encode('ascii'))
        await self.process.stdin.drain()
        if await self.process.stdout.readline() != encode([self.serial, value]) + b'\n':
            raise ValueError('invalid worker result')
        return expected


async def prepare(revision, aliases, modes):
    validate_routes(aliases)
    # The immutable script receives only bounded integers. No package text,
    # user input or application environment is exposed to the interpreter.
    table = [-1] + [mode_index(name, modes[name]) for name in MODES]
    table.extend(TARGETS.index(v) for v in aliases.values())
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        '/bin/sh', str(WORKER), *map(str, table), cwd=WORKER.parent, env={},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=256))
    try:
        child = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        await retire(await spawn)
        raise
    try:
        async with asyncio.timeout(1):
            version = Version(revision, aliases, modes, child)
            for feature in MODES:
                await version.resolve('', feature)
            for word in ('', *aliases):
                await version.resolve(word)
            return version
    except BaseException:
        await retire(child)
        raise


class ResidentSearch:
    def __init__(self, image, baked=None, *, modes=None, capacity=None):
        self.image = sha(image)
        self.capacity = capacity
        self.baked = baked or {}
        self.modes = modes or dict.fromkeys(MODES, 'standard')
        validate_routes(self.baked)
        self.current = self.previous = None
        self.admin = asyncio.Lock()
        self.pipe = asyncio.Lock()
        self.seen = set()
        self.closed = False
        self.watchers = set()
        self.voice_probe = None

    @classmethod
    def installed(cls):
        root = Path(__file__).resolve().parents[1]
        obj = package(lambda path: (root / path).read_bytes())
        return cls(os.environ['APP_COMMIT'], obj['aliases'],
                   modes={name: obj[name] for name in MODES}, capacity=check_capacity)

    @property
    def active(self):
        return self.current.revision if self.current else self.image

    @property
    def worker(self):
        return self.current.process if self.current else None

    def _drop(self, version):
        if self.current is version:
            self.current, self.previous = self.previous, None
        elif self.previous is version:
            self.previous = None

    async def _watch(self, version):
        await version.process.wait()
        async with self.pipe:
            self._drop(version)

    async def install(self, obj, *, supervised=False):
        async with self.admin:
            target = obj['target']
            if (self.closed or obj['image'] != self.image or obj['before'] != self.active
                    or target in self.seen or len(self.seen) >= 256):
                raise ValueError('out of sequence')
            modes = {key: obj[key] for key in MODES}
            previous_modes = self.current.modes if self.current else self.modes
            previous_aliases = self.current.aliases if self.current else self.baked
            changes = sum(previous_modes[k] != modes[k] for k in MODES)
            if changes + (previous_aliases != obj['aliases']) != 1:
                raise ValueError('expected one changed feature')
            check = None
            if supervised or self.voice_probe is not None:
                if self.voice_probe is None:
                    raise ValueError('voice receiver unavailable')
                check = self.voice_probe.stage_feature(self.image, target)
            self.seen.add(target)
            if self.capacity:
                self.capacity()
            version = await prepare(target, obj['aliases'], modes)
            try:
                async with self.pipe:
                    if self.capacity:
                        self.capacity()
                    if (self.closed or obj['before'] != self.active or version.process.returncode is not None
                            or (self.worker and self.worker.returncode is not None)):
                        raise ValueError('stale activation')
                    # Last reversible point. No await between the veto and publication.
                    if check is not None:
                        check()
                    obsolete = self.previous
                    self.current, self.previous = version, self.current
                    watch = asyncio.create_task(self._watch(version))
                    self.watchers.add(watch)
                    watch.add_done_callback(self.watchers.discard)
            finally:
                if self.current is not version:
                    await retire(version.process)
            if obsolete:
                await retire(obsolete.process)

    async def resolve(self, text, *, feature=None):
        default = self.modes[feature] if feature is not None else self.baked.get(text)
        if self.closed or not self.current:
            return default
        async with self.pipe:
            for _ in range(2):
                version = self.current
                if not version:
                    break
                # The process can exit before its watcher is scheduled. Reconcile
                # the generation before treating a term as absent from its table.
                if version.process.returncode is not None:
                    self._drop(version)
                    continue
                if (text and text not in version.aliases and text not in self.baked
                        and (not self.previous or text not in self.previous.aliases)):
                    return None
                try:
                    async with asyncio.timeout(.20):
                        return await version.resolve(text, feature)
                except (OSError, TimeoutError, ValueError, asyncio.CancelledError) as exc:
                    self._drop(version)
                    await retire(version.process)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
            return default

    async def _receive(self, reader, writer, production):
        try:
            if production:
                peer = writer.get_extra_info('socket')
                _, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != 0:
                    return
            async with asyncio.timeout(3):
                raw = await reader.readline()
                if not raw.endswith(b'\n') or await reader.read(1):
                    return
                if raw != b'status\n':
                    obj = unpack(raw, envelope=True)
                    await self.install(obj, supervised=production)
                await self.resolve('')
                if self.closed:
                    return
                writer.write(encode({'image': self.image, 'active': self.active}) + b'\n')
                await writer.drain()
        except (ValueError, OSError, TimeoutError, RecursionError):
            pass
        finally:
            writer.close()

    @asynccontextmanager
    async def serve(self, folder=None):
        # Production uses Linux abstract IPC, root peer only. Tests have a private directory.
        production = folder is None
        if production:
            path = ENDPOINT
        else:
            if folder.stat().st_mode & 0o077:
                raise ValueError('expected private fixture directory')
            path = str(folder / 'release.sock')
        server = await asyncio.start_unix_server(
            lambda r, w: self._receive(r, w, production), path, limit=MAX_BYTES, backlog=2)
        try:
            async with server:
                yield path
        finally:
            await self.close()
            if not production:
                Path(path).unlink(missing_ok=True)

    async def close(self):
        self.closed = True
        async with self.admin, self.pipe:
            for version in (self.current, self.previous):
                if version:
                    await retire(version.process)
            self.current = self.previous = None
        await asyncio.gather(*self.watchers)
