"""Exercise the actual slash command, discord.py payload and persistent component router."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs.community_directory import CommunityDirectory
from cogs.share import Share
from core.audit_monitor import ALERT_CHANNEL
from scripts.backup_runtime import backup
from features.share_access import CHATS, DENIED, viewer
from features.share_cards import Card, EXPIRED, Receipts
from features.stream_center import CenterButton, CenterPanel
from test_community_scope import FC, GID, SHARED, GAME_CHATS


def button(view, label):
    return next(item for item in view.children if getattr(item, "label", None) == label)


class ShareTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.client = discord.Client(intents=discord.Intents.none())
        state = self.state = self.client._connection
        state.user = N(id=900)
        perms = discord.Permissions(view_channel=True, send_messages=True, read_message_history=True,
                                    embed_links=True, use_application_commands=True)
        self.guild = discord.Guild(state=state, data={
            "id": str(GID), "name": "offline", "owner_id": "999",
            "roles": [{"id": str(GID), "name": "@everyone", "permissions": str(perms.value)},
                      {"id": str(config.VERIFIED_ROLE_ID), "name": "member", "permissions": "0"},
                      {"id": str(config.HELPER_ROLE_IDS[0]), "name": "staff", "permissions": "0"},
                      {"id": "77", "name": "helpers", "permissions": "0"}],
        })
        self.member(900, [], bot=True)
        self.helper = self.member(1, config.HELPER_ROLE_IDS)
        self.a = self.member(2)
        self.b = self.member(3)
        self.member(4, config.HELPER_ROLE_IDS)
        for cid in (FC, CHATS["tft"]):
            parent, slug, title = GAME_CHATS[cid]
            self.channel(parent, title)
            self.channel(cid, slug + "-聊天組隊", parent)
        self.channel(20, "俱樂部服務")
        self.channel(SHARED, "每日簽到", 20)
        self.channel(config.PUBLIC_CHAT_CHANNEL_ID, "公海吹水", 20)
        self.routes = {str(GAME_CHATS[FC][0]): FC}
        self.cogs = {"SquadCards": N(state={"settings": {"routes": self.routes}}),
                     "StreamAlerts": N(store=N(state={"enabled": True, "entries": {}}))}
        self.client.get_cog = self.cogs.get
        self.client.fetch_guild = AsyncMock(return_value=self.guild)
        directory = self.cogs["CommunityDirectory"] = CommunityDirectory(self.client)
        directory.directory = N(cards=Mock(return_value=[
            dict(key="fc1", name="Private Club", game="FC27", pic_id=123456, status="open"),
            dict(key="other", name="Different Game", game="TFT", pic_id=333, status="open")]),
                                details=N(read=Mock(return_value={})))
        self.message = N(id=800, channel=self.guild.get_channel(FC), author=state.user, webhook_id=None,
                         flags=discord.MessageFlags(), edit=AsyncMock())
        self.send = self.enterContext(patch.object(discord.http.HTTPClient, "send_message", new_callable=AsyncMock))
        self.enterContext(patch.object(type(state), "create_message", return_value=self.message))
        self.fetch = self.enterContext(patch.object(discord.Guild, "fetch_member", new_callable=AsyncMock))
        self.fetch.side_effect = self.guild.get_member
        self.enterContext(patch.object(discord.Guild, "fetch_roles", AsyncMock(return_value=self.guild.roles)))
        self.enterContext(patch.object(discord.Guild, "fetch_channel", AsyncMock(side_effect=self.guild.get_channel)))
        self.fetch_message = self.enterContext(patch.object(discord.TextChannel, "fetch_message",
                                                            AsyncMock(return_value=self.message)))
        await self.load_share()

    async def load_share(self):
        if "Share" in self.cogs:
            self.cog.cog_unload()
        self.cog = self.cogs["Share"] = Share(self.client)
        self.cog.receipts = Receipts(Path(self.folder) / "share.sqlite3")
        await self.cog.cog_load()
        self.assertTrue(self.cog.router.is_persistent())

    def member(self, uid, roles=None, *, bot=False):
        member = discord.Member(state=self.state, guild=self.guild, data={
            "user": {"id": str(uid), "username": "player", "discriminator": "0", "avatar": None, "bot": bot},
            "roles": [config.VERIFIED_ROLE_ID] if roles is None else roles, "joined_at": None, "flags": 0})
        self.guild._add_member(member)
        return member

    def channel(self, cid, name, parent=None, overwrites=()):
        cls = discord.TextChannel if parent else discord.CategoryChannel
        channel = cls(state=self.state, guild=self.guild, data={
            "id": str(cid), "type": 0 if parent else 4, "name": name, "position": 0,
            "parent_id": parent, "permission_overwrites": list(overwrites)})
        self.guild._add_channel(channel)

    def event(self, uid=1, cid=FC, *, public=False):
        actor = self.guild.get_member(uid)
        channel = self.guild.get_channel(cid)
        response = N(send_message=AsyncMock(), edit_message=AsyncMock(), send_modal=AsyncMock(),
                     defer=AsyncMock(), is_done=Mock(return_value=False))
        response.defer.side_effect = lambda **kw: setattr(response.is_done, "return_value", True)
        return N(guild=self.guild, guild_id=GID, channel=channel, channel_id=cid, id=700,
                 client=self.client, user=actor, permissions=channel.permissions_for(actor),
                 message=self.message if public else N(flags=discord.MessageFlags(ephemeral=True)),
                 data={}, response=response, edit_original_response=AsyncMock(), followup=N(send=AsyncMock()))

    async def slash(self, i, **opts):
        await self.cog.share.callback(self.cog, i, **opts)
        args = i.response.send_message.await_args
        self.assertTrue(args.kwargs["ephemeral"])
        return args.kwargs.get("view")

    async def publish(self, **opts):
        view = await self.slash(self.event(), **opts)
        i, duplicate = self.event(), self.event()
        confirm = button(view, "確認靜音分享")
        await asyncio.gather(confirm.callback(i), confirm.callback(duplicate))
        self.send.assert_awaited_once()
        duplicate.response.send_message.assert_awaited_once()
        self.assertTrue(duplicate.response.send_message.await_args.kwargs["ephemeral"])
        return i.edit_original_response.await_args.kwargs["view"]

    async def click(self, i, action):
        store = self.state._view_store
        store.dispatch_view(2, "share:v1:" + action, i)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def test_private_language_does_not_change_public_card(self):
        embeds = []
        for language, word in (("neutral", "不會"), ("tw", "不會"), ("hk", "唔會")):
            with patch("features.plan_browse_ui.language", return_value=language):
                i = self.event()
                view = await self.slash(i)
                call = i.response.send_message.await_args
                self.assertIn(word, call.args[0])
                embeds.append(call.kwargs["embed"].to_dict())
                await button(view, "取消").callback(self.event())
        self.assertEqual(embeds[0], embeds[1])
        self.assertEqual(embeds[0], embeds[2])
        self.assertIn("只有你能看見", embeds[0]["description"])
        self.assertIn("不會自動報名", embeds[0]["footer"]["text"])
        self.send.assert_not_awaited()

    async def test_fc_payload_two_private_directories_restart_and_withdrawal(self):
        await self.publish()
        payload = self.send.await_args.kwargs["params"].payload
        self.assertEqual(payload["nonce"], "700")
        self.assertTrue(payload["enforce_nonce"])
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertTrue(payload["flags"] & (1 << 12))
        self.assertEqual([[b["label"] for b in row["components"]] for row in payload["components"]],
                         [["公會目錄", "找隊友", "開房指引"], ["組隊通知", "登記 EA ID", "攻略情報"]])
        for hidden in ("Private Club", "123456", "PIC", "收起分享", "管理"):
            self.assertNotIn(hidden, str(payload))
        await self.load_share()
        panels = []
        for uid in (2, 3):
            i = self.event(uid, public=True)
            await self.click(i, "clubs")
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            result = i.followup.send.await_args.kwargs
            self.assertTrue(result["ephemeral"])
            self.assertEqual(result["view"].owner_id, uid)
            self.assertIn("Private Club", str(result["embed"].to_dict()))
            self.assertNotIn("Different Game", str(result["embed"].to_dict()))
            panels.append(result["view"])
        self.assertIsNot(*panels)
        self.assertFalse(await panels[0].interaction_check(self.event(3)))
        self.message.edit.assert_not_awaited()
        link = f"https://discord.com/channels/{GID}/{FC}/800"
        await self.cog.share.callback(self.cog, self.event(4), withdraw=link)
        self.message.edit.assert_not_awaited()
        await self.cog.share.callback(self.cog, self.event(), withdraw=link)
        self.message.edit.assert_awaited_once()
        self.assertIsNone(self.message.edit.await_args.kwargs["view"])
        stale = self.event(2, public=True)
        await self.click(stale, "clubs")
        self.assertEqual(stale.response.send_message.await_args.args[0], EXPIRED)
        stale.followup.send.assert_not_awaited()

    async def test_cancel_wrong_owner_source_and_revoked_publisher(self):
        view = await self.slash(self.event(), kind="clubs")
        confirm = button(view, "確認靜音分享")
        for event in (self.event(4), self.event(cid=SHARED), self.event(public=True)):
            await confirm.callback(event)
            event.response.send_message.assert_awaited_once()
        await button(view, "取消").callback(self.event())
        await confirm.callback(self.event())
        view = await self.slash(self.event())
        self.fetch.side_effect = lambda uid: self.a
        await button(view, "確認靜音分享").callback(self.event())
        view = await self.slash(self.event())
        stale = self.event()
        self.member(1)
        await button(view, "確認靜音分享").callback(stale)
        self.send.assert_not_awaited()

    async def test_context_and_scope_fail_closed(self):
        self.assertIsNone(await self.slash(self.event(), game="tft"))
        self.member(9, [77])
        self.assertIsNone(await self.slash(self.event(9)))
        self.assertIsNone(await self.slash(self.event(2)))
        self.assertIsNotNone(await self.slash(self.event(cid=SHARED), game="fc"))
        self.assertTrue(viewer(self.event(cid=config.PUBLIC_CHAT_CHANNEL_ID), "fc"))
        tft = self.event(cid=CHATS["tft"])
        view = await self.slash(tft)
        self.assertIn("TFT", tft.response.send_message.await_args.kwargs["embed"].title)
        self.assertEqual([b.label for b in view.children[:6]],
                         ["雙人搭檔", "即時看板", "官方更新", "組隊通知", "登記 Riot ID", "攻略情報"])
        self.routes.clear()
        self.assertFalse(viewer(self.event(), "fc"))
        self.assertFalse(viewer(self.event(cid=SHARED), "fc"))

    async def test_single_action_and_changed_member_or_message(self):
        controls = await self.publish(kind="clubs")
        i = self.event(2, public=True)
        await self.click(i, "notify")
        self.assertEqual(i.response.send_message.await_args.args[0], EXPIRED)
        self.member(2, [])
        for uid in (2, 3):
            event = self.event(uid, public=True)
            if uid == 3:
                self.message.webhook_id = 13
            await self.click(event, "clubs")
            self.assertEqual(event.response.send_message.await_args.args[0], DENIED)
        await button(controls, "收起分享").callback(self.event())
        self.message.edit.assert_not_awaited()
        self.message.webhook_id = None
        self.member(1)
        await button(controls, "收起分享").callback(self.event())
        self.message.edit.assert_not_awaited()

    async def test_private_stream_entry_public_lookup_and_interrupted_withdrawal(self):
        self.assertNotIn("分享到頻道", [b.label for b in CenterPanel().children])
        i = self.event()
        with patch("features.stream_center.banner_file", return_value=None):
            await CenterButton().callback(i)
        share = button(i.response.send_message.await_args.kwargs["view"], "分享到頻道")
        preview = self.event()
        await share.callback(preview)
        view = preview.response.send_message.await_args.kwargs["view"]
        await button(view, "確認靜音分享").callback(self.event())
        lookup = self.event(2, public=True)
        await self.click(lookup, "lookup")
        lookup.response.send_modal.assert_awaited_once()
        self.assertEqual(lookup.response.send_modal.await_args.args[0].owner, 2)
        self.message.edit.side_effect = OSError()
        await self.cog.withdraw(self.event(), 800)
        self.assertIsNone(self.cog.receipts.find(800, FC))
        self.message.edit.side_effect = None
        await self.cog.withdraw(self.event(), 800)
        self.assertEqual(self.message.edit.await_count, 2)

    async def test_private_fc_button_preview_and_restored_receipt(self):
        panel = self.event()
        await self.cogs["CommunityDirectory"].render_directory(panel)
        tap = button(panel.followup.send.await_args.kwargs["view"], "分享到頻道")
        i = self.event()
        await tap.callback(i)
        preview = i.response.send_message.await_args.kwargs
        self.assertTrue(preview["ephemeral"])
        self.assertEqual(preview["embed"].title, "FC · 公會目錄")
        self.assertNotIn("Private Club", str(preview["embed"].to_dict()))
        await button(preview["view"], "確認靜音分享").callback(self.event())
        folder, manifest = backup(self.folder, "a" * 40, environ={})
        self.assertTrue(manifest["ready"])
        copy = Receipts(folder / "stores" / self.cog.receipts.path.name)
        self.assertEqual(copy.find(800, FC, owner=1), Card("fc", "clubs"))
        self.assertIsNone(copy.find(800, SHARED, owner=1))
        self.assertIsNone(copy.find(800, FC, owner=4))

    async def test_maintenance_only_when_private_and_admin(self):
        self.member(999, [])
        self.channel(ALERT_CHANNEL, "private", 20)
        self.assertIsNone(await self.slash(self.event(cid=ALERT_CHANNEL), kind="clubs"))
        view = await self.slash(self.event(999, ALERT_CHANNEL), kind="clubs")
        await button(view, "確認靜音分享").callback(self.event(999, ALERT_CHANNEL))
        self.send.assert_not_awaited()
        view_bit = str(discord.Permissions(view_channel=True).value)
        self.channel(ALERT_CHANNEL, "private", 20, [
            {"type": 0, "id": str(GID), "deny": view_bit, "allow": "0"},
            {"type": 1, "id": "900", "deny": "0", "allow": view_bit}])
        self.message.channel = self.guild.get_channel(ALERT_CHANNEL)
        i = self.event(999, ALERT_CHANNEL)
        view = await self.slash(i, kind="clubs")
        await button(view, "確認靜音分享").callback(self.event(999, ALERT_CHANNEL))
        self.send.assert_awaited_once()
        self.assertEqual(self.cog.receipts.find(800, ALERT_CHANNEL), Card("fc", "clubs"))

    def stale_role(self, uid, cid, permission):
        # Gateway and click still have the grant, REST membership has already lost it.
        fresh = self.guild.get_member(uid)
        self.member(uid, [*fresh._roles, 77])
        bit = str(discord.Permissions(**{permission: True}).value)
        previous = self.guild.get_channel(cid)
        self.channel(cid, previous.name, previous.category_id, [
            {"type": 0, "id": str(GID), "deny": bit, "allow": "0"},
            {"type": 0, "id": "77", "deny": "0", "allow": bit}])
        self.fetch.side_effect = lambda requested: fresh if requested == uid else self.guild.get_member(requested)
        self.assertTrue(viewer(self.event(uid, SHARED), "fc"))
        self.assertFalse(getattr(self.guild.get_channel(cid).permissions_for(fresh), permission))

    async def test_no_share_if_helper_lost_access_to_target_between_preview_and_send(self):
        view = await self.slash(self.event(cid=SHARED), game="fc")
        self.stale_role(1, FC, "view_channel")
        await button(view, "確認靜音分享").callback(self.event(cid=SHARED))
        self.send.assert_not_awaited()

    async def test_latest_destination_overwrite_overrides_cached_allow(self):
        view = await self.slash(self.event(cid=SHARED), game="fc")
        old = self.guild.get_channel(FC)
        deny = str(discord.Permissions(read_message_history=True).value)
        self.channel(FC, old.name, old.category_id, [
            {"type": 1, "id": "1", "deny": deny, "allow": "0"}])
        updated = self.guild.get_channel(FC)
        self.guild._add_channel(old)
        with patch.object(discord.Guild, "fetch_channel", AsyncMock(
                side_effect=lambda cid: updated if cid == FC else self.guild.get_channel(cid))):
            await button(view, "確認靜音分享").callback(self.event(cid=SHARED))
        self.send.assert_not_awaited()

    async def test_no_club_data_after_losing_history_in_either_channel(self):
        self.message.channel = self.guild.get_channel(SHARED)
        view = await self.slash(self.event(cid=SHARED), kind="clubs")
        await button(view, "確認靜音分享").callback(self.event(cid=SHARED))
        self.send.assert_awaited_once()
        for uid, cid in [(2, FC), (3, SHARED)]:
            self.stale_role(uid, cid, "read_message_history")
            event = self.event(uid, SHARED, public=True)
            await self.click(event, "clubs")
            self.assertTrue(event.followup.send.await_args.kwargs["ephemeral"])
            self.assertNotIn("embed", event.followup.send.await_args.kwargs)
            self.cogs["CommunityDirectory"].directory.cards.assert_not_called()
            if cid == FC:
                self.channel(FC, "fc-聊天組隊", GAME_CHATS[FC][0])

    async def test_unknown_send_never_replayed(self):
        view = await self.slash(self.event(), kind="clubs")
        confirm = button(view, "確認靜音分享")
        self.send.side_effect = TimeoutError()
        await confirm.callback(self.event())
        await confirm.callback(self.event())
        self.send.assert_awaited_once()
        self.assertIsNone(self.cog.receipts.find(800, FC))

    def test_all_cards_fit_and_only_offer_registered_actions(self):
        ids = {b.custom_id for b in self.cog.router.children}
        for game in CHATS:
            actions = Card(game, "tools").actions()
            self.assertTrue(1 <= len(actions) <= 6)
            for key, label in actions:
                self.assertIn("share:v1:" + key, ids)
                self.assertEqual(Card(game, key).actions(), ((key, label),))
