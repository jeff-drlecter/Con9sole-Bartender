"""An offline Gateway peer drives real discord.py views, forms and reply serialization."""
import asyncio
import json
import math
import os
import signal
from pathlib import Path
import sys
from time import monotonic
from unittest.mock import patch

import discord
from discord.webhook.async_ import async_context

from bot import Bot
from cogs.menu import Menu
from features.language_preferences import ROLE_NAMES
from features.menu_views import QuickBarView
from features.search_handoff import SearchHandoff, TERMS
from gateway_search_peer import loopback, require
from gateway_search_pair import exercise_pair, exercise_double_failure

COUNT = 24


class Responses:
    def __init__(self):
        self.sent = {}
        self.waiting = {}
        self.starts = {}
        self.durations = []
        self.submits = []
        self.duplicates = 0
        self.lost_ack = []

    async def execute_webhook(self, *args, **kwargs):
        self.duplicates += 1
        raise AssertionError('unexpected followup')

    async def create_interaction_response(self, iid, token, *, params, **kwargs):
        if iid in self.sent:
            self.duplicates += 1
            raise AssertionError('multiple replies to the same interaction')
        require(token == f'fixture-{iid}', 'reply crossed recipients')
        payload = params.payload
        self.sent[iid] = payload
        self.durations.append((monotonic() - self.starts[iid]) * 1000)
        self.waiting[iid].set_result(payload)
        if payload['type'] == 4:
            self.submits.append(self.durations[-1])
            if len(self.submits) == 3 * COUNT:
                self.lost_ack.append('timeout')
                raise TimeoutError('synthetic lost acknowledgement after acceptance')
            if len(self.submits) == 3 * COUNT - 1:
                self.lost_ack.append('truncated')
                return json.loads('{"interaction":')
            if len(self.submits) == 3 * COUNT - 2:
                self.lost_ack.append('missing-field')
                return {}
        return {'interaction': {'id': str(iid), 'type': payload['type'],
                                'response_message_id': str(iid + 5000)}}

    async def send(self, peer, actor, kind, data, *, message=None):
        seq = len(self.starts) + 1
        iid = 100000000000000000 + seq
        self.starts[iid] = monotonic()
        self.waiting[iid] = asyncio.get_running_loop().create_future()
        payload = dict(id=str(iid), type=kind, application_id='99', version=1,
                       attachment_size_limit=1024, token=f'fixture-{iid}', guild_id='1',
                       member=actor, data=data)
        if message is not None:
            payload['message'] = message
            payload['channel'] = dict(id=message['channel_id'], type=0, name='fixture', position=0,
                                      permission_overwrites=[])
        await peer.socket.send_json(dict(op=0, t='INTERACTION_CREATE', s=seq, d=payload))
        async with asyncio.timeout(1.5):
            return await self.waiting[iid]

    async def open(self, peer, actor):
        opened = await self.send(peer, actor, 3, dict(
            component_type=2, custom_id='bartender:quick:menu_search'))
        require(opened['type'] == 9, 'expected search form')
        return opened['data']

    async def submit(self, peer, actor, form, query):
        row, = form['components']
        field = row['component'] if 'component' in row else row['components'][0]
        value = dict(type=4, custom_id=field['custom_id'], value=query)
        result = await self.send(peer, actor, 5, dict(
            custom_id=form['custom_id'], components=[dict(type=1, components=[value])]))
        require(result['type'] == 4, 'expected one initial message')
        body = result['data']
        require(body['flags'] & 64 and not body['allowed_mentions']['parse'], 'unsafe reply')
        buttons = tuple((b['custom_id'], b.get('label')) for row in body['components']
                        for b in row['components'])
        require(all('admin' not in key for key, label in buttons), 'admin result')
        return body['content'], buttons


def add_members(bot):
    roles = [dict(id='1', name='@everyone', permissions='0')]
    for pos, name in enumerate(ROLE_NAMES.values(), start=2):
        roles.append(dict(id=str(pos), name=name, permissions='0'))
    actors = [dict(user=dict(id=str(100+i), username='fixture', avatar=None, discriminator='0'),
                   roles=[str(2 + i % 3)] if i % 3 != 2 else [], joined_at=None, flags=0)
              for i in range(COUNT)]
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=dict(
        id='99', username='synthetic', avatar=None, discriminator='0', bot=True))
    guild = discord.Guild(state=state, data=dict(id='1', name='fixture', owner_id='999',
                                                roles=roles, members=actors))
    state._guilds[1] = guild
    return actors


async def exercise(bot, route, callbacks, sample):
    actors = add_members(bot)
    with patch('cogs.menu.init_stats_db'):
        cog = Menu(bot, search_ranker=route)
    bot.add_view(QuickBarView(cog))
    async with loopback(bot) as (peer, gateway, receiver):
        async def forms():
            return await asyncio.gather(*(callbacks.open(peer, actor) for actor in actors))

        async def burst(opened):
            start = monotonic()
            results = await asyncio.gather(*(callbacks.submit(peer, actor, form, TERMS[i % len(TERMS)])
                                             for i, (actor, form) in enumerate(zip(actors, opened))))
            require(monotonic() - start < 1.5 and len(results) == COUNT, 'burst limit')
            return results

        original = await burst(await forms())
        require('今晚有空' in original[0][0] and '公會' in original[1][0], 'missing results')
        require('喺主選單' in original[0][0] and '你可以' in original[1][0], 'wrong languages')

        # A continues serving while the real B is waiting to return its admission verdict.
        read = route._read
        started, resume = asyncio.Event(), asyncio.Event()

        async def gate(*args):
            result = await read(*args)
            started.set()
            await resume.wait()
            return result

        with patch.object(route, '_read', gate):
            admit = asyncio.create_task(route.prepare())
            await asyncio.wait_for(started.wait(), 2)
            require(route._worker is None and await burst(await forms()) == original, 'warmup blocked A')
            opened = await forms()
            resume.set()
            require(await admit, 'candidate warmup')

        def live():
            require(route._worker is not None and route._worker.returncode is None, 'B unavailable')
            return route._worker

        async def healthy(forms_before_cutover):
            child = live()
            before = route._serial
            require(await burst(forms_before_cutover) == original, 'search drift')
            require(route._serial == before+COUNT and live() is child, 'unexpected fallback')

        await healthy(opened)
        for fault in ('exit', 'stall', 'wrong-result'):
            opened = await forms()
            child, before = live(), route._serial
            arrivals = len(peer.acks)
            if fault == 'exit':
                child.kill()
                await child.wait()
            elif fault == 'stall':
                child.send_signal(signal.SIGSTOP)

            async def inject(*args):
                serial, line = await read(*args)
                if fault == 'wrong-result':
                    return serial, b'["indexed-v1",%d,[[3,99999]]]' % serial + b'\n'
                return serial, line

            with patch.object(route, '_read', inject):
                require(await burst(opened) == original, 'bad fallback output')
            require(child.returncode is not None and route._worker is None, 'failed B still active')
            require(route._serial == before+1, 'queued requests retried a bad B')
            if fault == 'stall':
                require(len(peer.acks) > arrivals, 'no heartbeat during worker stall')
            before = route._serial
            require(await burst(await forms()) == original and before == route._serial, 'A not restored')
            print('ROLLBACK', fault, 'in_batch', COUNT, 'next_on_A', COUNT, flush=True)
            opened = await forms()
            require(await route.prepare() and live() is not child, 'failed re-admission')
            await healthy(opened)
        await peer.check(gateway, receiver, len(callbacks.starts))
        child = live()
        await route.close()
        require(child.returncode is not None, 'worker outlived owner shutdown')
        require(await burst(await forms()) == original, 'owner lost after shutdown')
        await peer.check(gateway, receiver, len(callbacks.starts))

        phases = await exercise_pair(cog, forms, burst, original, peer, COUNT, sample)
        await peer.check(gateway, receiver, len(callbacks.starts))
        phases += await exercise_double_failure(cog, forms, burst, original, peer, COUNT, sample)
        await peer.check(gateway, receiver, len(callbacks.starts))
        return phases


def memory():
    cg = Path('/sys/fs/cgroup')
    def value(name):
        return int((cg/name).read_text())
    require(os.getuid() == 10001 and os.listdir('/sys/class/net') == ['lo'], 'isolation')
    quota, period = map(int, (cg/'cpu.max').read_text().split())
    require(quota == period > 0 and value('memory.max') == 256*1024**2, 'cpu/memory limit')
    require(value('memory.swap.max') == value('memory.swap.current') == 0, 'swap')
    events = dict(row.split() for row in (cg/'memory.events').read_text().splitlines())
    require(all(events[k] == '0' for k in ('high', 'max', 'oom', 'oom_kill')), 'pressure')
    peak = value('memory.peak') / 1024**2
    current = value('memory.current') / 1024**2
    require(0 < current <= peak <= 216, 'memory headroom')
    print('LIMITS cpu 1 memory_MiB 256 swap 0 current_MiB %.2f peak_MiB %.2f' % (current, peak),
          'events', events, flush=True)
    return current


async def run(limited=False):
    padding = []
    if limited:
        current = memory()
        for _ in range(max(0, math.ceil(180 - current))):
            padding.append(b'X' * 1024**2)
        require(memory() >= 175, 'insufficient measured background load')
    route = SearchHandoff()
    callbacks = Responses()
    ctx = async_context.set(callbacks)
    try:
        async with Bot() as bot:
            async with asyncio.timeout(25):
                phases = await exercise(bot, route, callbacks, memory if limited else None)
    finally:
        await route.close()
        async_context.reset(ctx)
    require(len(callbacks.starts) == len(callbacks.sent) and not callbacks.duplicates, 'lost or repeated reply')
    if limited:
        memory()
    require(len(callbacks.sent) == (13 + phases) * COUNT * 2, 'coverage')
    require(callbacks.lost_ack == ['missing-field', 'truncated', 'timeout'], 'ack coverage')
    require(len(callbacks.submits) == (13 + phases) * COUNT, 'submit coverage')
    timings = sorted(callbacks.submits)
    p95 = timings[math.ceil(.95 * len(timings)) - 1]
    require(p95 <= 500, 'submit latency budget')
    print('SUBMITS', len(timings), 'lost_ack 3 p95_ms %.2f' % p95)
    data = sorted(callbacks.durations)
    require(data[math.ceil(.95*len(data))-1] <= 1000 and data[-1] < 1500, 'latency budget')
    print('GATEWAY_SEARCH interactions', len(data), 'duplicate 0 missing 0 p50_ms %.2f p95_ms %.2f max_ms %.2f' %
          (data[len(data)//2], data[math.ceil(.95*len(data))-1], data[-1]))


if __name__ == '__main__':
    asyncio.run(run(limited=sys.argv[1:] == ['--limited']))
