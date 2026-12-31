import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord

import config
from cogs.daily_checkin import CheckinGamesView, DailyCheckin, safe_name
from cogs.community_levels import CommunityLevels
from core.sqlite_storage import connect_sqlite
from features.daily_checkin import CheckinStore, local_day
from features.community_levels import Ledger
from features.drink_views import MemberCardView


NOW = datetime(2026, 12, 2, 15, 59, 59, tzinfo=timezone.utc)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "checkin.sqlite3"
        self.store = CheckinStore(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_atomic_concurrent_claim_and_restart(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda n: CheckinStore(self.path).claim(1, 10, n, NOW), range(8)))
        self.assertEqual(sum(claims), 1)
        self.assertFalse(CheckinStore(self.path).claim(1, 10, 100, NOW))
        self.assertEqual(self.store.receipt(1, 10, NOW), (10, None))
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*),SUM(coins) FROM daily_checkins").fetchone(), (1, 10))

    def test_hk_tw_midnight_guild_user_and_interaction_scope(self):
        self.assertEqual(local_day(NOW), "2026-12-02")
        tomorrow = NOW + timedelta(seconds=1)
        self.assertEqual(local_day(tomorrow), "2026-12-03")
        self.assertTrue(self.store.claim(1, 10, 1, NOW))
        self.assertFalse(self.store.claim(1, 10, 1, tomorrow))  # Replay of old interaction.
        self.assertTrue(self.store.claim(1, 10, 2, tomorrow))
        self.assertTrue(self.store.claim(1, 11, 3, NOW))
        self.assertTrue(self.store.claim(2, 10, 1, NOW))
        self.store.delivered(1, 10, NOW, 55)
        self.store.delivered(1, 10, NOW, 66)
        self.assertEqual(CheckinStore(self.path).receipt(1, 10, NOW), (10, 55))
        self.assertEqual(self.store.receipt(2, 10, NOW), (10, None))
        self.assertEqual(self.store.earned(1, 10), 20)
        self.assertEqual(self.store.earned(1, 11), 10)
        self.assertEqual(self.store.earned(2, 10), 10)
        self.assertEqual(self.store.earned(2, 11), 0)
        with self.assertRaises(ValueError):
            self.store.claim(1, 10, 8, NOW.replace(tzinfo=None))


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = patch.multiple(config, GUILD_ID=1, DAILY_CHECKIN_CHANNEL_ID=100, create=True)
        self.config.start()
        self.cog = object.__new__(DailyCheckin)
        self.cog.store = CheckinStore(Path(self.temp.name) / "checkin.sqlite3")
        self.levels = CommunityLevels(NS(get_cog=self.get_cog))
        self.levels.ledger = Ledger(Path(self.temp.name) / "levels.sqlite3")
        self.levels.cfg = self.levels.ledger.configure(1, mode="preview")
        self.cog.bot = self.levels.bot
        self.collection = patch("features.collection_milestones.collection_snapshot", return_value={
            "names": ["合成收藏"], "awards": [], "selected": None})
        self.collection.start()
        self.guild = NS(id=1, me=NS(id=50), fetch_member=AsyncMock())
        self.member = MagicMock(spec=discord.Member)
        self.member.id = 10
        self.member.guild = self.guild
        self.member.bot = False
        self.member.pending = False
        self.member.roles = [NS(id=config.VERIFIED_ROLE_ID, name="verified", managed=False,
                                permissions=discord.Permissions.none())]
        self.member.display_name = "玩家 **名字** @everyone <@123>\n第二行"
        self.guild.fetch_member.return_value = self.member
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id = 100
        self.channel.guild = self.guild
        self.channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=True, use_application_commands=True)
        self.channel.send = AsyncMock(return_value=NS(id=55))

    def tearDown(self):
        self.collection.stop()
        self.config.stop()
        self.temp.cleanup()

    def get_cog(self, name):
        return {"DailyCheckin": self.cog, "CommunityLevels": self.levels}.get(name)

    def interaction(self, **changes):
        values = dict(id=1000, guild_id=1, guild=self.guild, channel_id=100, channel=self.channel,
                      user=self.member, created_at=NOW,
                      response=NS(defer=AsyncMock(), send_message=AsyncMock()),
                      edit_original_response=AsyncMock())
        values.update(changes)
        return NS(**values)

    async def run_command(self, inter=None):
        inter = inter or self.interaction()
        await DailyCheckin.checkin.callback(self.cog, inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        inter.response.send_message.assert_not_called()
        self.assertTrue(inter.edit_original_response.await_count)
        payload = inter.edit_original_response.call_args.kwargs
        if any(word in payload['content'] for word in ('已入帳', '已簽到', '已記錄')):
            buttons = [c for c in payload['view'].children if c.custom_id == 'bartender:checkin:play_games']
            self.assertEqual(len(buttons), 1)
            self.assertEqual(buttons[0].label, '玩俱樂部遊戲')
            self.assertEqual(str(buttons[0].emoji), '🎲')
        return inter

    async def test_success_silent_public_no_balance_or_ping_and_duplicate_private(self):
        first = await self.run_command()
        private = first.edit_original_response.call_args.kwargs
        self.assertIn("10 俱樂部幣已入帳", private["content"])
        self.assertIsInstance(private["view"], MemberCardView)
        fields = {field.name: field.value for field in private["embed"].fields}
        self.assertEqual(fields["🪙 俱樂部幣餘額"], "10 俱樂部幣")
        self.assertEqual(fields["🍾 酒吧收藏"], "已收藏 1 款酒")
        self.assertIn("0 XP", private["embed"].description)
        self.assertEqual(private["allowed_mentions"].to_dict()["parse"], [])
        self.guild.fetch_member.assert_awaited_once_with(10)
        text = self.channel.send.call_args.args[0]
        kwargs = self.channel.send.call_args.kwargs
        self.assertEqual(text, f"✅ {safe_name(self.member.display_name)} 完成今日簽到，獲得 10 俱樂部幣。")
        self.assertNotIn("餘額", text)
        self.assertNotIn("\n", text)
        self.assertNotIn("@everyone", text)
        self.assertTrue(kwargs["silent"])
        self.assertEqual(kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(kwargs["nonce"], 1000)
        self.assertEqual(self.cog.store.receipt(1, 10, NOW), (10, 55))
        self.channel.name, self.channel.category_id = "每日簽到・娛樂", 579
        duplicate = await self.run_command(self.interaction(id=1001))
        self.assertIn("不會重複", duplicate.edit_original_response.call_args.kwargs["content"])
        self.assertNotIn("俱樂部幣餘額：", duplicate.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(private["embed"].to_dict(),
                         duplicate.edit_original_response.call_args.kwargs["embed"].to_dict())
        self.assertIsInstance(duplicate.edit_original_response.call_args.kwargs["view"], MemberCardView)
        self.assertEqual(self.levels.ledger.profile(1, 10)["total"], 0)
        self.channel.send.assert_awaited_once()

    async def test_missing_card_cog_shows_net_balance_and_today_credit(self):
        self.cog.bot = NS(get_cog=lambda name: None)
        self.cog.store.claim(1, 10, 900, NOW - timedelta(days=1))
        with patch("features.daily_checkin.secrets.randbelow", return_value=0):
            self.cog.store.play_dice(1, 10, 901, "small", 5)
        result = await self.run_command()
        private = result.edit_original_response.call_args.kwargs
        self.assertIn("10 俱樂部幣已入帳", private["content"])
        self.assertIn("俱樂部幣餘額：15 俱樂部幣", private["content"])
        self.assertNotIn("embed", private)
        self.channel.send.assert_awaited_once()

    async def test_each_card_reads_earnings_once_and_does_not_repeat_total_in_text(self):
        with patch.object(self.cog.store, "balance", wraps=self.cog.store.balance) as balance:
            first = await self.run_command()
            again = await self.run_command(self.interaction(id=1001))
        self.assertEqual(balance.call_count, 2)
        for result in (first, again):
            private = result.edit_original_response.call_args.kwargs
            self.assertNotIn("俱樂部幣餘額", private["content"])
            self.assertEqual(sum(field.name == "🪙 俱樂部幣餘額"
                                 for field in private["embed"].fields), 1)
        self.channel.send.assert_awaited_once()

    async def test_failed_or_timed_out_card_keeps_confirmation_without_public_retry(self):
        for error in (RuntimeError("optional card failed"), asyncio.TimeoutError()):
            with patch.object(self.levels, "member_card", new=AsyncMock(side_effect=error)):
                with self.assertLogs("cogs.daily_checkin", level="ERROR"):
                    result = await self.run_command(self.interaction(id=1001))
                self.assertIn("10 俱樂部幣", result.edit_original_response.call_args.kwargs["content"])
                self.assertNotIn("embed", result.edit_original_response.call_args.kwargs)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.earned(1, 10), 10)

    async def test_failed_optional_coin_read_never_invents_zero_or_loses_confirmation(self):
        with patch.object(self.cog.store, "balance", side_effect=RuntimeError("unavailable")):
            with self.assertLogs(level="ERROR"):
                result = await self.run_command()
        private = result.edit_original_response.call_args.kwargs
        self.assertIn("10 俱樂部幣已入帳", private["content"])
        self.assertNotIn("俱樂部幣餘額：", private["content"])
        coins = next(field for field in private["embed"].fields if field.name == "🪙 俱樂部幣餘額")
        self.assertIn("稍後再試", coins.value)
        self.assertNotIn("0 俱樂部幣", coins.value)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.earned(1, 10), 10)

    async def test_both_optional_displays_fail_but_saved_credit_is_still_confirmed(self):
        with patch.object(self.levels, "member_card", new=AsyncMock(side_effect=RuntimeError("card"))):
            with patch.object(self.cog.store, "balance", side_effect=sqlite3.OperationalError("coins")):
                with self.assertLogs("cogs.daily_checkin", level="ERROR"):
                    result = await self.run_command()
        private = result.edit_original_response.call_args.kwargs
        self.assertEqual(private["content"], "簽到完成，10 俱樂部幣已入帳。")
        self.assertNotIn("embed", private)
        self.assertEqual(self.cog.store.earned(1, 10), 10)
        self.channel.send.assert_awaited_once()

    async def test_concurrent_callbacks_only_one_public_receipt(self):
        await asyncio.gather(*(self.run_command(self.interaction(id=1000+n)) for n in range(8)))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.receipt(1, 10, NOW), (10, 55))

    async def test_dm_other_guild_channel_thread_or_unconfigured_never_credit(self):
        thread = MagicMock(spec=discord.Thread)
        for changes in (dict(guild=None, guild_id=None), dict(guild_id=2), dict(channel_id=101),
                        dict(channel=thread), dict(guild=NS(id=2))):
            await self.run_command(self.interaction(**changes))
        with patch.object(config, "DAILY_CHECKIN_CHANNEL_ID", None):
            await self.run_command()
        self.guild.fetch_member.assert_not_called()
        self.channel.send.assert_not_called()
        self.assertIsNone(self.cog.store.receipt(1, 10, NOW))

    async def test_fresh_verification_bot_and_nonmember_fail_closed(self):
        self.member.roles = []
        result = await self.run_command()
        self.assertIn("我是人類", result.edit_original_response.call_args.kwargs["content"])
        self.member.roles = [NS(id=config.VERIFIED_ROLE_ID)]
        self.member.pending = True
        await self.run_command()
        self.member.pending = False
        self.member.bot = True
        await self.run_command()
        self.guild.fetch_member.return_value = MagicMock(spec=discord.User, id=10, bot=False)
        # Unexpected non-member payload is rejected by the existing permission helper.
        self.guild.fetch_member.return_value.guild = self.guild
        await self.run_command()
        self.channel.send.assert_not_called()
        self.assertIsNone(self.cog.store.receipt(1, 10, NOW))

    async def test_fetch_failure_and_storage_failure_remain_private(self):
        self.guild.fetch_member.side_effect = OSError("offline")
        with self.assertLogs("cogs.daily_checkin", level="ERROR"):
            await self.run_command()
        self.guild.fetch_member.side_effect = None
        with patch.object(self.cog.store, "claim", side_effect=sqlite3.OperationalError("locked")):
            with self.assertLogs("cogs.daily_checkin", level="ERROR"):
                await self.run_command()
        self.channel.send.assert_not_called()
        self.assertIsNone(self.cog.store.receipt(1, 10, NOW))

    async def test_network_disconnect_after_credit_is_private_and_not_retried(self):
        self.channel.send.side_effect = aiohttp.ServerDisconnectedError("closed")
        with self.assertLogs("cogs.daily_checkin", level="ERROR"):
            result = await self.run_command()
        self.assertIn("未能確認", result.edit_original_response.call_args.kwargs["content"])
        await self.run_command(self.interaction(id=1001))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.earned(1, 10), 10)

    async def test_bot_send_permission_failure_never_credits(self):
        self.channel.permissions_for.side_effect = lambda who: (
            discord.Permissions(view_channel=True, use_application_commands=True)
            if who is self.member else discord.Permissions.none())
        await self.run_command()
        self.channel.send.assert_not_called()
        self.assertIsNone(self.cog.store.receipt(1, 10, NOW))
        self.guild.me = None
        await self.run_command()
        self.assertIsNone(self.cog.store.receipt(1, 10, NOW))

    async def test_current_member_channel_permission_loss_never_credits(self):
        for permissions in (discord.Permissions(view_channel=True),
                            discord.Permissions(use_application_commands=True)):
            self.channel.permissions_for.return_value = permissions
            await self.run_command()
        self.channel.send.assert_not_called()
        self.assertIsNone(self.cog.store.receipt(1, 10, NOW))

    async def test_lost_send_response_restart_and_unknown_receipt_are_not_retried(self):
        self.channel.send.side_effect = OSError("response lost after Discord accepted")
        with self.assertLogs("cogs.daily_checkin", level="ERROR"):
            first = await self.run_command()
        self.assertIn("未能確認", first.edit_original_response.call_args.kwargs["content"])
        self.assertIsInstance(first.edit_original_response.call_args.kwargs["view"], MemberCardView)
        self.cog.store = CheckinStore(self.cog.store.path)
        self.channel.send.side_effect = None
        again = await self.run_command(self.interaction(id=1001))
        self.assertIn("未能確認", again.edit_original_response.call_args.kwargs["content"])
        fields = {field.name: field.value for field in again.edit_original_response.call_args.kwargs["embed"].fields}
        self.assertEqual(fields["🪙 俱樂部幣餘額"], "10 俱樂部幣")
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.receipt(1, 10, NOW), (10, None))

    async def test_receipt_persistence_failure_keeps_credit_and_prevents_resend(self):
        with patch.object(self.cog.store, "delivered", side_effect=sqlite3.OperationalError("disk")):
            with self.assertLogs("cogs.daily_checkin", level="ERROR"):
                await self.run_command()
        await self.run_command(self.interaction(id=1001))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.receipt(1, 10, NOW), (10, None))

    async def test_private_reply_loss_after_public_delivery_never_recredits_or_resends(self):
        inter = self.interaction(edit_original_response=AsyncMock(side_effect=OSError("lost reply")))
        with self.assertRaises(OSError):
            await self.run_command(inter)
        self.cog.store = CheckinStore(self.cog.store.path)
        await self.run_command(self.interaction(id=1001))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog.store.earned(1, 10), 10)

    async def test_private_language_follows_hk_but_public_stays_neutral(self):
        self.member.roles.append(NS(id=66, name="語境偏好｜香港", managed=False,
                                    permissions=discord.Permissions.none()))
        result = await self.run_command(self.interaction(channel_id=101))
        self.assertIn("請喺", result.edit_original_response.call_args.kwargs["content"])
        self.assertIn("<#100>", result.edit_original_response.call_args.kwargs["content"])
        await self.run_command()
        self.assertIn("完成今日簽到，獲得 10 俱樂部幣", self.channel.send.call_args.args[0])

    async def test_real_discord_textchannel_send_serializes_silent_and_nonce(self):
        # Keep the installed discord.py send path; replace only its HTTP transport.
        state = NS(allowed_mentions=None, http=NS(send_message=AsyncMock(return_value={})),
                   create_message=MagicMock(return_value=NS(id=55)), store_view=MagicMock())
        channel = discord.TextChannel(state=state, guild=self.guild,
            data=dict(id="100", name="每日簽到", type=0, position=0, permission_overwrites=[]))
        with patch.object(discord.TextChannel, "permissions_for",
                          return_value=discord.Permissions(view_channel=True, send_messages=True,
                                                           use_application_commands=True)):
            await self.run_command(self.interaction(channel=channel))
        state.store_view.assert_not_called()
        payload = state.http.send_message.call_args.kwargs["params"].payload
        self.assertTrue(discord.MessageFlags._from_value(payload["flags"]).suppress_notifications)
        self.assertEqual(payload["allowed_mentions"], dict(parse=[]))
        self.assertNotIn("message_reference", payload)
        self.assertEqual(payload["nonce"], "1000")
        self.assertTrue(payload["enforce_nonce"])
        self.assertFalse(payload["tts"])
        self.assertNotIn("embeds", payload)
        component = payload['components'][0]['components'][0]
        self.assertEqual(component['custom_id'], 'bartender:checkin:play_games')
        self.assertEqual(component['label'], '玩俱樂部遊戲')
        self.assertEqual(component['emoji']['name'], '🎲')

    async def test_receipt_button_opens_clickers_real_private_entertainment_without_wallet_write(self):
        from cogs.menu import Menu
        result = await self.run_command()
        public = self.channel.send.call_args.kwargs['view']
        self.assertTrue(public.is_finished())
        menu = object.__new__(Menu)
        menu.record_usage = AsyncMock()
        other = MagicMock(spec=discord.Member)
        other.id = 11
        other.guild = self.guild
        other.roles = self.member.roles
        other.bot = other.pending = False
        # Run the actual Menu -> private renderer -> registry path for a different clicker.
        click = self.interaction(user=other, type=discord.InteractionType.component,
                                 message=NS(flags=discord.MessageFlags()),
                                 client=NS(get_cog=lambda key: menu if key == 'Menu' else self.get_cog(key)))
        click.response.is_done = lambda: False
        click.response.edit_message = AsyncMock()
        await public.children[0].callback(click)
        click.response.edit_message.assert_not_awaited()
        click.edit_original_response.assert_not_awaited()
        sent = click.response.send_message.call_args.kwargs
        self.assertTrue(sent['ephemeral'])
        ids = {c.custom_id for c in sent['view'].children}
        self.assertTrue({'bartender:entertainment:club_games', 'bartender:entertainment:blackjack',
                         'bartender:entertainment:dice_duel'} <= ids)
        menu.record_usage.assert_awaited_once_with('menu_entertainment', 11, 1)
        self.assertEqual(self.cog.store.balance(1, 10), 10)
        self.assertEqual(self.cog.store.balance(1, 11), 0)
        self.channel.send.assert_awaited_once()
        # Credited member card also has the route; unrelated generic card stays untouched.
        private_view = result.edit_original_response.call_args.kwargs['view']
        self.assertTrue(any(c.custom_id == 'bartender:checkin:play_games' for c in private_view.children))
        generic = await self.levels.member_card(self.interaction())
        self.assertFalse(any(c.custom_id == 'bartender:checkin:play_games' for c in generic['view'].children))

    async def test_private_card_button_navigates_privately_and_missing_menu_is_private(self):
        from cogs.menu import Menu
        result = await self.run_command()
        button = next(c for c in result.edit_original_response.call_args.kwargs['view'].children
                      if c.custom_id == 'bartender:checkin:play_games')
        menu = object.__new__(Menu)
        menu.record_usage = AsyncMock()
        flags = discord.MessageFlags()
        flags.ephemeral = True
        click = self.interaction(type=discord.InteractionType.component, message=NS(flags=flags),
                                 client=NS(get_cog=lambda key: menu))
        click.response.is_done = lambda: False
        click.response.edit_message = AsyncMock()
        with patch.object(self.cog.store, 'claim', wraps=self.cog.store.claim) as credit:
            await button.callback(click)
        credit.assert_not_called()
        click.response.send_message.assert_not_awaited()
        self.assertEqual(click.response.edit_message.call_args.kwargs['view'].layer, 'entertainment')
        self.channel.send.assert_awaited_once()
        unavailable = self.interaction(client=NS(get_cog=lambda key: None))
        unavailable.response.is_done = lambda: False
        await CheckinGamesView().children[0].callback(unavailable)
        self.assertTrue(unavailable.response.send_message.call_args.kwargs['ephemeral'])
        self.channel.send.assert_awaited_once()

    async def test_restart_registers_same_stateless_receipt_route_once(self):
        bot = NS(add_view=MagicMock())
        with patch('cogs.daily_checkin.DATA_DIR', Path(self.temp.name)):
            cog = DailyCheckin(bot)
        await cog.cog_load()
        await cog.cog_load()
        bot.add_view.assert_called_once()
        view = bot.add_view.call_args.args[0]
        self.assertTrue(view.is_persistent())
        self.assertEqual(view.children[0].custom_id, CheckinGamesView().children[0].custom_id)
        await cog.cog_unload()
        self.assertTrue(view.is_finished())

    async def test_sent_receipts_dispatch_through_one_global_view(self):
        from discord.ui.view import ViewStore
        state = NS(allowed_mentions=None, http=NS(send_message=AsyncMock(return_value={})),
                   create_message=MagicMock(side_effect=[NS(id=i) for i in range(1, 11)]))
        registry = ViewStore(state)
        state.store_view = registry.add_view
        with patch('cogs.daily_checkin.DATA_DIR', Path(self.temp.name)):
            cog = DailyCheckin(NS(add_view=registry.add_view))
        await cog.cog_load()
        channel = discord.TextChannel(state=state, guild=self.guild, data=dict(
            id="100", name="簽到", type=0, position=0, permission_overwrites=[]))
        for _ in range(10):
            await channel.send("簽到", view=CheckinGamesView.receipt())
        self.assertEqual(registry.persistent_views, [cog._games_view])
        view = cog._games_view
        button = view.children[0]
        click = NS(message=NS(id=10))
        with patch.object(view, "_dispatch_item", return_value=None) as dispatch:
            registry.dispatch_view(button.type.value, button.custom_id, click)
            dispatch.assert_called_once_with(button, click)
        await cog.cog_unload()

    async def test_command_registration_and_setup(self):
        from cogs.daily_checkin import setup
        self.assertEqual(DailyCheckin.checkin.name, "簽到")
        bot = NS(add_cog=AsyncMock())
        with patch("cogs.daily_checkin.DATA_DIR", Path(self.temp.name)):
            await setup(bot)
        self.assertIsInstance(bot.add_cog.call_args.args[0], DailyCheckin)


if __name__ == "__main__":
    unittest.main()
