"""Load the real extensions without logging in. Standby uses a separate disposable store."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic
from unittest.mock import AsyncMock

CG = Path('/sys/fs/cgroup')
LIMITED = '--limited' in sys.argv


def check(ok, why):
    if not ok:
        raise AssertionError(why)


def sandbox(folder):
    return dict(PYTHONPATH='tests', DRINK_DATA_DIR=str(folder), LOG_LEVEL='CRITICAL',
                TWITCH_RELAY_CONFIG='[]', RSS_TRIAL_STOP='1', RSS_DELIVERY_SOURCES='',
                RSS_DIGEST_CONFIG='', HELPER_SANDBOX='')


def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        host = args[1][0] if event == 'socket.connect' else args[0]
        if host not in ('127.0.0.1', '::1'):
            raise RuntimeError('external network disabled')


def cpu():
    if not LIMITED:
        return 0
    values = dict(row.split() for row in (CG / 'cpu.stat').read_text().splitlines())
    return int(values['usage_usec']) / 1000


def sample(phase, start, used):
    if not LIMITED:
        print('BUDGET', phase, 'local_unlimited', flush=True)
        return 0
    quota, period = map(int, (CG / 'cpu.max').read_text().split())
    events = dict(row.split() for row in (CG / 'memory.events').read_text().splitlines())
    check(os.getuid() == 10001 and os.listdir('/sys/class/net') == ['lo'], 'isolation')
    check(quota == period > 0 and int((CG / 'memory.max').read_text()) == 256 * 1024**2, 'limits')
    check(int((CG / 'memory.swap.max').read_text()) == int((CG / 'memory.swap.current').read_text()) == 0,
          'swap')
    current = int((CG / 'memory.current').read_text()) / 1024**2
    peak = int((CG / 'memory.peak').read_text()) / 1024**2
    print('BUDGET', phase, 'current_MiB %.2f peak_MiB %.2f cpu_ms %.2f elapsed_ms %.2f' %
          (current, peak, cpu()-used, (monotonic()-start)*1000), flush=True)
    check(0 < current <= peak <= 216 and all(events[k] == '0' for k in ('high', 'max', 'oom', 'oom_kill')),
          'insufficient memory margin')
    return current


async def overlap(bot, query, fingerprint):
    start, used = monotonic(), cpu()
    resident = sample('before_standby', start, used)
    if LIMITED and resident*2 + 8 > 216:
        print('CAPACITY standby declined projected_above_216', flush=True)
        return
    with tempfile.TemporaryDirectory() as tmp:
        args = [sys.executable, '-B', '-m', 'gateway_full_budget', '--standby']
        child = await asyncio.create_subprocess_exec(*args, env=sandbox(tmp),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(14):
                ready = asyncio.create_task(child.stdout.readline())
                served = 0
                while not ready.done():
                    await query()
                    served += 1
                    await asyncio.sleep(.05)
                check(served and (await ready).decode().strip() == fingerprint, 'standby shape mismatch')
                await query()
                check(child.returncode is None and len(bot.extensions) > 0, 'lost owner')
                sample('full_plus_standby', start, used)
                child.stdin.write(b'close\n')
                await child.stdin.drain()
                check(await child.wait() == 0 and not await child.stdout.read(), 'standby shutdown')
                await query()
                print('CAPACITY standby loaded searches_during_boot', served, 'connections 1', flush=True)
        finally:
            if child.returncode is None:
                child.kill()
                await child.wait()


@asynccontextmanager
async def loaded():
    import config
    import discord
    from bot import Bot
    from core.storage_paths import DATA_DIR
    from data.menu_registry import MENU_ITEMS_BY_LAYER
    import cogs

    check(DATA_DIR == Path(os.environ['DRINK_DATA_DIR']), 'wrong data root')
    expected = {'cogs.' + p.stem for p in Path(cogs.__file__).parent.glob('*.py')
                if not p.name.startswith('_') and '.' not in p.stem}
    async with Bot() as bot:
        bot._connection.application_id = 101
        bot.http.bulk_upsert_global_commands = AsyncMock(return_value=[])
        bot.http.bulk_upsert_guild_commands = AsyncMock(return_value=[])
        receipt = DATA_DIR / f'command-sync-v1-101-{config.GUILD_ID}.json'
        expected_syncs = int(not receipt.exists())
        await bot.setup_hook()
        check(expected and set(bot.extensions) == expected, 'incomplete extension load')
        commands = bot.tree.get_commands(guild=discord.Object(config.GUILD_ID))
        check(commands and receipt.exists() and bot.http.bulk_upsert_guild_commands.await_count == expected_syncs,
              'command registration or receipt reuse')
        check(all(callable(getattr(bot.get_cog(item.cog), item.method, None))
                  for items in MENU_ITEMS_BY_LAYER.values() for item in items), 'missing menu callback')
        fingerprint = f'FULL extensions {len(expected)} cogs {len(bot.cogs)} commands {len(commands)}'
        yield bot, fingerprint


async def run():
    start, used = monotonic(), cpu()
    from discord.webhook.async_ import async_context
    from gateway_search_peer import loopback
    from gateway_search_trial import Responses, add_members
    from gateway_search_pair import Pair, Cached

    async with loaded() as (bot, fingerprint):
        print(fingerprint, flush=True)
        if '--standby' in sys.argv:
            check(sys.stdin.readline() == 'close\n', 'unexpected control')
            return
        sample('full_setup', start, used)
        callbacks = Responses()
        ctx = async_context.set(callbacks)
        actor = add_members(bot)[0]
        menu = bot.get_cog('Menu')
        check(menu is not None and menu.search_ranker is None, 'unexpected menu entry')
        try:
            async with loopback(bot) as (peer, gateway, reader):
                async def query():
                    form = await callbacks.open(peer, actor)
                    result = await callbacks.submit(peer, actor, form, '公會')
                    check('公會' in result[0], 'private search failed')
                    return result

                reference = await query()
                sample('full_search', start, used)
                pair = Pair()
                start, used = monotonic(), cpu()
                try:
                    check(await pair.old.prepare(), 'A failed')
                    menu.search_ranker = pair
                    check(await query() == reference, 'A mismatch')
                    sample('full_plus_ranker', start, used)
                    check(await pair.promote(Cached()), 'B failed')
                    check(await query() == reference and pair.local == 0 and sum(pair.served.values()) == 2,
                          'ranker fallback')
                    sample('full_plus_two_rankers', start, used)
                finally:
                    menu.search_ranker = None
                    await pair.close()
                await overlap(bot, query, fingerprint)
                await peer.check(gateway, reader, len(callbacks.starts))
                check(not callbacks.duplicates and callbacks.starts.keys() == callbacks.sent.keys(),
                      'lost or duplicate reply')
                print('CAPACITY searches', len(callbacks.submits), 'worst_ms %.2f' % max(callbacks.durations),
                      'ready_event 0 external_calls 0', flush=True)
        finally:
            async_context.reset(ctx)
    sample('shutdown', start, used)


if __name__ == '__main__':
    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory() as folder:
        os.environ.clear()
        os.environ.update(sandbox(folder))
        asyncio.run(run())
