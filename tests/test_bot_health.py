import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from pathlib import Path
from features.bot_health import database_health,storage_health,review_history
from features.community_levels import Ledger


class HealthTests(unittest.TestCase):
    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'missing'
            self.assertIn('未',database_health(path,[])['status'])
            self.assertFalse(path.exists())

    def test_health_is_read_only_and_reports_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger=Ledger(Path(folder)/'levels')
            ledger.configure(1,mode='active')
            ledger.adjust(1,10,20,5,'test',100)
            before=ledger.path.read_bytes()
            health=storage_health(ledger.path,1,Path(folder)/'missing-stats')
            self.assertEqual(health['等級帳本']['status'],'ok')
            self.assertEqual(health['等級帳本']['待同步角色'],1)
            self.assertEqual(ledger.path.read_bytes(),before)
            self.assertFalse((Path(folder)/'missing-stats').exists())


    def test_audit_is_guild_scoped_bounded_and_read_only(self):
        import json
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'stats'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE notification_reviews(id INTEGER PRIMARY KEY,guild INTEGER,audit TEXT)')
                for i in range(15):
                    db.execute('INSERT INTO notification_reviews(guild,audit) VALUES(?,?)',(1,json.dumps(dict(actor=7,stamp=i,action='retry'))))
                db.execute('INSERT INTO notification_reviews(guild,audit) VALUES(?,?)',(2,json.dumps(dict(actor=9,stamp=100,action='retry'))))
            before=path.read_bytes()
            rows=review_history(None,1,path)
            self.assertEqual(len(rows),10)
            self.assertEqual(rows[0]['stamp'],14)
            self.assertEqual({r['actor'] for r in rows},{7})
            self.assertEqual(path.read_bytes(),before)

    def test_audit_missing_files_are_not_created(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'missing'
            self.assertEqual(review_history(path,1,path),[])
            self.assertFalse(path.exists())


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_without_level_cog_still_reads_queues(self):
        from cogs.bot_health import BotHealth
        member=SimpleNamespace(id=7,bot=False)
        bot=SimpleNamespace(get_cog=lambda name:None)
        inter=SimpleNamespace(guild_id=1,user=member,message=SimpleNamespace(flags=SimpleNamespace(ephemeral=True)),
            guild=SimpleNamespace(get_member=lambda uid:member,fetch_member=AsyncMock(return_value=member),fetch_roles=AsyncMock(return_value=[])),
            response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(),followup=SimpleNamespace(send=AsyncMock()))
        with patch('config.GUILD_ID',1), patch('cogs.bot_health.can_use_staff_tool',return_value=True), patch('cogs.bot_health.HealthView',return_value=None), patch('cogs.bot_health.storage_health',return_value={'社群紀錄':{'待發通知':3}}) as read:
            await BotHealth(bot).menu_entry(inter,refresh=True)
        read.assert_called_once()
        inter.response.defer.assert_awaited_once_with(ephemeral=True,thinking=False)
        inter.edit_original_response.assert_awaited_once()
        inter.followup.send.assert_not_awaited()
        embed=inter.edit_original_response.call_args.kwargs['embed']
        fields = {field.name: field.value for field in embed.fields}
        self.assertNotIn('活動提醒', fields)
        self.assertEqual(fields['玩家約局'], '未載入')
        self.assertTrue(any(f.name=='社群紀錄' and '3' in f.value for f in embed.fields))

    def panel(self, *, admin=True, private=True):
        from cogs.bot_health import BotHealth, HealthView

        user = SimpleNamespace(id=7, bot=False, admin=admin)
        bot = SimpleNamespace(get_cog=lambda key: cogs.get(key))
        cogs = {"BotHealth": BotHealth(bot)}
        inter = SimpleNamespace(
            client=bot, user=user, guild_id=1, guild=SimpleNamespace(id=1),
            message=SimpleNamespace(flags=SimpleNamespace(ephemeral=private)),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())
        self.enterContext(patch("config.GUILD_ID", 1))
        self.enterContext(patch("cogs.bot_health.is_server_admin", lambda m: m is not None and m.admin))
        self.enterContext(patch("cogs.bot_health.can_use_staff_tool", lambda m, tool: m is not None))
        self.enterContext(patch("cogs.bot_health.storage_health", return_value={}))
        return HealthView(user), inter, cogs

    async def click(self, view, inter, label):
        button = next(item for item in view.children if item.label == label)
        inter.data = {"custom_id": button.custom_id}
        if await view.interaction_check(inter):
            await button.callback(inter)

    async def test_refresh_acknowledges_before_checks_and_limits_admin_embed(self):
        view, inter, cogs = self.panel()
        cogs["CommunityAudit"] = SimpleNamespace(
            store=SimpleNamespace(summary=lambda: ({}, None)),
            deliver=SimpleNamespace(is_running=lambda: True), last_error="錯" * 7000)
        cogs["CommunityOutcomes"] = SimpleNamespace(health_status=lambda: {"heartbeat": "心" * 4000})
        cogs["Maintenance"] = SimpleNamespace(summary=lambda guild: "維" * 2000)
        cogs["RSSDelivery"] = cogs["StreamAlerts"] = SimpleNamespace(health_snapshot=lambda: {})

        async def current(i):
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=False)
            return i.user

        with patch("cogs.bot_health.current_member", side_effect=current) as check, \
                patch("core.delivery_health.format_health", return_value="訊" * 1000), \
                patch.object(cogs["BotHealth"].resources, "sample", return_value="RAM 可用：5% ⚠️") as sample:
            await self.click(view, inter, "重新整理")
        self.assertEqual(check.await_count, 2)
        sample.assert_called_once()
        inter.followup.send.assert_not_awaited()
        embed = inter.edit_original_response.await_args.kwargs["embed"]
        self.assertIn("RAM 可用", str(embed.to_dict()))
        self.assertNotIn("錯" * 10, str(embed.to_dict()))
        self.assertLessEqual(len(embed), 6000)
        self.assertLessEqual(len(embed.fields), 25)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))

    async def test_public_panel_uses_private_reply_and_helper_never_samples(self):
        view, inter, cogs = self.panel(admin=False, private=False)
        with patch("cogs.bot_health.current_member", return_value=inter.user), \
                patch.object(cogs["BotHealth"].resources, "sample") as sample:
            await self.click(view, inter, "重新整理")
        sample.assert_not_called()
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        inter.edit_original_response.assert_not_awaited()
        result = inter.followup.send.await_args.kwargs
        self.assertTrue(result["ephemeral"])
        self.assertNotIn("系統資源", str(result["embed"].to_dict()))

    async def test_refresh_admin_demotion_withholds_results(self):
        view, inter, cogs = self.panel()
        with patch("cogs.bot_health.current_member", side_effect=[inter.user, SimpleNamespace(admin=False)]), \
                patch.object(cogs["BotHealth"].resources, "sample", return_value="private"):
            await self.click(view, inter, "重新整理")
        self.assertIsNone(inter.edit_original_response.await_args.kwargs["embed"])
        inter.followup.send.assert_not_awaited()

    async def test_audit_acknowledges_before_checks_and_withholds_after_revocation(self):
        view, inter, _ = self.panel()
        for revoked in (False, True):
            inter.response.defer.reset_mock()
            inter.followup.send.reset_mock()
            members = iter([inter.user, None if revoked else inter.user])

            async def current(i):
                i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                return next(members)

            with patch("cogs.bot_health.current_member", side_effect=current) as check, \
                    patch("features.bot_health.review_history", return_value=[]) as read:
                await self.click(view, inter, "通知操作紀錄")
            read.assert_called_once()
            self.assertEqual(check.await_count, 2)
            inter.edit_original_response.assert_not_awaited()
            result = inter.followup.send.await_args.kwargs
            self.assertTrue(result["ephemeral"])
            self.assertEqual("embed" in result, not revoked)

    async def test_other_owner_wrong_guild_and_revoked_admin_cannot_read_audit(self):
        view, inter, _ = self.panel()
        with patch("cogs.bot_health.current_member", return_value=None) as check, \
                patch("features.bot_health.review_history") as read:
            for inter.user.id, inter.guild_id in ((8, 1), (7, 2)):
                await self.click(view, inter, "通知操作紀錄")
            check.assert_not_awaited()
            inter.user.id, inter.guild_id = 7, 1
            await self.click(view, inter, "通知操作紀錄")
            check.assert_awaited_once()
            read.assert_not_called()
            self.assertTrue(inter.followup.send.await_args.kwargs["ephemeral"])
