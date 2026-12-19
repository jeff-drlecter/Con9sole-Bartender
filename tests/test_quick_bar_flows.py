from __future__ import annotations

import asyncio
import itertools
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
from quick_bar_fakes import interaction as base_interaction, member

from cogs.cheers import Cheers
from cogs.drink import Drink
from data.drink_data import DrinkEntry
from features.member_picker import MemberPicker
from features.daily_checkin import CheckinStore


_interactions = itertools.count(900)


def interaction(*args, **kwargs):
    result = base_interaction(*args, **kwargs)
    result.id = next(_interactions)
    result.app_permissions = discord.Permissions(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True)
    result.public_message = MagicMock(spec=discord.Message)
    result.public_message.edit = AsyncMock()
    result.channel.send = AsyncMock(return_value=result.public_message)
    return result


class DrinkDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patches = []

        def stub(name, **kwargs):
            patcher = patch(f"cogs.drink.{name}", **kwargs)
            value = patcher.start()
            self.patches.append(patcher)
            return value

        self.cooldown = stub("get_drink_retry_after", return_value=0)
        self.gift_cooldown = stub("get_gift_drink_retry_after", return_value=0)
        self.touch = stub("touch_drink_cooldown")
        self.touch_gift = stub("touch_gift_drink_cooldown")
        self.history = stub("save_recent_draws")

        def recorded(**kwargs):
            kwargs["progress"].update(is_new=True, unlocked=["初嚐一杯"], total=1)
            return True

        self.record = stub("record_drink_event", side_effect=recorded)
        stub("init_drink_events_db")
        stub("load_recent_draw_map", return_value={})
        stub("pick_rarity", return_value="Rare")
        self.drink = DrinkEntry(
            eng="Test", zh="測試", desc="Test", typ="short", rarity="Rare"
        )
        stub("pick_weighted_drink", return_value=self.drink)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = CheckinStore(Path(tmp.name) / "checkin.sqlite3")
        self.when = datetime(2026, 5, 1, 15, 30, tzinfo=timezone.utc)
        clock = patch("features.self_drink.now", side_effect=lambda: self.when)
        clock.start()
        self.addCleanup(clock.stop)
        self.cog = Drink(MagicMock())
        self.cog.bot.user.id = 90
        self.cog.bot.get_cog.return_value.store = self.store
        self.cog._record_usage = AsyncMock()
        self.cog._complete_daily_bar = AsyncMock()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()

    def click(self, **kwargs):
        i = interaction(**kwargs)
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        return i

    async def free_then_quote(self):
        self.assertTrue(self.store.claim(1, 10, 500, self.when))
        first = interaction()
        from features.menu_views import SectionMenuView
        first.client.get_cog = {"Drink": self.cog}.get
        panel = SectionMenuView(MagicMock(), "entertainment")
        await next(b for b in panel.children if b.item.id == "drink").callback(first)
        self.assertIn("首杯免費", first.edit_original_response.await_args.kwargs["content"])
        return await self.quote()

    async def quote(self):
        i = interaction()
        await Drink.drink.callback(self.cog, i, i.user)
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        i.channel.send.assert_not_awaited()
        payload = i.edit_original_response.await_args.kwargs
        self.assertIn("5 俱樂部幣", payload["content"])
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
        return payload["view"]

    async def test_self_menu_and_slash_share_quota_and_confirm_once_per_order(self):
        view = await self.free_then_quote()
        self.assertEqual(self.store.balance(1, 10), 10)
        a, b = self.click(), self.click()
        await asyncio.gather(view.confirm.callback(a), view.confirm.callback(b))
        self.assertEqual(a.channel.send.await_count + b.channel.send.await_count, 1)
        sent = a if a.channel.send.await_count else b
        self.assertTrue(sent.channel.send.await_args.kwargs["silent"])
        self.assertNotIn("俱樂部幣", str(sent.channel.send.await_args.kwargs["embed"].to_dict()))
        self.assertIn("已扣 5", sent.edit_original_response.await_args.kwargs["content"])
        self.assertEqual(self.store.balance(1, 10), 5)
        third = await self.quote()
        await third.confirm.callback(self.click())
        self.assertEqual(self.store.balance(1, 10), 0)
        denied = self.click()
        await self.cog.menu_entry(denied)
        self.assertIn("不足", denied.edit_original_response.await_args.kwargs["content"])
        denied.channel.send.assert_not_awaited()
        self.assertEqual(self.record.call_count, 3)
        self.assertEqual(self.cog._complete_daily_bar.await_count, 3)

    async def test_gifts_never_use_either_daily_cup_or_require_coins(self):
        for _ in range(3):
            i = self.click()
            target = member(20, guild=i.guild)
            i.guild.get_member.return_value = target
            self.assertTrue(await self.cog._gift_from_picker(i, to=target))
        for user in (10, 20):
            self.assertTrue(await self.cog.do_drink(self.click(user=member(user))))
            self.assertEqual(self.store.balance(1, user), 0)
        gift = self.click()
        gift.guild.get_member.return_value = member(20, guild=gift.guild)
        self.assertTrue(await self.cog.do_drink(gift, to=gift.guild.get_member.return_value))
        self.touch_gift.assert_called_with(10)
        self.assertEqual(self.touch_gift.call_count, 4)

    async def test_quote_rechecks_owner_channel_permission_cancel_and_hk_midnight(self):
        view = await self.free_then_quote()
        outside = self.click()
        outside.channel_id += 1
        public = self.click()
        public.message.flags.ephemeral = False
        for blocked in (public, outside, self.click(user=member(20))):
            await view.confirm.callback(blocked)
            blocked.channel.send.assert_not_awaited()
            self.assertTrue(blocked.response.send_message.await_args.kwargs["ephemeral"])
        await view.cancel.callback(self.click())
        await view.confirm.callback(self.click())
        denied = await self.quote()
        await denied.confirm.callback(self.click(can_send=False))
        expired = await self.quote()
        expired.deadline = 0
        await expired.confirm.callback(self.click())
        old = await self.quote()
        self.when += timedelta(minutes=30)
        await old.confirm.callback(self.click())
        self.assertEqual(self.record.call_count, 1)
        self.assertTrue(await self.cog.do_drink(self.click()))
        self.assertEqual(self.store.balance(1, 10), 10)

    async def test_cooldown_after_quote_closes_card_without_misleading_wait_or_charge(self):
        view = await self.free_then_quote()
        self.cooldown.return_value = 12
        click = self.click()
        await view.confirm.callback(click)
        closed = click.response.edit_message.await_args.kwargs
        self.assertIsNone(closed["view"])
        self.assertIn("私人回覆", closed["content"])
        self.assertNotIn("正在", closed["content"])
        self.assertTrue(click.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn("12.0 秒", click.followup.send.await_args.kwargs["content"])
        click.channel.send.assert_not_awaited()
        self.assertEqual(self.store.balance(1, 10), 10)
        self.record.assert_called_once()

    async def test_confirm_rechecks_funds_after_another_order(self):
        first = await self.free_then_quote()
        second = await self.quote()
        stale = await self.quote()
        for order in (first, second):
            await order.confirm.callback(self.click())
        click = self.click()
        await stale.confirm.callback(click)
        self.assertIn("不足", click.edit_original_response.await_args.kwargs["content"])
        click.channel.send.assert_not_awaited()
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertEqual(self.record.call_count, 3)

    async def test_paid_order_waits_across_midnight_releases_reservation(self):
        from features.drink_pricing import reserve_drink
        view = await self.free_then_quote()

        def delayed(*args, **kwargs):
            result = reserve_drink(*args, **kwargs)
            self.when += timedelta(minutes=30)
            return result

        click = self.click()
        with patch("features.self_drink.reserve_drink", side_effect=delayed):
            await view.confirm.callback(click)
        self.assertIn("過期", click.edit_original_response.await_args.kwargs["content"])
        click.channel.send.assert_not_awaited()
        self.assertTrue(await self.cog.do_drink(interaction()))
        self.assertEqual(self.store.balance(1, 10), 10)

    async def test_failed_paid_send_releases_hold_and_awards_nothing(self):
        view = await self.free_then_quote()
        click = self.click()
        click.channel.send.side_effect = TimeoutError()
        with self.assertLogs("con9sole-bartender.drink", level="ERROR"):
            await view.confirm.callback(click)
        self.assertEqual(self.store.balance(1, 10), 10)
        click.channel.send.assert_awaited_once()
        self.record.assert_called_once()
        self.touch.assert_called_once()
        self.cog._complete_daily_bar.assert_awaited_once()
        await view.confirm.callback(self.click())
        self.assertEqual(self.store.balance(1, 10), 10)
        retried = await self.quote()
        await retried.confirm.callback(self.click())
        self.assertEqual(self.store.balance(1, 10), 5)

    async def test_drink_shows_confirmed_xp_without_dispatching_twice(self):
        levels = MagicMock(store=self.store, action_credit=AsyncMock(return_value='會員 XP +1'))
        self.cog.bot.get_cog.return_value = levels
        i = interaction()
        self.assertTrue(await self.cog.do_drink(i))
        levels.action_credit.assert_awaited_once_with(i, f'drink:{i.id}')
        self.cog.bot.dispatch.assert_not_called()
        embeds = [call.kwargs['embed'] for call in i.public_message.edit.call_args_list if 'embed' in call.kwargs]
        self.assertTrue(any(field.value == '會員 XP +1' for embed in embeds for field in embed.fields))

    async def test_first_collection_adds_glass_to_same_message_only(self):
        i = interaction()
        i.app_permissions.attach_files = True
        self.assertTrue(await self.cog.do_drink(i))
        i.channel.send.assert_awaited_once()
        payload = i.public_message.edit.await_args.kwargs
        self.assertEqual(payload["embed"].thumbnail.url, "attachment://short.jpg")
        self.assertEqual([f.filename for f in payload["attachments"]], ["short.jpg", "con9sole-lounge.jpg"])
        self.assertEqual(payload["embed"].image.url, "attachment://con9sole-lounge.jpg")
        self.assertTrue(all(f.description for f in payload["attachments"]))
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
        i.public_message.edit.assert_awaited_once()

        def no_milestone(**kwargs):
            kwargs["progress"].update(is_new=True, unlocked=[], total=2)
            return True

        self.record.side_effect = no_milestone
        self.when += timedelta(days=1)
        ordinary = interaction()
        ordinary.app_permissions.attach_files = True
        self.assertTrue(await self.cog.do_drink(ordinary))
        payload = ordinary.public_message.edit.await_args.kwargs
        self.assertEqual([f.filename for f in payload["attachments"]], ["short.jpg"])
        self.assertIsNone(payload["embed"].image.url)
        self.record.side_effect = None
        self.record.return_value = True
        self.when += timedelta(days=1)
        repeat = interaction()
        repeat.app_permissions.attach_files = True
        self.assertTrue(await self.cog.do_drink(repeat))
        self.assertNotIn("file", repeat.channel.send.await_args.kwargs)
        self.assertFalse(any("attachments" in call.kwargs for call in repeat.public_message.edit.await_args_list))

    async def test_milestone_upload_rejection_keeps_text_on_same_message(self):
        i = interaction()
        i.app_permissions.attach_files = True
        i.public_message.edit.side_effect = [
            discord.HTTPException(MagicMock(status=413), "too large"), None
        ]
        self.assertTrue(await self.cog.do_drink(i))
        i.channel.send.assert_awaited_once()
        self.record.assert_called_once()
        self.assertEqual(i.public_message.edit.await_count, 2)
        payload = i.public_message.edit.await_args.kwargs
        self.assertNotIn("attachments", payload)
        self.assertIsNone(payload["embed"].image.url)
        self.assertIsNone(payload["embed"].thumbnail.url)
        self.assertIn("初嚐一杯", payload["embed"].fields[0].value)
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})

    async def test_unpersisted_drink_does_not_complete_daily_task(self):
        self.record.side_effect = None
        self.record.return_value = False
        await self.cog.do_drink(interaction())
        self.cog._complete_daily_bar.assert_not_awaited()

    async def test_delivered_result_commits_cooldown_history_and_event(self):
        i = interaction()
        self.assertTrue(await self.cog.do_drink(i))
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.touch.assert_called_once_with(i.user.id)
        self.history.assert_called_once()
        self.record.assert_called_once()
        payload = i.channel.send.await_args.kwargs
        self.assertEqual(payload["embed"].fields[0].name, "✨ 新收藏")
        self.assertNotIn("attachments", i.public_message.edit.await_args.kwargs)
        self.assertIsNone(i.public_message.edit.await_args.kwargs["embed"].image.url)
        self.assertNotIn("file", payload)

    async def test_storage_failure_never_claims_collection_or_milestone(self):
        self.record.side_effect = None
        self.record.return_value = False
        i = interaction()
        self.assertTrue(await self.cog.do_drink(i))
        i.channel.send.assert_awaited_once()
        i.public_message.edit.assert_not_awaited()
        self.assertEqual(
            len(i.channel.send.await_args.kwargs["embed"].fields), 0
        )
        self.assertIn("保存唔到", i.followup.send.await_args.args[0])

    async def test_notice_edit_failure_does_not_undo_saved_drink(self):
        i = interaction()
        i.public_message.edit.side_effect = discord.HTTPException(
            MagicMock(status=503, reason="Unavailable"), "failed"
        )
        with self.assertLogs("con9sole-bartender.drink", level="WARNING"):
            self.assertTrue(await self.cog.do_drink(i))
        self.record.assert_called_once()
        self.touch.assert_called_once()

    async def test_delivery_failure_does_not_charge_or_record(self):
        i = interaction()
        i.channel.send.side_effect = discord.HTTPException(
            MagicMock(status=503, reason="Unavailable"), "failed"
        )
        with self.assertLogs("con9sole-bartender.drink", level="ERROR"):
            self.assertFalse(await self.cog.do_drink(i))
        self.touch.assert_not_called()
        self.touch_gift.assert_not_called()
        self.history.assert_not_called()
        self.record.assert_not_called()
        self.assertEqual(list(self.cog.user_recent_draws[i.user.id]), [])

    async def test_read_only_channel_cannot_be_used_to_post(self):
        i = interaction(can_send=False)
        self.assertFalse(await self.cog.do_drink(i))
        i.edit_original_response.assert_not_awaited()
        self.record.assert_not_called()

    async def test_slash_and_picker_both_reject_bot(self):
        target = member(20, bot=True)
        i = interaction()
        self.assertFalse(await self.cog.do_drink(i, target))
        j = interaction()
        await Drink.drink.callback(self.cog, j, target)
        self.record.assert_not_called()
        self.touch_gift.assert_not_called()

    async def test_picker_self_target_is_rejected_without_cooldown(self):
        i = interaction()
        self.assertFalse(await self.cog._gift_from_picker(i, to=i.user))
        self.touch.assert_not_called()
        self.touch_gift.assert_not_called()

    async def test_picker_rechecks_cooldown_at_delivery(self):
        i = interaction()
        await self.cog.gift_drink_entry(i)
        self.gift_cooldown.return_value = 30
        j = interaction()
        self.assertFalse(await self.cog._gift_from_picker(j, to=member(20)))
        self.record.assert_not_called()

    async def test_private_apps_confirmation_already_acknowledged(self):
        i = interaction()
        target = member(20, guild=i.guild)
        i.guild.get_member.return_value = target
        await i.response.defer(ephemeral=True, thinking=True)
        self.assertTrue(await self.cog.do_drink(i, to=target))
        i.response.defer.assert_awaited_once()
        i.channel.send.assert_awaited_once()
        self.assertEqual(i.channel.send.await_args.kwargs["allowed_mentions"].users, [target])

    async def test_gift_uses_gift_cooldown_and_only_mentions_recipient(self):
        i = interaction()
        target = member(20, guild=i.guild)
        i.guild.get_member.return_value = target
        self.assertTrue(await self.cog.do_drink(i, target))
        self.touch_gift.assert_called_once()
        self.touch.assert_not_called()
        payload = i.channel.send.await_args.kwargs
        self.assertEqual(payload["content"], "<@20>")
        self.assertEqual(payload["allowed_mentions"].users, [target])
        self.assertFalse(payload["allowed_mentions"].everyone)
        self.assertFalse(payload["allowed_mentions"].roles)
        self.assertFalse(payload["allowed_mentions"].replied_user)
        self.assertFalse(payload["silent"])
        i.channel.send.assert_awaited_once()

    def enable_theme_award(self):
        def recorded(**kwargs):
            kwargs["progress"].update(
                is_new=True,
                unlocked=[],
                total=1,
                theme_awards=[
                    {"award_id": "theme:v1:classics:1", "label": "經典巡禮 · 入門完成"}
                ],
            )
            return True

        self.record.side_effect = recorded

    async def test_theme_awards_are_private_and_acknowledged_after_delivery(self):
        self.enable_theme_award()
        i = interaction()
        with patch("features.theme_collections.acknowledge") as ack:
            self.assertTrue(await self.cog.do_drink(i))
            ack.assert_called_once_with(i.guild_id, i.user.id, ["theme:v1:classics:1"])
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn("經典巡禮", i.followup.send.await_args.args[0])
        public = i.channel.send.await_args.kwargs["embed"]
        self.assertNotIn("經典巡禮", str(public.to_dict()))

    async def test_theme_notice_failure_keeps_pending_and_successful_drink(self):
        self.enable_theme_award()
        i = interaction()
        i.followup.send.side_effect = discord.HTTPException(
            MagicMock(status=503, reason="Unavailable"), "fail"
        )
        with (
            patch("features.theme_collections.acknowledge") as ack,
            self.assertLogs("con9sole-bartender.drink", level="ERROR"),
        ):
            self.assertTrue(await self.cog.do_drink(i))
            ack.assert_not_called()
        self.record.assert_called_once()
        self.touch.assert_called_once()

    async def test_gift_does_not_deliver_recipient_private_awards_to_giver(self):
        self.enable_theme_award()
        i = interaction()
        target = member(20, guild=i.guild)
        i.guild.get_member.return_value = target
        with patch("features.theme_collections.acknowledge") as ack:
            self.assertTrue(await self.cog.do_drink(i, target))
            ack.assert_not_called()
        i.followup.send.assert_not_awaited()

    async def test_concurrent_clicks_only_deliver_once(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause(**kwargs):
            entered.set()
            await release.wait()
            return first.public_message

        first = interaction()
        first.channel.send.side_effect = pause
        task = asyncio.create_task(self.cog.do_drink(first))
        await entered.wait()
        second = interaction()
        self.assertFalse(await self.cog.do_drink(second))
        release.set()
        self.assertTrue(await task)
        self.record.assert_called_once()

    async def test_cancelled_delivery_releases_guard_without_committing(self):
        i = interaction()
        i.channel.send.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.cog.do_drink(i)
        self.touch.assert_not_called()
        self.assertTrue(await self.cog.do_drink(interaction()))


    async def test_self_drink_is_silent_and_retains_result_buttons(self):
        from features.drink_views import DrinkResultView
        for use_self in (False, True):
            with self.subTest(explicit_self=use_self):
                self.when += timedelta(days=1)
                i = interaction()
                await Drink.drink.callback(self.cog, i, i.user if use_self else None)
                payload = i.channel.send.await_args.kwargs
                self.assertTrue(payload["silent"])
                self.assertIsNone(payload["content"])
                self.assertEqual(payload["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
                self.assertIsInstance(payload["view"], DrinkResultView)
                i.channel.send.assert_awaited_once()
                i.edit_original_response.assert_awaited_once()
                self.assertIn("結果已送出", i.edit_original_response.await_args.kwargs["content"])
                i.followup.send.assert_not_awaited()

    async def test_private_receipt_failure_never_resends_or_loses_progress(self):
        i = interaction()
        i.edit_original_response.side_effect = discord.HTTPException(
            MagicMock(status=503, reason="Unavailable"), "failed"
        )
        self.assertTrue(await self.cog.do_drink(i))
        i.channel.send.assert_awaited_once()
        self.touch.assert_called_once()
        self.record.assert_called_once()
        self.assertIn("結果已送出", i.edit_original_response.await_args.kwargs["content"])
        i.public_message.edit.assert_awaited_once()

    async def test_private_receipt_timeout_happens_after_record_and_xp(self):
        i = interaction()
        async def receipt(**kwargs):
            self.record.assert_called_once()
            credit.assert_awaited_once()
            raise TimeoutError("private receipt response lost")
        i.edit_original_response.side_effect = receipt
        with patch("cogs.drink.credit_success", new=AsyncMock(return_value="XP +1")) as credit:
            self.assertTrue(await self.cog.do_drink(i))
        i.channel.send.assert_awaited_once()
        self.touch.assert_called_once()
        self.cog._complete_daily_bar.assert_awaited_once()

    async def test_thread_without_member_send_permission_cannot_publish(self):
        i = interaction(channel=MagicMock(spec=discord.Thread))
        i.permissions.send_messages_in_threads = False
        self.assertFalse(await self.cog.do_drink(i))
        i.channel.send.assert_not_awaited()

    async def test_public_leaderboard_is_silent_with_navigation(self):
        i = interaction()
        with patch("cogs.drink.run_stats", new=AsyncMock(return_value=discord.Embed(title="榜"))):
            await Drink.drink_leaderboard.callback(self.cog, i)
        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        i.channel.send.assert_awaited_once()
        payload = i.channel.send.await_args.kwargs
        self.assertTrue(payload["silent"])
        self.assertEqual(payload["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        self.assertTrue(payload["view"].children)
        i.edit_original_response.assert_awaited_once()
        i.followup.send.assert_not_awaited()

    async def test_public_leaderboard_respects_member_permissions(self):
        i = interaction(can_send=False)
        await Drink.drink_leaderboard.callback(self.cog, i)
        i.channel.send.assert_not_awaited()


    async def run_public_entry(self, route, i):
        if route == "drink":
            await Drink.drink.callback(self.cog, i)
        elif route == "cheers":
            cog = Cheers(MagicMock())
            cog._record_usage = AsyncMock()
            cog._complete_daily_bar = AsyncMock()
            await Cheers.cheers.callback(cog, i)
        elif route == "leaderboard":
            with patch("cogs.drink.run_stats", new=AsyncMock(return_value=discord.Embed(title="榜"))):
                await Drink.drink_leaderboard.callback(self.cog, i)
        else:
            from cogs.confession import Confession, ConfessionModal
            cog = Confession(MagicMock())
            cog._target_channel = AsyncMock(return_value=i.channel)
            modal = ConfessionModal(cog)
            modal.confession._value = "synthetic anonymous text"
            await modal.on_submit(i)

    async def test_public_callbacks_check_each_bot_permission_normal_and_thread(self):
        for route in ("drink", "cheers", "leaderboard", "confession"):
            for threaded in (False, True):
                send_flag = "send_messages_in_threads" if threaded else "send_messages"
                for missing in ("view_channel", send_flag, "embed_links"):
                    with self.subTest(route=route, threaded=threaded, missing=missing):
                        i = interaction(channel=MagicMock(spec=discord.Thread) if threaded else None)
                        setattr(i.app_permissions, missing, False)
                        with (
                            patch("cogs.cheers.get_cheers_retry_after", return_value=0),
                            patch("cogs.confession.get_retry_after", return_value=0),
                            patch("cogs.cheers.touch_cheers_cooldown") as cheer_touch,
                            patch("cogs.confession.touch_cooldown") as confession_touch,
                            patch("cogs.drink.credit_success", new=AsyncMock()) as drink_credit,
                            patch("cogs.cheers.credit_success", new=AsyncMock()) as cheer_credit,
                        ):
                            await self.run_public_entry(route, i)
                        i.channel.send.assert_not_awaited()
                        response = i.followup.send.await_args if route == "confession" else i.response.send_message.await_args
                        self.assertTrue(response.kwargs["ephemeral"])
                        self.assertIn("助手未有", response.kwargs["content"])
                        expected = {"view_channel": "檢視頻道", "send_messages": "傳送訊息", "send_messages_in_threads": "在討論串傳送訊息", "embed_links": "嵌入連結"}[missing]
                        self.assertIn(expected, response.kwargs["content"])
                        self.record.assert_not_called()
                        self.touch.assert_not_called()
                        cheer_touch.assert_not_called()
                        confession_touch.assert_not_called()
                        drink_credit.assert_not_awaited()
                        cheer_credit.assert_not_awaited()

    async def test_public_callbacks_distinguish_forbidden_from_uncertain_transport(self):
        from contextlib import nullcontext
        for route in ("drink", "cheers", "leaderboard", "confession"):
            for threaded in (False, True):
                for failure in (TimeoutError("lost response"), OSError("connection lost"), aiohttp.ClientConnectionError("lost connection"), aiohttp.ClientPayloadError("truncated response"), discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "missing permissions")):
                    with self.subTest(route=route, threaded=threaded, failure=type(failure).__name__):
                        i = interaction(channel=MagicMock(spec=discord.Thread) if threaded else None)
                        i.channel.send.side_effect = failure
                        with (
                            patch("cogs.cheers.get_cheers_retry_after", return_value=0),
                            patch("cogs.confession.get_retry_after", return_value=0),
                            patch("cogs.cheers.touch_cheers_cooldown") as cheer_touch,
                            patch("cogs.confession.touch_cooldown") as confession_touch,
                            patch("cogs.drink.credit_success", new=AsyncMock()) as drink_credit,
                            patch("cogs.cheers.credit_success", new=AsyncMock()) as cheer_credit,
                            self.assertLogs("con9sole-bartender." + route, level="ERROR") if route in ("drink", "cheers") else nullcontext(),
                        ):
                            await self.run_public_entry(route, i)
                        i.channel.send.assert_awaited_once()
                        i.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
                        feedback = i.edit_original_response.await_args.kwargs["content"]
                        if isinstance(failure, discord.Forbidden):
                            self.assertIn("權限不足", feedback)
                            self.assertNotIn("可能已送出", feedback)
                        else:
                            self.assertIn("訊息可能已送出", feedback)
                            self.assertIn("請先查看頻道", feedback)
                            self.assertIn("避免重複", feedback)
                        self.assertEqual(i.edit_original_response.await_args.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
                        self.record.assert_not_called()
                        self.touch.assert_not_called()
                        self.history.assert_not_called()
                        cheer_touch.assert_not_called()
                        confession_touch.assert_not_called()
                        drink_credit.assert_not_awaited()
                        cheer_credit.assert_not_awaited()
                        self.assertEqual(list(self.cog.user_recent_draws[i.user.id]), [])

    async def test_member_permission_denial_still_precedes_bot_send_for_all_entries(self):
        for route in ("drink", "cheers", "leaderboard", "confession"):
            with self.subTest(route=route):
                i = interaction(can_send=False)
                await self.run_public_entry(route, i)
                i.channel.send.assert_not_awaited()
                self.assertIn("你未有", i.response.send_message.await_args.kwargs["content"])

    async def test_confession_redirect_uses_destination_bot_permissions(self):
        from cogs.confession import Confession, ConfessionModal
        i = interaction()
        destination = MagicMock(spec=discord.TextChannel)
        destination.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True, embed_links=False)
        cog = Confession(MagicMock())
        cog._target_channel = AsyncMock(return_value=destination)
        modal = ConfessionModal(cog)
        modal.confession._value = "synthetic anonymous text"
        with patch("cogs.confession.get_retry_after", return_value=0), patch("cogs.confession.touch_cooldown") as touch:
            await modal.on_submit(i)
        destination.permissions_for.assert_called_once_with(i.guild.me)
        destination.send.assert_not_awaited()
        i.channel.send.assert_not_awaited()
        self.assertIn("嵌入連結", i.followup.send.await_args.kwargs["content"])
        touch.assert_not_called()


class PickerTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_only_and_timeout_removes_controls(self):
        view = MemberPicker(owner_id=10, deliver=AsyncMock(), label="請人飲")
        self.assertFalse(await view.interaction_check(interaction(member(99))))
        view.message = MagicMock(edit=AsyncMock())
        await view.on_timeout()
        self.assertTrue(view.finished)
        self.assertIsNone(view.message.edit.await_args.kwargs["view"])

    async def test_failed_delivery_leaves_selection_available(self):
        deliver = AsyncMock(return_value=False)
        view = MemberPicker(owner_id=10, deliver=deliver, label="請人飲")
        view.selector._values = [member(20)]
        await view.select_member(interaction())
        self.assertFalse(view.finished)
        self.assertFalse(view.busy)

    async def test_successful_selection_cannot_repeat(self):
        deliver = AsyncMock(return_value=True)
        view = MemberPicker(owner_id=10, deliver=deliver, label="請人飲")
        view.selector._values = [member(20)]
        await view.select_member(interaction())
        await view.select_member(interaction())
        deliver.assert_awaited_once()
        self.assertTrue(view.finished)


class CheersTests(unittest.IsolatedAsyncioTestCase):
    async def test_slash_rejects_bot(self):
        cog = Cheers(MagicMock())
        i = interaction()
        await Cheers.cheers.callback(cog, i, member(20, bot=True))
        i.edit_original_response.assert_not_awaited()

    async def test_failed_send_does_not_consume_cooldown(self):
        cog = Cheers(MagicMock())
        i = interaction()
        i.channel.send.side_effect = discord.HTTPException(
            MagicMock(status=503, reason="fail"), "fail"
        )
        with (
            patch("cogs.cheers.get_cheers_retry_after", return_value=0),
            patch("cogs.cheers.touch_cheers_cooldown") as touch,
        ):
            with self.assertLogs("con9sole-bartender.cheers", level="ERROR"):
                self.assertFalse(await cog.do_cheers(i))
        touch.assert_not_called()


    async def test_cheers_self_is_silent_and_target_only_allows_recipient(self):
        cog = Cheers(MagicMock())
        cog._record_usage = AsyncMock()
        cog._complete_daily_bar = AsyncMock()
        for target_kind in ("none", "self", "other"):
            with self.subTest(target_kind=target_kind):
                i = interaction()
                target = member(20, guild=i.guild) if target_kind == "other" else i.user if target_kind == "self" else None
                i.guild.get_member.return_value = target
                with (
                    patch("cogs.cheers.get_cheers_retry_after", return_value=0),
                    patch("cogs.cheers.touch_cheers_cooldown"),
                    patch("cogs.cheers.credit_success", new=AsyncMock(return_value="XP +1")) as credit,
                ):
                    await Cheers.cheers.callback(cog, i, target)
                    credit.assert_awaited_once()
                payload = i.channel.send.await_args.kwargs
                self.assertEqual(payload["silent"], target_kind != "other")
                self.assertEqual(payload["allowed_mentions"].users, [target] if target_kind == "other" else False)
                self.assertFalse(payload["allowed_mentions"].roles)
                self.assertFalse(payload["allowed_mentions"].everyone)
                self.assertFalse(payload["allowed_mentions"].replied_user)
                self.assertEqual(payload["content"], "<@20>" if target_kind == "other" else None)
                self.assertTrue(payload["view"].children)
                i.channel.send.assert_awaited_once()
                i.public_message.edit.assert_awaited_once()
                i.edit_original_response.assert_awaited_once()
                self.assertIn("結果已送出", i.edit_original_response.await_args.kwargs["content"])


class ConfessionQuietTests(unittest.IsolatedAsyncioTestCase):
    async def test_anonymous_public_result_is_silent_confirmation_private(self):
        from cogs.confession import Confession
        cog = Confession(MagicMock())
        i = interaction()
        cog._target_channel = AsyncMock(return_value=i.channel)
        with patch("cogs.confession.get_retry_after", return_value=0), patch("cogs.confession.touch_cooldown") as touch:
            await cog.submit_confession(i, "@everyone <@20> private synthetic confession")
        i.channel.send.assert_awaited_once()
        payload = i.channel.send.await_args.kwargs
        self.assertTrue(payload["silent"])
        self.assertEqual(payload["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        self.assertNotIn(str(i.user.id), str(payload["embed"].to_dict()))
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        touch.assert_called_once_with(i.user.id)


class SocialTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_discord_sender_serializes_creation_flags_and_only_target_mentions(self):
        from types import MethodType
        from features.drink_result import send_social_result
        from features.drink_views import DrinkResultView

        for targeted in (False, True):
            with self.subTest(targeted=targeted):
                i = interaction()
                state = MagicMock()
                state.allowed_mentions = discord.AllowedMentions.all()
                state.http.send_message = AsyncMock(return_value={})
                state.create_message.return_value = i.public_message
                i.channel._state = state
                i.channel._get_channel = AsyncMock(return_value=i.channel)
                i.channel.send = MethodType(discord.abc.Messageable.send, i.channel)
                target = member(20) if targeted else None
                view = DrinkResultView()
                result = await send_social_result(
                    i, embed=discord.Embed(description="<@10> <@20> @everyone"),
                    view=view, recipient=target,
                )
                payload = state.http.send_message.await_args.kwargs["params"].payload
                flags = discord.MessageFlags._from_value(payload.get("flags", 0))
                self.assertEqual(flags.suppress_notifications, not targeted)
                self.assertFalse(flags.ephemeral)
                self.assertEqual(payload["allowed_mentions"]["parse"], [])
                self.assertEqual(payload["allowed_mentions"].get("users", []), [20] if targeted else [])
                self.assertFalse(payload["allowed_mentions"].get("replied_user", False))
                self.assertTrue(payload["components"])
                self.assertIs(result, i.public_message)
                state.store_view.assert_called_once_with(view, i.public_message.id)
                i.edit_original_response.assert_not_awaited()
