"""Offline SDK handoff trial. Run PYTHONPATH=tests python -B -m resident_gateway_trial."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from time import monotonic
from unittest.mock import AsyncMock

from features.resident_package import encode
from scripts.resident_release import sender_args

IMAGE = 'a' * 40
ALIAS = '相約開波'
CG = Path('/sys/fs/cgroup')


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


def budget(phase):
    def value(file):
        return int((CG / file).read_text())

    check(os.getuid() == 10001 and os.listdir('/sys/class/net') == ['lo'], 'isolation')
    quota, period = map(int, (CG / 'cpu.max').read_text().split())
    check(quota == period > 0 and value('memory.max') == 256 * 1024**2, 'limits')
    check(value('memory.swap.max') == value('memory.swap.current') == 0, 'swap')
    events = dict(row.split() for row in (CG / 'memory.events').read_text().splitlines())
    cpu = dict(row.split() for row in (CG / 'cpu.stat').read_text().splitlines())
    current_bytes = value('memory.current')
    peak_bytes = value('memory.peak')
    current = current_bytes / 1024**2
    peak = peak_bytes / 1024**2
    print('RAW_MEMORY', phase, current_bytes, peak_bytes, flush=True)
    print('BUDGET', phase, 'cpu 1 memory_MiB 256 swap 0 current_MiB %.2f peak_MiB %.2f cpu_total_ms %.2f' %
          (current, peak, int(cpu['usage_usec']) / 1000), flush=True)
    check(0 < current <= peak <= 216 and all(events[k] == '0' for k in ('high', 'max', 'oom', 'oom_kill')),
          'insufficient headroom')
    return current_bytes, peak_bytes


def offline(event, args):
    if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo'):
        if event != 'socket.getaddrinfo' and isinstance(args[1], (str, bytes)):
            return  # Unix domain socket to the release process.
        host = args[0] if event == 'socket.getaddrinfo' else args[1][0]
        check(host in ('127.0.0.1', '::1'), 'external network disabled')


async def setup(bot, data):
    import cogs
    import config
    import discord
    from core.storage_paths import DATA_DIR

    check(DATA_DIR == data, 'wrong data root')
    expected = {'cogs.' + p.stem for p in Path(cogs.__file__).parent.glob('*.py')
                if not p.name.startswith('_') and '.' not in p.stem}
    bot._connection.application_id = 101
    bot.http.bulk_upsert_global_commands = AsyncMock(return_value=[])
    bot.http.bulk_upsert_guild_commands = AsyncMock(return_value=[])
    await bot.setup_hook()
    check(expected and set(bot.extensions) == expected, 'incomplete extension load')
    commands = bot.tree.get_commands(guild=discord.Object(config.GUILD_ID))
    check(commands and bot.http.bulk_upsert_guild_commands.await_count == 1, 'registration')
    print('FULL extensions', len(expected), 'cogs', len(bot.cogs), 'commands', len(commands), flush=True)


@asynccontextmanager
async def control_channel(owner, control):
    if not limited:
        async with owner.serve(control) as path:
            yield path
        return
    # In the network-none container both peers are UID 10001. Exercise the
    # installed sender unchanged. Only this fixture omits the root caller check.
    from features.resident_package import ENDPOINT, MAX_BYTES
    server = await asyncio.start_unix_server(
        lambda r, w: owner._receive(r, w, False), ENDPOINT, limit=MAX_BYTES, backlog=2)
    try:
        async with server:
            yield None
    finally:
        await owner.close()


async def deliver(path, target, query, reference, *, before=IMAGE, aliases=None,
                  tonight='standard', club='standard', bar='standard'):
    packet = json.dumps(dict(image=IMAGE, before=before, target=target,
                             aliases={ALIAS: '約局'} if aliases is None else aliases, schema=2,
                             tonight=tonight, club=club, bar=bar))
    args = sender_args(packet.encode(), IMAGE)
    if path is not None:
        # Developer workstation only. Use a private temporary socket instead
        # of Linux abstract IPC. No sender options can change its live endpoint.
        args[4:5] = [sys.executable, '-ISBu', '-c',
                     "import sys; sys.path.insert(0, sys.argv[1]); "
                     "import resident_sender_reference as s; s.ENDPOINT = sys.argv[2]; "
                     "s.check_owner = lambda conn: None; sys.stdout.buffer.write(s.deliver(*sys.argv[3:]))",
                     str(Path(__file__).resolve().parent), str(path)]
    if limited:
        budget('send_' + target[0])
    child = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(os.environ, PATH='/usr/local/bin:' + os.defpath, APP_COMMIT=IMAGE, RESIDENT_SEARCH='1'))
    count = 0
    try:
        async with asyncio.timeout(8):
            delivery = asyncio.create_task(child.communicate())
            try:
                await asyncio.sleep(0)
                while not delivery.done():
                    check(await query('公會') == reference, 'existing search changed during delivery')
                    if not delivery.done():
                        count += 1
                        await asyncio.sleep(.01)
                stdout, stderr = await delivery
                expected = encode({'active': target, 'image': IMAGE}) + b'\nguard-exited-zero\n'
                check(stdout == expected and not stderr, 'invalid delivery receipt')
                check(child.returncode == 0 and count, 'delivery failed or no overlapping response')
            finally:
                delivery.cancel()
                await asyncio.gather(delivery, return_exceptions=True)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    return count


async def exercise(bot, owner, path, calls, sample, panels):
    async def query(text):
        return await calls.submit(await calls.open(), text)

    guild = await query('公會')
    plan = await query('約局')
    missing = await query(ALIAS)
    check('公會' in guild[0] and '喺主選單' in guild[0], 'missing guild result')
    check('喺主選單' in plan[0] and '約局' in plan[0], 'missing plan result')
    check('未搵到' in missing[0], 'alias already configured')
    check('bartender:quick:guild_cards' in dict(guild[1])
          and 'bartender:quick:squad_plans' in dict(plan[1])
          and 'bartender:quick:squad_plans' not in dict(missing[1]), 'unexpected search buttons')
    for target, fault in [('b' * 40, 'exit'), ('c' * 40, 'stall')]:
        check(owner.active == IMAGE and owner.worker is None, 'unexpected initial version')
        # A second member can keep a modal open while the first keeps searching.
        opened = await calls.open(other=True)
        sample('before_' + target[0])
        count = await deliver(path, target, query, guild)
        worker = owner.worker
        check(owner.active == target and worker and worker.returncode is None, 'worker unavailable')
        check(await calls.submit(opened, ALIAS, other=True) == plan, 'pre-cutover modal did not use new version')
        check(await query('公會') == guild and await query(ALIAS) == plan, 'unexpected result on B')
        check(owner.worker is worker and owner.active == target, 'lost B')
        sample('active_' + target[0])
        pending = await calls.open()
        start = monotonic()
        if fault == 'exit':
            worker.kill()
            await worker.wait()
        else:
            worker.send_signal(signal.SIGSTOP)
        check(await calls.submit(pending, ALIAS) == missing, 'bad fallback during fault')
        elapsed = (monotonic() - start) * 1000
        check(owner.active == IMAGE and owner.worker is None, 'owner did not recover')
        await asyncio.wait_for(worker.wait(), 1)
        check(await query('公會') == guild and await query(ALIAS) == missing, 'A not restored')
        print('ROLLBACK', fault, 'target', target[0], 'overlapping_searches', count,
              'preopened_modal_ok 1 fallback_ms %.2f' % elapsed, flush=True)

    # Stage with both the current and its predecessor still alive. Change the
    # dictionary on each release and check the first lookup after losing F.
    sample('before_chain')
    workers = []
    for name, aliases, expected in [('d', {ALIAS: '公會'}, guild),
                                    ('e', {ALIAS: '約局'}, plan),
                                    ('f', {'齊齊來玩': '公會'}, missing)]:
        target = name * 40
        await deliver(path, target, query, guild, before=owner.active, aliases=aliases)
        check(owner.active == target and await query(ALIAS) == expected, 'wrong active dictionary')
        workers.append(owner.worker)
        sample('chain_' + name)
    check(workers[0].returncode is not None and workers[1].returncode is None, 'wrong retire order')
    workers[2].kill()
    await workers[2].wait()
    check(await query(ALIAS) == plan and owner.active == 'e' * 40, 'previous dictionary unavailable')
    print('CHAIN versions 3 old_retired 1 previous_recovered 1', flush=True)

    # E already has the plan alias. Each subsequent delivery changes one panel only.
    async def stage(name, *, club='standard', bar='standard'):
        target = name * 40
        count = await deliver(path, target, query, guild, before=owner.active,
                              tonight='soonest', club=club, bar=bar)
        worker = owner.worker
        check(owner.active == target and worker and worker.returncode is None, 'inactive panel release')
        await panels.verify(soonest=True, mine_first=club == 'mine_first')
        check(await query(ALIAS) == plan and owner.active == target, 'panel delivery lost search')
        sample('panel_' + name)
        print('PANEL_RELEASE', name, 'overlapping_searches', count, flush=True)
        return worker

    await panels.verify(soonest=False, mine_first=False)
    worker = await stage('5')
    worker.kill()
    await asyncio.wait_for(worker.wait(), 1)
    await panels.verify(soonest=False, mine_first=False)
    check(owner.active == 'e' * 40 and await query(ALIAS) == plan, 'tonight rollback lost search')
    await stage('1')
    worker = await stage('2', club='mine_first')
    worker.kill()
    await asyncio.wait_for(worker.wait(), 1)
    await panels.verify(soonest=True, mine_first=False)
    check(owner.active == '1' * 40 and await query(ALIAS) == plan, 'club rollback lost previous revision')
    await stage('3', club='mine_first')

    from resident_bar import verify_bar
    await verify_bar(bot, 'standard')
    worker = await stage('4', club='mine_first', bar='tonight_first')
    await verify_bar(bot, 'tonight_first')
    worker.send_signal(signal.SIGSTOP)
    await verify_bar(bot, 'standard')
    await asyncio.wait_for(worker.wait(), 1)
    await panels.verify(soonest=True, mine_first=True)
    check(owner.active == '3' * 40 and await query(ALIAS) == plan, 'bar rollback lost previous revision')
    print('PANEL_ROLLBACK tonight_exit 1 club_exit 1 bar_stall 1 previous_preserved 3', flush=True)
    # Layout-only handoff and automatic rollback, without losing the earlier
    # Tonight order, club policy, search alias or the open Gateway connection.
    count = await deliver(path, '6' * 40, query, guild, before=owner.active,
                          tonight='soonest:places,time,mode,tags', club='mine_first')
    check(owner.active == '6' * 40, 'layout not active')
    await panels.verify(soonest=True, mine_first=True, places_first=True)
    worker = owner.worker
    worker.kill()
    await asyncio.wait_for(worker.wait(), 1)
    await panels.verify(soonest=True, mine_first=True)
    check(owner.active == '3' * 40 and await query(ALIAS) == plan, 'layout rollback lost prior state')
    print('LAYOUT_ROLLBACK exit 1 previous_preserved 1 overlapping_searches', count, flush=True)

    # The same open Gateway must render a whole private card from one snapshot.
    # Exercise both fault paths at the user entry, not by directly calling resolve.
    card = 'room_first:guide:tempvc'
    worker = await stage('7', club='mine_first', bar=card)
    await verify_bar(bot, card)
    worker.send_signal(signal.SIGSTOP)
    start = monotonic()
    await verify_bar(bot, 'standard')
    elapsed = (monotonic() - start) * 1000
    await asyncio.wait_for(worker.wait(), 1)
    check(owner.active == '3' * 40, 'card timeout lost prior settings')
    await stage('8', club='mine_first', bar=card)
    await verify_bar(bot, card)
    count = await deliver(path, '9' * 40, query, guild, before=owner.active, bar=card,
                          tonight='soonest:5', club='mine_first')
    check(owner.active == '9' * 40, 'page size not active')
    await panels.verify(soonest=True, mine_first=True, short=True)
    worker = owner.worker
    worker.kill()
    await asyncio.wait_for(worker.wait(), 1)
    await panels.verify(soonest=True, mine_first=True)
    await verify_bar(bot, card)
    check(owner.active == '8' * 40 and await query(ALIAS) == plan, 'lost card or alias on fallback')
    print('PRESET_ROLLBACK bar_stall_ms %.2f page_exit 1 prior_card_kept 1 overlapping_searches'
          % elapsed, count, flush=True)
    panels.report()


async def run(root, sample):
    from discord.webhook.async_ import async_context
    from bot import Bot
    from features.resident_search import ResidentSearch, check_capacity
    from resident_peer import Responses, loopback, members
    from resident_panels import Panels

    checks = []

    def capacity():
        if limited:
            check_capacity()
        checks.append(len(checks))
        sample('capacity_' + str(len(checks)))

    owner = ResidentSearch(IMAGE, capacity=capacity)
    async with Bot(resident=owner) as bot:
        await setup(bot, root)
        baseline = sample('setup')
        calls = Responses(members(bot))
        panels = Panels(bot, root)
        ctx = async_context.set(calls)
        try:
            control = root / 'control'
            control.mkdir(mode=0o700)
            async with control_channel(owner, control) as path, loopback(bot) as (peer, gateway, reader):
                calls.peer = peer
                await exercise(bot, owner, path, calls, sample, panels)
                await peer.check(gateway, reader, len(calls.starts))
        finally:
            async_context.reset(ctx)
    check(len(checks) == 28, 'missing capacity checks')
    check(not calls.duplicates and calls.starts.keys() == calls.sent.keys(), 'lost or duplicate reply')
    check(len(calls.submits) * 2 == len(calls.sent), 'incomplete modal')
    check(max(calls.durations) < 1500, 'slow response')
    print('RESIDENT interactions', len(calls.sent), 'duplicate 0 missing 0 max_ms %.2f' %
          max(calls.durations), 'ready_event 0', flush=True)
    result = sample('shutdown')
    if limited:
        print('PEAK_DELTA_BYTES', result[1] - baseline[0], flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--limited', action='store_true')
    limited = parser.parse_args().limited
    sys.addaudithook(offline)
    if limited:
        budget('start')
    with tempfile.TemporaryDirectory(dir='/tmp') as folder:
        os.environ.clear()
        os.environ.update(PYTHONPATH='tests', DRINK_DATA_DIR=folder, LOG_LEVEL='CRITICAL',
                          TWITCH_RELAY_CONFIG='[]', RSS_TRIAL_STOP='1', RSS_DELIVERY_SOURCES='',
                          RSS_DIGEST_CONFIG='', HELPER_SANDBOX='', PYTHON_DOTENV_DISABLED='1')
        asyncio.run(asyncio.wait_for(run(Path(folder), budget if limited else lambda phase: None), 30))
