"""Offline, synthetic message-context interactions only."""
from copy import copy
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import config
from cogs.member_entry import MemberEntry
from features.language_preferences import ROLE_NAMES
from quick_bar_fakes import interaction, member

HK = "今晚 9 點差一隻腳，唔開咪都得"
TW = "今晚 9 點缺一人，不開麥也可以"


def preference(*codes):
    return [N(name=ROLE_NAMES[c], managed=False, permissions=discord.Permissions.none()) for c in codes]


class MessageWording(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        self.i = interaction(can_send=False)
        self.i.permissions.read_message_history = True
        self.i.type = discord.InteractionType.application_command
        self.guild, self.channel = self.i.guild, self.i.channel
        self.i.response.send_message = AsyncMock(return_value=N(message_id=500))
        self.reader = member(self.i.user.id, guild=self.guild)
        self.reader.roles = preference("tw")
        self.author = member(502, guild=self.guild)
        self.author.roles = preference("hk")
        self.guild.fetch_member = AsyncMock(return_value=self.author)
        self.msg = N(id=401, author=self.author, guild=self.guild, channel=self.channel, content=HK,
                     type=discord.MessageType.default, webhook_id=None, edited_at=None, attachments=[],
                     flags=discord.MessageFlags(), message_snapshots=[], reference=None)
        self.i.data = {"target_id": "401"}
        self.channel.fetch_message = AsyncMock(return_value=copy(self.msg))
        self.channel.send = AsyncMock()
        self.entry = MemberEntry(N(user=N(id=77)))

    async def test_existing_command_opens_private_opt_in_without_reading_history(self):
        async with commands.Bot(command_prefix="!", intents=discord.Intents.none()) as bot:
            with patch.object(discord.Client, "user", new=N(id=77)):
                await bot.add_cog(MemberEntry(bot))
                cmds = bot.tree.get_commands(guild=discord.Object(1), type=discord.AppCommandType.message)
                self.assertEqual(len(cmds), 4)
                await next(c for c in cmds if c.name == "開主選單").callback(self.i, self.msg)
        args = self.i.response.send_message.await_args
        self.assertTrue(args.kwargs["ephemeral"])
        self.assertNotIn(HK, str(args))
        view = args.kwargs["view"]
        self.assertEqual([b.label for b in view.children], ["港台用語翻譯", "開主選單"])
        self.assertNotIn(HK, str(vars(view)))
        self.channel.fetch_message.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        view.stop()

    async def offer(self):
        await self.entry.message_menu.callback(self.i, self.msg)
        return self.i.response.send_message.await_args.kwargs["view"]

    def click(self):
        i = interaction(self.i.user, guild=self.guild, channel=self.channel, can_send=False)
        i.type = discord.InteractionType.component
        i.permissions.read_message_history = True
        i.message.flags = discord.MessageFlags(ephemeral=True)
        return i

    async def run_button(self, *, failure=None):
        view = await self.offer()
        i = self.click()
        with patch("features.message_wording.fresh_access", side_effect=failure,
                   return_value=(self.reader, self.channel)) as access:
            await view.translate.callback(i)
        self.assertTrue(view.is_finished())
        i.response.defer.assert_awaited_once_with(ephemeral=True)
        i.edit_original_response.assert_awaited_once()
        access.assert_awaited_once_with(self.guild, i.user.id, self.channel.id)
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result["allowed_mentions"].to_dict()["parse"], [])
        self.channel.send.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        self.author.send.assert_not_called()
        self.reader.send.assert_not_called()
        return result

    async def test_latest_reader_preference_including_conflict_and_no_preference(self):
        neutral = "今晚 9 點還缺一位隊友，可以不開麥克風"
        for roles, expected, label in [
            (("tw",), TW, "台灣"), ((), neutral, "中性繁中"), (("hk", "tw"), neutral, "中性繁中"),
            (("hk",), "冇適合轉換嘅常用語，原文保持不變。", "香港"),
        ]:
            self.reader.roles = preference(*roles)
            result = await self.run_button()
            self.assertIn(label, result["embed"].title)
            self.assertEqual(result["embed"].description, expected)
            self.assertIsNone(result["content"])
            self.assertEqual(self.msg.content, HK)
            self.channel.fetch_message.assert_awaited_with(self.msg.id)
        self.msg.content = self.channel.fetch_message.return_value.content = "有人要揪團嗎？缺一人"
        result = await self.run_button()
        self.assertEqual(result["embed"].description, "有冇人想組隊？差一個人")

    async def test_wrong_viewer_channel_guild_public_receipt_replay_or_expiry(self):
        view = await self.offer()
        for change in ("viewer", "guild", "channel", "public", "receipt", "history", "expiry"):
            i = self.click()
            if change == "viewer":
                i.user = self.author
            elif change == "guild":
                i.guild_id = 123
            elif change == "channel":
                i.channel_id = 999
            elif change == "public":
                i.message.flags = discord.MessageFlags()
            elif change == "receipt":
                i.message.id += 1
            elif change == "history":
                i.permissions.read_message_history = False
            else:
                view.expires = 0
            await view.translate.callback(i)
            self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
            i.edit_original_response.assert_not_awaited()
        view.stop()
        self.guild.fetch_member.assert_not_awaited()
        self.channel.fetch_message.assert_not_awaited()

    async def test_invalid_initial_targets_never_offer(self):
        for change in ({"guild": None}, {"id": 402}, {"author": member(23, bot=True)},
                       {"webhook_id": 1}, {"type": discord.MessageType.pins_add},
                       {"content": "", "attachments": [object()]}, {"message_snapshots": [object()]},
                       {"channel": N(id=300)}, {"flags": discord.MessageFlags(ephemeral=True)},
                       {"flags": discord.MessageFlags(forwarded=True)},
                       {"reference": N(type=discord.MessageReferenceType.forward)}):
            msg = copy(self.msg)
            vars(msg).update(change)
            await self.entry.message_menu.callback(self.i, msg)
            reply = self.i.response.send_message.await_args
            self.assertTrue(reply.kwargs["ephemeral"])
            self.assertNotIn("view", reply.kwargs)
            self.assertNotIn(HK, str(reply))
        self.channel.fetch_message.assert_not_awaited()

    async def test_no_disclosure_on_replacement_deletion_or_revocation(self):
        from core.private_source import SourceUnavailable
        for change in ({"content": "edit"}, {"edited_at": 1}, {"id": 403}, {"guild": None},
                       {"channel": N(id=999)}, {"author": member(45)}, {"webhook_id": 100},
                       {"type": discord.MessageType.reply}, {"message_snapshots": [object()]},
                       {"flags": discord.MessageFlags(forwarded=True)},
                       {"reference": N(type=discord.MessageReferenceType.forward)}):
            self.channel.fetch_message.return_value = copy(self.msg)
            vars(self.channel.fetch_message.return_value).update(change)
            self.assertNotIn("embed", await self.run_button())
        self.channel.fetch_message.return_value = copy(self.msg)
        for failure in (SourceUnavailable(), TimeoutError(HK), OSError(TW)):
            result = await self.run_button(failure=failure)
            self.assertNotIn("embed", result)
            self.assertNotIn(HK, str(result))
            self.assertNotIn(TW, str(result))
        self.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason="gone"), HK)
        result = await self.run_button()
        self.assertNotIn("embed", result)
        self.assertNotIn(HK, str(result))

    async def test_real_access_checks_before_fetch_in_channel_and_private_thread(self):
        self.guild.fetch_member.side_effect = lambda uid: self.reader if uid == self.reader.id else self.author
        self.guild.fetch_roles = AsyncMock(return_value=[])
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        for view_channel, history in ((True, False), (False, True), (True, True)):
            self.channel.permissions_for.return_value = discord.Permissions(
                view_channel=view_channel, read_message_history=history)
            view = await self.offer()
            i = self.click()
            await view.translate.callback(i)
            result = i.edit_original_response.await_args.kwargs
            if view_channel and history:
                self.assertEqual(result["embed"].description, TW)
                self.channel.fetch_message.assert_awaited_once_with(self.msg.id)
            else:
                self.assertNotIn("embed", result)
                self.channel.fetch_message.assert_not_awaited()
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.parent_id, thread.guild = self.channel.id, 123, self.guild
        parent = MagicMock(spec=discord.TextChannel)
        parent.guild, parent.id = self.guild, thread.parent_id
        parent.permissions_for.return_value = self.channel.permissions_for.return_value
        thread.permissions_for.return_value = self.channel.permissions_for.return_value
        thread.is_private.return_value = True
        thread.fetch_member = AsyncMock(side_effect=discord.NotFound(N(status=404, reason="gone"), "gone"))
        self.guild.fetch_channel.side_effect = [thread, parent]
        view = await self.offer()
        i = self.click()
        await view.translate.callback(i)
        thread.fetch_member.assert_awaited_once_with(self.reader.id)
        thread.fetch_message.assert_not_called()
        self.assertNotIn("embed", i.edit_original_response.await_args.kwargs)

    async def test_multiple_clicks_author_is_reader_and_mentions(self):
        self.msg.author = self.author = self.reader
        self.guild.fetch_member.return_value = self.reader
        self.msg.content = "@everyone <@123> <@&456> " + HK
        self.channel.fetch_message.return_value = copy(self.msg)
        view = await self.offer()
        first, second = self.click(), self.click()
        with patch("features.message_wording.fresh_access", return_value=(self.reader, self.channel)):
            await view.translate.callback(first)
            await view.translate.callback(second)
        self.assertTrue(second.response.send_message.await_args.kwargs["ephemeral"])
        second.edit_original_response.assert_not_awaited()
        self.channel.fetch_message.assert_awaited_once()
        output = first.edit_original_response.await_args.kwargs
        self.assertEqual(output["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(output["embed"].description, "@everyone <@123> <@&456> " + TW)

    async def test_unknown_and_oversize_never_echo_or_cut_text(self):
        self.reader.roles = []
        for text in ("unmatched content", "🎮" * 2045 + " " + HK, "差一隻腳，" * 790):
            self.msg.content = self.channel.fetch_message.return_value.content = text
            desc = (await self.run_button())["embed"].description
            self.assertLess(len(desc), 60)
            self.assertNotIn(text[:5], desc)
        self.reader.roles = preference("tw")
        text = "x" * 3450 + " " + HK
        self.msg.content = self.channel.fetch_message.return_value.content = text
        self.assertEqual((await self.run_button())["embed"].description, "x" * 3450 + " " + TW)


class PhraseTests(unittest.TestCase):
    def test_platform_labels_concatenated_spaced_or_multiline(self):
        from features.message_wording import convert
        for label in ("PSN", "Steam", "Riot", "EA", "Xbox", "Discord", "Switch", "Ubisoft",
                      "Epic", "Battle.net", "遊戲", "角色"):
            for suffix in ("ID:", " ID：\n", " ID 是\n", " ID 係", "ID=", " ID is"):
                keep = label + suffix + " 差一隻腳"
                with self.subTest(label=label, suffix=suffix):
                    self.assertEqual(convert(keep + "\n" + HK, "tw"), keep + "\n" + TW)
        for label in ("Gamertag", "遊戲暱稱", "遊戲名", "名稱", "用戶名", "角色名稱", "Steam 名稱"):
            keep = label + "： 差一隻腳"
            self.assertEqual(convert(keep, "tw"), keep)
        line = "[A](https://example.com/a) 唔開咪都得 [B](https://example.com/b)"
        self.assertEqual(convert(line, "tw"), line.replace("唔開咪都得", "不開麥也可以"))

    def test_overlapping_code_ids_and_destinations_stay_untouched(self):
        from features.message_wording import convert
        for keep in ("遊戲ID是 差一隻腳", "ID係 差一隻腳", "Game Tag: 差一隻腳",
                     "ID：\n差一隻腳", "ID： ```\n差一隻腳\n```",
                     "[團隊](https://example.org/(test)/9點差一隻腳.foo)",
                     "https://example.org/(test)/9點差一隻腳.foo",
                     "遊戲名稱：要開咪", "PSN ID is 差一隻腳", "ID 係 唔開咪都得"):
            with self.subTest(keep=keep):
                self.assertEqual(convert(keep + "\n" + HK, "tw"), keep + "\n" + TW)

    def test_protected_text_and_negation(self):
        from features.message_wording import convert
        for keep in ("<@100> <#200> @everyone 21:00 FC Clubs EA_07#TW",
                     "PSN: 差一隻腳", "Game ID: 唔開咪都得", "https://example.org/差一隻腳",
                     "唔係要開咪，唔係差一隻腳，唔係唔開咪都得", "《差一隻腳》",
                     "`差一隻腳`", "```\n唔開咪都得\n```", "|| 唔開咪都得 ||",
                     "[ 差一隻腳 ](https://example.org)", "> 差一隻腳",
                     "差一隻腳_99，唔開咪都得#TW，#差一隻腳", "未知用語"):
            self.assertEqual(convert(keep + "\n" + HK, "tw"), keep + "\n" + TW)
        self.assertEqual(convert("FC 21:00 唔開咪都得", "tw"), "FC 21:00 不開麥也可以")
        self.assertEqual(convert("Raid 唔開咪都得", "tw"), "Raid 不開麥也可以")
        self.assertEqual(convert("差一隻腳，唔開咪都得", "hk"), "差一隻腳，唔開咪都得")

    def test_known_phrases_convert_once_and_are_idempotent(self):
        from features.message_wording import convert, _PHRASES
        for hk, tw, neutral, *_ in _PHRASES:
            for locale, expected in (("tw", tw), ("hk", hk), ("neutral", neutral)):
                for original in (hk, tw, neutral):
                    self.assertEqual(convert(original, locale), expected)
                    self.assertEqual(convert(expected, locale), expected)
