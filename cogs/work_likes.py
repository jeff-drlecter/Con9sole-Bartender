"""Track ordinary heart reactions on approved forum starters."""
from __future__ import annotations

import asyncio
import logging
from typing import TypeGuard
from weakref import WeakValueDictionary

import discord
from discord.ext import commands

import config
from features import recognition

log = logging.getLogger(__name__)


def _allowed_forum(forum_id: int | None) -> bool:
    return forum_id == config.PLAYTEST_FORUM_ID or forum_id in config.GAME_GUIDE_FORUM_IDS


def _work_thread(channel: object) -> TypeGuard[discord.Thread]:
    return (
        isinstance(channel, discord.Thread)
        and channel.type == discord.ChannelType.public_thread
        and channel.guild.id == config.GUILD_ID
        and _allowed_forum(channel.parent_id)
    )


def _heart(emoji: discord.PartialEmoji) -> bool:
    return emoji.id is None and emoji.name in ("❤", "❤️")


def _normal_heart(payload: discord.RawReactionActionEvent) -> bool:
    return payload.type == discord.ReactionType.normal and not payload.burst and _heart(payload.emoji)


class WorkLikes(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()

    def _thread_lock(self, thread_id: int) -> asyncio.Lock:
        # Keep locks only while held or queued. Fetch and writes for one thread
        # stay ordered without delaying unrelated threads.
        return self._locks.setdefault(thread_id, asyncio.Lock())

    async def _starter_author(self, thread_id: int, actor_id: int) -> tuple[int, int] | None:
        try:
            thread = self.bot.get_channel(thread_id) or await self.bot.fetch_channel(thread_id)
            if not _work_thread(thread) or thread.id != thread_id or thread.owner_id == actor_id:
                return None

            parent = thread.parent or await self.bot.fetch_channel(thread.parent_id)
            if (
                not isinstance(parent, discord.ForumChannel)
                or parent.guild.id != config.GUILD_ID
                or parent.id != thread.parent_id
            ):
                return None

            message = thread.starter_message or await thread.fetch_message(thread_id)
        except discord.NotFound:
            return None
        except (discord.HTTPException, discord.InvalidData):
            log.warning("Could not verify a forum starter for work recognition")
            return None

        author = message.author
        if (
            message.id == thread_id and message.channel.id == thread_id
            and message.type == discord.MessageType.default and message.webhook_id is None
            and isinstance(author, (discord.Member, discord.User))
            and author.id == thread.owner_id and not author.bot and not author.system
        ):
            return parent.id, author.id
        return None

    def _cleanup_candidate(self, guild_id: int | None, channel_id: int) -> bool:
        if guild_id != config.GUILD_ID:
            return False
        # An archived or deleted thread might not be cached or fetchable.
        # In that case cleanup can target existing stored rows by ID alone.
        channel = self.bot.get_channel(channel_id)
        return channel is None or _work_thread(channel)

    async def _clear(self, thread_id: int) -> None:
        async with self._thread_lock(thread_id):
            await asyncio.to_thread(recognition.clear_work_likes, config.GUILD_ID, thread_id)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if (
            payload.guild_id != config.GUILD_ID or payload.message_id != payload.channel_id
            or not _normal_heart(payload) or payload.user_id == payload.message_author_id
        ):
            return

        member = payload.member
        if (
            not isinstance(member, discord.Member)
            or member.id != payload.user_id or member.guild.id != config.GUILD_ID
            or member.bot or member.system
        ):
            return

        thread_id = payload.channel_id
        async with self._thread_lock(thread_id):
            starter = await self._starter_author(thread_id, member.id)
            if starter is not None:
                forum_id, author_id = starter
                await asyncio.to_thread(
                    recognition.add_work_like, config.GUILD_ID, forum_id, thread_id, member.id, author_id
                )

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if (
            payload.message_id == payload.channel_id and _normal_heart(payload)
            and self._cleanup_candidate(payload.guild_id, payload.channel_id)
        ):
            async with self._thread_lock(payload.channel_id):
                await asyncio.to_thread(
                    recognition.remove_work_like, config.GUILD_ID, payload.channel_id, payload.user_id
                )

    async def _clear_candidate(self, guild_id: int | None, channel_id: int) -> None:
        if self._cleanup_candidate(guild_id, channel_id):
            await self._clear(channel_id)

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        if payload.message_id == payload.channel_id:
            await self._clear_candidate(payload.guild_id, payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent) -> None:
        if payload.message_id == payload.channel_id and _heart(payload.emoji):
            await self._clear_candidate(payload.guild_id, payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.message_id == payload.channel_id:
            await self._clear_candidate(payload.guild_id, payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        if payload.channel_id in payload.message_ids:
            await self._clear_candidate(payload.guild_id, payload.channel_id)

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        if (
            payload.guild_id == config.GUILD_ID
            and payload.thread_type == discord.ChannelType.public_thread
            and _allowed_forum(payload.parent_id)
        ):
            await self._clear(payload.thread_id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(WorkLikes(bot))
