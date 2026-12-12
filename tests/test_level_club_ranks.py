"""Synthetic end-to-end rank, private operator cutover and durable restart checks."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from cogs.community_levels import CommunityLevels, replacement_preflight
from core.sqlite_storage import connect_sqlite
from features.community_levels import (Ledger, LEVEL_TEMPLATES, LEGACY_LEVEL5_TEMPLATE,
    LEGACY_REWARD_LEVELS, REWARD_NAMES, level_for, threshold, rank_name)
from features.level_baseline import role_mapping
from features.level_ranks import plan, apply


class Role:
    def __init__(self, level):
        self.id = level * 10
        self.name = REWARD_NAMES[level] if level>=50 else f'Lv {level} {REWARD_NAMES[level]}'
        self.position = level
        self.permissions = discord.Permissions.none()
        self.managed = False

    def is_default(self): return False
    def __ge__(self, other): return self.position >= other.position


class RankStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'levels'
        self.ledger = Ledger(self.path)
        self.old = {str(level): level * 10 for level in LEGACY_REWARD_LEVELS}
        self.ledger.configure(1, mode='off', rewards=self.old)
        self.roles = [dict(id=level*10, name=(name if level>=50 and level!=75 else f'Lv {level} {name}'), position=level)
                      for level, name in REWARD_NAMES.items() if level not in (1,250,350)]
        self.roles.append(dict(id=750,name='Lv 75 ★1｜俱樂部會員',position=75))
        self.members = [dict(user=1, roles=[50]), dict(user=2, roles=[150]),
                        dict(user=3, roles=[50]), dict(user=4, roles=[50]),
                        dict(user=5, roles=[50,150])]
        for uid, level in ((1,10),(2,15),(4,9),(5,12)):
            self.ledger.adjust(1,uid,99,threshold(level),'fixture',100)

    def tearDown(self): self.temp.cleanup()

    def preview(self): return plan(self.ledger,1,self.roles,self.members,100)

    def test_exact_curve_names_and_all_other_rank_thresholds(self):
        self.assertEqual(threshold(10),1655)
        self.assertEqual([level_for(xp) for xp in (1654,1655,1656)],[9,10,10])
        self.assertEqual(rank_name(354),'俱樂部新朋友')
        self.assertEqual(rank_name(355),'俱樂部新秀')
        self.assertEqual(rank_name(1654),'俱樂部新秀')
        self.assertEqual(rank_name(1655),'俱樂部熟客')
        self.assertEqual(rank_name(3954),'俱樂部熟客')
        self.assertEqual(rank_name(3955),'俱樂部會員')
        self.assertEqual({level:threshold(level) for level in (5,15,30,50,75,100,150,200,300,400)},
            {5:355,15:3955,30:16855,50:48055,75:109555,100:196055,150:444055,200:792055,300:1788055,400:3184055})

    def test_saved_stock_only_template_upgrade_and_custom_ten_retention(self):
        stock = {'5':LEGACY_LEVEL5_TEMPLATE,'15':'unchanged','10':'custom ten'}
        # Represent a persisted pre-upgrade settings row, rather than new configure().
        with connect_sqlite(self.path) as db:
            db.execute('UPDATE settings SET value=? WHERE guild=1',
                (json.dumps(dict(level_templates=stock)),))
        cfg = Ledger(self.path).settings(1)
        self.assertEqual(cfg['level_templates'],{'5':LEVEL_TEMPLATES['5'],'15':'unchanged','10':'custom ten',**{k:LEVEL_TEMPLATES[k] for k in ('250','350')}})
        custom = LEGACY_LEVEL5_TEMPLATE + ' custom'
        self.ledger.configure(1,level_templates={'5':custom,'30':'keep'})
        templates = Ledger(self.path).settings(1)['level_templates']
        self.assertEqual(templates,{'5':custom,'30':'keep',**{k:LEVEL_TEMPLATES[k] for k in ('10','250','350')}})
        self.assertNotIn('註冊會員',LEVEL_TEMPLATES['5'])

    def test_legacy_and_new_role_discovery_preserve_same_id_reject_duplicate(self):
        old = [r for r in self.roles if r['id'] != 100]
        old[0] = {**old[0], 'name':'Lv 5 註冊會員'}
        self.assertEqual(role_mapping(old),{int(k):v for k,v in self.old.items()})
        self.assertEqual(role_mapping(self.roles)[5],50)
        with self.assertRaises(ValueError):
            role_mapping(self.roles+[dict(id=500,name='Lv 5 註冊會員')])
        with self.assertRaises(ValueError): role_mapping(old[:-1])

    def test_private_plan_apply_restart_does_not_touch_xp_unlocks_or_announce(self):
        original = {uid:self.ledger.profile(1,uid) for uid in range(1,6)}
        reviewed = self.preview()
        self.assertEqual(reviewed['queue'],[[1,1655]])
        self.assertEqual(reviewed['held'],[5])
        self.assertEqual(self.ledger.settings(1)['rewards'],self.old)
        result = apply(self.ledger,1,99,self.roles,self.members,100,reviewed['digest'])
        self.assertEqual(result,dict(already_applied=False,queued=1))
        resumed = Ledger(self.path)
        self.assertEqual(resumed.settings(1)['rewards']['5'],50)
        self.assertEqual(resumed.settings(1)['rewards']['10'],100)
        self.assertEqual(resumed.pending_roles(1),[(1,1655,1655)])
        self.assertEqual(resumed.notice_level(1,1,0),10)
        self.assertEqual({uid:resumed.profile(1,uid) for uid in range(1,6)},original)
        resumed.mark_repaired(1,1,1655)
        self.assertTrue(apply(resumed,1,99,self.roles,self.members,100,reviewed['digest'])['already_applied'])
        self.assertEqual(resumed.pending_roles(1),[])
        fresh = plan(resumed,1,self.roles,self.members,100)
        self.assertTrue(apply(resumed,1,99,self.roles,self.members,100,fresh['digest'])['already_applied'])
        self.assertEqual(resumed.pending_roles(1),[])
        self.assertEqual(config.VERIFIED_ROLE_ID,1279040517451022419)
        self.assertNotIn(100,config.VC_LIMIT_LEVEL_ROLE_IDS)

    def test_existing_pending_notice_and_role_job_are_not_overwritten(self):
        self.ledger.configure(1,mode='active')
        self.ledger.adjust(1,1,99,1,'pending original notice',200)
        self.ledger.mark_notice(1,1,4)
        self.ledger.configure(1,mode='off')
        before = self.ledger.pending_roles(1)
        reviewed = self.preview()
        result=apply(self.ledger,1,99,self.roles,self.members,100,reviewed['digest'])
        self.assertEqual(result['queued'],0)
        self.assertEqual(self.ledger.pending_roles(1),before)
        self.assertEqual(self.ledger.notice_level(1,1,0),4)

    def test_mode_digest_same_id_unused_role_and_manual_rename_are_required(self):
        reviewed = self.preview()
        with self.assertRaises(ValueError): apply(self.ledger,1,99,self.roles,self.members,100,'bad')
        self.ledger.configure(1,mode='preview')
        with self.assertRaises(ValueError): apply(self.ledger,1,99,self.roles,self.members,100,reviewed['digest'])
        self.ledger.configure(1,mode='off')
        self.roles[0]['name']='Lv 5 註冊會員'
        reviewed=self.preview()
        self.assertTrue(reviewed['rename_required'])
        with self.assertRaises(ValueError): apply(self.ledger,1,99,self.roles,self.members,100,reviewed['digest'])
        self.roles[0]['name']='Lv 5 俱樂部新秀'
        with self.assertRaises(ValueError): apply(self.ledger,1,99,self.roles,self.members,100,reviewed['digest'])
        self.members[0]['roles'].append(100)
        with self.assertRaises(ValueError): self.preview()
        self.members[0]['roles'].remove(100)
        self.roles[0]['id']=500
        with self.assertRaises(ValueError): self.preview()
        self.assertNotIn('10',self.ledger.settings(1)['rewards'])

    def test_unrelated_role_member_or_xp_change_does_not_invalidate_review(self):
        reviewed=self.preview()
        self.roles.append(dict(id=99999,name='unrelated role',position=888))
        self.members.append(dict(user=1000,roles=[99999]))
        self.ledger.adjust(1,1000,99,10,'unrelated score',100)
        self.members[0]['roles'].append(99999)
        self.assertEqual(self.preview()['digest'],reviewed['digest'])
        self.ledger.adjust(1,1,99,1,'relevant score',200)
        self.assertNotEqual(self.preview()['digest'],reviewed['digest'])



class RankEntryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.cog=CommunityLevels(MagicMock())
        self.cog.ledger=Ledger(Path(self.temp.name)/'levels')
        self.roles=[Role(level) for level in REWARD_NAMES]
        self.rank10=next(r for r in self.roles if r.id==100)
        self.guild=types.SimpleNamespace(id=1,roles=self.roles,channels=[],members=[],member_count=0,
            me=types.SimpleNamespace(top_role=types.SimpleNamespace(position=999),
                guild_permissions=discord.Permissions(manage_roles=True)))
        self.guild.get_role=lambda rid:next((r for r in self.roles if r.id==rid),None)
        self.guild.get_channel=lambda cid:self.channel
        self.channel=MagicMock(spec=discord.TextChannel)
        self.channel.send=AsyncMock()
        self.channel.permissions_for.return_value=discord.Permissions(view_channel=True,send_messages=True,embed_links=True)
        self.member=types.SimpleNamespace(id=2,mention='<@2>',display_name='member',guild=self.guild,roles=[],bot=False,
            add_roles=AsyncMock(),remove_roles=AsyncMock())
        self.guild.members=[self.member]
        self.inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=types.SimpleNamespace(id=99),
            followup=types.SimpleNamespace(send=AsyncMock()),response=types.SimpleNamespace(send_message=AsyncMock()))
        self.mapping={str(level):level*10 for level in REWARD_NAMES}
        self.cog.cfg=self.cog.ledger.configure(1,mode='active',rewards=self.mapping,announcement_channel=123)
        self.cog.guard=AsyncMock(return_value=True)

    async def asyncTearDown(self): self.temp.cleanup()

    async def reconcile(self,old,new):
        self.cog.ledger.adjust(1,2,99,threshold(new)-self.cog.ledger.profile(1,2)['total'],'fixture',100)
        self.cog.ledger.mark_notice(1,2,old)
        return await self.cog.apply_rewards(self.member,(threshold(old),threshold(new)))

    async def test_normal_award_entry_exact_ten_is_silent_no_mentions_and_once(self):
        await self.reconcile(9,10)
        self.member.add_roles.assert_awaited_once_with(self.rank10,reason='Con9sole 會員等級')
        sent=self.channel.send.call_args.kwargs
        self.assertTrue(sent['silent'])
        self.assertIsNone(sent['content'])
        self.assertEqual(sent['allowed_mentions'].to_dict(),{'parse':[]})
        self.assertIn('俱樂部熟客',sent['embed'].description)
        await self.cog.apply_rewards(self.member,(threshold(9),threshold(10)))
        self.assertEqual(self.channel.send.await_count,1)

    async def test_normal_text_listener_awards_exact_threshold_and_deduplicates(self):
        from datetime import datetime, timezone
        member=MagicMock(spec=discord.Member)
        member.id=2;member.roles=[];member.guild=self.guild;member.bot=False
        member.mention='<@2>';member.display_name='member';member.name='member';member.global_name=None
        member.joined_at=datetime.fromtimestamp(50,timezone.utc);member.premium_since=None
        member.add_roles=AsyncMock();member.remove_roles=AsyncMock()
        self.guild.get_member=lambda uid:member if uid==2 else None
        self.guild.fetch_member=AsyncMock(return_value=member)
        channel=types.SimpleNamespace(id=200,parent_id=None,category_id=None)
        self.cog.ledger.adjust(1,2,99,1654,'existing score',100)
        self.cog.ledger.mark_notice(1,2,9)
        message=types.SimpleNamespace(id=500,guild=self.guild,author=member,channel=channel,
            content='synthetic message',attachments=[],created_at=datetime.fromtimestamp(1000,timezone.utc))
        with patch('config.GUILD_ID',1),patch('features.daily_bar.get_daily_bar_task',return_value=types.SimpleNamespace(key='activity')):
            await self.cog.on_message(message)
            await self.cog.on_message(message)
        self.assertEqual(self.cog.ledger.profile(1,2)['total'],1655)
        member.add_roles.assert_awaited_once_with(self.rank10,reason='Con9sole 會員等級')
        self.channel.send.assert_awaited_once()
        self.assertTrue(self.channel.send.call_args.kwargs['silent'])
        self.assertEqual(self.channel.send.call_args.kwargs['allowed_mentions'].to_dict(),{'parse':[]})

    async def test_crossing_higher_rank_keeps_original_notification_and_off_stays_off(self):
        await self.reconcile(9,15)
        sent=self.channel.send.call_args.kwargs
        self.assertNotIn('silent',sent)
        self.assertEqual(sent['content'],'<@2>')
        self.assertIn('俱樂部會員',sent['embed'].description)
        self.assertEqual(sent['allowed_mentions'].to_dict(),{'users':[2],'parse':[]})
        self.channel.send.reset_mock()
        self.cog.cfg['announcement_mode']='off'
        self.cog.ledger.notice_level(1,3,9)
        self.member.id=3
        await self.reconcile(9,10)
        self.channel.send.assert_not_awaited()

    async def test_menu_and_rank_card_display_total_xp_title_without_claiming_role_sync(self):
        self.member.id=99;self.member.mention='<@99>'
        self.inter.user=self.member
        self.cog.bot.get_cog.return_value=None
        self.inter.response.defer=AsyncMock()
        for total,title in ((0,None),(1,'俱樂部新朋友'),(354,'俱樂部新朋友'),(355,'俱樂部新秀'),(1655,'俱樂部熟客'),(3955,'俱樂部會員')):
            self.cog.ledger.adjust(1,99,99,total-self.cog.ledger.profile(1,99)['total'],'fixture',100)
            with patch('features.collection_milestones.collection_snapshot',return_value=dict(names=[],awards=[],selected=None)):
                for entry in (self.cog.menu_entry,self.cog.rank.callback):
                    if entry==self.cog.menu_entry: await entry(self.inter)
                    else: await entry(self.cog,self.inter)
                    fields={f.name:f.value for f in self.inter.followup.send.call_args.kwargs['embed'].fields}
                    self.assertEqual(fields.get('等級稱號'),title)

    async def test_private_active_rewards_sync_preview_commit_restart_retry_and_reconcile(self):
        self.cog.cfg=self.cog.ledger.configure(1,mode='active',rewards={k:v for k,v in self.mapping.items() if k!='10'})
        self.cog.ledger.adjust(1,2,99,1655,'fixture',100)
        # A pre-existing score has already settled before this additive cutover.
        self.cog.ledger.mark_repaired(1,2,1655)
        await self.cog.rewards_sync.callback(self.cog,self.inter,club_rank=self.rank10)
        sent=self.inter.followup.send.call_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(),{'parse':[]})
        preview=sent.args[0].split('預覽摘要：')[1]
        self.assertNotIn('10',self.cog.ledger.settings(1)['rewards'])
        await self.cog.rewards_sync.callback(self.cog,self.inter,commit=True,club_rank=self.rank10,preview_digest=preview)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.mapping)
        await self.cog.rewards_sync.callback(self.cog,self.inter,commit=True,club_rank=self.rank10,preview_digest=preview)
        self.assertIn('已套用',self.inter.followup.send.call_args.args[0])
        self.member.add_roles.assert_not_awaited();self.member.remove_roles.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.cog.ledger=Ledger(self.cog.ledger.path)
        self.cog.cfg=self.cog.ledger.settings(1)
        self.assertEqual(self.cog.cfg['mode'],'active')
        # The actual existing timer worker resumes from the durable queue after restart.
        self.cog.gateway_confirmed=True
        self.cog.bot.is_ready.return_value=True
        self.cog.bot.get_guild.return_value=self.guild
        self.guild.get_member=lambda uid:self.member if uid==2 else None
        with patch('config.GUILD_ID',1):
            await self.cog.repair_pending()
        self.member.add_roles.assert_awaited_once_with(self.rank10,reason='Con9sole 會員等級')
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.cog.ledger.pending_roles(1),[])

    async def test_permission_names_positions_reuse_and_partial_roster_fail_closed(self):
        self.cog.cfg=self.cog.ledger.configure(1,mode='off',rewards={k:v for k,v in self.mapping.items() if k!='10'})
        async def rejected():
            await self.cog.rewards_sync.callback(self.cog,self.inter,commit=True,club_rank=self.rank10,preview_digest='bad')
            self.assertNotIn('10',self.cog.ledger.settings(1)['rewards'])
        for permission in ('view_channel','administrator','manage_roles'):
            self.rank10.permissions=discord.Permissions(**{permission:True})
            await rejected()
        self.rank10.permissions=discord.Permissions.none()
        self.guild.channels=[types.SimpleNamespace(overwrites={self.rank10:discord.PermissionOverwrite(view_channel=True)})]
        await rejected()
        self.guild.channels=[]
        self.rank10.managed=True;await rejected();self.rank10.managed=False
        self.rank10.position=16;await rejected();self.rank10.position=10
        self.guild.member_count=2;await rejected();self.guild.member_count=0
        self.rank10.name='unrelated';await rejected();self.rank10.name='Lv 10 俱樂部熟客'
        self.cog.guard=AsyncMock(return_value=False)
        self.inter.followup.send.reset_mock()
        await self.cog.rewards_sync.callback(self.cog,self.inter,commit=True,club_rank=self.rank10)
        self.inter.followup.send.assert_not_awaited()
        self.assertEqual(len(CommunityLevels.levels.commands),25)

    async def test_bound_rank_permissions_drift_blocks_normal_role_worker(self):
        member=MagicMock(spec=discord.Member)
        member.id=2;member.roles=[];member.guild=self.guild
        member.add_roles=AsyncMock();member.remove_roles=AsyncMock()
        for channels,permissions in (([],discord.Permissions(view_channel=True)),
                ([types.SimpleNamespace(overwrites={self.rank10:discord.PermissionOverwrite(view_channel=True)})],discord.Permissions.none())):
            self.guild.channels=channels;self.rank10.permissions=permissions
            self.assertFalse(await self.cog._apply_rewards_locked(member,(threshold(9),threshold(10))))
            member.add_roles.assert_not_awaited();member.remove_roles.assert_not_awaited()
            self.channel.send.assert_not_awaited()

    async def test_other_rank_worker_does_not_scan_unrelated_ten_overwrites(self):
        member=MagicMock(spec=discord.Member)
        member.id=2;member.roles=[];member.guild=self.guild
        member.display_name='member';member.mention='<@2>'
        member.add_roles=AsyncMock();member.remove_roles=AsyncMock()
        self.rank10.permissions=discord.Permissions(administrator=True)
        with patch('cogs.community_levels.club_role_safe',side_effect=AssertionError('unrelated scan')):
            self.assertTrue(await self.cog._apply_rewards_locked(member,(threshold(14),threshold(15))))
        member.add_roles.assert_awaited_once_with(self.guild.get_role(150),reason='Con9sole 會員等級')
        self.channel.send.assert_awaited_once()

    async def test_legacy_preflight_with_prepared_ten_role_does_not_force_cutover(self):
        old={k:v for k,v in self.mapping.items() if k!='10'}
        self.guild.get_role(50).name='Lv 5 註冊會員'
        self.assertEqual(replacement_preflight(self.guild,old),{int(k):v for k,v in old.items()})
        # A new role carrying any channel overwrite is rejected even after binding.
        self.guild.channels=[types.SimpleNamespace(overwrites={self.rank10:discord.PermissionOverwrite(send_messages=False)})]
        with self.assertRaises(ValueError): replacement_preflight(self.guild,self.mapping)
