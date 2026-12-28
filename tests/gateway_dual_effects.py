"""Synthetic voice event and existing reminder pipeline, for disposable children only."""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import signal
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import patch


def root():
    folder = Path(os.environ['DRINK_DATA_DIR'])
    if not (folder / 'dual-fixture').is_file():
        raise RuntimeError('missing disposable workspace')
    return folder


def voice(boundary):
    from features.community_levels import Ledger

    folder = root()
    ledger = Ledger(folder / 'voice.sqlite3')
    with closing(sqlite3.connect(folder / 'events.sqlite3')) as events:
        if boundary != 'resume':
            ledger.configure(1, mode='preview')
            with events:
                events.execute('CREATE TABLE events(uid INTEGER PRIMARY KEY, stamp INTEGER)')
                events.execute('INSERT INTO events VALUES(100, 1700000000)')
        uid, stamp = events.execute('SELECT * FROM events').fetchone()
    if boundary == 'queued':
        return
    award = ledger._record_award

    def before_commit(*args):
        result = award(*args)
        print('["xp", "transaction"]', flush=True)
        signal.pause()  # killed with a real transaction still open
        raise RuntimeError('unexpected resume')

    def base(now):
        return ledger.award(1, uid, 'voice', f'voice:{uid}:1', now)

    def extra():
        return ledger.share_bonus(1, uid, 73, 'fixture', 1, stamp)

    if boundary == 'transaction':
        with patch.object(ledger, '_record_award', before_commit):
            base(stamp)
    base(stamp)
    if boundary != 'base':
        extra()
    if boundary == 'resume':
        # Outside the cooldown, a repeated award would expose broken receipts.
        if base(stamp + 301) is not None or extra() is not None:
            raise AssertionError('replay credited')


async def reminder(boundary):
    folder = root()
    from features import welcome_reminders as queue

    if queue.STATS_DB != folder / 'community_stats.sqlite3':
        raise RuntimeError('unexpected reminder path')

    def stop(where):
        if boundary == where:
            print(where, flush=True)
            signal.pause()
            raise RuntimeError('unexpected resume')

    async def sink(content, *, view, nonce, allowed_mentions):
        if (content != 'fixture' or nonce != 'c9wr:710' or allowed_mentions.to_dict()['users'] != [100]):
            raise AssertionError('wrong notice')
        stop('reserved')
        print('received', flush=True)  # pipe is the sole mock destination
        stop('accepted')

    async def prepare(*args):
        channel = SimpleNamespace(id=72, guild=SimpleNamespace(id=1), send=sink)
        return channel, 'fixture', None

    entry = SimpleNamespace(verification=SimpleNamespace(locks={}))
    bot = SimpleNamespace(is_ready=lambda: True, get_cog=lambda name: entry)
    with patch.object(queue, 'config', SimpleNamespace(GUILD_ID=1, WELCOME_CHANNEL_ID=72)), \
            patch.object(queue, 'remembered', return_value=False), patch.object(queue, 'prepare_reminder', prepare):
        row = queue.Welcome(1, 100, '2023-11-14T22:13:20.000000+00:00', 710)
        queue._schedule(row)
        stop('waiting')
        await queue.WelcomeReminders(bot).process_next()
        stop('sent')
        if boundary == 'resume':
            queue._schedule(row)
            await queue.WelcomeReminders(bot).process_next()
            print('complete', flush=True)


if __name__ == '__main__':
    asyncio.run(reminder(sys.argv[1]))
