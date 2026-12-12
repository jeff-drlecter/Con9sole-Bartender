"""Member-star display and explicit config-only, non-replaying mapping cutover."""
import json
import types
import unittest
from unittest.mock import AsyncMock, patch

import discord
import config
import test_level_club_ranks as fixtures
from core.sqlite_storage import connect_sqlite
from features.community_levels import (Ledger, LEVEL_TEMPLATES, LEGACY_LEVEL_TEMPLATES,
    LEGACY_REWARD_NAMES, LEGACY_REWARD_LEVELS, REWARD_NAMES, rank_name, threshold)
from features.level_baseline import role_mapping
from features.level_ranks import star_plan


class MemberStarsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.RankEntryTests.asyncSetUp(self)
        self.additions={250:2500,350:3500}
        self.config_patch=patch.object(config,'MEMBER_STAR_ADDITIONS',self.additions,create=True)
        self.config_patch.start()
        self.old={k:v for k,v in self.mapping.items() if k not in ('250','350')}
        self.cog.cfg=self.cog.ledger.configure(1,rewards=self.old)

    async def asyncTearDown(self):
        self.config_patch.stop()
        await fixtures.RankEntryTests.asyncTearDown(self)

    def score(self,uid,total):
        delta=total-self.cog.ledger.profile(1,uid)['total']
        while delta:
            change=max(-1000000,min(delta,1000000))
            self.cog.ledger.adjust(1,uid,99,change,'fixture',100)
            delta-=change

    async def sync(self,**kwargs):
        await self.cog.rewards_sync.callback(self.cog,self.inter,member_stars=True,**kwargs)
        return self.inter.followup.send.call_args.args[0]

    async def preview(self):
        return (await self.sync()).split('預覽摘要：')[1]

    def test_names_curve_aliases_and_exact_star_names(self):
        expected={0:None,1:'俱樂部新朋友',4:'俱樂部新朋友',5:'俱樂部新秀',9:'俱樂部新秀',10:'俱樂部熟客',14:'俱樂部熟客',
                  15:'俱樂部會員',30:'俱樂部會員',49:'俱樂部會員',75:'★1｜俱樂部會員',499:'★8｜俱樂部會員'}
        for star,start in enumerate(range(50,401,50),1):
            expected[start]=f'★{star}｜俱樂部會員'
            expected[start+49]=f'★{star}｜俱樂部會員'
        for level,name in expected.items():
            self.assertEqual(rank_name(threshold(level)),name,(level,name))
        legacy=[dict(id=level*10,name=f'Lv {level} {name}') for level,name in LEGACY_REWARD_NAMES.items()]
        old_mapping=role_mapping(legacy)
        self.assertEqual(set(old_mapping),set(LEGACY_REWARD_LEVELS)|{10})
        roles=[dict(id=r.id,name=r.name) for r in self.roles]
        self.assertEqual(role_mapping(roles,include_retired=False),{int(k):v for k,v in self.mapping.items()})
        for level in (15,30):
            self.assertTrue(next(r['name'] for r in roles if r['id']==level*10).startswith(f'Lv {level} '))
        for malformed in ('★0｜俱樂部會員','★9｜俱樂部會員','★1 | 俱樂部會員','Lv 50 ★1｜俱樂部會員'):
            with self.assertRaises(ValueError):
                role_mapping([{**r,'name':malformed} if r['id']==500 else r for r in roles])
        with self.assertRaises(ValueError):role_mapping(roles+[dict(id=999,name='Lv 50 高級會員')])

    def test_persisted_stock_only_templates_upgrade(self):
        saved={**LEGACY_LEVEL_TEMPLATES,'10':'custom ten','15':'my custom 會員','77':'custom seven'}
        with connect_sqlite(self.cog.ledger.path) as db:
            db.execute('UPDATE settings SET value=? WHERE guild=1',(json.dumps(dict(level_templates=saved)),))
        templates=Ledger(self.cog.ledger.path).settings(1)['level_templates']
        for key in LEGACY_LEVEL_TEMPLATES:
            self.assertEqual(templates[key],saved[key] if key in ('10','15') else saved[key] if key == '75' else LEVEL_TEMPLATES[key])
        self.assertEqual(templates['77'],'custom seven')
        self.assertEqual(templates['250'],LEVEL_TEMPLATES['250'])
        self.assertEqual(templates['350'],LEVEL_TEMPLATES['350'])
        for phrase in ('高級會員','核心會員','階層','資深會員','晉升','傳奇會員'):
            self.assertNotIn(phrase,' '.join(LEVEL_TEMPLATES.values()))

    async def test_private_active_preview_atomic_apply_restart_retry_no_replay_or_xp_change(self):
        self.cog.ledger.adjust(1,2,99,threshold(61),'existing',100)
        self.cog.ledger.mark_repaired(1,2,threshold(61))
        original=self.cog.ledger.profile(1,2)
        digest=await self.preview()
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        sent=self.inter.followup.send.call_args.kwargs
        self.assertTrue(sent['ephemeral']);self.assertEqual(sent['allowed_mentions'].to_dict(),{'parse':[]})
        await self.sync(commit=True,preview_digest=digest)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.mapping)
        self.cog.ledger=Ledger(self.cog.ledger.path)
        self.assertIn('已套用',await self.sync(commit=True,preview_digest=digest))
        self.assertEqual(self.cog.ledger.profile(1,2),original)
        self.assertEqual(self.cog.ledger.settings(1)['mode'],'active')
        self.assertEqual(self.cog.ledger.pending_roles(1),[])
        self.member.add_roles.assert_not_awaited();self.member.remove_roles.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        for key,value in self.old.items():self.assertEqual(self.cog.cfg['rewards'][key],value)

    async def test_lv10_only_migration_ignores_prepared_stars_and_remains_retryable_after_stars(self):
        old_no_ten={k:v for k,v in self.old.items() if k!='10'}
        self.cog.cfg=self.cog.ledger.configure(1,rewards=old_no_ten)
        await self.cog.rewards_sync.callback(self.cog,self.inter,club_rank=self.rank10)
        ten_digest=self.inter.followup.send.call_args.args[0].split('預覽摘要：')[1]
        await self.cog.rewards_sync.callback(self.cog,self.inter,club_rank=self.rank10,commit=True,preview_digest=ten_digest)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        digest=await self.preview()
        await self.sync(commit=True,preview_digest=digest)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.mapping)
        await self.cog.rewards_sync.callback(self.cog,self.inter,club_rank=self.rank10)
        fresh_ten=self.inter.followup.send.call_args.args[0].split('預覽摘要：')[1]
        await self.cog.rewards_sync.callback(self.cog,self.inter,club_rank=self.rank10,commit=True,preview_digest=fresh_ten)
        self.assertIn('已套用',self.inter.followup.send.call_args.args[0])
        self.assertEqual(self.cog.ledger.pending_roles(1),[])
        self.channel.send.assert_not_awaited()

    async def test_stale_digest_ids_role_safety_holders_roster_and_permissions_fail_closed(self):
        digest=await self.preview()
        async def rejected():
            await self.sync(commit=True,preview_digest=digest)
            self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        await self.sync(commit=True,preview_digest='bad')
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        role=self.guild.get_role(2500)
        role.permissions=discord.Permissions(view_channel=True);await rejected()
        role.permissions=discord.Permissions.none()
        self.guild.channels=[types.SimpleNamespace(overwrites={role:discord.PermissionOverwrite(send_messages=False)})]
        await rejected();self.guild.channels=[]
        role.managed=True;await rejected();role.managed=False
        role.name='Lv 250 ★5｜俱樂部會員';await rejected();role.name='★5｜俱樂部會員'
        self.additions[250]=999;await rejected();self.additions[250]=2500
        self.guild.get_role(300).id=999;await rejected();self.guild.get_role(999).id=300
        self.member.roles=[role];await rejected();self.member.roles=[]
        self.guild.members.append(types.SimpleNamespace(id=3,bot=True,roles=[role]));await rejected();self.guild.members.pop()
        self.guild.member_count=2;await rejected();self.guild.member_count=0
        self.cog.guard=AsyncMock(return_value=False);self.inter.followup.send.reset_mock()
        await self.cog.rewards_sync.callback(self.cog,self.inter,member_stars=True,commit=True,preview_digest=digest)
        self.inter.followup.send.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_eligible_legacy_new_tiers_reject_including_score_change_after_preview(self):
        roles=[dict(id=r.id,name=r.name) for r in self.roles]
        members=[dict(user=2,roles=[])]
        digest=await self.preview()
        for level in (249,250,299,300,349,350,399,400):
            self.score(2,threshold(level))
            if level in (250,299,350,399):
                with self.assertRaises(ValueError):star_plan(self.cog.ledger,1,roles,members,self.additions)
                await self.sync(commit=True,preview_digest=digest)
                self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
            else:star_plan(self.cog.ledger,1,roles,members,self.additions)
        self.member.add_roles.assert_not_awaited()

    async def test_unreviewed_mapping_entry_points_cannot_bypass_star_confirmation(self):
        await self.cog.reward.callback(self.cog,self.inter,250,self.guild.get_role(2500))
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        self.cog.cfg=self.cog.ledger.configure(1,mode='off')
        await self.cog.rewards_sync.callback(self.cog,self.inter,commit=True)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)
        await self.cog.rewards_sync.callback(self.cog,self.inter,member_stars=True,club_rank=self.rank10,commit=True)
        self.assertEqual(self.cog.ledger.settings(1)['rewards'],self.old)

    async def test_normal_reward_crossovers_and_access_role_replacements_use_factual_notice(self):
        self.cog.cfg=self.cog.ledger.configure(1,rewards=self.mapping)
        for old,new in ((14,15),(29,30),(49,50),(99,100),(149,150),(199,200),(249,250),(299,300),(349,350),(399,400)):
            self.channel.send.reset_mock();self.member.add_roles.reset_mock()
            await fixtures.RankEntryTests.reconcile(self,old,new)
            self.member.add_roles.assert_awaited_once_with(self.guild.get_role(new*10),reason='Con9sole 會員等級')
            sent=self.channel.send.call_args.kwargs
            self.assertIn(REWARD_NAMES[new],sent['embed'].description)
            self.assertNotIn('晉升',sent['embed'].description)
            self.assertNotIn('高級',sent['embed'].description)
            self.assertEqual(sent['allowed_mentions'].to_dict(),{'users':[2],'parse':[]})
            await self.cog.apply_rewards(self.member,(threshold(old),threshold(new)))
            self.assertEqual(self.channel.send.await_count,1)

    async def test_multiple_level_jump_uses_actual_current_tier_not_generic_or_old_title(self):
        self.cog.cfg=self.cog.ledger.configure(1,rewards=self.mapping)
        for old,new in ((9,12),(14,49),(49,76),(99,149),(199,301)):
            self.channel.send.reset_mock()
            self.score(2,threshold(new))
            self.cog.ledger.mark_notice(1,2,old)
            await self.cog.apply_rewards(self.member,(threshold(old),threshold(new)))
            sent=self.channel.send.call_args.kwargs
            self.assertIn(rank_name(threshold(new)),sent['embed'].description)
            self.assertIn(f'Lv.{new}',sent['embed'].description)
            self.assertEqual(bool(sent.get('silent')),new==12)
        self.member.remove_roles.assert_not_awaited()

    async def test_new_star_grants_recheck_zero_permissions_and_overwrites(self):
        self.cog.cfg=self.cog.ledger.configure(1,rewards=self.mapping)
        member=fixtures.MagicMock(spec=discord.Member)
        member.id=2;member.roles=[];member.guild=self.guild
        member.add_roles=AsyncMock();member.remove_roles=AsyncMock()
        for level in (250,350):
            role=self.guild.get_role(level*10)
            for channels,permissions in (([],discord.Permissions(view_channel=True)),
                    ([types.SimpleNamespace(overwrites={role:discord.PermissionOverwrite(view_channel=True)})],discord.Permissions.none())):
                self.guild.channels=channels;role.permissions=permissions
                self.assertFalse(await self.cog._apply_rewards_locked(member,(threshold(level-1),threshold(level))))
                member.add_roles.assert_not_awaited();member.remove_roles.assert_not_awaited()
            self.guild.channels=[];role.permissions=discord.Permissions.none()
        self.channel.send.assert_not_awaited()

    async def test_private_menu_and_rank_card_show_stars_even_without_role_sync(self):
        self.member.id=99;self.member.mention='<@99>';self.inter.user=self.member
        self.cog.bot.get_cog.return_value=None;self.inter.response.defer=AsyncMock()
        for level in (0,4,5,10,15,30,49,50,75,100,150,200,250,300,350,400,500):
            self.score(99,threshold(level))
            with patch('features.collection_milestones.collection_snapshot',return_value=dict(names=[],awards=[],selected=None)):
                for entry in (self.cog.menu_entry,self.cog.rank.callback):
                    if entry==self.cog.menu_entry:await entry(self.inter)
                    else:await entry(self.cog,self.inter)
                    fields={f.name:f.value for f in self.inter.followup.send.call_args.kwargs['embed'].fields}
                    self.assertEqual(fields.get('等級稱號'),rank_name(threshold(level)))
        self.member.add_roles.assert_not_awaited()


class ConfigAgreementTests(unittest.TestCase):
    def test_real_config_verified_additions_and_voice_access_agree(self):
        self.assertEqual(config.MEMBER_STAR_ADDITIONS,{250:1579450646422360116,350:1579450649484202057})
        self.assertTrue(set(config.MEMBER_STAR_ADDITIONS.values())<=set(config.VC_LIMIT_LEVEL_ROLE_IDS))
        self.assertNotIn(config.VERIFIED_ROLE_ID,config.MEMBER_STAR_ADDITIONS.values())
