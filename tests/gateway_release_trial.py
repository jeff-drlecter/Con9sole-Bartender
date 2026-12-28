"""Keep the SDK Gateway running across disposable application package swaps."""
import asyncio
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
from time import monotonic
from zipfile import ZipFile

from features.menu_search import _matches
from features.search_handoff import TERMS, LANGUAGES
from gateway_search_peer import loopback, require
from gateway_search_trial import Responses, memory

ENTRY = Path(__file__).with_name('gateway_release_app.py')


def package(source, folder, version, protocol):
    dest = folder / f'{version}-{protocol}.pyz'
    shutil.copyfile(source, dest)
    with ZipFile(dest, 'a') as archive:
        require(all(name.endswith(('/', '.py')) for name in archive.namelist()), 'unexpected archive')
        archive.write(ENTRY, '__main__.py')
        archive.writestr('revision.py', f'VERSION = {version!r}\nPROTOCOL = {protocol}\n')
    return dest, hashlib.sha256(dest.read_bytes()).hexdigest()


class Application:
    def __init__(self, artifact, version, fault=''):
        self.path, self.digest = artifact
        self.version = version
        self.fault = fault
        self.process = None

    async def start(self):
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != self.digest:
            return False
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, '-IB', str(self.path), cwd=self.path.parent,
            env={'DRINK_DATA_DIR': str(self.path.parent)},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        if self.fault == 'startup-timeout':
            self.process.send_signal(signal.SIGSTOP)
        async with asyncio.timeout(.5 if self.fault == 'startup-timeout' else 6):
            hello = json.loads(await self.process.stdout.readline())
        matrix = [[m.path for m in _matches(q, c)] for q in TERMS for c in LANGUAGES]
        return hello == ['ready', 1, self.version, self.process.pid, self.digest, matrix]

    async def close(self):
        if self.process is not None:
            with suppress(ProcessLookupError):
                self.process.kill()
            await self.process.wait()

    async def propose(self, frame):
        proc = self.process
        if frame[0] == '123' and self.fault == 'probe-timeout':
            proc.send_signal(signal.SIGSTOP)
        proc.stdin.write(json.dumps(frame).encode() + b'\n')
        await proc.stdin.drain()
        values = json.loads(await proc.stdout.readline())
        if (not isinstance(values, list) or len(values) != 5
                or values[:4] != ['proposal', self.version, proc.pid, frame[0]]
                or not isinstance(values[4], dict)):
            raise ValueError('crossed proposal')
        if frame[0] == '123' and self.fault == 'bad-probe':
            return {'type': 4}
        return values[4]


class Gateway:
    """One dispatcher, one writable reply path. No production token or real events."""
    def __init__(self, first, callbacks):
        self.first = self.current = first
        self.callbacks = callbacks
        self._connection = self
        self.forms = {}
        self.seen = set()
        self.queue = asyncio.Queue()
        self.lock = asyncio.Lock()
        self.routes = []
        self.rollbacks = 0
        self.cold_starts = 0

    def dispatch(self, *args):
        pass

    def parse_interaction_create(self, data):
        self.queue.put_nowait(data)

    async def restore(self):
        # No warm process left. Use the original pinned fixture, not the failed B.
        old = self.first
        require(old.process.returncode is not None, 'A still alive')
        replacement = Application((old.path, old.digest), old.version)
        try:
            if not await replacement.start():
                raise ValueError('recovery artifact mismatch')
            probe = ['123', 3, dict(component_type=2, custom_id='bartender:quick:menu_search')]
            if (await replacement.propose(probe)).get('type') != 9:
                raise ValueError('recovery probe failed')
            self.first = replacement
            self.cold_starts += 1
        finally:
            if self.first is not replacement:
                await replacement.close()

    async def switch(self, second):
        try:
            if not await second.start():
                return False
            # Never hold up A's requests while probing the new application.
            probe = ['123', 3, dict(component_type=2, custom_id='bartender:quick:menu_search')]
            async with asyncio.timeout(.8):
                if (await second.propose(probe)).get('type') != 9:
                    return False
            async with self.lock:
                async with asyncio.timeout(.8):
                    if (await self.first.propose(probe)).get('type') != 9:
                        return False
                if second.process.returncode is not None:
                    return False
                self.current = second
                return True
        except (OSError, ValueError, TimeoutError):
            return False
        finally:
            if self.current is not second:
                await second.close()

    async def route(self, frame):
        try:
            async with asyncio.timeout(.35):
                return await self.current.propose(frame)
        except (OSError, ValueError, TimeoutError):
            if self.current is self.first:
                raise
            await self.current.close()
            if self.first.process.returncode is not None:
                async with asyncio.timeout(1.1):
                    await self.restore()
            self.current = self.first
            self.rollbacks += 1
            async with asyncio.timeout(.5):
                return await self.first.propose(frame)

    async def serve(self):
        while True:
            data = await self.queue.get()
            async with self.lock:
                iid, kind, request = data['id'], data['type'], data['data']
                user = data['member']['user']['id']
                require(user == '100' and data['guild_id'] == '1' and iid not in self.seen, 'bad input')
                self.seen.add(iid)
                if kind == 5:
                    field = request['components'][0]['components'][0]
                    require(self.forms.pop(request['custom_id']) == (user, field['custom_id'])
                            and field['value'] == '公會', 'form mismatch')
                else:
                    require(kind == 3 and request['custom_id'] == 'bartender:quick:menu_search', 'button')
                proposal = await self.route([iid, kind, request])
                if kind == 3:
                    require(proposal['type'] == 9, 'missing form')
                    form = proposal['data']
                    row, = form['components']
                    field = row.get('component') or row['components'][0]
                    self.forms[form['custom_id']] = (user, field['custom_id'])
                else:
                    body = proposal['data']
                    require(proposal['type'] == 4 and body['flags'] == 64
                            and body['allowed_mentions'] == {'parse': []}, 'unsafe proposal')
                self.routes.append(self.current.process.pid)
                self.callbacks.sent[int(iid)] = proposal
                self.callbacks.waiting[int(iid)].set_result(proposal)


async def exercise(folder, source, limited):
    first = Application(package(source, folder, 'A', 1), 'A')
    new = package(source, folder, 'B', 1)
    invalid = package(source, folder, 'B', 2)
    require(len({first.digest, new[1], invalid[1]}) == 3, 'indistinct releases')
    print('PACKAGES A', first.digest, 'B', new[1], 'incompatible', invalid[1], flush=True)
    apps = [first]
    callbacks = Responses()
    owner = Gateway(first, callbacks)
    mismatch = Application((new[0], first.digest), 'A')
    require(not await mismatch.start() and mismatch.process is None, 'wrong recovery package executed')
    actor = dict(user=dict(id='100', username='fixture', avatar=None, discriminator='0'),
                 roles=[], joined_at=None, flags=0)
    try:
        require(await first.start(), 'baseline startup')
        async with loopback(owner) as (peer, gateway, reader), asyncio.TaskGroup() as group:
            dispatcher = group.create_task(owner.serve())

            async def check(app, opened=None):
                form = opened or await callbacks.open(peer, actor)
                result = await callbacks.submit(peer, actor, form, '公會')
                require(owner.routes[-1] == app.process.pid and '公會' in result[0], 'wrong app')
                return result

            reference = await check(first)
            rejected = ('incompatible', 'startup-timeout', 'probe-timeout', 'bad-probe')
            for fault in (*rejected, 'exit', 'stall', 'cold-exit', 'cold-stall', 'healthy'):
                before = len(peer.acks)
                opened = await callbacks.open(peer, actor)
                candidate = Application(invalid if fault == 'incompatible' else new, 'B', fault)
                apps.append(candidate)
                upgrade = group.create_task(owner.switch(candidate))
                # Keep processing actual requests during package loading.
                served = 0
                while not upgrade.done():
                    form = await callbacks.open(peer, actor)
                    result = await callbacks.submit(peer, actor, form, '公會')
                    require(result == reference, 'changed result during swap')
                    served += int(owner.routes[-1] == first.process.pid)
                    await asyncio.sleep(.035)
                require(served > 0 and len(peer.acks) > before, 'no traffic while preparing')
                require(await upgrade == (fault not in rejected), 'admission')
                if fault in rejected:
                    require(candidate.process.returncode is not None and owner.current is first
                            and not dispatcher.done(), 'rejection leaked B or stopped A')
                expected = first if fault in rejected else candidate
                require(await check(expected, opened) == reference, 'pre-switch form lost')
                if limited:
                    memory()
                recovery = 0
                cold = fault in ('cold-exit', 'cold-stall')
                if cold or fault == 'healthy':
                    await first.close()
                    require(first.process.returncode is not None and owner.current is candidate,
                            'retirement before healthy cutover')
                    for _ in range(4):
                        require(await check(candidate) == reference, 'B not serving alone')
                if cold or fault in ('exit', 'stall'):
                    inflight = await callbacks.open(peer, actor)
                    start = monotonic()
                    candidate.process.send_signal(signal.SIGKILL if fault.endswith('exit') else signal.SIGSTOP)
                    result = await callbacks.submit(peer, actor, inflight, '公會')
                    recovery = (monotonic()-start)*1000
                    if cold:
                        require(first.process.pid != owner.first.process.pid
                                and first.digest == owner.first.digest, 'A not restored')
                        first = owner.first
                    require(result == reference and owner.routes[-1] == first.process.pid
                            and candidate.process.returncode is not None, 'automatic rollback')
                    require(recovery < (1500 if cold else 1000) and owner.current is first, 'rollback budget')
                expected = candidate if fault == 'healthy' else first
                for _ in range(4):
                    require(await check(expected) == reference, 'post-switch mismatch')
                print('ROLLOUT', fault, 'prior_served', served, 'current', owner.current.version,
                      'rollback_ms %.2f' % recovery, 'pid', owner.current.process.pid, flush=True)
            require(owner.rollbacks == 4 and owner.cold_starts == 2 and not owner.forms and not owner.queue.qsize()
                    and callbacks.starts.keys() == callbacks.sent.keys()
                    and len(callbacks.sent) == len(owner.seen) == len(owner.routes),
                    'lost or duplicate request')
            await peer.check(gateway, reader, len(owner.routes))
            require(all(future.done() and not future.cancelled()
                        for future in callbacks.waiting.values()), 'unfinished')
            print('ROLLOUT_TOTAL', len(owner.routes),
                  'connections 1 rollback 4 cold 2 missing 0 duplicate 0 prior_retired 1', flush=True)
            dispatcher.cancel()
    finally:
        await owner.first.close()
        for app in apps:
            await app.close()
    if limited:
        memory()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(exercise(Path(tmp), Path(sys.argv[1]), sys.argv[2:] == ['--limited']))
