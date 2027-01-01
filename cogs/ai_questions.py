"""Explicitly provisioned question pilot. No automatic grants, enrolment or card writes."""
from __future__ import annotations

from copy import copy
from datetime import datetime, timezone
import os

import aiohttp
import discord

import config
from core.permissions import is_verified_member
from core.private_source import fresh_access
from core.sqlite_storage import connect_sqlite
from core.storage_paths import DATA_DIR
from features.ai_mention import PrivateQuestion, PublicQuestions, TrialQuestions
from features.ai_pilot import Budget, Grant, HOLD, Pilot


def ids(value):
    entries = value.split(",")
    if not all(v.isascii() and v.isdecimal() and 0 < int(v) < 2**63 for v in entries):
        raise ValueError("invalid pilot scope")
    return frozenset(map(int, entries))


def existing_budget(path, now):
    """Only open a previously provisioned ledger. A missing or changed ledger stops use."""
    if not path.is_file() or path.is_symlink():
        return None
    with connect_sqlite(path) as db:
        rows = db.execute("SELECT * FROM funding").fetchall()
        if len(rows) != 1 or db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            return None
        amount, cap, start, end = rows[0]
        grant = Grant(amount, cap, datetime.fromisoformat(start), datetime.fromisoformat(end))
        used, pending = db.execute(
            "SELECT count(*), count(*) FILTER (WHERE state != 'complete') FROM pilot"
        ).fetchone()
        if pending or (used + 1) * HOLD > grant.limit(now):
            return None
        db.execute("SELECT request FROM offered LIMIT 0")
    return Budget(path, grant)


class QuestionsRuntime(TrialQuestions):
    def __init__(self, bot, pilot, channels, members):
        super().__init__(bot, pilot, self.resolve)
        self.channels, self.members = channels, members

    async def channel(self, guild_id, user_id, cid):
        if (self.pilot.enabled is not True or guild_id != config.GUILD_ID
                or user_id not in self.members or cid not in self.channels):
            return None
        guild = self.bot.get_guild(guild_id)
        if not guild or guild.unavailable or not self.bot.is_ready():
            return None
        member, channel = await fresh_access(guild, user_id, cid)
        if (not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text
                or channel.id != cid or channel.guild.id != guild_id or channel.is_nsfw()
                or member.id != user_id or member.bot or member.pending is not False
                or not is_verified_member(member)):
            return None
        me = copy(await guild.fetch_member(self.bot.user.id))
        me.guild = channel.guild
        perms = channel.permissions_for(me)
        if (me.id != self.bot.user.id or not me.bot or not perms.view_channel
                or not perms.read_message_history or not self.pilot.enabled):
            return None
        return channel, member, perms

    async def resolve(self, source):
        current = await self.channel(source.guild, source.author, source.channel)
        if current:
            channel, member, perms = current
            if perms.send_messages and channel.permissions_for(member).send_messages:
                return await channel.fetch_message(source.message)
        return None

    def private_form(self, i):
        """For the owner-bound, authorised assistant card only. Never use a public fallback."""
        if (i.client is not self.bot or i.guild_id != config.GUILD_ID or i.user.bot
                or i.user.id not in self.members or i.channel_id not in self.channels
                or i.user.pending is not False or not self.pilot.accepting()):
            return None

        async def check(inter):
            if inter.client is not self.bot:
                return False
            try:
                current = await self.channel(inter.guild_id, inter.user.id, inter.channel_id)
            except Exception:
                return False
            return current is not None

        return PrivateQuestion(self.pilot, i.user.id, i.channel_id, check)


class BoundQuestions(PublicQuestions):
    def __init__(self, bot, service, session):
        super().__init__(bot, service)
        self.session = session

    async def cog_unload(self):
        super().cog_unload()
        await self.session.close()


async def setup(bot):
    if os.getenv("AI_PILOT_ENABLED") != "1":
        return
    try:
        members = ids(os.environ["AI_PILOT_MEMBERS"])
        channels = ids(os.environ["AI_PILOT_CHANNELS"])
        budget = existing_budget(DATA_DIR / "ai_pilot.sqlite3", datetime.now(timezone.utc))
        if not budget or not os.environ.get("OPENAI_API_KEY", "").strip():
            return
        session = aiohttp.ClientSession(
            headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
            timeout=aiohttp.ClientTimeout(total=24))
    except Exception:
        # Configuration errors must not dump environment values or affect other extensions.
        return
    try:
        service = QuestionsRuntime(bot, Pilot(budget, enabled=True, post=session.post), channels, members)
        await bot.add_cog(BoundQuestions(bot, service, session))
    except BaseException:
        await session.close()
        raise
