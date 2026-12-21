"""One event-driven reminder per new welcome. Never scan the guild or retry a send."""
import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import logging
from typing import NamedTuple

import discord

import config
from core.sqlite_storage import connect_sqlite
from core.storage_paths import STATS_DB
from features.welcome_reminder_card import prepare_reminder
from features.welcome_verification import remembered

log = logging.getLogger(__name__)
DELAY = timedelta(hours=24)


class Welcome(NamedTuple):
    guild: int
    member: int
    joined: str
    message: int


def _utcnow():
    return datetime.now(timezone.utc)


def _key(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _schedule(row):
    with connect_sqlite(STATS_DB) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS welcome_reminder (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, joined TEXT NOT NULL,
            message INTEGER NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY (guild, member, joined))""")
        db.execute("""CREATE INDEX IF NOT EXISTS welcome_reminder_waiting
                      ON welcome_reminder(guild, joined) WHERE state='waiting'""")
        db.execute("""INSERT INTO welcome_reminder VALUES (?, ?, ?, ?, 'waiting')
                      ON CONFLICT(guild, member, joined) DO NOTHING""", row)


def _next():
    if not STATS_DB.exists():
        return None
    with connect_sqlite(STATS_DB) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='welcome_reminder'").fetchone():
            return None
        row = db.execute("""SELECT guild,member,joined,message FROM welcome_reminder
                            WHERE guild=? AND state='waiting' ORDER BY joined LIMIT 1""",
                         (config.GUILD_ID,)).fetchone()
        return Welcome(*row) if row else None


def _transition(row, old, new):
    with connect_sqlite(STATS_DB) as db:
        return db.execute("""UPDATE welcome_reminder SET state=?
                             WHERE guild=? AND member=? AND joined=? AND message=? AND state=?""",
                          (new, *row, old)).rowcount == 1


def _reserve(row):
    # Same database and write lock as self-verification, revocation and Helper grants.
    # No role yet does not imply the member has never been verified.
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='welcome_verification_used'").fetchone():
            if db.execute('SELECT 1 FROM welcome_verification_used WHERE member_id=?', (row.member,)).fetchone():
                return False
        return db.execute("""UPDATE welcome_reminder SET state='reserved'
                             WHERE guild=? AND member=? AND joined=? AND message=? AND state='checking'""",
                          row).rowcount == 1


class WelcomeReminders:
    def __init__(self, bot):
        self.bot = bot
        self.changed = asyncio.Event()
        self.worker = None

    def start(self):
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            with suppress(asyncio.CancelledError):
                await self.worker

    async def schedule(self, member, message):
        joined = member.joined_at
        if (member.bot or member.guild.id != config.GUILD_ID or not isinstance(joined, datetime)
                or joined.tzinfo is None or not timedelta() <= _utcnow() - joined < DELAY
                or type(getattr(message, "id", None)) is not int or message.id <= 0
                or message.channel.id != config.WELCOME_CHANNEL_ID):
            return
        await asyncio.to_thread(_schedule, Welcome(member.guild.id, member.id, _key(joined), message.id))
        self.changed.set()
        # A join callback can outlive its cog while the Welcome send is in flight.
        active = self.bot.get_cog('WelcomeLog')
        if active is not None and active.reminders is not self:
            active.reminders.changed.set()

    async def _deliver(self, row, joined):
        entry = self.bot.get_cog('MemberEntry')
        if entry is None:
            return
        async with entry.verification.locks.setdefault(row.member, asyncio.Lock()):
            # Most members already verified. Keep this path entirely local.
            if await asyncio.to_thread(remembered, row.member):
                return
            card = await prepare_reminder(self.bot, row.member, joined, row.message)
            if not card:
                return
            channel, content, view = card
            if (channel.guild.id != config.GUILD_ID or channel.id != config.WELCOME_CHANNEL_ID
                    or not self.bot.is_ready() or _utcnow() < joined + DELAY
                    or not await asyncio.to_thread(_reserve, row)):
                return
            if not self.bot.is_ready() or self.bot.get_cog('MemberEntry') is not entry:
                await asyncio.to_thread(_transition, row, 'reserved', 'skipped')
                return
            # A failed send, cancellation or lost acknowledgement must never re-arm a reminder.
            try:
                await channel.send(content, view=view, nonce=f'c9wr:{row.message}',
                                   allowed_mentions=discord.AllowedMentions(
                                       everyone=False, roles=False, users=[discord.Object(row.member)],
                                       replied_user=False))
            except Exception:
                state = 'needs_review'
                log.warning('Welcome reminder delivery unconfirmed, no retry')
            else:
                state = 'sent'
            await asyncio.to_thread(_transition, row, 'reserved', state)

    async def process_next(self):
        row = await asyncio.to_thread(_next)
        if not row:
            return None
        joined = datetime.fromisoformat(row.joined)
        delay = (joined + DELAY - _utcnow()).total_seconds()
        if delay > 0:
            return delay
        if await asyncio.to_thread(_transition, row, 'waiting', 'checking'):
            try:
                await self._deliver(row, joined)
            except Exception:
                log.warning('Welcome reminder eligibility unavailable, no retry')
            finally:
                await asyncio.to_thread(_transition, row, 'checking', 'skipped')
        return 0

    async def _run(self):
        while True:
            await self.bot.wait_until_ready()
            self.changed.clear()
            try:
                delay = await self.process_next()
            except Exception:
                log.warning('Welcome reminder queue unavailable')
                delay = 300
            if delay == 0:
                continue
            # Wake only for a join, the next due time or a local queue read failure.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
