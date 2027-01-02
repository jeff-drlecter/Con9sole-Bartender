"""Exercise existing XP and welcome-reminder transactions, with a fake Discord sink."""
import asyncio
from collections import Counter
from datetime import datetime, timezone
import os
import sys
from types import SimpleNamespace as Obj

from limits import require

GUILD = 71
STAMP = 1700000000
JOINED = datetime.fromtimestamp(STAMP, timezone.utc).isoformat(timespec='microseconds')
USERS = 12


class Effects:
    def __init__(self, root, temp, *, initialize=True):
        # This script owns one private interpreter. Set all storage paths before imports.
        os.environ.update(DRINK_DATA_DIR=str(temp), STATS_DB_PATH=str(temp / 'stats.sqlite3'))
        sys.path.insert(0, str(root))
        sys.modules['config'] = Obj(GUILD_ID=GUILD, WELCOME_CHANNEL_ID=72)
        sys.modules['features.welcome_verification'] = Obj(remembered=lambda member: False)
        sys.modules['features.welcome_reminder_card'] = Obj(prepare_reminder=self.prepare)
        from features import welcome_reminders as reminders
        from features.community_levels import Ledger

        self.q = reminders
        self.path = temp / 'xp.sqlite3'
        require(reminders.STATS_DB == temp / 'stats.sqlite3', 'unexpected storage')
        self.ledger = Ledger(self.path)
        if initialize:
            self.ledger.configure(GUILD, mode='preview')
        self.attempts = Counter()
        self.accepted = Counter()
        self.reopens = 0
        self.awards = 0
        self.release = asyncio.Event()

    async def prepare(self, bot, member, joined, message):
        return Obj(id=72, guild=Obj(id=GUILD), send=self.send), member, None

    async def send(self, member, *, view, nonce, allowed_mentions):
        require(nonce == f'c9wr:{member+1000}', 'wrong notification key')
        require(allowed_mentions.to_dict()['users'] == [member], 'wrong recipient')
        self.attempts[member] += 1
        if member % 3 != 0:
            self.accepted[member] += 1
        # Hold the receipt open across the search worker fault. No actual transport.
        await self.release.wait()
        if member % 3 == 0:
            raise asyncio.CancelledError  # cancelled before the fake sink accepted it
        if member % 3 == 1:
            raise TimeoutError  # accepted but no acknowledgement

    def queue(self):
        entry = Obj(verification=Obj(locks={}))
        return self.q.WelcomeReminders(Obj(get_cog=lambda name: entry, is_ready=lambda: True))

    def seed(self, members):
        for user in members:
            self.q._schedule(self.q.Welcome(GUILD, user, JOINED, user+1000))

    async def start(self, members):
        self.release.clear()
        # Equal join times have no defined tie order. Alternate insertion order.
        order = members if self.reopens % 2 == 0 else reversed(members)
        await asyncio.to_thread(self.seed, order)
        before = self.attempts.copy()
        # Each handler has its own locks. SQLite is the shared authority.
        tasks = []
        try:
            for _ in members:
                count = self.attempts.total()
                tasks.append(asyncio.create_task(self.queue().process_next()))
                while self.attempts.total() == count:
                    if tasks[-1].done():
                        tasks[-1].result()
                        raise RuntimeError('reminder never reached sink')
                    await asyncio.sleep(.001)
            require(self.attempts - before == Counter(members), 'incorrect in-flight audience')
            return tasks
        except BaseException:
            self.release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def replay(self, members):
        await asyncio.to_thread(self.seed, members)
        checks = await asyncio.gather(*(self.queue().process_next() for _ in range(4)))
        require(all(v is None for v in checks), 'reminder re-armed')

    async def finish(self, tasks):
        self.release.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        require(sum(isinstance(v, asyncio.CancelledError) for v in outcomes) == USERS//3
                and all(isinstance(v, asyncio.CancelledError) or v == 0 for v in outcomes),
                'unexpected delivery failure')

    def award(self, user, replay):
        # A new connection per operation. Later attempts are beyond voice cooldown.
        now = STAMP + (301 if replay else 0)
        normal = self.ledger.award(GUILD, user, 'voice', f'voice:{user}:1', now)
        bonus = self.ledger.share_bonus(GUILD, user, 73, 'lab', 1, STAMP)
        return int(normal is not None) + int(bonus is not None)

    async def reopen(self):
        self.ledger = await asyncio.to_thread(type(self.ledger), self.path)
        self.reopens += 1

    def verify(self, count):
        from core.sqlite_storage import connect_sqlite
        members = range(1, count+1)
        require(self.awards == 2*count, 'wrong number of positive XP results')
        with connect_sqlite(self.path) as db:
            require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'XP integrity')
            require(dict(db.execute('SELECT user,total FROM xp')) == {u: 26 for u in members}, 'total XP')
            require(dict(db.execute('SELECT user,points FROM periods')) ==
                    {u: 26 for u in members}, 'weekly XP')
            expected = {(u, f'voice:{u}:1', 25) for u in members}
            expected |= {(u, f'vs:73:{u}:lab:1', 1) for u in members}
            require(set(db.execute('SELECT user,event,amount FROM xp_events')) == expected, 'XP receipts')
        # A fresh event outside cooldown must still work. This control lives
        # in a separate guild to avoid changing the measured cohort totals.
        self.ledger.configure(GUILD+1, mode='preview')
        require(self.ledger.award(GUILD+1, 1, 'voice', 'first', STAMP) == (0, 25)
                and self.ledger.award(GUILD+1, 1, 'voice', 'second', STAMP+301) == (25, 50),
                'fresh XP event blocked by cooldown')
        require(self.attempts == Counter(members), 'wrong number of send attempts')
        require(self.accepted == Counter(u for u in members if u % 3), 'fake delivery mismatch')
        with connect_sqlite(self.q.STATS_DB) as db:
            require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'notice integrity')
            rows = db.execute('SELECT member,state FROM welcome_reminder').fetchall()
            states = ('reserved', 'needs_review', 'sent')
            require(sorted(rows) == [(u, states[u % 3]) for u in members], 'notice receipts')
        print('EFFECTS users', count, 'xp_events', self.awards, 'xp_total', count*26,
              'send_calls', self.attempts.total(), 'sink_accepted', self.accepted.total(),
              'states', dict(Counter(dict(rows).values())), 'duplicates 0', flush=True)
