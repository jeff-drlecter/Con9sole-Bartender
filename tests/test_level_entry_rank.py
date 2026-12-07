"""Synthetic Lv1 entry, guarded cutover, restart and historical curve checks."""
import copy
import json
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
import test_level_club_ranks as fixtures
from cogs.community_levels import replacement_preflight
from features.community_levels import Ledger, level_for, threshold, legacy_level_for, legacy_threshold, rank_name
from features.level_baseline import stage_public
from features.level_intake import normalize
from features.level_migration import validate_snapshot
from features.level_ranks import entry_plan


class EntryCurveTests(unittest.TestCase):
    def test_only_entry_threshold_changes_and_zero_has_no_rank(self):
        self.assertEqual(threshold(0),0)
        self.assertEqual(threshold(1),1)
        self.assertEqual([level_for(x) for x in (0,1,34,35,54,55)],[0,1,1,1,1,2])
        self.assertIsNone(rank_name(0))
        for xp in (1,34,35,54,55,114,115,214,354):
            self.assertEqual(rank_name(xp),'俱樂部新朋友')
        self.assertEqual(rank_name(355),'俱樂部新秀')
        for level in range(2,10001):
            self.assertEqual(threshold(level),legacy_threshold(level))
            self.assertEqual(level_for(threshold(level)),level)
            self.assertEqual(level_for(threshold(level)-1),level-1)
        with self.assertRaises(ValueError):threshold(-1)

    def test_external_amari_intake_and_snapshot_keep_original_low_xp_curve(self):
        mapping={'columns':{key:key for key in ('user_id','total_xp','level')}}
        for xp,old_level,within in ((0,0,0),(1,0,1),(34,0,34),(35,1,0),(54,1,19),(55,2,0)):
            raw=json.dumps([dict(user_id=10,total_xp=xp,level=old_level)]).encode()
            rows,derived=normalize(raw,'json',mapping)
            self.assertFalse(derived)
            self.assertEqual((rows[10]['level'],rows[10]['level_xp']),(old_level,within))
            rows,derived=normalize(raw,'json',{'columns':{'user_id':'user_id','total_xp':'total_xp'}})
            self.assertTrue(derived)
            self.assertEqual((rows[10]['level'],rows[10]['level_xp']),(old_level,within))
            snapshot=dict(schema=1,source='amari',guild_id=1,captured_at='2026-11-06T15:00:00Z',
                cutover_at='2026-11-06T15:00:00Z',source_frozen_at='2026-11-06T15:00:00Z',
                weekly_period='supplied old counter',users=[dict(user_id=10,total_xp=xp,
                    level=old_level,level_xp=within,weekly_xp=0)])
            self.assertEqual(validate_snapshot(snapshot,guild=1,roster_ids=[10],expected_count=1)['rows'][0]['total_xp'],xp)
            bad=copy.deepcopy(snapshot)
            bad['users'][0]['level_xp']=within+1
            with self.assertRaises(ValueError):validate_snapshot(bad,guild=1,roster_ids=[10],expected_count=1)
            self.assertEqual(legacy_level_for(xp),old_level)
        for xp in (1,34):
            with self.assertRaises(ValueError):
                normalize(json.dumps([dict(user_id=10,total_xp=xp,level=1)]).encode(),'json',mapping)


class EntryRankTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.RankEntryTests.asyncSetUp(self)
        self.rank1=self.guild.get_role(10)
        self.old={key:value for key,value in self.mapping.items() if key!='1'}
        self.cog.cfg=self.cog.ledger.configure(1,rewards=self.old)

    async def asyncTearDown(self):
        await fixtures.RankEntryTests.asyncTearDown(self)

    async def sync(self,**kwargs):
        await self.cog.rewards_sync.callback(self.cog,self.inter,entry_rank=self.rank1,**kwargs)
        return self.inter.followup.send.call_args.args[0]

    async def preview(self):
        return (await self.sync()).split('預覽摘要：')[1]

    def score(self,member,total):
        self.cog.ledger.adjust(1,member.id,99,total-self.cog.ledger.profile(1,member.id)['total'],'fixture',100)
        self.cog.ledger.mark_repaired(1,member.id,total)

    def add_member(self,uid):
        member=types.SimpleNamespace(**{**vars(self.member),'id':uid,'roles':[],
            'add_roles':AsyncMock(),'remove_roles':AsyncMock()})
        self.guild.members.append(member)
        return member

    async def repair(self):
        self.cog.gateway_confirmed=True
        self.cog.bot.is_ready.return_value=True
        self.cog.bot.get_guild.return_value=self.guild
        self.guild.get_member=lambda uid:next((m for m in self.guild.members if m.id==uid),None)
        with patch('config.GUILD_ID',1):await self.cog.repair_pending()

    async def test_private_active_cutover_repairs_existing_low_xp_after_restart_without_posts(self):
        totals=(0,1,34,35,54,55,354,355)
        members=[self.member]+[self.add_member(uid) for uid in range(3,10)]
        for member,total in zip(members,totals):self.score(member,total)
        original={m.id:self.cog.ledger.profile(1,m.id) for m in members}
        digest=await self.preview()
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        sent=self.inter.followup.send.call_args.kwargs
        self.assertTrue(sent['ephemeral'])
        self.assertEqual(sent['allowed_mentions'].to_dict(),{'parse':[]})
        await self.sync(commit=True,preview_digest=digest)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.mapping)
        self.assertEqual(len(self.cog.ledger.pending_roles(1,20)),6)
        self.cog.ledger=Ledger(self.cog.ledger.path)
        self.cog.cfg=self.cog.ledger.settings(1)
        self.assertEqual(self.cog.cfg['mode'],'active')
        self.assertIn('已套用',await self.sync(commit=True,preview_digest=digest))
        await self.repair()
        for member,total in zip(members,totals):
            if 1<=total<355:
                member.add_roles.assert_awaited_once_with(self.rank1,reason='Con9sole 會員等級')
                self.assertEqual(self.cog.ledger.notice_level(1,member.id,0),level_for(total))
            else:member.add_roles.assert_not_awaited()
            member.remove_roles.assert_not_awaited()
        self.assertEqual(self.cog.ledger.pending_roles(1),[])
        self.assertEqual({m.id:self.cog.ledger.profile(1,m.id) for m in members},original)
        self.channel.send.assert_not_awaited()
        await self.sync(commit=True,preview_digest=await self.preview())
        self.assertEqual(self.cog.ledger.pending_roles(1),[])
        self.assertNotIn(self.rank1.id,config.VC_LIMIT_LEVEL_ROLE_IDS)
        self.assertNotEqual(self.rank1.id,config.VERIFIED_ROLE_ID)

    async def test_message_entry_first_valid_unverified_message_once_no_public_notice(self):
        digest=await self.preview()
        await self.sync(commit=True,preview_digest=digest)
        member=MagicMock(spec=discord.Member)
        member.id=2;member.roles=[];member.guild=self.guild;member.bot=False
        member.premium_since=None;member.joined_at=datetime.fromtimestamp(50,timezone.utc)
        member.add_roles=AsyncMock();member.remove_roles=AsyncMock()
        self.guild.get_member=lambda uid:member if uid==2 else None
        self.guild.fetch_member=AsyncMock(return_value=member)
        channel=types.SimpleNamespace(id=200,parent_id=None,category_id=None)
        message=types.SimpleNamespace(id=500,guild=self.guild,author=member,channel=channel,
            content=' ',attachments=[],created_at=datetime.fromtimestamp(1000,timezone.utc))
        with patch('config.GUILD_ID',1),patch('features.daily_bar.get_daily_bar_task',return_value=types.SimpleNamespace(key='activity')):
            await self.cog.on_message(message)
            self.assertEqual(self.cog.ledger.profile(1,2)['total'],0)
            member.add_roles.assert_not_awaited()
            message.content='synthetic first contribution'
            await self.cog.on_message(message)
            await self.cog.on_message(message)
            message.id=501  # The existing shared cooldown still applies.
            await self.cog.on_message(message)
        self.assertEqual(self.cog.ledger.profile(1,2)['total'],1)
        member.add_roles.assert_awaited_once_with(self.rank1,reason='Con9sole 會員等級')
        self.assertEqual(self.cog.ledger.notice_level(1,2,0),1)
        self.channel.send.assert_not_awaited()

    async def test_existing_pending_notice_is_preserved_and_high_role_is_held(self):
        self.score(self.member,34)
        self.cog.ledger.award(1,2,'text','pending',200)
        self.cog.ledger.mark_notice(1,2,0)
        before=self.cog.ledger.pending_roles(1)
        high=self.add_member(3);high.roles=[self.guild.get_role(50)]
        self.score(high,34)
        roles,members=self.cog.rank_cutover_snapshot(self.guild,self.rank1,1)
        plan=entry_plan(self.cog.ledger,1,roles,members,self.rank1.id)
        self.assertEqual(plan['held'],[3])
        await self.sync(commit=True,preview_digest=plan['digest'])
        self.assertEqual(self.cog.ledger.pending_roles(1),before)
        self.assertEqual(self.cog.ledger.notice_level(1,2,0),0)
        await self.repair()
        self.channel.send.assert_not_awaited()
        high.remove_roles.assert_not_awaited();high.add_roles.assert_not_awaited()

    async def test_failed_grant_is_durable_and_retries_silently(self):
        self.score(self.member,1)
        await self.sync(commit=True,preview_digest=await self.preview())
        self.member.add_roles.side_effect=discord.Forbidden(types.SimpleNamespace(status=403,reason='fixture'),'fixture')
        await self.repair()
        self.assertEqual(len(self.cog.ledger.pending_roles(1,now=10**12)),1)
        self.cog.ledger=Ledger(self.cog.ledger.path)
        self.cog.cfg=self.cog.ledger.settings(1)
        self.member.add_roles.side_effect=None
        with patch('cogs.community_levels.time.time',return_value=10**12):await self.repair()
        self.assertEqual(self.cog.ledger.pending_roles(1),[])
        self.channel.send.assert_not_awaited()

    async def test_preview_drift_role_reuse_complete_roster_and_other_entries_fail_closed(self):
        self.score(self.member,1)
        digest=await self.preview()
        async def rejected():
            await self.sync(commit=True,preview_digest=digest)
            self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        for permission in ('view_channel','administrator','manage_roles'):
            self.rank1.permissions=discord.Permissions(**{permission:True});await rejected()
        self.rank1.permissions=discord.Permissions.none()
        self.guild.channels=[types.SimpleNamespace(overwrites={self.rank1:discord.PermissionOverwrite(view_channel=False)})]
        await rejected();self.guild.channels=[]
        self.rank1.managed=True;await rejected();self.rank1.managed=False
        self.rank1.position=5;await rejected();self.rank1.position=1
        self.rank1.name='unrelated';await rejected();self.rank1.name='Lv 1 俱樂部新朋友'
        self.guild.member_count=2;await rejected();self.guild.member_count=0
        self.member.roles=[self.rank1];await rejected();self.member.roles=[]
        bot=types.SimpleNamespace(id=3,bot=True,roles=[self.rank1])
        self.guild.members.append(bot);await rejected();self.guild.members.pop()
        for protected in (config.VERIFIED_ROLE_ID,config.MOD_ROLE_ID,*config.HELPER_ROLE_IDS,*config.VC_LIMIT_LEVEL_ROLE_IDS):
            with patch.object(self.rank1,'id',protected):await rejected()
        self.score(self.member,34);await rejected()  # Relevant XP changes invalidate confirmation.
        self.cog.cfg=self.cog.ledger.configure(1,mode='off')
        await self.cog.reward.callback(self.cog,self.inter,1,self.rank1)
        await self.cog.rewards_sync.callback(self.cog,self.inter,commit=True)
        for other in ({'club_rank':self.rank10},{'member_stars':True}):
            await self.sync(commit=True,preview_digest=digest,**other)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        self.cog.guard=AsyncMock(return_value=False)
        self.inter.followup.send.reset_mock()
        await self.cog.rewards_sync.callback(self.cog,self.inter,entry_rank=self.rank1,commit=True,preview_digest=digest)
        self.inter.followup.send.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_bound_role_permission_drift_blocks_grant_and_does_not_affect_higher_rank(self):
        self.cog.cfg=self.cog.ledger.configure(1,rewards=self.mapping)
        member=MagicMock(spec=discord.Member)
        member.id=2;member.roles=[];member.guild=self.guild
        member.add_roles=AsyncMock();member.remove_roles=AsyncMock()
        for channels,permissions in (([],discord.Permissions(view_channel=True)),
                ([types.SimpleNamespace(overwrites={self.rank1:discord.PermissionOverwrite(view_channel=True)})],discord.Permissions.none())):
            self.guild.channels=channels;self.rank1.permissions=permissions
            self.assertFalse(await self.cog._apply_rewards_locked(member,(0,1)))
            member.add_roles.assert_not_awaited();member.remove_roles.assert_not_awaited()
            with self.assertRaises(ValueError):replacement_preflight(self.guild,self.mapping)
        self.guild.channels=[];self.rank1.permissions=discord.Permissions.none()
        self.member.roles=[self.rank1]
        self.score(self.member,355)
        self.cog.ledger.mark_notice(1,2,4)
        await self.cog.apply_rewards(self.member,(354,355))
        self.member.add_roles.assert_awaited_once_with(self.guild.get_role(50),reason='Con9sole 會員等級')
        self.member.remove_roles.assert_awaited_once_with(self.rank1,reason='Con9sole 等級角色替換')
        self.assertEqual(self.channel.send.call_args.kwargs['allowed_mentions'].to_dict(),{'users':[2],'parse':[]})

    async def test_legacy_mapping_remains_valid_and_public_board_staging_uses_old_curve(self):
        self.assertEqual(replacement_preflight(self.guild,self.old),{int(k):v for k,v in self.old.items()})
        self.cog.ledger.import_levels(2,[(10,1)],100,commit=True)
        self.assertEqual(self.cog.ledger.profile(2,10)['imported'],35)
        rows=[[1,'synthetic one',1,0],[2,'synthetic two',34,0],[3,'synthetic three',35,1]]
        raw=json.dumps(dict(batch='legacy',part=1,parts=1,rows=rows,expected_count=3,observed_at=100))
        self.assertTrue(stage_public(self.cog.ledger,1,raw,100,expected_count=3)['complete'])
        rows[0][-1]=1
        bad=json.dumps(dict(batch='bad',part=1,parts=1,rows=rows,expected_count=3,observed_at=100))
        with self.assertRaises(ValueError):stage_public(self.cog.ledger,1,bad,100,expected_count=3)

