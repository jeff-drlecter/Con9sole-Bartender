import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

import config
from features.community_levels import CARD_STYLES, Ledger
from features.member_keepsake import anniversary, anniversary_milestone, open_style, show_anniversary, style_attachments
from quick_bar_fakes import interaction


class KeepsakeTests(unittest.IsolatedAsyncioTestCase):
    def test_banners_ship_distinct_art_and_fall_back_to_readable_cards(self):
        click = interaction()
        click.app_permissions = discord.Permissions(attach_files=True)
        images = set()
        for style in CARD_STYLES:
            embed = discord.Embed(title="玩家名片")
            banner, = style_attachments(embed, style, click)
            self.assertEqual(embed.image.url, f"attachment://{banner.filename}")
            self.assertTrue(banner.description)
            image = banner.fp.read()
            self.assertTrue(image.startswith(b"\xff\xd8") and image.endswith(b"\xff\xd9"))
            self.assertLess(len(image), 100_000)
            images.add(image)
        self.assertEqual(len(images), len(CARD_STYLES))
        fallback, = style_attachments(discord.Embed(), "old-style", click)
        self.assertEqual(fallback.filename, "con9sole-classic.jpg")
        for can_attach in (True, False):
            click.app_permissions.attach_files = can_attach
            embed = discord.Embed(title="玩家名片")
            with patch("features.card_art._banner_bytes", side_effect=OSError) as read:
                if can_attach:
                    with self.assertLogs("features.card_art", level="ERROR"):
                        self.assertEqual(style_attachments(embed, "arcade", click), [])
                else:
                    self.assertEqual(style_attachments(embed, "arcade", click), [])
                    read.assert_not_called()
            self.assertNotIn("image", embed.to_dict())
            self.assertEqual(embed.author.name, "霓虹街機")

    def test_default_and_explicit_styles_agree_on_private_and_public_cards_after_restart(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.sqlite3"
        ledger = Ledger(path)
        for user, style in enumerate(("classic", "arcade", "coast", "jade"), 1):
            ledger.set_card_style(1, user, style)
        restored = Ledger(path)
        for user, style in enumerate(("jade", "classic", "arcade", "coast", "jade")):
            self.assertEqual(restored.card_style(1, user), style)
            self.assertEqual(restored.public_card(1, user)[2], style)
            self.assertEqual(restored.card_style(2, user), "jade")

    def test_current_membership_anniversary_uses_hk_date_and_february_end(self):
        joined = datetime(2024, 2, 28, 16, 30, tzinfo=timezone.utc)
        self.assertIn("已滿 1 周年", anniversary(joined, date(2025, 3, 1)))
        self.assertIn("今天是你加入俱樂部 1 周年", anniversary(joined, date(2025, 2, 28)))
        self.assertIn("28/02/2025", anniversary(joined, date(2024, 2, 29)))
        for value in (None, datetime(2024, 2, 29)):
            self.assertIsNone(anniversary(value, date(2024, 3, 1)))
        self.assertIsNone(anniversary(joined, date(2024, 2, 28)))
        self.assertEqual(anniversary_milestone(joined, date(2025, 2, 28)), 1)
        for today in (date(2024, 2, 29), date(2025, 2, 27), date(2025, 3, 1)):
            self.assertIsNone(anniversary_milestone(joined, today))
        for value in (None, datetime(2024, 2, 29)):
            self.assertIsNone(anniversary_milestone(value, date(2025, 2, 28)))

    async def test_actual_anniversary_private_card_with_readable_attachment_fallback(self):
        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 10, 12, tzinfo=tz)

        self.enterContext(patch.object(config, "GUILD_ID", 1))
        self.enterContext(patch("features.member_keepsake.datetime", FrozenDateTime))
        for can_attach in (True, False):
            click = interaction()
            click.user.joined_at = FrozenDateTime(2024, 12, 9, 16, 30, tzinfo=timezone.utc)
            click.app_permissions = discord.Permissions(attach_files=can_attach)
            await show_anniversary(click)
            payload = click.response.send_message.await_args.kwargs
            self.assertEqual(payload["embed"].title, "🎂 入會 2 周年紀念")
            self.assertIn("10/12/2024", payload["embed"].description)
            self.assertIn("今天是你加入俱樂部 2 周年", payload["embed"].description)
            self.assertTrue(payload["ephemeral"])
            self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
            self.assertEqual(len(payload["files"]), int(can_attach))
            if can_attach:
                self.assertEqual(payload["embed"].image.url, "attachment://con9sole-classic.jpg")
                self.assertTrue(payload["files"][0].description)
            else:
                self.assertNotIn("image", payload["embed"].to_dict())
            click.response.send_message.assert_awaited_once()
            click.channel.send.assert_not_called()
        click = interaction()
        click.user.joined_at = FrozenDateTime(2024, 12, 8, 16, 30, tzinfo=timezone.utc)
        await show_anniversary(click)
        payload = click.response.send_message.await_args
        self.assertNotIn("embed", payload.kwargs)
        self.assertIn("下次紀念日", payload.args[0])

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
        picker = next(child for child in view.children if isinstance(child, discord.ui.Select))
        self.assertEqual([o.value for o in picker.options if o.default], ["jade"])
        self.assertEqual({o.value for o in picker.options}, {"jade", "classic", "arcade", "coast"})
        picker._values = ["arcade"]
        def selection(user):
            click = interaction(user)
            click.type = discord.InteractionType.component
            click.message.flags = discord.MessageFlags(ephemeral=True)
            return click
        other = interaction().user
        other.id = member.id + 1
        wrong = selection(other)
        self.assertFalse(await view.interaction_check(wrong))
        self.assertTrue(wrong.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual(cog.ledger.card_style(1, member.id), "jade")
        shared = selection(member)
        shared.message.flags = discord.MessageFlags()
        self.assertFalse(await view.interaction_check(shared))
        shared.edit_original_response.assert_not_awaited()
        click = selection(member)
        self.assertTrue(await view.interaction_check(click))
        await picker.callback(click)
        self.assertEqual(Ledger(path).card_style(1, member.id), "arcade")
        self.assertEqual(cog.ledger.card_style(1, other.id), "jade")
        preview = selection(member)
        preview.app_permissions = discord.Permissions(attach_files=True)
        with patch.object(cog, "member_card", side_effect=AssertionError("loaded private member card")), \
                patch("features.game_ids.own", side_effect=AssertionError("loaded private game IDs")):
            self.assertTrue(await view.interaction_check(preview))
            await view.share.callback(preview)
        preview.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        payload = preview.edit_original_response.await_args.kwargs
        self.assertIn("Lv.0", payload["embed"].description)
        self.assertIn("🌟 下一個稱號", [f.name for f in payload["embed"].fields])
        self.assertNotIn("XP", str(payload["embed"].to_dict()))
        self.assertEqual(payload["embed"].author.name, "霓虹街機")
        banner, = payload["attachments"]
        self.assertEqual(banner.filename, "con9sole-arcade.jpg")
        self.assertEqual(payload["embed"].image.url, f"attachment://{banner.filename}")
        self.assertEqual(payload["allowed_mentions"].to_dict()["parse"], [])
        preview.channel.send.assert_not_called()
        self.assertEqual(cog.ledger.profile(1, member.id)["total"], 0)


    async def test_anniversary_uses_clicking_member_and_private_missing_date_response(self):
        self.enterContext(patch.object(config, "GUILD_ID", 1))
        for joined in (None, datetime(2020, 3, 4, tzinfo=timezone.utc)):
            click = interaction()
            click.user.joined_at = joined
            await show_anniversary(click)
            args = click.response.send_message.await_args
            self.assertIn("04/03/2020" if joined else "無法取得", args.args[0])
            self.assertTrue(args.kwargs["ephemeral"])
            self.assertEqual(args.kwargs["allowed_mentions"].to_dict(), {"parse": []})
