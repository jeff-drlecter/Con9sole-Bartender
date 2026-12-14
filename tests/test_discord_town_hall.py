"""Synthetic Town Hall messages through the production listener and publication loop."""
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import discord

from core.automatic_receipts import AutomaticReceipts
from core.automatic_updates import DESTINATIONS
from core.gta_translation import DISCORD_INFO, MONTHLY_LIMIT, TranslationQueue
from core.sqlite_storage import connect_sqlite
from features.discord_town_hall import FEEDS, TOWN_HALL
import test_automatic_updates as fixtures
from test_automatic_updates import NOW


class TownHallTests(IsolatedAsyncioTestCase):
    setUp = fixtures.AutomaticFlow.setUp
    send = fixtures.AutomaticFlow.send

    def post(self, text="A new update is available.", *, feed=0, delta=0):
        self.channel.id = DISCORD_INFO
        msg = fixtures.AutomaticFlow.original(self, text)
        msg.id += delta
        source, msg.webhook_id = list(FEEDS.items())[feed]
        msg.reference = discord.MessageReference(message_id=msg.id, channel_id=source, guild_id=TOWN_HALL)
        msg.flags = discord.MessageFlags(is_crossposted=True)
        msg.jump_url = f"https://discord.com/channels/{msg.guild.id}/{msg.channel.id}/{msg.id}"
        return msg

    async def intake(self, msg):
        self.messages.append(msg)
        with patch("cogs.gta_translation.time.time", return_value=NOW):
            await self.cog.on_message(msg)

    async def test_three_native_sources_no_web_poll_and_no_repeat_after_restart(self):
        self.assertEqual(len(FEEDS), 3)
        self.assertNotIn(DISCORD_INFO, DESTINATIONS.values())
        for i in range(3):
            msg = self.post(feed=i, delta=i)
            await self.intake(msg)
            await self.send()
            self.cog.automatic = AutomaticReceipts(self.path, NOW + 650)
            await self.intake(msg)
            await self.send()
            self.assertEqual(self.channel.send.await_count, i + 1)
            opts = self.channel.send.await_args.kwargs
            self.assertEqual(opts["reference"].message_id, msg.id)
            self.assertTrue(opts["reference"].fail_if_not_exists)
            self.assertTrue(opts["silent"] and opts["suppress_embeds"])
            self.assertFalse(opts["mention_author"])
            self.assertEqual(opts["allowed_mentions"].to_dict(), {"parse": []})

    async def test_component_body_and_nested_text_links_and_large_attachment(self):
        msg = self.post("")
        msg.components = [
            discord.TextDisplay({"type": 10, "content": "# A holiday surprise"}),
            discord.Container({"type": 17, "components": [
                {"type": 9, "components": [{"type": 10, "content": "Visit [news](https://discord.com/blog) <@123>"}],
                 "accessory": {"type": 2, "style": 5, "label": "Ignore", "url": "https://example.com"}}
            ]}, state=None),
        ]
        self.cog.translate_reviewed.return_value = "新功能" * 700
        await self.intake(msg)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(
            "# A holiday surprise\n\nVisit news <https://discord.com/blog>", channel_id=DISCORD_INFO)
        self.assertEqual(self.channel.send.await_args.kwargs["file"].filename, "Discord-繁中翻譯.txt")

    async def test_mentions_outside_links_only(self):
        url = "https://discord.com/blog/@everyone-settings?section=@here"
        msg = self.post(f"@everyone See new settings [here]({url}) @here")
        await self.intake(msg)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(
            f"See new settings here <{url}>", channel_id=DISCORD_INFO)

    async def test_rich_embed_only_and_repeated_upstream_id(self):
        msg = self.post("")
        msg.embeds = [discord.Embed(title="Discord news", description="Check the new features.")]
        await self.intake(msg)
        duplicate = self.post(delta=5)
        duplicate.reference = msg.reference
        await self.intake(duplicate)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(
            "Discord news\n\nCheck the new features.", channel_id=DISCORD_INFO)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.kwargs["reference"].message_id, msg.id)

    async def test_only_matching_sources_and_future_english(self):
        msg = self.post()
        for key, val in (("webhook_id", 9), ("reference", None),
                         ("flags", discord.MessageFlags()),
                         ("flags", discord.MessageFlags(is_crossposted=True, source_message_deleted=True)),
                         ("guild", NS(id=7)), ("type", discord.MessageType.reply)):
            with patch.object(msg, key, val):
                await self.intake(msg)
        for key, val in (("guild_id", 7), ("channel_id", list(FEEDS)[1]), ("message_id", None),
                         ("message_id", msg.id + (120_000 << 22))):
            with patch.object(msg.reference, key, val):
                await self.intake(msg)
        for text in ("", "Discord 今天推出新功能。", "https://discord.com/blog"):
            await self.intake(self.post(text))
        link = self.post("https://discord.com/blog")
        link.embeds = [discord.Embed(type="article", title="A preview, not a written announcement")]
        await self.intake(link)
        await self.intake(self.post(delta=-(2000 << 22)))
        self.assertIsNone(self.store.next(NOW + 700))
        self.cog.automatic = None
        await self.intake(msg)
        self.assertIsNone(self.cog.store.claim(NOW + 700, message_id=msg.id))

    async def test_skip_local_copy_and_emoji_without_spending_quota(self):
        for i, text in enumerate(("立即領取 Discord Nitro！", "Discord Quests 新任務",
                                  "<:discord_nitro:123456789012345678>", "@everyone @here")):
            await self.intake(self.post(text, delta=i))
        await self.send()
        self.cog.translate_reviewed.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        with connect_sqlite(self.path) as db:
            self.assertFalse(db.execute("SELECT * FROM usage").fetchall())
        msg = self.post("New sounds <a:snow_comfy:123456789012345678> @here", delta=5)
        await self.intake(msg)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with("New sounds", channel_id=DISCORD_INFO)

    async def test_prior_game_install_does_not_enable_historical_discord_posts(self):
        with connect_sqlite(self.path) as db:
            db.execute("DROP TABLE discord_info_start")
        self.cog.automatic = AutomaticReceipts(self.path, NOW + 1)
        self.cog.automatic = AutomaticReceipts(self.path, NOW + 2)
        self.assertEqual(self.cog.automatic.discord_started, NOW + 1)
        await self.intake(self.post())
        self.assertIsNone(self.cog.automatic.next(NOW + 700))

    async def test_already_translated_and_missing_original_do_not_spend_quota(self):
        msg = self.post()
        await self.intake(msg)
        reply = self.post("已經翻譯。", delta=10)
        reply.type = discord.MessageType.reply
        reply.reference.message_id = msg.id
        self.messages.append(reply)
        await self.send()
        self.messages.clear()
        await self.intake(self.post(delta=1))
        self.messages.clear()
        await self.send()
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_recheck_original_after_translation_and_no_legacy_drain(self):
        msg = self.post()
        await self.intake(msg)
        async def translate(*args, **kwargs):
            msg.webhook_id = 44
            return "繁體中文"
        self.cog.translate_reviewed.side_effect = translate
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.assertIsNone(TranslationQueue(self.path).claim(NOW + 5000))

    async def test_shared_quota_and_no_standalone_fallback(self):
        await self.intake(self.post())
        key, item, parent, aliases = self.store.next(NOW + 610)
        self.assertIsNone(self.store.follow_job(key, replace(item, body="other"), parent, NOW))
        with connect_sqlite(self.path) as db:
            db.execute("INSERT INTO usage VALUES ('2026-11', ?)", (MONTHLY_LIMIT,))
        self.assertIsNone(self.store.follow_job(key, item, parent, NOW))
        self.channel.send.assert_not_awaited()

    async def test_lost_response_does_not_send_again(self):
        msg = self.post()
        self.channel.send.side_effect = TimeoutError
        await self.intake(msg)
        await self.send()
        self.cog.automatic = AutomaticReceipts(self.path, NOW + 7200)
        await self.intake(msg)
        self.assertIsNone(self.cog.automatic.next(NOW + 8000))
        self.channel.send.assert_awaited_once()
