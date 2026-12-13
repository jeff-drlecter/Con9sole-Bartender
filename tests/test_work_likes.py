import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

import config
from cogs import work_likes


GUILD = config.GUILD_ID
GUIDE = min(config.GAME_GUIDE_FORUM_IDS)
THREAD = 111
AUTHOR = 222
ACTOR = 333


def event_data(*, channel_id=THREAD, message_id=THREAD, guild_id=GUILD):
    data = {"channel_id": str(channel_id), "message_id": str(message_id)}
    if guild_id is not None:
        data["guild_id"] = str(guild_id)
    return data


def member(user_id, *, bot=False, system=False, guild_id=GUILD, spec=discord.Member):
    return Mock(spec=spec, id=user_id, bot=bot, system=system, guild=SimpleNamespace(id=guild_id))


class WorkLikesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.parent = Mock(spec=discord.ForumChannel, id=GUIDE, guild=SimpleNamespace(id=GUILD))
        self.thread = Mock(
            spec=discord.Thread, id=THREAD, parent_id=GUIDE,
            type=discord.ChannelType.public_thread, owner_id=AUTHOR, guild=self.parent.guild,
        )
        self.starter = SimpleNamespace(
            id=THREAD, channel=self.thread, author=member(AUTHOR),
            type=discord.MessageType.default, webhook_id=None,
        )
        self.thread.parent = self.parent
        self.thread.starter_message = self.starter
        self.thread.fetch_message = AsyncMock(return_value=self.starter)
        self.bot = SimpleNamespace(get_channel=Mock(return_value=self.thread), fetch_channel=AsyncMock())
        self.cog = work_likes.WorkLikes(self.bot)
        self.rows = {}
        self.mutations = []
        self.add = Mock(side_effect=self.record)
        self.remove = Mock(side_effect=self.unrecord)
        self.clear = Mock(side_effect=self.clear_rows)
        self.enterContext(patch.multiple(
            work_likes.recognition,
            add_work_like=self.add, remove_work_like=self.remove, clear_work_likes=self.clear,
        ))

    def record(self, guild_id, forum_id, thread_id, actor_id, target_id):
        self.mutations.append("add")
        key = guild_id, thread_id, actor_id
        if key in self.rows:
            return False
        self.rows[key] = forum_id, target_id
        return True

    def unrecord(self, guild_id, thread_id, actor_id):
        self.mutations.append("remove")
        return self.rows.pop((guild_id, thread_id, actor_id), None) is not None

    def clear_rows(self, guild_id, thread_id):
        self.mutations.append("clear")
        keys = [key for key in self.rows if key[:2] == (guild_id, thread_id)]
        for key in keys:
            del self.rows[key]
        return bool(keys)

    def reaction(
        self, *, text="❤️", emoji_id=None, actor_id=ACTOR, author_id=None,
        actor=True, burst=False, kind="REACTION_ADD", **scope,
    ):
        data = event_data(**scope)
        data.update(user_id=str(actor_id), type=int(burst), burst=burst)
        if author_id is not None:
            data["message_author_id"] = str(author_id)
        payload = discord.RawReactionActionEvent(
            data, discord.PartialEmoji(name=text, id=emoji_id), kind,
        )
        if kind == "REACTION_ADD":
            payload.member = member(actor_id) if actor is True else actor
        return payload

    async def test_extension_registers_raw_listeners(self):
        async with commands.Bot(command_prefix="?", intents=discord.Intents.default()) as bot:
            await bot.load_extension("cogs.work_likes")
            self.assertTrue(bot.intents.guild_reactions)
            self.assertIsNotNone(bot.get_cog("WorkLikes"))
            event_types = (
                "reaction_add", "reaction_remove", "reaction_clear", "reaction_clear_emoji",
                "message_delete", "bulk_message_delete", "thread_delete",
            )
            for event in event_types:
                self.assertEqual(len(bot.extra_events[f"on_raw_{event}"]), 1)

    async def test_guide_starter_and_heart_variations_have_one_identity(self):
        for text in ("❤", "❤️", "❤️"):
            await self.cog.on_raw_reaction_add(self.reaction(text=text))

        self.assertEqual(self.rows, {(GUILD, THREAD, ACTOR): (GUIDE, AUTHOR)})
        self.add.assert_called_with(GUILD, GUIDE, THREAD, ACTOR, AUTHOR)
        self.bot.fetch_channel.assert_not_awaited()
        self.thread.fetch_message.assert_not_awaited()

    async def test_uncached_playtest_thread_and_starter_author(self):
        self.parent.id = self.thread.parent_id = config.PLAYTEST_FORUM_ID
        self.thread.parent = self.thread.starter_message = None
        self.starter.author = member(AUTHOR, spec=discord.User)
        self.bot.get_channel.return_value = None
        self.bot.fetch_channel.side_effect = (self.thread, self.parent)

        await self.cog.on_raw_reaction_add(self.reaction())

        self.assertEqual([call.args for call in self.bot.fetch_channel.await_args_list],
                         [(THREAD,), (config.PLAYTEST_FORUM_ID,)])
        self.thread.fetch_message.assert_awaited_once_with(THREAD)
        self.add.assert_called_once_with(GUILD, config.PLAYTEST_FORUM_ID, THREAD, ACTOR, AUTHOR)

    async def test_rejects_unrelated_events_and_invalid_actors_before_fetching(self):
        for kwargs in (
            {"guild_id": None}, {"guild_id": 5}, {"message_id": THREAD + 1},
            {"text": "💙"}, {"emoji_id": 123}, {"burst": True},
            {"author_id": ACTOR}, {"actor": None}, {"actor": member(ACTOR, bot=True)},
            {"actor": member(ACTOR, system=True)}, {"actor": member(ACTOR, guild_id=5)},
            {"actor": member(ACTOR + 1)},
        ):
            with self.subTest(kwargs=kwargs):
                await self.cog.on_raw_reaction_add(self.reaction(**kwargs))

        self.bot.get_channel.assert_not_called()
        self.bot.fetch_channel.assert_not_awaited()
        self.add.assert_not_called()

    async def test_rejects_out_of_scope_threads_without_fetching_starters(self):
        self.thread.parent = Mock(spec=discord.TextChannel, id=GUIDE, guild=self.parent.guild)
        self.thread.starter_message = None
        for cached in (
            Mock(spec=discord.TextChannel, id=THREAD),
            Mock(spec=discord.Thread, id=THREAD, guild=self.parent.guild,
                 type=discord.ChannelType.private_thread, parent_id=GUIDE),
            Mock(spec=discord.Thread, id=THREAD, guild=self.parent.guild,
                 type=discord.ChannelType.public_thread, parent_id=config.TEMPLATE_FORUM_ID),
            Mock(spec=discord.Thread, id=THREAD, guild=SimpleNamespace(id=5),
                 type=discord.ChannelType.public_thread, parent_id=GUIDE),
            self.thread,
        ):
            with self.subTest(cached=cached):
                self.bot.get_channel.return_value = cached
                await self.cog.on_raw_reaction_add(self.reaction())
                cached.fetch_message.assert_not_called()

        self.bot.fetch_channel.assert_not_awaited()
        self.add.assert_not_called()

    async def test_rejects_self_like_without_gateway_message_author(self):
        await self.cog.on_raw_reaction_add(self.reaction(actor_id=AUTHOR))
        self.thread.fetch_message.assert_not_awaited()
        self.add.assert_not_called()

    async def test_rejects_non_original_or_non_human_starters(self):
        for kwargs in (
            {"author": member(AUTHOR, bot=True)}, {"author": member(AUTHOR, system=True)},
            {"author": member(AUTHOR + 1)}, {"webhook_id": 5}, {"id": THREAD + 1},
            {"channel": SimpleNamespace(id=THREAD + 1)},
            {"type": discord.MessageType.thread_starter_message},
        ):
            with self.subTest(kwargs=kwargs):
                starter = dict(vars(self.starter))
                starter.update(kwargs)
                self.thread.starter_message = SimpleNamespace(**starter)
                await self.cog.on_raw_reaction_add(self.reaction())

        self.add.assert_not_called()

    async def test_missing_thread_and_inaccessible_starter_fail_closed(self):
        response = SimpleNamespace(status=404, reason="Not found")
        self.bot.get_channel.return_value = None
        self.bot.fetch_channel.side_effect = discord.NotFound(response, "Not found")
        await self.cog.on_raw_reaction_add(self.reaction())

        response = SimpleNamespace(status=403, reason="Forbidden")
        self.bot.get_channel.return_value = self.thread
        self.thread.starter_message = None
        self.thread.fetch_message.side_effect = discord.Forbidden(response, "Forbidden")
        with self.assertLogs(work_likes.log, level="WARNING"):
            await self.cog.on_raw_reaction_add(self.reaction())

        self.add.assert_not_called()

    async def test_removal_targets_one_actor_after_cog_recreation_without_discord_fetch(self):
        await self.cog.on_raw_reaction_add(self.reaction())
        await self.cog.on_raw_reaction_add(self.reaction(actor_id=ACTOR + 1))

        self.bot.get_channel.return_value = None
        recreated = work_likes.WorkLikes(self.bot)
        for kwargs in ({"burst": True}, {"emoji_id": 50}, {"message_id": THREAD + 1}, {"guild_id": 5}):
            await recreated.on_raw_reaction_remove(self.reaction(kind="REACTION_REMOVE", **kwargs))
        self.remove.assert_not_called()

        payload = self.reaction(text="❤", kind="REACTION_REMOVE")
        await recreated.on_raw_reaction_remove(payload)
        await recreated.on_raw_reaction_remove(payload)

        self.remove.assert_called_with(GUILD, THREAD, ACTOR)
        self.assertEqual(self.rows, {(GUILD, THREAD, ACTOR + 1): (GUIDE, AUTHOR)})
        self.bot.fetch_channel.assert_not_awaited()

    def thread_delete(self, *, guild_id=GUILD, parent_id=GUIDE,
                      thread_type=discord.ChannelType.public_thread):
        return discord.RawThreadDeleteEvent({
            "id": str(THREAD), "guild_id": str(guild_id), "parent_id": str(parent_id),
            "type": thread_type.value,
        })

    async def test_cleanup_events_clear_only_starter_hearts(self):
        data = event_data()
        cleanup_events = (
            ("on_raw_reaction_clear", discord.RawReactionClearEvent(data)),
            ("on_raw_reaction_clear_emoji", discord.RawReactionClearEmojiEvent(
                data, discord.PartialEmoji(name="❤️"),
            )),
            ("on_raw_message_delete", discord.RawMessageDeleteEvent({**data, "id": str(THREAD)})),
            ("on_raw_bulk_message_delete", discord.RawBulkMessageDeleteEvent(
                {**data, "ids": [str(THREAD), str(THREAD + 1)]},
            )),
            ("on_raw_thread_delete", self.thread_delete()),
        )
        for listener, payload in cleanup_events:
            with self.subTest(listener=listener):
                self.rows[(GUILD, THREAD, ACTOR)] = (GUIDE, AUTHOR)
                self.rows[(GUILD, THREAD + 1, ACTOR)] = (GUIDE, AUTHOR)
                await getattr(self.cog, listener)(payload)
                self.assertEqual(self.rows, {(GUILD, THREAD + 1, ACTOR): (GUIDE, AUTHOR)})
        self.assertEqual(self.clear.call_count, len(cleanup_events))
        self.bot.fetch_channel.assert_not_awaited()

    async def test_cleanup_ignores_replies_other_emojis_and_out_of_scope_deletions(self):
        for emoji in (discord.PartialEmoji(name="💙"), discord.PartialEmoji(name="❤️", id=44)):
            await self.cog.on_raw_reaction_clear_emoji(discord.RawReactionClearEmojiEvent(event_data(), emoji))
        await self.cog.on_raw_bulk_message_delete(discord.RawBulkMessageDeleteEvent(
            {**event_data(), "ids": [str(THREAD + 1)]},
        ))
        await self.cog.on_raw_message_delete(discord.RawMessageDeleteEvent(
            {**event_data(), "id": str(THREAD + 1)},
        ))
        for kwargs in ({"guild_id": 5}, {"parent_id": 55}, {"thread_type": discord.ChannelType.private_thread}):
            await self.cog.on_raw_thread_delete(self.thread_delete(**kwargs))
        self.bot.get_channel.return_value = Mock(spec=discord.TextChannel, id=THREAD)
        await self.cog.on_raw_reaction_clear(discord.RawReactionClearEvent(event_data()))
        self.clear.assert_not_called()
        self.bot.fetch_channel.assert_not_awaited()

    async def test_cleanup_waits_for_inflight_uncached_add(self):
        self.bot.get_channel.return_value = None
        cleanups = (
            (self.cog.on_raw_reaction_remove, self.reaction(kind="REACTION_REMOVE"), "remove"),
            (self.cog.on_raw_reaction_clear, discord.RawReactionClearEvent(event_data()), "clear"),
            (self.cog.on_raw_thread_delete, self.thread_delete(), "clear"),
        )
        for cleanup, payload, mutation in cleanups:
            with self.subTest(cleanup=cleanup.__name__):
                started, fetched = asyncio.Event(), asyncio.Event()

                async def fetch_channel(_):
                    started.set()
                    await fetched.wait()
                    return self.thread

                self.bot.fetch_channel.side_effect = fetch_channel
                self.mutations.clear()
                add_task = asyncio.create_task(self.cog.on_raw_reaction_add(self.reaction()))
                await asyncio.wait_for(started.wait(), timeout=2)
                cleanup_task = asyncio.create_task(cleanup(payload))
                await asyncio.sleep(0)
                fetched.set()
                await asyncio.gather(add_task, cleanup_task)

                self.assertEqual(self.mutations, ["add", mutation])
                self.assertEqual(self.rows, {})
