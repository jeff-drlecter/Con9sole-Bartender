"""Test-only local handoff. No network listener, external release command or Bot state."""
import asyncio
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import sys

from .worker import table

ROOT = Path(__file__).resolve().parent
BASE = '1b868aabd9ab22eaeb243e024bbfb0b478197269'


@dataclass(frozen=True)
class Receipt:
    image: str
    previous: str
    digest: str


# The fixture's trust anchor is independent of the submitted bytes.
# It stands in for a reviewed handoff, NOT a production approval mechanism.
A = Receipt(BASE, BASE, 'a266d741cc71a075e43818c8308c0721d5ce53f6d147a7f1a6498277f2cbc424')
B = Receipt(BASE, A.digest, '9eb70e856880bf2e95b2b90cc3b821857323c87a56603847ecbeb0cb0987d4f1')


def decode(line, serial, batch, weights):
    # Require the precise stable permutation, including the reply counter.
    expected = sorted(range(len(batch)), key=lambda i: -weights[batch[i]])
    if line != (' '.join(map(str, [serial, *expected])) + '\n').encode('ascii'):
        raise ValueError('incorrect ranking or stale reply')
    return expected


class Generation:
    def __init__(self, proc, revision, weights):
        self.proc, self.revision, self.weights = proc, revision, weights
        self.serial = 0
        self.pipe = asyncio.Lock()
        self.broken = False

    async def close(self):
        self.broken = True
        if self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        await self.proc.wait()

    async def request(self, batch):
        async with self.pipe:
            if self.broken or self.proc.returncode is not None:
                raise OSError('worker unavailable')
            self.serial += 1
            try:
                self.proc.stdin.write((' '.join(map(str, [self.serial, *batch])) + '\n').encode())
                await self.proc.stdin.drain()
                return decode(await self.proc.stdout.readline(), self.serial, batch, self.weights)
            except (OSError, ValueError, asyncio.CancelledError):
                self.broken = True
                raise


class Switch:
    def __init__(self, image):
        self.image = image
        self.current = self.previous = None
        self.used = set()
        self.closed = False
        self.admin = asyncio.Lock()
        self.fallbacks = 0

    @property
    def active(self):
        return self.current.revision if self.current else self.image

    async def install(self, receipt, raw):
        async with self.admin:
            if (self.closed or receipt not in (A, B) or receipt.image != self.image
                    or receipt.previous != self.active or receipt.digest in self.used
                    or type(raw) is not bytes or len(raw) > 64
                    or sha256(raw).hexdigest() != receipt.digest):
                raise ValueError('unapproved or stale')
            weights = table(raw)
            self.used.add(receipt.digest)
            p = await asyncio.create_subprocess_exec(
                sys.executable, '-I', '-S', '-B', str(ROOT / 'worker.py'),
                env={}, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, close_fds=True, limit=64)
            candidate = Generation(p, receipt.digest, weights)
            try:
                async with asyncio.timeout(1):
                    p.stdin.write(raw)
                    await p.stdin.drain()
                    if await p.stdout.readline() != b'ready\n':
                        raise ValueError('worker rejected program')
                    await candidate.request((1, 0, 23, 8))
                if (self.active != receipt.previous or p.returncode is not None
                        or self.current and (self.current.broken or self.current.proc.returncode is not None)):
                    raise ValueError('generation changed during preparation')
                # No await between the check and the swap. A remains alive for in-flight requests.
                self.previous, self.current = self.current, candidate
            finally:
                if self.current is not candidate:
                    await candidate.close()

    async def _discard(self, failed):
        if self.current is failed:
            self.current, self.previous = self.previous, None
        elif self.previous is failed:
            self.previous = None
        await failed.close()

    async def order(self, matches):
        if not 2 <= len(matches) <= 4 or self.closed:
            return matches
        batch = []
        for item in matches:
            depth = item.path.count(' → ')
            if not 1 <= item.score <= 3 or depth > 7:
                return matches
            batch.append((item.score - 1) * 8 + depth)
        # One immutable generation per attempt. Never repeat the interaction itself.
        # Never advance an old request to a newer program after a late fault.
        for gen in (self.current, self.previous):
            if not gen:
                break
            try:
                async with asyncio.timeout(.2):
                    indices = await gen.request(batch)
                return [matches[i] for i in indices]
            except asyncio.CancelledError:
                if gen.broken:
                    await self._discard(gen)
                raise
            except (OSError, ValueError, TimeoutError):
                self.fallbacks += 1
                await self._discard(gen)
        return matches

    async def close(self):
        async with self.admin:
            self.closed = True
            for gen in (self.current, self.previous):
                if gen:
                    await gen.close()
            self.current = self.previous = None
