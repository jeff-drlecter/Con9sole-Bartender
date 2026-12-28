"""Keep the SDK Gateway running across disposable application package swaps."""
import asyncio
from collections import OrderedDict
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import py_compile
import shutil
import signal
import sys
import tempfile
from time import monotonic
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from features.menu_search import _matches
from features.search_handoff import TERMS, LANGUAGES
from gateway_search_peer import loopback, require
from gateway_search_trial import Responses, memory

ENTRY = Path(__file__).with_name('gateway_release_app.py')
FIXTURES = {str(uid): dict(user=dict(id=str(uid), username='fixture', avatar=None, discriminator='0'),
                           roles=[], joined_at=None, flags=0) for uid in range(100, 124)}


def prepare_source(source, folder):
    # Build once, before starting the Gateway. No compilation storm on cold restore.
    compiled = folder / 'compiled.zip'
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        script = Path(tmp) / 'input.py'
        cache = Path(tmp) / 'output.pyc'
        with ZipFile(source) as inputs, ZipFile(compiled, 'w', ZIP_DEFLATED, compresslevel=1) as output:
            for entry in inputs.infolist():
                if entry.is_dir():
                    output.writestr(entry.filename, b'')
                    continue
                require(entry.filename.endswith('.py'), 'unexpected archive')
                script.write_bytes(inputs.read(entry))
                py_compile.compile(str(script), cfile=str(cache), dfile=entry.filename, doraise=True,
                                   invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
                output.write(cache, entry.filename + 'c')
    print('PREPARED', sys.version_info[:2], 'package_bytes', compiled.stat().st_size, flush=True)
    return compiled


def package(source, folder, version, protocol, *, consume=False):
    dest = folder / f'{version}-{protocol}.pyz'
    if consume:
        source.rename(dest)
    else:
        shutil.copyfile(source, dest)
    with ZipFile(dest, 'a') as archive:
        require(all(name.endswith(('/', '.pyc')) for name in archive.namelist()), 'unexpected archive')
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
        if (not isinstance(values, list) or len(values) != 6
                or values[:5] != ['proposal', self.version, proc.pid, frame[0], frame[3]]
                or not isinstance(values[5], dict)):
            raise ValueError('crossed proposal')
        if frame[0] == '123' and self.fault == 'bad-probe':
            return {'type': 4}
        return values[5]


class Gateway:
    """One dispatcher, one writable reply path. No production token or real events."""
    def __init__(self, first, callbacks):
        self.first = self.current = first
        self.callbacks = callbacks
        self._connection = self
        self.forms = {}
        self.seen = set()
        # Ordered keys allow a deadline to free its slot even during a stalled call.
        self.queue = OrderedDict()
        self.available = asyncio.Event()
        self.replays = self.peak = 0
        self.rejected = {}
        self.pending = {}
        self.latencies = {}
        self.retry_after = 0
        self.restore_attempts = 0
        self.lock = asyncio.Lock()
        self.routes = []
        self.rollbacks = 0
        self.cold_starts = 0

    def dispatch(self, *args):
        pass

    def parse_interaction_create(self, data):
        iid = data['id']
        if iid in self.seen:
            self.replays += 1
            return
        self.seen.add(iid)
        # Only the supervisor can offer a reply. Timeouts need no application lock.
        loop = asyncio.get_running_loop()
        self.pending[iid] = loop.call_later(1.4, self.refuse, iid, 'deadline')
        user = data['member']['user']['id']
        if data['guild_id'] != '1' or user not in FIXTURES:
            self.refuse(iid, 'identity')
            return
        if data['type'] == 5:
            request = data['data']
            field = request['components'][0]['components'][0]
            if (self.forms.get(request['custom_id']) != (user, field['custom_id'])
                    or field['value'] not in TERMS):
                self.refuse(iid, 'form')
                return
            # Consume before admission, even if this submission later expires.
            del self.forms[request['custom_id']]
        if len(self.queue) >= 32:
            self.refuse(iid, 'busy')
            return
        self.queue[iid] = data
        self.available.set()
        self.peak = max(self.peak, len(self.queue))

    def finish(self, iid, proposal):
        self.pending.pop(iid).cancel()
        self.queue.pop(iid, None)
        if not self.queue:
            self.available.clear()
        key = int(iid)
        require(key not in self.callbacks.sent and not self.callbacks.waiting[key].done(), 'duplicate commit')
        self.latencies[key] = 1000 * (monotonic() - self.callbacks.starts[key])
        self.callbacks.sent[key] = proposal
        self.callbacks.waiting[key].set_result(proposal)

    def refuse(self, iid, reason):
        self.rejected[int(iid)] = reason
        self.finish(iid, dict(type=4, data=dict(flags=64, allowed_mentions={'parse': []},
                                                 content='請重新開啟搜尋。', components=[])))

    async def restore(self):
        # No warm process left. Use the original pinned fixture, not the failed B.
        self.restore_attempts += 1
        start = monotonic()
        stage = 'startup'
        old = self.first
        require(old.process.returncode is not None, 'A still alive')
        replacement = Application((old.path, old.digest), old.version)
        try:
            if not await replacement.start():
                raise ValueError('recovery artifact mismatch')
            stage = 'probe'
            probe = ['123', 3, dict(component_type=2, custom_id='bartender:quick:menu_search'), '100']
            if (await replacement.propose(probe)).get('type') != 9:
                raise ValueError('recovery probe failed')
            self.first = replacement
            self.cold_starts += 1
            stage = 'ready'
        finally:
            print('RESTORE', self.restore_attempts, stage, 'elapsed_ms %.2f' %
                  (1000 * (monotonic() - start)), flush=True)
            if self.first is not replacement:
                await replacement.close()

    async def switch(self, second):
        try:
            if not await second.start():
                return False
            # Never hold up A's requests while probing the new application.
            probe = ['123', 3, dict(component_type=2, custom_id='bartender:quick:menu_search'), '100']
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
        if self.retry_after:
            if monotonic() < self.retry_after:
                return None
            async with asyncio.timeout(1.1):
                await self.restore()
            self.current = self.first
            self.retry_after = 0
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
            await self.available.wait()
            async with self.lock:
                if not self.queue:
                    continue
                _, data = self.queue.popitem(last=False)
                if not self.queue:
                    self.available.clear()
                iid, kind, request = data['id'], data['type'], data['data']
                user = data['member']['user']['id']
                if iid not in self.pending:
                    continue
                if kind != 5:
                    require(kind == 3 and request['custom_id'] == 'bartender:quick:menu_search', 'button')
                try:
                    proposal = await self.route([iid, kind, request, user])
                except (OSError, ValueError, TimeoutError):
                    await self.current.close()
                    self.retry_after = monotonic() + .5
                    proposal = None
                if iid not in self.pending:
                    continue  # late proposals cannot replace a timeout reply
                if proposal is None:
                    self.refuse(iid, 'unavailable')
                    continue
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
                self.finish(iid, proposal)


class Wire:
    """The same interaction can arrive more than once with different event sequences."""
    def __init__(self, peer):
        self.peer = peer
        self.socket = self
        self.seq = 0
        self.repeat = False
        self.last = None

    async def send_json(self, event):
        self.last = event
        for _ in range(2 if self.repeat else 1):
            self.seq += 1
            await self.peer.socket.send_json(dict(event, s=self.seq))


async def batch(owner, wire, fault, expected=None):
    actors = list(FIXTURES.values())
    cb = owner.callbacks
    forms = await asyncio.gather(*(cb.open(wire, actor) for actor in actors))
    require(len({form['custom_id'] for form in forms}) == len(actors), 'reused modal id')
    if expected is None:
        # A wrong user must not consume the legitimate user's form.
        require(await cb.submit(wire, actors[1], forms[0], TERMS[0])
                == ('請重新開啟搜尋。', ()), 'crossed form')
    replays = owner.replays
    owner.peak = 0
    count = len(cb.starts)
    wire.repeat = True
    if expected is not None:
        owner.current.process.send_signal(signal.SIGKILL if fault.endswith('exit') else signal.SIGSTOP)
    results = await asyncio.gather(*(cb.submit(wire, actor, forms[i], TERMS[i % len(TERMS)])
                                     for i, actor in enumerate(actors)))
    wire.repeat = False
    keys = list(cb.starts)[count:]
    times = sorted(owner.latencies[k] for k in keys)
    require(len(keys) == len(actors), 'wrong batch size')
    rejected = [owner.rejected[k] for k in keys if k in owner.rejected]
    require(not rejected, f'{fault} incomplete batch {rejected}')
    require(times[-1] < 1500, f'{fault} late completion')
    require(owner.peak > 1, f'{fault} serialized at source')
    require(len(set(results)) > 5 and (expected is None or results == expected),
            'reply changed or reached another member')
    require(owner.routes[-len(keys):] == [owner.first.process.pid] * len(keys), 'wrong worker')
    # Replay one completion and submit the same form with a fresh interaction ID.
    await wire.send_json(wire.last)
    require(await cb.submit(wire, actors[-1], forms[-1], TERMS[0])
            == ('請重新開啟搜尋。', ()), 'reused form')
    require(owner.replays - replays == len(actors) + 1, 'duplicate event lost')
    print('BURST', fault, 'users', len(keys), 'peak_queue', owner.peak,
          'replays', owner.replays - replays, 'p50_ms %.2f p95_ms %.2f max_ms %.2f' %
          (times[11], times[22], times[-1]), 'timeouts 0 duplicate 0', flush=True)
    return results, owner.latencies[keys[0]]


async def overload(owner, wire):
    # Force a late in-flight result and a full queue independently of machine speed.
    cb = owner.callbacks
    route = owner.route
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(frame):
        result = await route(frame)
        entered.set()
        await release.wait()
        return result

    async def request(i):
        result = await cb.send(wire, FIXTURES[str(100+i % 24)], 3,
                               dict(component_type=2, custom_id='bartender:quick:menu_search'))
        require(result == dict(type=4, data=dict(flags=64, allowed_mentions={'parse': []},
                                                 content='請重新開啟搜尋。', components=[])), 'unsafe timeout')

    count = len(cb.starts)
    with patch.object(owner, 'route', hold):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(request(0))
            async with asyncio.timeout(1):
                await entered.wait()
            for i in range(1, 37):
                tasks.create_task(request(i))
    keys = list(cb.starts)[count:]
    reasons = [owner.rejected[key] for key in keys]
    require(reasons.count('busy') == 4 and reasons.count('deadline') == 33
            and max(owner.latencies[key] for key in keys) < 1500, 'queue limits')
    require(not owner.queue and not owner.pending, 'expired work still occupies queue slots')
    # Admit a new request before releasing the stalled proposal, without an idle turn.
    async with asyncio.TaskGroup() as tasks:
        fresh = tasks.create_task(cb.open(wire, FIXTURES['100']))
        async with asyncio.timeout(1):
            await owner.available.wait()
        require(len(owner.queue) == 1 and not fresh.done(), 'fresh request not queued')
        release.set()
    print('OVERLOAD deadline 33 busy 4 private_replies 37 late_commits 0 admitted_during_stall 1', flush=True)
    return fresh.result()


async def missing_package(owner, wire, reference):
    cb = owner.callbacks
    actors = list(FIXTURES.values())
    forms = await asyncio.gather(*(cb.open(wire, who) for who in actors))
    old = owner.first
    count = len(cb.starts)
    attempts = owner.restore_attempts
    saved = old.path.with_suffix('.saved')
    old.path.rename(saved)
    try:
        owner.current.process.kill()
        replies = await asyncio.gather(*(cb.submit(wire, who, form, '公會')
                                         for who, form in zip(actors, forms)))
        require(replies == [('請重新開啟搜尋。', ())] * len(actors)
                and owner.restore_attempts == attempts + 1, 'failed recovery storm')
        old.path.write_bytes(b'invalid synthetic package')
        await asyncio.sleep(.51)
        invalid = await cb.send(wire, actors[0], 3, dict(
            component_type=2, custom_id='bartender:quick:menu_search'))
        require(invalid['type'] == 4 and invalid['data']['flags'] == 64
                and invalid['data']['allowed_mentions'] == {'parse': []}
                and owner.first is old and owner.restore_attempts == attempts + 2
                and all(owner.rejected[key] == 'unavailable' for key in list(cb.starts)[count:]),
                'unverified package started')
    finally:
        saved.replace(old.path)
    await asyncio.sleep(.51)
    start = monotonic()
    form = await cb.open(wire, actors[0])
    require(await cb.submit(wire, actors[0], form, '公會') == reference and owner.current is owner.first
            and owner.current.process.pid != old.process.pid and owner.current.digest == old.digest
            and owner.restore_attempts == attempts + 3, 'next request did not recover')
    print('ARTIFACT missing 24 attempts 1 mismatched 1 new_search 1 recovery_ms %.2f' %
          (1000*(monotonic()-start)), flush=True)


async def exercise(folder, source, limited):
    source = prepare_source(source, folder)
    first = Application(package(source, folder, 'A', 1), 'A')
    new = package(source, folder, 'B', 1)
    invalid = package(source, folder, 'B', 2, consume=True)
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
            wire = Wire(peer)

            async def check(app, opened=None):
                form = opened or await callbacks.open(wire, actor)
                result = await callbacks.submit(wire, actor, form, '公會')
                require(owner.routes[-1] == app.process.pid and '公會' in result[0], 'wrong app')
                return result

            reference = await check(first)
            expected_batch, _ = await batch(owner, wire, 'baseline')
            rejected = ('incompatible', 'startup-timeout', 'probe-timeout', 'bad-probe')
            for fault in (*rejected, 'exit', 'stall', 'cold-exit', 'cold-stall', 'healthy'):
                before = len(peer.acks)
                opened = await callbacks.open(wire, actor)
                candidate = Application(invalid if fault == 'incompatible' else new, 'B', fault)
                apps.append(candidate)
                upgrade = group.create_task(owner.switch(candidate))
                # Keep processing actual requests during package loading.
                served = 0
                while not upgrade.done():
                    form = await callbacks.open(wire, actor)
                    result = await callbacks.submit(wire, actor, form, '公會')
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
                    _, recovery = await batch(owner, wire, fault, expected_batch)
                    if cold:
                        require(first.process.pid != owner.first.process.pid
                                and first.digest == owner.first.digest, 'A not restored')
                        first = owner.first
                    require(owner.routes[-1] == first.process.pid
                            and candidate.process.returncode is not None, 'automatic rollback')
                    require(recovery < (1500 if cold else 1000) and owner.current is first, 'rollback budget')
                expected = candidate if fault == 'healthy' else first
                for _ in range(4):
                    require(await check(expected) == reference, 'post-switch mismatch')
                print('ROLLOUT', fault, 'prior_served', served, 'current', owner.current.version,
                      'rollback_ms %.2f' % recovery, 'pid', owner.current.process.pid, flush=True)
            fresh = await overload(owner, wire)
            require(await check(owner.current, fresh) == reference, 'not serving after overload')
            await missing_package(owner, wire, reference)
            require(owner.rollbacks == 4 and owner.cold_starts == 3 and not owner.forms and not owner.queue
                    and callbacks.starts.keys() == callbacks.sent.keys()
                    and not owner.pending and len(owner.rejected) == 68 and owner.replays == 125
                    and len(callbacks.sent) == len(owner.seen) == len(owner.routes) + len(owner.rejected),
                    'lost or duplicate request')
            await peer.check(gateway, reader, wire.seq)
            require(all(future.done() and not future.cancelled()
                        for future in callbacks.waiting.values()), 'unfinished')
            print('ROLLOUT_TOTAL', len(owner.routes), 'private_retry', len(owner.rejected), 'replays', owner.replays,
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
