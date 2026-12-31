"""Offline only: two members and one local SDK Gateway. No Discord login."""
import asyncio
import os
from pathlib import Path
import resource
import signal
import sys
import tempfile
from time import monotonic
from unittest.mock import patch

from rank_lab.handoff import A, B, BASE, ROOT, Switch
from rank_lab.journal import SnapshotMismatch
from rank_lab.publisher_replay import replay
from resident_gateway_trial import budget, check, offline, setup


def pause_acks(acks, start, stop):
    hits = sum(start < stamp < stop for stamp in acks)
    check(hits > 0, 'no ACK within the stalled request before rollback')
    return hits


async def verify(calls, owner, peer, fault, sample, reboot):
    async def ask(word='我的', other=False):
        return await calls.submit(await calls.open(other=other), word, other=other)

    stock = await ask()
    plan = await ask('約局')
    check(await ask('相約開波') == plan, 'baked alias')
    lines = stock[0].splitlines()
    check(len(lines) == 5 and '排行榜' in lines[2], 'expected tie in initial results')
    expected = '\n'.join([lines[0], lines[1], lines[3], lines[4], lines[2]])

    await owner.install(A, (ROOT / 'a.rank').read_bytes())
    check(await ask() == stock, 'baseline differs')
    owner = await reboot(save='A')
    old = owner.current
    preopened = await calls.open(other=True)
    # One real numeric request is in flight at the exact moment of the swap.
    async with asyncio.timeout(1):
        n = len(peer.acks)
        while len(peer.acks) == n:
            await asyncio.sleep(.002)
    before = len(peer.acks)
    serial = old.serial
    old.proc.send_signal(signal.SIGSTOP)
    pending = asyncio.create_task(ask())
    try:
        async with asyncio.timeout(.4):
            while old.serial == serial and not pending.done():
                await asyncio.sleep(.001)
        await owner.install(B, (ROOT / 'b.rank').read_bytes())
        check(not pending.done() and owner.previous is old and old.pipe.locked(), 'no overlap')
        new = await calls.submit(preopened, '我的', other=True)
        check(new[0] == expected and set(new[1]) == set(stock[1]), 'wrong B result or buttons')
        check(not pending.done() and not owner.fallbacks, 'lost A during staging')
    finally:
        if old.proc.returncode is None:
            old.proc.send_signal(signal.SIGCONT)
        first = await pending
    check(first == stock and not owner.fallbacks, 'old reply changed')
    sample('two-workers')
    for _ in range(6):
        pair = await asyncio.gather(ask(), ask('我的', True))
        check(pair == [new, new], 'parallel order mismatch')
    check(await ask('相約開波') == plan, 'alias changed by ranking')
    async with asyncio.timeout(1):
        while len(peer.acks) <= before:
            await asyncio.sleep(.002)
    during = len(peer.acks)
    check(owner.active == B.digest and not owner.fallbacks, 'not on B')
    form = await calls.open()
    owner = await reboot(save='B', restore='A')
    check(owner.active == B.digest and await ask(other=True) == new, 'B not restored')
    broken = owner.current
    child = broken.proc
    stamps = []
    discard = owner._discard

    async def mark_discard(gen):
        check(gen is broken and not stamps, 'unexpected rollback')
        stamps.append(monotonic())
        await discard(gen)

    start = monotonic()
    if fault == 'exit':
        child.kill()
        await child.wait()
    else:
        child.send_signal(signal.SIGSTOP)
    after_signal = monotonic()
    with patch.object(owner, '_discard', mark_discard):
        check(await calls.submit(form, '我的') == stock, 'unsafe recovery')
    delta = (monotonic() - start) * 1000
    check(len(stamps) == 1, 'missing discard boundary')
    if fault == 'stall':
        print('ACKs_after_stop_before_discard', pause_acks(peer.acks, after_signal, stamps[0]))
    check(owner.active == A.digest and owner.fallbacks == 1, 'did not restore A')
    check(child.returncode is not None and await ask(other=True) == stock, 'rollback incomplete')
    owner = await reboot(restore='B')
    check(owner.active == A.digest and await ask() == stock, 'rollback lost on restart')
    for receipt, name in ((A, 'a.rank'), (B, 'b.rank')):
        try:
            await owner.install(receipt, (ROOT / name).read_bytes())
        except ValueError:
            continue
        raise AssertionError('replayed a consumed release')
    print(f'RECOVERY {fault} restored=B rollback=A replays_rejected=2')
    async with asyncio.timeout(1):
        n = len(peer.acks)
        while len(peer.acks) == n:
            await asyncio.sleep(.002)
    print(f'{fault} fallback_ms={delta:.2f} ACKs_before={before} B={during} after={len(peer.acks)}')


async def trial(root, sample):
    from bot import Bot
    from discord.webhook.async_ import async_context
    from features.menu_search import MenuSearchModal
    from features.resident_search import ResidentSearch
    from resident_peer import Responses, loopback, members

    pid = os.getpid()
    print(f'PUBLISHER offline_replay=1 conflicts_rejected={replay()}')
    retained = root / 'retained'
    retained.mkdir()
    restore = root / 'restore'
    restore.mkdir()
    async with Bot(resident=ResidentSearch.installed()) as bot:
        await setup(bot, root)
        sample('startup')
        calls = Responses(members(bot))
        ctx = async_context.set(calls)
        try:
            async with loopback(bot) as (peer, gateway, reader):
                calls.peer = peer
                for fault in ('exit', 'stall'):
                    history = restore / (fault + '.db')
                    witness = retained / history.name
                    owner = await Switch.recover(BASE, history, witness=witness, create=True)
                    saved = {}

                    async def reboot(*, save=None, restore=None):
                        nonlocal owner
                        await owner.close()
                        if save:
                            saved[save] = history.read_bytes()
                        if restore:
                            # Only the fixture may put the intact current file back.
                            good = history.read_bytes()
                            history.write_bytes(saved[restore])
                            try:
                                with patch.object(Switch, '_start', side_effect=AssertionError('stale worker')):
                                    await Switch.recover(BASE, history, witness=witness)
                            except SnapshotMismatch:
                                print('SNAPSHOT', fault, f'stale_{restore}=blocked workers_started=0')
                            else:
                                raise AssertionError('retired version restored')
                            finally:
                                history.write_bytes(good)
                        owner = await Switch.recover(BASE, history, witness=witness)
                        return owner

                    async def order(_modal, matches):
                        return await owner.order(matches)

                    try:
                        with patch.object(MenuSearchModal, 'order_matches', order):
                            await verify(calls, owner, peer, fault, sample, reboot)
                    finally:
                        await owner.close()
                await peer.check(gateway, reader, len(calls.starts))
        finally:
            async_context.reset(ctx)
    check(os.getpid() == pid and not calls.duplicates and calls.sent.keys() == calls.starts.keys(),
          'restart or lost/duplicate reply')
    check(2 * len(calls.submits) == len(calls.sent) and max(calls.durations) < 1500, 'response gate')
    print('SDK interactions', len(calls.sent), 'private replies', len(calls.submits),
          'missing 0 duplicate 0 max_ms %.2f' % max(calls.durations))
    sample('closed')
    scale = 1024 ** 2 if sys.platform == 'darwin' else 1024
    for label, scope in [('owner', resource.RUSAGE_SELF), ('children', resource.RUSAGE_CHILDREN)]:
        times = resource.getrusage(scope)
        print(label, 'ru_maxrss_MiB %.2f cpu_s %.3f' %
              (times.ru_maxrss / scale, times.ru_utime + times.ru_stime))


if __name__ == '__main__':
    sys.addaudithook(offline)
    limited = sys.argv[1:] == ['--limited']
    if limited:
        budget('start')
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.clear()
        os.environ.update(DRINK_DATA_DIR=tmp, LOG_LEVEL='CRITICAL', TWITCH_RELAY_CONFIG='[]',
                          RSS_TRIAL_STOP='1', RSS_DELIVERY_SOURCES='', RSS_DIGEST_CONFIG='',
                          HELPER_SANDBOX='', PYTHON_DOTENV_DISABLED='1', APP_COMMIT=BASE)
        asyncio.run(asyncio.wait_for(trial(Path(tmp), budget if limited else lambda _: None), 15))
