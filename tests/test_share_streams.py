import copy
import sys
import time
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, Mock, patch

import config
from core.twitch_alerts import default_state
from features import share_streams as share
from features import stream_center as center


class ShareStreamsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = default_state()
        self.state.update(enabled=True, partner_minutes=60)
        self.access = Mock(return_value=True)
        self.api = N(get=AsyncMock(), streams=AsyncMock())
        self.store = N(state=self.state, save=Mock(), commit=Mock())
        self.cog = N(api=self.api, store=self.store)
        self.guild = N(id=config.GUILD_ID, get_channel=Mock(side_effect=self.channel))
        self.member = N(id=100, bot=False, guild=self.guild, restricted=False)
        self.current = self.member
        self.guild.get_member = Mock(side_effect=lambda uid: self.current if uid == self.current.id else None)
        self.client = N(get_cog=Mock(return_value=self.cog))
        self.visible_channels = {self.state["member_channel"], self.state["partner_channel"]}
        modules = patch.dict(sys.modules, {"features.share_access": N(viewer=self.access)})
        modules.start()
        self.addCleanup(modules.stop)

    def tearDown(self):
        self.api.get.assert_not_awaited()
        self.api.streams.assert_not_awaited()
        self.store.save.assert_not_called()
        self.store.commit.assert_not_called()

    def channel(self, cid):
        return N(permissions_for=lambda user: N(view_channel=cid in self.visible_channels and not user.restricted))

    def interaction(self, member=None):
        response = N(send_message=AsyncMock(), send_modal=AsyncMock(), is_done=Mock(return_value=False))
        return N(user=member or self.member, guild=self.guild, guild_id=self.guild.id, client=self.client,
                 response=response, followup=N(send=AsyncMock()))

    def add(self, login, group="member", **kwargs):
        entry = dict(group=group, enabled=True, initialized=False, last_check=0, stream_id=None)
        entry.update(kwargs)
        self.state["entries"][login] = entry
        return entry

    def reply(self, i):
        self.assertEqual(i.response.send_message.await_count, 1)
        i.followup.send.assert_not_awaited()
        args, kwargs = i.response.send_message.await_args
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(kwargs["allowed_mentions"], center.NONE)
        return args[0] if args[0] is not None else kwargs["embed"].description, kwargs.get("view")

    async def directory(self, action):
        i = self.interaction()
        await share.open_stream(i, action)
        return self.reply(i)

    async def lookup(self, text, **kwargs):
        opened = self.interaction()
        await share.open_stream(opened, "lookup")
        opened.response.send_message.assert_not_awaited()
        opened.response.send_modal.assert_awaited_once()
        form = opened.response.send_modal.await_args.args[0]
        form.login._value = text
        submitted = self.interaction(**kwargs)
        await form.on_submit(submitted)
        return self.reply(submitted)

    async def click(self, view, label, **kwargs):
        button = next(c for c in view.children if c.label == label)
        i = self.interaction(**kwargs)
        await button.callback(i)
        return self.reply(i)

    async def test_lookup_shows_visible_legacy_offline_roster_and_current_cadence(self):
        self.add("member_offline")
        self.add("legacy_partner", "partner", show_on_card=False)
        before = copy.deepcopy(self.state)
        found, view = await self.lookup(" https://www.twitch.tv/Legacy_Partner/ ")
        self.assertEqual(found, "[legacy_partner](https://www.twitch.tv/legacy_partner) · 友台（每 60 分鐘檢查）")
        self.assertEqual([c.label for c in view.children], ["我的宣傳"])
        found, _ = await self.lookup("Member_Offline")
        self.assertEqual(found, "[member_offline](https://www.twitch.tv/member_offline) · 成員台（每 5 分鐘檢查）")
        self.assertEqual(self.state, before)
        self.assertEqual(self.access.call_count, 2)
        self.assertEqual(self.access.call_args.args[1], None)

    async def test_lookup_no_record_does_not_disclose_status_or_private_fields(self):
        self.add("disabled", enabled=False, owner_id=100)
        self.add("identity_problem", identity_issue=True, owner_id=200)
        self.add("inaccessible", "partner", owner_id=200, binding_id="private_binding")
        self.visible_channels.remove(self.state["partner_channel"])
        self.state["applications"] = {"200": {"status": "pending", "login": "waiting", "bio": "private_bio"}}
        for login in ("unknown", "disabled", "identity_problem", "inaccessible", "waiting"):
            with self.subTest(login=login):
                text, view = await self.lookup(login)
                self.assertEqual(text, "暫時查唔到可顯示嘅記錄")
                self.assertEqual([c.label for c in view.children], ["我的宣傳"])

    async def test_promotion_paused_or_unavailable_do_not_look_like_no_record(self):
        self.add("known")
        self.state["enabled"] = False
        for login in ("known", "unknown"):
            text, _ = await self.lookup(login)
            self.assertEqual(text, share.PAUSED)
        text, _ = await self.directory("members")
        self.assertEqual(text, share.PAUSED)

        self.state["enabled"] = True
        opened = self.interaction()
        await share.open_stream(opened, "lookup")
        form = opened.response.send_modal.await_args.args[0]
        form.login._value = "known"
        submitted = self.interaction()
        self.client.get_cog.return_value = None
        await form.on_submit(submitted)
        self.assertEqual(self.reply(submitted)[0], share.UNAVAILABLE)
        self.assertEqual((await self.directory("partners"))[0], share.UNAVAILABLE)

    async def test_twitch_api_failure_does_not_change_cached_lookup_or_trigger_retry(self):
        self.add("still_cached", "partner")
        self.api.get.side_effect = RuntimeError("Twitch HTTP 429")
        self.api.streams.side_effect = TimeoutError
        self.assertIn("still_cached", (await self.lookup("still_cached"))[0])
        self.assertEqual((await self.lookup("missing"))[0], share.NO_RECORD)

    async def test_lookup_treats_bad_shape_as_failure_and_rejects_unrelated_urls(self):
        self.add("bad", "partner")
        self.state["partner_minutes"] = "private_config"
        self.assertEqual((await self.lookup("bad"))[0], share.UNAVAILABLE)
        invalid, _ = await self.lookup("https://different.example/@everyone")
        self.assertIn("請輸入有效 Twitch 帳號", invalid)
        self.assertNotIn("@everyone", invalid)
        self.guild.get_channel.assert_called_once_with(self.state["partner_channel"])

    async def test_directory_routes_match_groups_live_recency_and_visibility(self):
        self.add("member")
        self.add("partner", "partner", initialized=True, last_check=time.time(), stream_id="new")
        self.add("stale", initialized=True, last_check=time.time() - 8000, stream_id="stale")
        self.add("disabled", enabled=False, initialized=True, last_check=time.time(), stream_id="disabled")
        self.add("member_hidden", message_id=7, message_channel=42)
        members, _ = await self.directory("members")
        partners, _ = await self.directory("partners")
        live, _ = await self.directory("live")
        self.assertEqual(members.splitlines(), [
            "[member](https://www.twitch.tv/member) · 成員台（每 5 分鐘檢查）",
            "[stale](https://www.twitch.tv/stale) · 成員台（每 5 分鐘檢查）",
        ])
        self.assertEqual(partners, "[partner](https://www.twitch.tv/partner) · 友台（每 60 分鐘檢查）")
        self.assertEqual(live, partners)

    async def test_lookup_honours_original_or_pending_channel_and_cached_member(self):
        original = self.state["member_channel"]
        entry = self.add("reclassified", "partner", message_id=77, message_channel=original)
        self.visible_channels.remove(original)
        self.assertEqual((await self.lookup("reclassified"))[0], share.NO_RECORD)
        entry.update(message_channel=None)
        self.assertEqual((await self.lookup("reclassified"))[0], share.NO_RECORD)
        entry.update(message_id=None, pending={"channel": original})
        self.assertEqual((await self.lookup("reclassified"))[0], share.NO_RECORD)
        entry["pending"] = None
        self.assertIn("reclassified", (await self.lookup("reclassified"))[0])
        self.current = N(id=self.member.id, bot=False, guild=self.guild, restricted=True)
        self.assertEqual((await self.lookup("reclassified"))[0], share.NO_RECORD)

    async def test_pagination_rechecks_membership_and_current_sources(self):
        for pos in range(13):
            self.add(f"member{pos:02d}")
        first, view = await self.directory("members")
        self.assertEqual(len(first.splitlines()), 12)
        second, _ = await self.click(view, "下一頁")
        self.assertIn("member12", second)
        self.visible_channels.clear()
        self.assertEqual((await self.click(view, "下一頁"))[0], share.NO_RECORD)
        self.access.return_value = False
        self.assertEqual((await self.click(view, "下一頁"))[0], share.DENIED)

    async def test_modal_and_my_promotion_are_owner_bound_and_recheck_access(self):
        self.add("visible")
        different = N(id=999, bot=False, guild=self.guild, restricted=False)
        text, _ = await self.lookup("visible", member=different)
        self.assertEqual(text, share.DENIED)
        self.access.assert_not_called()
        self.access.return_value = False
        self.assertEqual((await self.lookup("visible"))[0], share.DENIED)
        self.access.return_value = True

        _, view = await self.lookup("visible")
        self.state["applications"] = {
            "100": {"status": "pending", "login": "mine", "id": "app1"},
            "999": {"status": "pending", "login": "another_member", "id": "app2"},
        }
        self.assertEqual((await self.click(view, "我的宣傳", member=different))[0], share.DENIED)
        text, _ = await self.click(view, "我的宣傳")
        self.assertIn("https://www.twitch.tv/mine", text)
        self.assertNotIn("another_member", text)
        self.access.return_value = False
        self.assertEqual((await self.click(view, "我的宣傳"))[0], share.DENIED)

    async def test_promo_only_opens_the_existing_application(self):
        i = self.interaction()
        await share.open_stream(i, "promo")
        i.response.send_modal.assert_awaited_once()
        self.assertIsInstance(i.response.send_modal.await_args.args[0], center.Application)
        i.response.send_message.assert_not_awaited()
        self.assertNotIn("applications", self.state)
