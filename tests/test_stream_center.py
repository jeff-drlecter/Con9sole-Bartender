import copy
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from core.twitch_alerts import AlertStore
from features import stream_center as ui
from features.menu_views import SectionMenuView
from cogs.stream_alerts import StreamAdmin, StreamAlerts


def button(view, label):
    return next(x for x in view.children if getattr(x, "label", None) == label)


def result(i):
    return (i.followup.send if i.followup.send.called else i.response.send_message).call_args


class StreamCenter(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        self.guild = N(id=config.GUILD_ID, get_member=lambda uid: self.user(uid), default_role=object(),
                       get_channel=lambda cid: N(permissions_for=lambda u: N(view_channel=True)))
        self.staff = N(guild=self.guild, send=AsyncMock(), permissions_for=lambda r: N(view_channel=False))
        self.bot = N(user=N(id=99), get_cog=lambda name: self.cog, get_channel=lambda cid: self.staff)
        self.cog = StreamAlerts(self.bot)
        self.cog.store = AlertStore(self.path)
        self.cog.store.state["enabled"] = True
        self.cog.api = N(get=AsyncMock(return_value={"data": [{"login":"apollo","display_name":"星","id":"32"}]}),
                         streams=AsyncMock(return_value={}), requests=0)
        self.cog.channel = lambda group: None
        self.fresh = patch.object(ui, "fresh_member", AsyncMock(side_effect=lambda g, uid: self.user(uid)))
        self.fresh.start()
        self.addCleanup(self.fresh.stop)

    def user(self, uid):
        user = MagicMock(spec=discord.Member)
        user.id, user.bot, user.guild = uid, False, self.guild
        user.display_name, user.joined_at = "Player", None
        user.guild_permissions = discord.Permissions(administrator=uid == 7)
        return user

    def inter(self, uid=1):
        response = N(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock())
        response.is_done = lambda: response.defer.called or response.send_message.called
        return N(guild=self.guild, guild_id=config.GUILD_ID, user=self.user(uid), client=self.bot,
                 response=response, followup=N(send=AsyncMock()), app_permissions=discord.Permissions.none())

    async def press(self, view, label, uid=1):
        i = self.inter(uid)
        await button(view, label).callback(i)
        if i.response.send_message.called or i.followup.send.called:
            self.assertTrue(result(i).kwargs["ephemeral"])
            self.assertEqual(result(i).kwargs["allowed_mentions"], ui.NONE)
        return i

    def state(self):
        return AlertStore(self.path).state

    async def preview(self):
        i = await self.press(SectionMenuView(None, "social"), "直播中心")
        panel = result(i).kwargs["view"]
        self.assertTrue(panel.is_persistent())
        i = await self.press(panel, "自薦開台")
        form = i.response.send_modal.call_args.args[0]
        form.login._value = "https://www.twitch.tv/Apollo/"
        form.language._value = "廣東話"
        form.bio._value = "@everyone"
        preview = self.inter()
        await form.on_submit(preview)
        self.assertNotIn("@everyone", result(preview).args[0])
        self.assertIn("首次批准後會加入「主播」身份組", result(preview).args[0])
        self.assertIn("家用夠の小明", result(preview).args[0])
        self.assertIn("成員台（每 5 分鐘檢查）", result(preview).args[0])
        self.assertIn(f"友台（每 {self.cog.store.state['partner_minutes']} 分鐘檢查）", result(preview).args[0])
        self.assertEqual(button(panel, "自薦開台").custom_id, "stream:center:apply")
        self.assertNotIn("applications", self.state())
        return result(preview).kwargs["view"]

    async def apply(self):
        v = await self.preview()
        await self.press(v, "確認申請", 4)
        self.assertNotIn("applications", self.state())
        await self.press(v, "確認申請")
        await self.press(v, "確認申請")
        self.staff.send.assert_awaited_once()
        self.assertTrue(self.staff.send.call_args.kwargs["silent"])
        self.assertNotIn("apollo", self.staff.send.call_args.args[0])
        self.assertEqual(self.state()["applications"]["1"]["status"], "pending")
        self.cog.store = AlertStore(self.path)
        self.assertEqual(self.cog.store.state["applications"]["1"]["streamer_role_notice"], "v1")
        review = result(await self.press(StreamAdmin(self.cog), "審核申請", 7))
        self.assertIn("加入「主播」身份組", review.args[0])
        return review.kwargs["view"]

    async def test_manual_creation_uses_verified_name_and_rejects_incomplete_profiles(self):
        from cogs.stream_alerts import AddStream
        self.cog.show = AsyncMock()
        user = dict(login="apollo", id="32", display_name="家用夠の 阿晴")
        for response in ({}, {"data": None}, {"data": [dict(user, id="032")]},
                         {"data": [dict(user, display_name="")]}, {"data": [user, user]}):
            self.cog.api.get.return_value = response
            form = AddStream(self.cog)
            form.login._value = "apollo"
            await form.on_submit(self.inter(7))
            self.assertFalse(self.state()["entries"])
        self.cog.api.get.return_value = {"data": [user]}
        form = AddStream(self.cog)
        form.login._value = "apollo"
        await form.on_submit(self.inter(7))
        row = self.state()["entries"]["apollo"]
        self.assertEqual((row["group"], row["twitch_id"], row["initialized"]), ("member", "32", False))
        self.staff.send.assert_not_awaited()

    async def test_stream_rules_and_admin_panel_direct_viewers_to_twitch_for_reminders(self):
        i = await self.press(ui.CenterPanel(), "宣傳規則")
        for notice in (result(i).args[0], self.cog.embed().description):
            self.assertIn("開台提醒請在 Twitch 開啟", notice)
            self.assertIn("靜音", notice)

    @patch.object(ui, "grant_streamer_role")
    async def test_apply_review_and_initial_baseline(self, grant):
        async def after_commit(guild, uid, bot_id):
            self.assertEqual(self.state()["applications"]["1"]["status"], "approved")
            return "已加入「主播」身份組。"

        grant.side_effect = after_commit
        review = await self.apply()
        self.assertFalse(self.state()["entries"])
        await self.press(review, "確認歸屬並批准", 8)
        self.assertFalse(self.state()["entries"])
        grant.assert_not_awaited()
        approved = await self.press(review, "確認歸屬並批准", 7)
        feedback = approved.followup.send.await_args_list[0]
        self.assertIn("已加入「主播」身份組", feedback.args[0])
        self.assertTrue(feedback.kwargs["ephemeral"])
        self.assertEqual(feedback.kwargs["allowed_mentions"], ui.NONE)
        await self.press(review, "確認歸屬並批准", 7)
        grant.assert_awaited_once_with(self.guild, 1, 99)
        self.assertEqual(self.state()["entries"]["apollo"]["group"], "partner")
        self.cog.api.streams.return_value = {"apollo": {"id":"z","user_id":"32","started_at":"now"}}
        self.cog.send_live = AsyncMock()
        await self.cog.poll.coro(self.cog)
        self.cog.send_live.assert_not_awaited()
        self.assertEqual(self.state()["entries"]["apollo"]["stream_id"], "z")
        await self.cog.on_member_remove(self.user(1))
        self.assertFalse(self.state()["entries"]["apollo"]["enabled"])

    @patch.object(ui, "grant_streamer_role")
    async def test_legacy_pending_without_public_notice_survives_upgrade_without_grant(self, grant):
        ui.change(self.cog, ui.apps.submit, 1, "apollo", "星", "", "廣東話", "", "32")
        self.cog.store = AlertStore(self.path)
        review = result(await self.press(StreamAdmin(self.cog), "審核申請", 7))
        self.assertIn("不會自動加", review.args[0])
        await self.press(review.kwargs["view"], "確認歸屬並批准", 7)
        self.assertEqual(self.state()["applications"]["1"]["status"], "approved")
        grant.assert_not_awaited()

    async def test_member_approval_survives_role_failure_without_retry(self):
        self.cog.api.get.return_value["data"][0]["display_name"] = "家用夠の小明"
        review = await self.apply()
        self.guild.fetch_member = AsyncMock(side_effect=OSError("unavailable"))
        approved = await self.press(review, "確認歸屬並批准", 7)
        feedback = approved.followup.send.await_args_list[0]
        self.assertIn("已批准", feedback.args[0])
        self.assertIn("手動核對", feedback.args[0])
        self.assertTrue(feedback.kwargs["ephemeral"])
        self.assertEqual(feedback.kwargs["allowed_mentions"], ui.NONE)
        await self.press(review, "確認歸屬並批准", 7)
        self.guild.fetch_member.assert_awaited_once_with(99)
        self.staff.send.assert_awaited_once()
        self.assertEqual(self.state()["entries"]["apollo"]["group"], "member")
        self.assertEqual(self.state()["applications"]["1"]["status"], "approved")

    @patch.object(ui, "grant_streamer_role")
    async def test_failed_commit_rejection_and_stale_approval_grant_nothing(self, grant):
        review = await self.apply()
        with patch.object(self.cog.store, "commit", side_effect=OSError):
            await self.press(review, "確認歸屬並批准", 7)
        self.assertEqual(self.state()["applications"]["1"]["status"], "pending")
        await self.press(review, "拒絕", 7)
        await self.press(review, "確認歸屬並批准", 7)
        self.assertEqual(self.state()["applications"]["1"]["status"], "rejected")
        grant.assert_not_awaited()

    @patch.object(ui, "grant_streamer_role")
    async def test_revoked_admin_and_twitch_reassignment_fail_closed(self, grant):
        review = await self.apply()
        with patch.object(ui, "member", AsyncMock(return_value=self.user(6))):
            await self.press(review, "確認歸屬並批准", 7)
        self.assertFalse(self.state()["entries"])
        self.cog.api.get.return_value["data"][0]["id"] = "33"
        await self.press(review, "確認歸屬並批准", 7)
        self.assertFalse(self.state()["entries"])
        await self.press(review, "請補充資料", 7)
        grant.assert_not_awaited()
        self.assertEqual(self.state()["applications"]["1"]["status"], "changes")
        i = await self.press(ui.CenterPanel(), "我的宣傳")
        form = await self.press(result(i).kwargs["view"], "補充資料")
        self.assertEqual(form.response.send_modal.call_args.args[0].login.default, "apollo")

    async def pair(self):
        self.cog.store.add("apollo", "partner")
        admin = StreamAdmin(self.cog, "apollo")
        await self.press(admin, "配對會員", 2)
        i = await self.press(admin, "配對會員", 7)
        select = result(i).kwargs["view"].children[0]
        select._values = [self.user(1)]
        choose = self.inter(7)
        await select.callback(choose)
        view = result(choose).kwargs["view"]
        self.assertNotIn("owner_id", self.state()["entries"]["apollo"])
        await self.press(view, "確認配對", 7)
        self.assertEqual(self.state()["entries"]["apollo"]["owner_id"], 1)
        self.staff.send.assert_not_called()

    async def test_pair_and_cancel_is_private_and_owner_only(self):
        await self.pair()
        panel = ui.CenterPanel()
        other = await self.press(panel, "我的宣傳", 2)
        self.assertNotIn("apollo", result(other).args[0])
        own = result(await self.press(panel, "我的宣傳")).kwargs["view"]
        card = discord.Embed()
        ui.card_stream(card, self.bot, config.GUILD_ID, 1)
        self.assertFalse(card.fields)
        await self.press(own, "在會員卡公開 Twitch")
        ui.card_stream(card, self.bot, config.GUILD_ID, 1)
        self.assertIn("apollo", card.fields[0].value)
        ask = result(await self.press(own, "取消宣傳")).kwargs["view"]
        await self.press(ask, "確認取消宣傳", 2)
        self.assertIn("apollo", self.state()["entries"])
        await self.press(ask, "確認取消宣傳")
        self.assertFalse(self.state()["entries"])
        self.cog.store.add("apollo", "member")
        await self.press(ask, "確認取消宣傳")
        self.assertIn("apollo", self.state()["entries"])
        self.staff.send.assert_not_called()

    @patch.object(ui, "grant_streamer_role")
    async def test_change_reclassifies_new_account_preserving_pause_and_no_role(self, grant):
        await self.pair()
        self.cog.store.state["entries"]["apollo"]["enabled"] = False
        own = result(await self.press(ui.CenterPanel(), "我的宣傳")).kwargs["view"]
        form = (await self.press(own, "更改 Twitch ID")).response.send_modal.call_args.args[0]
        form.login._value, form.language._value = "newstream", "國語"
        self.cog.api.get.return_value = {"data":[{"login":"newstream","id":"99","display_name":"家用夠の小明"}]}
        preview = self.inter()
        await form.on_submit(preview)
        await self.press(result(preview).kwargs["view"], "確認申請")
        self.assertEqual(list(self.state()["entries"]), ["apollo"])
        i = await self.press(StreamAdmin(self.cog), "審核申請", 7)
        await self.press(result(i).kwargs["view"], "確認歸屬並更換", 7)
        grant.assert_not_awaited()
        self.assertNotIn("加入「主播」身份組", result(preview).args[0])
        self.assertNotIn("加入「主播」身份組", result(i).args[0])
        self.assertEqual(list(self.state()["entries"]), ["newstream"])
        e = self.state()["entries"]["newstream"]
        self.assertEqual(e["group"], "member")
        self.assertFalse(e["enabled"] or e["initialized"] or e["show_on_card"])

    @patch.object(ui, "grant_streamer_role", return_value="已加入")
    async def test_approval_rechecks_latest_name_and_confirms_changed_group_once(self, grant):
        self.cog.store.state["partner_minutes"] = 120
        self.cog.api.get.return_value["data"][0]["display_name"] = "家用狗の小明"
        review = await self.apply()
        self.cog.api.get.reset_mock()
        self.cog.api.get.return_value["data"][0]["display_name"] = "家用夠の小明"
        changed = result(await self.press(review, "確認歸屬並批准", 7))
        self.assertIn("將歸入成員台（每 5 分鐘檢查）", changed.args[0])
        confirm = changed.kwargs["view"]
        await self.press(confirm, "確認新分類並批准", 1)
        with patch.object(ui, "member", AsyncMock(return_value=self.user(4))):
            await self.press(confirm, "確認新分類並批准", 7)
        self.assertFalse(self.state()["entries"])
        grant.assert_not_awaited()
        await self.press(confirm, "確認新分類並批准", 7)
        await self.press(confirm, "確認新分類並批准", 7)
        self.cog.api.get.assert_awaited_once_with("users", [("login", "apollo")])
        self.assertEqual(self.state()["entries"]["apollo"]["group"], "member")
        grant.assert_awaited_once_with(self.guild, 1, 99)

    @patch.object(ui, "grant_streamer_role")
    async def test_later_failed_or_mismatched_review_invalidates_old_confirmation(self, grant):
        review = await self.apply()
        for failure in ("changed", "timeout"):
            self.cog.api.get.side_effect = None
            self.cog.api.get.return_value["data"][0].update(id="32", display_name="家用夠の小明")
            changed = result(await self.press(review, "確認歸屬並批准", 7))
            if failure == "changed":
                self.cog.api.get.return_value["data"][0]["id"] = "98"
            else:
                self.cog.api.get.side_effect = TimeoutError
            await self.press(review, "確認歸屬並批准", 7)
            await self.press(changed.kwargs["view"], "確認新分類並批准", 7)
            grant.assert_not_awaited()
            self.assertFalse(self.state()["entries"])
            self.assertEqual(self.state()["applications"]["1"]["status"], "pending")

    @patch.object(ui, "grant_streamer_role")
    async def test_changed_group_approval_expires(self, grant):
        review = await self.apply()
        self.cog.api.get.return_value["data"][0]["display_name"] = "家用夠の小明"
        changed = result(await self.press(review, "確認歸屬並批准", 7))
        with patch.object(ui, "time", N(monotonic=lambda: time.monotonic() + 61)):
            await self.press(changed.kwargs["view"], "確認新分類並批准", 7)
        grant.assert_not_awaited()
        self.assertFalse(self.state()["entries"])
        self.assertEqual(self.state()["applications"]["1"]["status"], "pending")

    @patch.object(ui, "grant_streamer_role")
    async def test_missing_or_ambiguous_profile_never_approves_or_uses_login(self, grant):
        review = await self.apply()
        user = {"login": "apollo", "id": "32"}
        for data in ([user], [dict(user, display_name="  ")], [user, dict(user, display_name="星")],
                     [dict(user, login="another", display_name="家用夠の小明")]):
            self.cog.api.get.return_value = {"data": data}
            await self.press(review, "確認歸屬並批准", 7)
            self.assertFalse(self.state()["entries"])
            self.assertEqual(self.state()["applications"]["1"]["status"], "pending")
        grant.assert_not_awaited()

    async def test_owner_recheck_changes_only_group_even_when_paused(self):
        await self.pair()
        entry = self.cog.store.state["entries"]["apollo"]
        entry.update(enabled=False, initialized=True, last_check=42, show_on_card=True,
                     card_revision=7, stream_id="live", message_id=12, message_channel=35,
                     stream={"id": "live", "user_id": "32"},
                     pending={"channel": 35, "stream": {"id": "live", "user_id": "32"}})
        before = copy.deepcopy(self.cog.store.state)
        self.cog.api.get.reset_mock()
        self.cog.api.get.return_value["data"][0]["display_name"] = "家用夠の小明"
        me = result(await self.press(ui.CenterPanel(), "我的宣傳")).kwargs["view"]
        other = result(await self.press(ui.CenterPanel(), "我的宣傳", 2)).kwargs["view"]
        self.assertNotIn("重新核對名稱", [b.label for b in other.children])
        await self.press(me, "重新核對名稱", 2)
        self.cog.api.get.assert_not_awaited()
        reply = result(await self.press(me, "重新核對名稱"))
        self.assertIn("成員台", reply.args[0])
        await self.press(me, "重新核對名稱")
        self.cog.api.get.assert_awaited_once_with("users", [("login", "apollo")])
        before["entries"]["apollo"]["group"] = "member"
        self.assertEqual(self.state(), before)
        self.staff.send.assert_not_called()

    async def test_owner_recheck_stale_binding_or_permission_fails_closed(self):
        await self.pair()
        entry = self.cog.store.state["entries"]["apollo"]
        me = result(await self.press(ui.CenterPanel(), "我的宣傳")).kwargs["view"]
        self.cog.api.get.reset_mock()
        for field, changed in (("owner_id", 2), ("binding_id", "rebound"), ("revision", "new"),
                               ("identity_issue", True), ("twitch_id", "91")):
            with patch.dict(entry, {field: changed}):
                await self.press(me, "重新核對名稱")
        self.cog.api.get.assert_not_awaited()
        profile = self.cog.api.get.return_value["data"][0]
        profile.update(id="77", display_name="家用夠の小明")
        await self.press(me, "重新核對名稱")
        self.cog.preview_times.clear()
        profile.update(id="32")
        with patch.object(ui, "fresh_member", side_effect=ui.SourceUnavailable):
            await self.press(me, "重新核對名稱")
        self.cog.preview_times.clear()

        async def rebound(*args):
            entry["binding_id"] = "rebound"
            return {"data": [profile]}

        self.cog.api.get.side_effect = rebound
        await self.press(me, "重新核對名稱")
        self.assertEqual(self.cog.store.state["entries"]["apollo"]["group"], "partner")
        self.assertEqual(self.state()["entries"]["apollo"]["group"], "partner")
        self.staff.send.assert_not_called()

    async def test_daily_batch_reclassifies_only_matching_unambiguous_profiles(self):
        await self.pair()
        self.cog.store.add("second", "member", twitch_id="52")
        profiles = [{"login": "apollo", "id": "32", "display_name": "家用夠の星"},
                    {"login": "second", "id": "52", "display_name": "家用狗の星"}]
        due, now = ["apollo", "second"], time.time()
        entries = self.cog.store.state["entries"]
        self.cog.api.get.reset_mock()

        async def poll(at):
            for entry in entries.values():
                entry["last_check"] = 0
            with patch("cogs.stream_alerts.time", N(time=lambda: at)):
                await self.cog.poll.coro(self.cog)
            self.cog.api.streams.assert_awaited_with(due)

        for batch in (profiles * 2, [profiles[0], dict(profiles[1], id="32")],
                      [dict(profile, display_name=None) for profile in profiles]):
            self.cog.api.get.return_value = {"data": batch}
            await poll(now)
            self.assertEqual([entries[k]["group"] for k in due], ["partner", "member"])
            now += 86401
        self.cog.api.get.return_value = {"data": profiles}
        await poll(now)
        self.assertEqual([entries[k]["group"] for k in due], ["member", "partner"])
        await poll(now + 10)
        self.assertEqual(self.cog.api.get.await_count, 4)
        self.cog.api.get.assert_awaited_with("users", [("login", name) for name in due])
        self.staff.send.assert_not_called()

    async def test_directory_checks_original_card_channel_after_reclassification(self):
        await self.pair()
        s = self.cog.store.state
        entry = s["entries"]["apollo"]
        entry.update(initialized=True, stream_id="live", last_check=time.time(),
                     message_id=88, message_channel=s["member_channel"])
        allowed = s["partner_channel"]
        self.guild.get_channel = lambda cid: N(permissions_for=lambda u: N(view_channel=cid == allowed))
        for label in ("正在直播", "合作友台"):
            hidden = result(await self.press(ui.CenterPanel(), label)).kwargs["embed"]
            self.assertNotIn("apollo", hidden.description)
        allowed = s["member_channel"]
        shown = result(await self.press(ui.CenterPanel(), "正在直播")).kwargs["embed"]
        self.assertIn("apollo", shown.description)
        entry["message_channel"] = None
        allowed = s["partner_channel"]
        hidden = result(await self.press(ui.CenterPanel(), "正在直播")).kwargs["embed"]
        self.assertNotIn("apollo", hidden.description)

    async def test_invalid_identity_and_api_failure(self):
        await self.pair()
        self.cog.api.get.side_effect = RuntimeError("offline")
        await self.cog.poll.coro(self.cog)
        self.assertTrue(self.state()["entries"]["apollo"]["enabled"])
        self.cog.api.get.side_effect = None
        self.cog.api.get.return_value = {"data":[]}
        e = self.cog.store.state["entries"]["apollo"]
        e.update(last_check=0, identity_check=0, observed_since=time.time()-61*86400)
        self.assertTrue(ui.inactive(e))
        await self.cog.poll.coro(self.cog)
        self.assertFalse(self.state()["entries"]["apollo"]["enabled"])
        self.staff.send.assert_awaited_once()

    async def test_wrong_guild_and_failed_save(self):
        i = self.inter()
        i.guild_id = 2
        await ui.CenterPanel().apply.callback(i)
        i.response.send_modal.assert_not_called()
        before = copy.deepcopy(self.cog.store.state)
        with patch.object(self.cog.store, "commit", side_effect=OSError):
            with self.assertRaises(OSError):
                ui.change(self.cog, lambda s: s.update(enabled=False))
        self.assertEqual(self.cog.store.state, before)

    async def test_manual_partner_departure_unlinks_and_preserves_channel(self):
        await self.pair()
        self.guild.get_member = lambda uid: None
        self.guild.fetch_member = AsyncMock(side_effect=discord.NotFound(
            N(status=404, reason="not found"), {"code":10007, "message":"unknown member"}))
        self.assertEqual(await ui.check_departures(self.cog, self.guild, ["apollo"]), ["apollo"])
        e = self.state()["entries"]["apollo"]
        self.assertTrue(e["enabled"])
        self.assertNotIn("owner_id", e)

        self.assertTrue(e["owner_departed"])
        self.cog.store.add("unlinked", "partner")
        self.cog.store.add("ordinary", "member")
        snapshot = self.state()
        admin = StreamAdmin(self.cog)
        denied = await self.press(admin, "友台待核對", 2)
        self.assertNotIn("apollo", result(denied).args[0])
        review = await self.press(admin, "友台待核對", 7)
        description = result(review).args[0]
        self.assertIn("apollo` · 啟用 · 配對會員已離群", description)
        self.assertIn("unlinked` · 啟用 · 未配對", description)
        self.assertNotIn("ordinary", description)
        with patch.object(ui, "member", AsyncMock(return_value=self.user(6))):
            retry = await self.press(result(review).kwargs["view"], "重新整理", 7)
            self.assertNotIn("apollo", result(retry).args[0])
        self.assertEqual(self.state(), snapshot)
        self.staff.send.assert_not_called()

    async def test_partner_review_is_bounded_and_lists_identity_failures(self):
        for n in range(13):
            self.cog.store.add("p" + str(n), "partner")
        self.cog.store.state["entries"]["p12"].update(identity_issue=True, enabled=False)
        review = await self.press(StreamAdmin(self.cog), "友台待核對", 7)
        self.assertNotIn("p12", result(review).args[0])
        second = await self.press(result(review).kwargs["view"], "下一頁", 7)
        self.assertIn("Twitch 帳號異常", result(second).args[0])
        self.assertIn("p12", result(second).args[0])
        self.staff.send.assert_not_called()

    async def test_public_panel_requires_staff_confirmation_and_is_once_only(self):
        i = self.inter(7)
        channel = MagicMock(spec=discord.TextChannel)
        channel.name, channel.guild, channel.send = "直播相關💬", self.guild, AsyncMock(return_value=N(id=44,jump_url="ok"))
        i.channel, i.channel_id, i.permissions = channel, 50, discord.Permissions(send_messages=True)
        await StreamAdmin(self.cog).create_center.callback(i)
        view = result(i).kwargs["view"]
        channel.send.assert_not_called()
        for _ in range(2):
            j = self.inter(7)
            j.channel, j.channel_id, j.permissions = channel, 50, i.permissions
            await button(view, "確認靜音發佈").callback(j)
        channel.send.assert_awaited_once()
        self.assertTrue(channel.send.call_args.kwargs["silent"])
        self.assertTrue(channel.send.call_args.kwargs["view"].is_persistent())
        self.assertEqual(self.state()["center_message"], 44)

    async def test_public_card_rechecks_channel_visibility(self):
        await self.pair()
        i = await self.press(ui.CenterPanel(), "合作友台")
        self.assertIn("apollo", result(i).kwargs["embed"].description)
        self.guild.get_channel = lambda cid: None
        i = await self.press(ui.CenterPanel(), "合作友台")
        self.assertNotIn("apollo", result(i).kwargs["embed"].description)

    async def test_revocation_while_reading_never_exposes_application(self):
        view = await self.preview()
        await self.press(view, "確認申請")
        with patch.object(ui, "member", AsyncMock(side_effect=[self.user(7), self.user(5)])):
            i = await self.press(StreamAdmin(self.cog), "審核申請", 7)
        self.assertNotIn("apollo", result(i).args[0])
        self.assertNotIn("view", result(i).kwargs)

    async def test_cancel_preserves_unrelated_draft_with_same_login(self):
        s = self.cog.store.state
        app = ui.apps.submit(s, 4, "apollo", "Star", "", "中文", "保留內容", "32")
        ui.apps.review(s, 4, app["id"], "changes")
        await self.pair()
        own = result(await self.press(ui.CenterPanel(), "我的宣傳")).kwargs["view"]
        ask = result(await self.press(own, "取消宣傳")).kwargs["view"]
        await self.press(ask, "確認取消宣傳")
        self.assertNotIn("apollo", self.state()["entries"])
        self.assertEqual(self.state()["applications"]["4"]["bio"], "保留內容")

    async def test_reassigned_login_between_preview_and_pair(self):
        self.cog.store.add("apollo", "partner")
        i = await self.press(StreamAdmin(self.cog, "apollo"), "配對會員", 7)
        select = result(i).kwargs["view"].children[0]
        select._values = [self.user(1)]
        choose = self.inter(7)
        await select.callback(choose)
        self.assertIn("Twitch ID 32", result(choose).args[0])
        self.cog.api.get.return_value["data"][0]["id"] = "10099"
        await self.press(result(choose).kwargs["view"], "確認配對", 7)
        self.assertNotIn("owner_id", self.state()["entries"]["apollo"])
