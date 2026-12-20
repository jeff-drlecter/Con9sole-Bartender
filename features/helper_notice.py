"""One silent notice per newcomer in the single configured Welcome channel."""
import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path

import discord

import config
from core.sqlite_storage import connect_sqlite

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class HelperNotice:
    """Created only from a completed Helper grant, never from the pre-grant hold."""
    db_path: Path
    channel: discord.TextChannel
    helper_id: int
    member_id: int

    def _reserve(self):
        # The existing verification ledger is also single-guild. A crash on
        # either side of send leaves 'pending' permanently reserved.
        with connect_sqlite(self.db_path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS helper_verification_notice '
                       '(member_id TEXT PRIMARY KEY, state TEXT NOT NULL)')
            return db.execute("INSERT INTO helper_verification_notice VALUES (?, 'pending') "
                              "ON CONFLICT(member_id) DO NOTHING", (str(self.member_id),)).rowcount == 1

    def _finish(self, state):
        with connect_sqlite(self.db_path) as db:
            db.execute("UPDATE helper_verification_notice SET state=? WHERE member_id=? AND state='pending'",
                       (state, str(self.member_id)))

    async def send_once(self):
        """Best effort only. No exception details, private data or retry on failure."""
        if (not isinstance(self.channel, discord.TextChannel) or self.channel.type != discord.ChannelType.text
                or self.channel.guild.id != config.GUILD_ID or self.channel.id != config.WELCOME_CHANNEL_ID
                or any(type(uid) is not int or not 0 < uid < 2**64 for uid in (self.helper_id, self.member_id))
                or self.helper_id == self.member_id):
            return
        try:
            if not await asyncio.to_thread(self._reserve):
                return
            try:
                # discord.py 2.7.1 sets enforce_nonce and retains the payload
                # for its internal HTTP retries. Never retry at application level.
                await self.channel.send(
                    f'協助員 <@{self.helper_id}> 已協助 <@{self.member_id}> 完成驗證。',
                    allowed_mentions=discord.AllowedMentions.none(), silent=True,
                    nonce=f'c9hv:{self.member_id}')
            except Exception:
                state = 'needs_review'
                log.warning('Welcome notice delivery unconfirmed, no retry')
            else:
                state = 'sent'
            await asyncio.to_thread(self._finish, state)
        except Exception:
            log.warning('Welcome notice receipt unavailable, no retry')
