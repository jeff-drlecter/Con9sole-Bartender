import tempfile
import types
import unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import AsyncMock,MagicMock,patch
import discord
from features import drink_storage as storage,title_roles as store
from features.collection_milestones import select_title,collection_snapshot
from cogs.title_roles import TitleRoles,ConfirmTitle,Titles,AdminTitles,catalog


class Role:
    def __init__(self,id,position=1):
        self.id=id;self.position=position;self.permissions=discord.Permissions.none();self.colour=discord.Colour.default()
        self.hoist=False;self.mentionable=False;self.managed=False;self.members=[]
    def is_default(self):return False
    def __lt__(self,other):return self.position<other.position
    def __ge__(self,other):return self.position>=other.position


class TitleRoleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.p=patch.object(storage,'STATS_DB',Path(self.temp.name)/'stats')
        self.p.start();store.initialize()
        with storage.connect_sqlite(storage.STATS_DB) as db:
            for key,label in [('count:1','初嚐一杯'),('count:5','吧枱熟客')]:
                db.execute('INSERT INTO drink_milestones VALUES(?,?,?,?,?,?,?)',('1',10,key,label,1,None,'2026-11-08'))
        self.roles={10:Role(10,3),11:Role(11,4),90:Role(90,2)}
        self.member=types.SimpleNamespace(id=10,bot=False,joined_at=datetime(2026,1,1,tzinfo=timezone.utc),roles=[self.roles[90]],top_role=self.roles[90])
        async def add(role,**kwargs):self.member.roles.append(role)
        async def remove(role,**kwargs):self.member.roles.remove(role)
        self.member.add_roles=AsyncMock(side_effect=add);self.member.remove_roles=AsyncMock(side_effect=remove)
        self.guild=types.SimpleNamespace(id=1,owner_id=999,me=types.SimpleNamespace(guild_permissions=discord.Permissions(manage_roles=True),top_role=Role(100,100)),
            get_role=lambda rid:self.roles.get(rid),get_member=lambda uid:self.member if uid==10 else None,fetch_member=AsyncMock(return_value=self.member),chunked=True,members=[self.member])
        self.member.guild=self.guild
        self.cog=TitleRoles(MagicMock());self.cog.bot.get_cog.return_value=None
        store.bind(1,'count:1',10,20);store.bind(1,'count:5',11,20)

    def tearDown(self):self.p.stop();self.temp.cleanup()

    async def test_select_change_and_hide_preserve_game_roles(self):
        self.assertTrue(select_title(1,10,'count:1'))
        await self.cog.sync_user(self.guild,10)
        self.assertEqual({r.id for r in self.member.roles},{90,10})
        self.assertTrue(select_title(1,10,'count:5'))
        await self.cog.sync_user(self.guild,10)
        self.assertEqual({r.id for r in self.member.roles},{90,11})
        self.assertTrue(select_title(1,10,'none'))
        await self.cog.sync_user(self.guild,10)
        self.assertEqual({r.id for r in self.member.roles},{90})
        self.assertIsNone(store.queue_status(1,10))

    async def test_locked_title_never_queues_or_grants(self):
        self.assertFalse(select_title(1,10,'count:1000'))
        self.assertIsNone(store.queue_status(1,10));self.member.add_roles.assert_not_awaited()

    async def test_selection_and_job_are_atomic(self):
        select_title(1,10,'count:1')
        with patch('features.title_roles.enqueue_in',side_effect=RuntimeError('storage failure')):
            with self.assertRaises(RuntimeError):select_title(1,10,'count:5')
        self.assertEqual(store.selected(1,10),'count:1')

    async def test_stale_completion_does_not_remove_newer_job(self):
        select_title(1,10,'count:1');old=store.pending(1)[0][1]
        select_title(1,10,'count:5')
        store.finish(1,10,old)
        self.assertIsNotNone(store.queue_status(1,10))
        await self.cog.sync_user(self.guild,10)
        self.assertEqual({r.id for r in self.member.roles},{90,11})

    async def test_unsafe_or_missing_role_holds_before_removing_old_role(self):
        self.member.roles.append(self.roles[10]);select_title(1,10,'count:5')
        self.roles[11].permissions=discord.Permissions(administrator=True)
        await self.cog.sync_user(self.guild,10)
        self.member.remove_roles.assert_not_awaited();self.member.add_roles.assert_not_awaited()
        self.assertTrue(store.queue_status(1,10)[0])
        self.roles[11].permissions=discord.Permissions.none();store.enqueue(1,10)
        await self.cog.sync_user(self.guild,10)
        self.assertEqual({r.id for r in self.member.roles},{90,11})

    async def test_role_api_failure_keeps_retry_job(self):
        select_title(1,10,'count:1');self.member.add_roles.side_effect=RuntimeError('offline')
        await self.cog.sync_user(self.guild,10)
        self.assertIsNotNone(store.queue_status(1,10))

    async def test_bulk_preview_is_read_only_and_changes_digest_on_mapping(self):
        select_title(1,10,'count:1')
        before={r.id for r in self.member.roles}
        rows,digest=await self.cog.bulk_plan(self.guild)
        self.assertEqual(rows[0][0],10);self.assertEqual({r.id for r in self.member.roles},before)
        store.bind(1,'count:1',None,20)
        _,new=await self.cog.bulk_plan(self.guild);self.assertNotEqual(digest,new)

    async def test_status_does_not_claim_synced_before_assignment(self):
        select_title(1,10,'count:1');rev=store.pending(1)[0][1];store.finish(1,10,rev)
        self.assertIn('尚未同步',await self.cog.status(self.guild,10,collection_snapshot(1,10)))

    async def test_role_safety_includes_color_group_mentions_and_level_roles(self):
        role=self.roles[10]
        self.assertTrue(store.safe_role(self.guild,role))
        for field,value in [('colour',discord.Colour.red()),('hoist',True),('mentionable',True),('managed',True)]:
            old=getattr(role,field);setattr(role,field,value)
            self.assertFalse(store.safe_role(self.guild,role));setattr(role,field,old)
        self.assertFalse(store.safe_role(self.guild,role,{10}))

    async def test_uncertain_role_creation_cannot_be_duplicated(self):
        store.begin_provision(1,'count:1',20)
        with self.assertRaises(ValueError):store.begin_provision(1,'count:1',20)
        store.bind(1,'count:1',10,20)
        self.assertNotIn('count:1',store.settings(1).get('provisioning',{}))

    async def test_theme_catalog_uses_real_award_ids(self):
        from features.theme_collections import themes
        self.assertTrue(all(t.award_id(t.targets[-1]) in catalog() for t in themes()))

    async def test_user_picker_has_no_admin_provisioning_controls(self):
        snap=collection_snapshot(1,10)
        view=Titles(self.cog,10,snap)
        labels={getattr(item,'label',None) for item in view.children}
        self.assertNotIn('建立標準稱號 Roles',labels)
        select=next(item for item in view.children if isinstance(item,discord.ui.Select))
        self.assertEqual({o.value for o in select.options},{'none','count:1','count:5'})
        view.stop()

    async def test_bulk_queue_commits_audited_preview_without_granting(self):
        rows=[(10,'count:1',[],[10])]
        store.enqueue_batch(1,[10],20,dict(rows=rows,digest='reviewed'))
        self.assertEqual(store.pending(1)[0][0],10)
        self.member.add_roles.assert_not_awaited()
        with storage.connect_sqlite(storage.STATS_DB) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM title_role_audit WHERE action='bulk_sync'").fetchone()[0],1)

    async def test_bulk_preview_refuses_unsafe_role_before_any_queue(self):
        select_title(1,10,'count:1');old=store.pending(1)[0][1];store.finish(1,10,old)
        self.roles[10].mentionable=True
        with self.assertRaises(ValueError):await self.cog.bulk_plan(self.guild)
        self.assertIsNone(store.queue_status(1,10))

    async def test_confirmation_rechecks_unlocked_title_and_permission(self):
        view=ConfirmTitle(self.cog,10,'count:1000')
        inter=MagicMock();inter.guild_id=1;inter.user.id=10;inter.guild=self.guild
        inter.response.defer=AsyncMock();inter.followup.send=AsyncMock()
        with patch('config.GUILD_ID',1):await view.children[0].callback(inter)
        self.assertIsNone(store.selected(1,10));self.member.add_roles.assert_not_awaited()
        view.stop()

    async def test_owner_pauses_existing_job_across_restarts_and_stale_ticks(self):
        select_title(1,10,'count:1')
        self.guild.owner_id=10
        self.cog.bot.get_guild.return_value=self.guild
        # An existing queued error from the previous release is rechecked once.
        old=store.pending(1)[0][1]
        store.finish(1,10,old,'Bot 無法修改呢位會員嘅角色。')
        with patch('features.title_roles.time.time',return_value=4_000_000_000):
            await self.cog.tick()
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()
        self.assertEqual(store.selected(1,10),'count:1')
        self.assertIn('需手動處理',await self.cog.status(self.guild,10,collection_snapshot(1,10)))
        store.initialize()
        restarted=TitleRoles(self.cog.bot)
        with patch('features.title_roles.time.time',return_value=5_000_000_000):
            self.assertEqual(store.pending(1),[])
            await restarted.tick()
            await restarted.sync_user(self.guild,10)
        self.guild.fetch_member.assert_awaited_once()
        self.assertIsNotNone(store.queue_status(1,10))
        # Matching roles require no role writes, even for the owner.
        self.member.roles.append(self.roles[10])
        view=Titles(restarted,10,collection_snapshot(1,10))
        inter=MagicMock(guild=self.guild,guild_id=1,user=self.member)
        inter.response.defer=AsyncMock()
        with patch.object(restarted,'show_titles',new_callable=AsyncMock):
            await next(b for b in view.children if getattr(b,'label',None)=='重新核對 Role').callback(inter)
        view.stop()
        inter.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
        self.assertIsNone(store.queue_status(1,10))
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()

    async def test_equal_or_higher_role_pauses_without_removing_and_new_selection_resumes(self):
        self.member.roles.append(self.roles[10])
        for level in (100,101):
            self.member.top_role=Role(120,level)
            select_title(1,10,'count:5')
            await self.cog.sync_user(self.guild,10)
            self.assertIn('需手動處理',await self.cog.status(self.guild,10,collection_snapshot(1,10)))
            self.member.add_roles.assert_not_awaited()
            self.member.remove_roles.assert_not_awaited()
        self.member.top_role=self.roles[90]
        select_title(1,10,'none')
        self.assertEqual(len(store.pending(1)),1)
        await self.cog.sync_user(self.guild,10)
        self.assertIsNone(store.queue_status(1,10))
        self.assertEqual(self.member.roles,[self.roles[90]])

    async def test_paused_job_does_not_block_others_or_survive_new_revision(self):
        select_title(1,10,'count:1')
        rev=store.pending(1)[0][1]
        self.guild.owner_id=10
        await self.cog.sync_user(self.guild,10)
        store.enqueue(1,20)
        self.assertEqual(store.pending(1,limit=1)[0][0],20)
        store.enqueue(1,10)
        store.require_manual(1,10,rev)
        self.assertEqual({uid for uid,_ in store.pending(1)},{10,20})

    async def test_admin_summary_separates_manual_and_scheduled_privately(self):
        self.guild.owner_id=10
        self.member.guild_permissions=discord.Permissions(administrator=True)
        select_title(1,10,'count:1')
        await self.cog.sync_user(self.guild,10)
        store.enqueue(1,20)
        inter=MagicMock(guild=self.guild,guild_id=1,user=self.member)
        inter.followup.send=AsyncMock()
        with patch('config.GUILD_ID',1):
            await self.cog.admin_entry(inter)
        args,kwargs=inter.followup.send.await_args
        self.assertIn('需手動處理 1 人',args[0])
        self.assertIn('待同步 1 人',args[0])
        self.assertIn('暫停自動重試',args[0])
        self.assertTrue(kwargs['ephemeral'])
        self.assertEqual(kwargs['allowed_mentions'].to_dict(),discord.AllowedMentions.none().to_dict())
        kwargs['view'].stop()
        self.guild.fetch_member.assert_awaited_once()

    async def test_transient_error_still_retries_and_clears(self):
        select_title(1,10,'count:1')
        with patch('features.title_roles.time.time',return_value=1000):
            with patch.object(self.guild,'fetch_member',AsyncMock(side_effect=TimeoutError())):
                await self.cog.sync_user(self.guild,10)
            self.assertEqual(store.pending(1),[])
            self.assertNotIn('需手動處理',await self.cog.status(self.guild,10,collection_snapshot(1,10)))
        with patch('features.title_roles.time.time',return_value=1061):
            self.assertEqual(len(store.pending(1)),1)
            await self.cog.sync_user(self.guild,10)
        self.member.add_roles.assert_awaited_once()
        self.assertIsNone(store.queue_status(1,10))

    async def test_owner_hide_preview_and_manual_discord_correction(self):
        self.guild.owner_id=10
        self.member.roles.append(self.roles[10])
        inter=MagicMock(guild=self.guild,guild_id=1,user=self.member)
        inter.response.send_message=AsyncMock()
        await self.cog.preview(inter,'none')
        args,kwargs=inter.response.send_message.await_args
        self.assertIn('手動處理',args[0])
        self.assertTrue(kwargs['ephemeral'])
        kwargs['view'].stop()
        select_title(1,10,'none')
        await self.cog.sync_user(self.guild,10)
        self.assertIn('需手動處理',await self.cog.status(self.guild,10,collection_snapshot(1,10)))
        with patch('config.GUILD_ID',1):
            await self.cog.on_member_update(self.member,self.member)
            self.assertEqual(store.pending(1),[])
            before=types.SimpleNamespace(roles=list(self.member.roles))
            self.member.roles.remove(self.roles[10])
            await self.cog.on_member_update(before,self.member)
        await self.cog.sync_user(self.guild,10)
        self.assertIsNone(store.queue_status(1,10))
        self.member.remove_roles.assert_not_awaited()

    async def test_admin_recheck_authorization_and_still_blocked_owner(self):
        self.guild.owner_id=10
        self.cog.bot.get_guild.return_value=self.guild
        select_title(1,10,'count:1')
        await self.cog.sync_user(self.guild,10)
        inter=MagicMock(guild=self.guild,guild_id=1,user=self.member)
        inter.response.send_message=AsyncMock()
        inter.response.defer=AsyncMock()
        view=AdminTitles(self.cog,10,catalog(),0)
        repair=next(b for b in view.children if getattr(b,'label',None)=='重試待同步')
        with patch('config.GUILD_ID',1), patch.object(self.cog,'admin_entry',new_callable=AsyncMock):
            self.member.guild_permissions=discord.Permissions.none()
            await repair.callback(inter)
            self.guild.fetch_member.assert_awaited_once()
            inter.response.defer.assert_not_awaited()
            self.member.guild_permissions=discord.Permissions(manage_guild=True)
            await repair.callback(inter)
            inter.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
        view.stop()
        self.assertEqual(self.guild.fetch_member.await_count,2)
        self.assertTrue(store.queue_status(1,10)[1])
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()

    async def test_protected_mismatch_with_unsafe_or_missing_role_does_not_retry(self):
        for case in ('missing','mentionable','permission','higher_existing'):
            with self.subTest(case=case):
                self.guild.owner_id=10 if case!='higher_existing' else 999
                self.guild.me.guild_permissions=discord.Permissions(manage_roles=case!='permission')
                self.member.roles=[self.roles[90]]
                self.member.top_role=self.roles[90]
                self.roles[10]=Role(10,3)
                if case=='missing':
                    del self.roles[10]
                elif case=='mentionable':
                    self.roles[10].mentionable=True
                elif case=='higher_existing':
                    self.roles[11].position=101
                    self.member.roles.append(self.roles[11])
                    self.member.top_role=self.roles[11]
                self.guild.fetch_member.reset_mock()
                select_title(1,10,'count:1')
                await self.cog.sync_user(self.guild,10)
                with patch('features.title_roles.time.time',return_value=5_000_000_000):
                    self.assertEqual(store.pending(1),[])
                    await self.cog.sync_user(self.guild,10)
                self.guild.fetch_member.assert_awaited_once()
                self.member.add_roles.assert_not_awaited()
                self.member.remove_roles.assert_not_awaited()
                status=await self.cog.status(self.guild,10,collection_snapshot(1,10))
                self.assertIn('需手動處理',status)
                self.assertIn('先核對',status)

    async def test_unbinding_an_already_matching_paused_job_prompts_for_verification_only(self):
        self.guild.owner_id=10
        select_title(1,10,'count:1')
        await self.cog.sync_user(self.guild,10)
        store.bind(1,'count:1',None,20)
        self.assertEqual(store.pending(1),[])
        status=await self.cog.status(self.guild,10,collection_snapshot(1,10))
        self.assertIn('已一致',status)
        self.assertIn('重新核對 Role',status)
        store.enqueue(1,10)
        await self.cog.sync_user(self.guild,10)
        self.assertIsNone(store.queue_status(1,10))
        self.member.add_roles.assert_not_awaited()
        self.member.remove_roles.assert_not_awaited()
