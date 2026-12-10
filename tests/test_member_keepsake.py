import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

import config
from features.community_levels import Ledger
from features.drink_views import MemberCardView
from features.member_keepsake import anniversary, open_style, share_preview
from quick_bar_fakes import interaction


class KeepsakeTests(unittest.IsolatedAsyncioTestCase):
    def test_current_membership_anniversary_uses_hk_date_and_february_end(self):
        joined = datetime(2024, 2, 28, 16, 30, tzinfo=timezone.utc)
        self.assertIn("已滿 1 周年", anniversary(joined, date(2025, 3, 1)))
        self.assertIn("今天是你加入俱樂部 1 周年", anniversary(joined, date(2025, 2, 28)))
        self.assertIn("28/02/2025", anniversary(joined, date(2024, 2, 29)))
        for value in (None, datetime(2024, 2, 29)):
            self.assertIsNone(anniversary(value, date(2024, 3, 1)))
        self.assertIsNone(anniversary(joined, date(2024, 2, 28)))

    async def test_style_menu_changes_only_owner_and_private_share_excludes_wallet(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "test.sqlite3"
        cog = SimpleNamespace(ledger=Ledger(path), member_card=AsyncMock(return_value={}))
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        member = interaction().user
        member.display_name = "Player"
        member.display_avatar = None
        i = interaction(member)
        await open_style(cog, i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        view = i.edit_original_response.await_args.kwargs["view"]
        picker = view.children[0]
        picker._values = ["arcade"]
        def selection(user):
            click = interaction(user)
            click.type = discord.InteractionType.component
            click.message.flags = discord.MessageFlags(ephemeral=True)
            return click
        other = interaction().user
        other.id = member.id + 1
        wrong = selection(other)
        await picker.callback(wrong)
        self.assertTrue(wrong.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(cog.ledger.card_style(1, member.id), "classic")
        shared = selection(member)
        shared.message.flags = discord.MessageFlags()
        await picker.callback(shared)
        shared.edit_original_response.assert_not_awaited()
        click = selection(member)
        await picker.callback(click)
        self.assertEqual(Ledger(path).card_style(1, member.id), "arcade")
        self.assertEqual(cog.ledger.card_style(1, other.id), "classic")
        own = MemberCardView()
        visitor = MemberCardView(own=False)
        self.assertIn("會員卡風格", [item.label for item in own.children])
        self.assertNotIn("會員卡風格", [item.label for item in visitor.children])
        preview = interaction(member)
        with patch.object(cog, "member_card", side_effect=AssertionError("loaded private member card")):
            await share_preview(cog, preview)
        preview.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        payload = preview.edit_original_response.await_args.kwargs
        self.assertEqual([f.name for f in payload["embed"].fields], ["俱樂部足跡"])
        self.assertEqual(payload["embed"].author.name, "霓虹街機")
        self.assertEqual(payload["allowed_mentions"].to_dict()["parse"], [])
        preview.channel.send.assert_not_called()
        self.assertEqual(cog.ledger.profile(1, member.id)["total"], 0)
