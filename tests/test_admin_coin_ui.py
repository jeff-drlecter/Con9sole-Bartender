from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.daily_checkin import DailyCheckin
from core.private_source import SourceUnavailable
from features.menu_views import AdminToolView


class AdminCoinTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("cogs.daily_checkin.DATA_DIR", Path(self.enterContext(TemporaryDirectory()))))
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        self.guild = NS(id=1, fetch_member=AsyncMock())
        self.owner = self.member(10, admin=True)
        self.target = self.member(20)
        self.target.display_name = "玩家 @everyone"
        self.guild.fetch_member.return_value = self.target
        self.cog = DailyCheckin(MagicMock())
        self.fresh = self.enterContext(patch("features.admin_coin_ui.fresh_member", new_callable=AsyncMock))
        self.fresh.return_value = self.owner
        self.when = datetime(2026, 12, 2, tzinfo=timezone.utc)

    def member(self, uid, admin=False):
        user = MagicMock(spec=discord.Member)
        user.guild, user.id, user.bot = self.guild, uid, False
        user.guild_permissions = discord.Permissions(administrator=admin)
        user.roles = []
        return user

    def inter(self, user=None, uid=111):
        return NS(user=user or self.owner, id=uid, guild=self.guild, guild_id=self.guild.id,
                  created_at=self.when, client=NS(get_cog=lambda _: self.cog),
                  response=NS(send_modal=AsyncMock(), send_message=AsyncMock(), defer=AsyncMock()),
                  edit_original_response=AsyncMock())

    async def open_form(self):
        inter = self.inter()
        view = AdminToolView(object(), self.owner)
        await next(b for b in view.children if b.item.id == "admin_coins").callback(inter)
        return inter.response.send_modal.call_args.args[0]

    async def preview(self, value, uid=111):
        form = await self.open_form()
        form.member._values = [self.target]
        form.amount._value = value
        form.reason._value = "補發 @everyone"
        inter = self.inter(uid=uid)
        await form.on_submit(inter)
        return inter

    async def test_menu_to_preview_confirm_and_replay(self):
        preview = await self.preview("+25")
        preview.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        payload = preview.edit_original_response.call_args.kwargs
        self.assertNotIn("@everyone", payload["content"])
        self.assertIn("0 → **25**", payload["content"])
        self.assertEqual(self.cog.store.balance(1, 20), 0)
        confirm = payload["view"].confirm
        for _ in range(2):
            click = self.inter()
            await confirm.callback(click)
            self.assertIn("已入帳", click.edit_original_response.call_args.kwargs["content"])
            self.assertEqual(click.edit_original_response.call_args.kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(self.cog.store.balance(1, 20), 25)
        deduction = (await self.preview("-5", 222)).edit_original_response.call_args.kwargs
        await deduction["view"].confirm.callback(self.inter())
        self.assertEqual(self.cog.store.balance(1, 20), 20)

    async def test_helper_hidden_and_direct_calls_denied(self):
        helper = self.member(30)
        helper.roles = [NS(id=42, name="Helper")]
        self.assertNotIn("admin_coins", [b.item.id for b in AdminToolView(object(), helper).children])
        inter = self.inter(helper)
        await self.cog.admin_coins_entry(inter)
        self.assertTrue(inter.response.send_message.call_args.kwargs["ephemeral"])
        inter.response.send_modal.assert_not_awaited()
        self.fresh.assert_not_awaited()

    async def test_confirm_checks_owner_fresh_role_target_and_changed_balance(self):
        view = (await self.preview("10")).edit_original_response.call_args.kwargs["view"]
        other = self.inter(self.member(11, admin=True))
        await view.confirm.callback(other)
        self.assertTrue(other.response.send_message.call_args.kwargs["ephemeral"])
        self.fresh.return_value = self.member(self.owner.id)
        denied = self.inter()
        await view.confirm.callback(denied)
        self.assertIn("無法核實", denied.edit_original_response.call_args.kwargs["content"])
        self.fresh.return_value = self.owner
        self.guild.fetch_member.side_effect = OSError("target unavailable")
        await view.confirm.callback(self.inter())
        self.assertEqual(self.cog.store.balance(1, 20), 0)
        self.guild.fetch_member.side_effect = None
        self.cog.store.claim(1, 20, 9, self.when)
        stale = self.inter()
        await view.confirm.callback(stale)
        self.assertIn("餘額已變動", stale.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(self.cog.store.balance(1, 20), 10)

    async def test_invalid_inputs_or_unavailable_member_never_offer_confirmation(self):
        for value in ("0", "++5", "3.1", "-6", "99999999999999999999"):
            with self.subTest(value=value):
                inter = await self.preview(value)
                self.assertNotIn("view", inter.edit_original_response.call_args.kwargs
                                 if inter.edit_original_response.called else {})
        self.fresh.side_effect = SourceUnavailable()
        rejected = await self.preview("1")
        self.assertIn("無法核實", rejected.edit_original_response.call_args.kwargs["content"])
        self.assertEqual(self.cog.store.balance(1, 20), 0)
