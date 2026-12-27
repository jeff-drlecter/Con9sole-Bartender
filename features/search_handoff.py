"""Offline opt-in pilot. The production Bot never constructs or starts this owner."""
import asyncio
import json
from pathlib import Path
import sys

from features.menu_search import SearchMatch, _matches

# Finite contract. Only public slot numbers cross the pipe after startup.
LANGUAGES = ('hk', 'tw', 'neutral')
TERMS = ('今晚有空', '公會', '每日任務', '約局', '我想搵隊友', '我想找隊友', '排',
         'ＢＬＡＣＫＪＡＣＫ', 'exp', '簽到', '語言設定', 'IG', 'Teamfight Tactics', 'FC27 吹水')
VERSION = 'indexed-v1'
WORKER = Path(__file__).with_name('search_worker.py')


def wire(data):
    return json.dumps(data, separators=(',', ':')).encode('ascii') + b'\n'


class SearchHandoff:
    """One connection owner, one optional process. No env toggle or remote loader."""
    version = VERSION

    def __init__(self):
        self._admin = asyncio.Lock()
        self._pipe = asyncio.Lock()
        self._worker = None
        self._serial = 0
        self._closed = False
        self._expected = {}

    @staticmethod
    async def _spawn():
        return await asyncio.create_subprocess_exec(
            sys.executable, '-ISB', str(WORKER), env={}, cwd=WORKER.parent,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=1024)

    async def _read(self, child, locale, slot):
        self._serial += 1
        serial = self._serial
        child.stdin.write(wire([serial, locale, slot]))
        await child.stdin.drain()
        line = await child.stdout.readline()
        if not line:
            raise ValueError('search worker exited')
        return serial, line

    @staticmethod
    async def _retire(child):
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
        await child.communicate()

    async def prepare(self):
        """Keep A serving until B passes every public case. Never overlap two Bs."""
        async with self._admin:
            if self._closed or self._worker is not None:
                return False
            spawn = asyncio.create_task(self._spawn())
            try:
                child = await asyncio.shield(spawn)
            except asyncio.CancelledError:
                await self._retire(await spawn)
                raise
            except OSError:
                return False
            try:
                async with asyncio.timeout(3):
                    catalogs = [[] for _ in LANGUAGES]
                    for code, rows in zip(LANGUAGES, catalogs):
                        _matches('', code, catalog=rows)
                    public = [[(labels, ig) for labels, ig, _, _ in rows] for rows in catalogs]
                    child.stdin.write(wire([public, TERMS]))
                    expected = {}
                    for locale, code in enumerate(LANGUAGES):
                        rows = catalogs[locale]
                        for slot, term in enumerate(TERMS):
                            serial, line = await self._read(child, locale, slot)
                            matches = _matches(term, code)
                            ordered = [[match.score, next(i for i, row in enumerate(rows)
                                        if row[2:] == (match.path, match.button))] for match in matches]
                            if line != wire([self.version, serial, ordered]):
                                return False
                            expected[locale, slot] = ordered
                    if self._closed or child.returncode is not None:
                        return False
                    self._catalogs = catalogs
                    self._expected = expected
                    self._worker = child
                    return True
            except (OSError, ValueError, TimeoutError):
                return False
            finally:
                if self._worker is not child:
                    await self._retire(child)

    async def _disable(self, child):
        if self._worker is child:
            try:
                await self._retire(child)
            finally:
                self._worker = None

    async def lookup(self, text, code):
        result = await self.try_worker(text, code)
        return _matches(text, code) if result is None else result

    async def try_worker(self, text, code):
        """Return None on failure. An empty list is a successful search."""
        child = self._worker
        if child is None or text not in TERMS or code not in LANGUAGES:
            return None
        # Include queuing in the budget. A waiting reader must never kill a
        # different generation or steal an outstanding response from the pipe.
        locale, slot = LANGUAGES.index(code), TERMS.index(text)
        try:
            async with asyncio.timeout(.2):
                async with self._pipe:
                    if child is not self._worker:
                        return None
                    try:
                        serial, line = await self._read(child, locale, slot)
                        ordered = self._expected[locale, slot]
                        if line != wire([self.version, serial, ordered]):
                            raise ValueError('invalid search reply')
                        rows = self._catalogs[locale]
                        return [SearchMatch(score, *rows[pos][2:]) for score, pos in json.loads(line)[2]]
                    except (OSError, ValueError, asyncio.CancelledError):
                        await self._disable(child)
                        raise
        except (OSError, ValueError, TimeoutError):
            return None

    async def close(self):
        self._closed = True
        async with self._admin, self._pipe:
            if self._worker is not None:
                await self._disable(self._worker)
