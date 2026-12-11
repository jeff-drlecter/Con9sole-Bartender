"""Lv75 retirement across persisted settings, operator entries and historical input."""
import json
import types
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
import test_level_club_ranks as fixtures
from cogs.community_levels import replacement_preflight
from core.sqlite_storage import connect_sqlite
from features.community_levels import (Ledger, REWARD_NAMES, LEVEL_TEMPLATES,
    effective_rewards, rank_name, next_rank, threshold)
from features.level_baseline import build_manifest, role_mapping
from features.level_intake import normalize
from features.level_migration import validate_snapshot
from features.level_role_drill import restore


class RetiredRankTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.RankEntryTests.asyncSetUp(self)
        self.saved = {**self.mapping, '75': 750}
        self.cog.cfg = self.cog.ledger.configure(1, rewards=self.saved,
            level_templates={**LEVEL_TEMPLATES, '75': 'RETIRED CUSTOM {user.ping}'})

    async def asyncTearDown(self):
        await fixtures.RankEntryTests.asyncTearDown(self)

    async def test_saved_row_survives_restart_and_startup_repair_without_retired_role(self):
        self.cog.ledger.adjust(1, 2, 99, threshold(75), 'existing score', 100)
        self.cog.ledger.mark_notice(1, 2, 75)
        self.cog.ledger = Ledger(self.cog.ledger.path)
        self.cog.cfg = self.cog.ledger.settings(1)
        self.assertEqual(self.cog.cfg['rewards'], self.saved)
        self.assertEqual(self.cog.cfg['level_templates']['75'], 'RETIRED CUSTOM {user.ping}')
        self.assertEqual(replacement_preflight(self.guild, self.saved), effective_rewards(self.mapping))
        with self.assertRaises(ValueError):
            replacement_preflight(self.guild, {k:v for k,v in self.saved.items() if k != '30'})
        self.cog.bot.get_guild.return_value = self.guild
        self.cog.bot.is_ready.return_value = True
        self.guild.get_member = lambda uid: self.member if uid == 2 else None
        with patch('config.GUILD_ID', 1):
            await self.cog.on_ready()
            await self.cog.repair_pending()
        self.member.add_roles.assert_awaited_once_with(self.guild.get_role(500), reason='Con9sole 會員等級')
        self.member.remove_roles.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.cog.ledger.pending_roles(1), [])
        self.assertEqual(self.cog.ledger.settings(1)['rewards'], self.saved)

    async def test_text_entry_crosses_75_as_ordinary_level_without_ping_or_role_change(self):
        member = MagicMock(spec=discord.Member)
        member.id = 2; member.roles = [self.guild.get_role(500)]; member.guild = self.guild
        member.bot = False; member.premium_since = None
        member.mention = '<@2>'; member.display_name = 'member'; member.name = 'member'; member.global_name = None
        member.joined_at = datetime.fromtimestamp(50, timezone.utc)
        member.add_roles = AsyncMock(); member.remove_roles = AsyncMock()
        self.guild.get_member = lambda uid: member if uid == 2 else None
        self.guild.fetch_member = AsyncMock(return_value=member)
        self.cog.ledger.adjust(1, 2, 99, threshold(75)-1, 'existing score', 100)
        self.cog.ledger.mark_notice(1, 2, 74)
        message = types.SimpleNamespace(id=500, guild=self.guild, author=member,
            channel=types.SimpleNamespace(id=200, parent_id=None, category_id=None),
            content='synthetic message', attachments=[], created_at=datetime.fromtimestamp(1000, timezone.utc))
        with patch('config.GUILD_ID', 1), patch('features.daily_bar.get_daily_bar_task', return_value=types.SimpleNamespace(key='activity')):
            await self.cog.on_message(message)
            await self.cog.on_message(message)
        self.assertEqual(self.cog.ledger.profile(1, 2)['total'], threshold(75))
        member.add_roles.assert_not_awaited(); member.remove_roles.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.call_args.kwargs
        self.assertNotIn('embed', sent)
        self.assertIn('Lv.75', sent['content'])
        self.assertNotIn('RETIRED', sent['content'])
        self.assertNotIn('<@', sent['content'])
        self.assertEqual(sent['allowed_mentions'].to_dict(), {'parse': []})

    async def test_75_has_no_milestone_notice_but_30_stays_a_reward(self):
        self.cog.cfg = self.cog.ledger.configure(1, announcement_mode='milestones')
        self.member.roles = [self.guild.get_role(500)]
        await fixtures.RankEntryTests.reconcile(self, 74, 75)
        self.member.add_roles.assert_not_awaited(); self.member.remove_roles.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.member.roles = []
        with connect_sqlite(self.cog.ledger.path) as db:
            db.execute('DELETE FROM notice_state WHERE guild=1 AND user=2')
        await fixtures.RankEntryTests.reconcile(self, 29, 30)
        self.member.add_roles.assert_awaited_once_with(self.guild.get_role(300), reason='Con9sole 會員等級')
        self.assertIn('俱樂部會員', self.channel.send.call_args.kwargs['embed'].description)
        self.assertIn('30', self.cog.cfg['rewards'])

    async def test_reward_command_cannot_reintroduce_75(self):
        await self.cog.reward.callback(self.cog, self.inter, 75, self.guild.get_role(500))
        self.assertIn('已併入', self.inter.followup.send.call_args.args[0])
        self.assertEqual(self.cog.ledger.settings(1)['rewards'], self.saved)
        self.member.add_roles.assert_not_awaited(); self.channel.send.assert_not_awaited()

    async def test_retired_announcement_cannot_be_reconfigured(self):
        before = self.cog.ledger.settings(1)
        await self.cog.announcements.callback(self.cog, self.inter, types.SimpleNamespace(value='all'), 'test', 75)
        self.assertIn('已併入', self.inter.followup.send.call_args.args[0])
        self.assertEqual(self.cog.ledger.settings(1), before)

    async def test_all_sync_entries_ignore_retired_role_and_preserve_its_saved_row(self):
        for variant in ('default', 'entry', 'club', 'stars'):
            with self.subTest(variant=variant):
                old = dict(self.saved)
                options = {}
                if variant == 'entry':
                    old.pop('1'); options['entry_rank'] = self.guild.get_role(10)
                elif variant == 'club':
                    old.pop('10'); options['club_rank'] = self.guild.get_role(100)
                elif variant == 'stars':
                    old.pop('250'); old.pop('350'); options['member_stars'] = True
                self.cog.cfg = self.cog.ledger.configure(1, mode='off', rewards=old,
                    entry_rank_migration=None, club_rank_migration=None, member_stars_migration=None)
                with patch.object(config, 'MEMBER_STAR_ADDITIONS', {250: 2500, 350: 3500}):
                    await self.cog.rewards_sync.callback(self.cog, self.inter, **options)
                    text = self.inter.followup.send.call_args.args[0]
                    self.assertNotIn('Lv75', text)
                    if variant != 'default': options['preview_digest'] = text.split('預覽摘要：')[1]
                    await self.cog.rewards_sync.callback(self.cog, self.inter, commit=True, **options)
                self.assertEqual(self.cog.ledger.settings(1)['rewards'], self.saved)
        self.member.add_roles.assert_not_awaited(); self.member.remove_roles.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_old_migration_markers_do_not_block_fresh_entry_or_club_review(self):
        for flag, level, key in (('entry_rank', 1, 'entry_rank_migration'), ('club_rank', 10, 'club_rank_migration')):
            self.cog.cfg = self.cog.ledger.configure(1, **{key:dict(mapping=self.saved, digest='historical')})
            await self.cog.rewards_sync.callback(self.cog, self.inter, **{flag:self.guild.get_role(level*10)})
            text = self.inter.followup.send.call_args.args[0]
            self.assertIn('預覽摘要：', text)
            await self.cog.rewards_sync.callback(self.cog, self.inter, commit=True,
                preview_digest=text.split('預覽摘要：')[1], **{flag:self.guild.get_role(level*10)})
            self.assertIn('已套用', self.inter.followup.send.call_args.args[0])
        self.assertEqual(self.cog.ledger.settings(1)['rewards'], self.saved)

    async def test_drill_preview_and_restart_restore_nonretired_role_with_old_mapping(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='off')
        self.member.roles = [self.guild.get_role(500)]
        self.member.joined_at = datetime.fromtimestamp(1000, timezone.utc)
        self.guild.fetch_member = AsyncMock(return_value=self.member)
        await self.cog.role_drill_command.callback(self.cog, self.inter, self.member)
        self.assertIn('只讀預覽', self.inter.followup.send.call_args.args[0])
        marker = dict(state='pending', mapping=self.saved, roles=[500], user=2, joined_at=1000)
        self.member.roles = []
        async def add(*roles, **kwargs): self.member.roles.extend(roles)
        self.member.add_roles.side_effect = add
        result = await restore(self.guild, self.cog.ledger, marker, lambda r, me: True)
        self.assertEqual(result['state'], 'restored')
        self.member.add_roles.assert_awaited_once_with(self.guild.get_role(500), reason='Con9sole 測試角色還原')
        self.assertEqual(self.cog.ledger.settings(1)['rewards'], self.saved)

    async def test_old_75_drill_is_held_without_granting_or_removing_anything(self):
        for field in ('roles', 'grant_intent', 'stale_grants'):
            marker = dict(state='pending', mapping=self.saved, roles=[500], user=2, joined_at=1000)
            marker[field] = [750]
            self.cog.ledger.configure(1, role_drill=marker)
            with self.assertRaisesRegex(ValueError, 'manual recovery'):
                await restore(self.guild, self.cog.ledger, marker, lambda r, me: True)
            self.assertEqual(self.cog.ledger.settings(1)['role_drill'], marker)
        self.member.add_roles.assert_not_awaited(); self.member.remove_roles.assert_not_awaited()


class HistoricalFidelityTests(unittest.TestCase):
    def test_original_75_input_and_role_floor_are_not_reinterpreted_as_50(self):
        xp = threshold(75)
        raw = json.dumps([dict(user_id=10, total_xp=xp, level=75)]).encode()
        rows, _ = normalize(raw, 'json', {'columns':{k:k for k in ('user_id','total_xp','level')}})
        self.assertEqual((rows[10]['level'], rows[10]['total_xp']), (75, xp))
        snapshot = dict(schema=1, source='amari', guild_id=1, captured_at='2026-11-06T15:00:00Z',
            cutover_at='2026-11-06T15:00:00Z', source_frozen_at='2026-11-06T15:00:00Z',
            weekly_period='original', users=[dict(user_id=10,total_xp=xp,level=75,level_xp=0,weekly_xp=17)])
        validated = validate_snapshot(snapshot, guild=1, roster_ids=[10], expected_count=1)
        self.assertEqual(validated['rows'][0]['total_xp'], xp)
        roles = [dict(id=level*10, name=(name if level>=50 else f'Lv {level} {name}'))
                 for level, name in REWARD_NAMES.items()]
        roles.append(dict(id=750, name='Lv 75 資深會員'))
        self.assertEqual(role_mapping(roles)[75], 750)
        manifest = build_manifest(1,99,[dict(id=10,aliases=['synthetic'],roles=[750])],roles,[],100,'fixture')
        self.assertEqual(manifest['role_mapping']['75'],750)
        self.assertEqual(manifest['rows'][0]['baseline'],xp)
        self.assertEqual(manifest['rows'][0]['role_level'],75)
        self.assertNotIn(75, role_mapping(roles, include_retired=False))
        self.assertNotIn(75, REWARD_NAMES)
        self.assertEqual(rank_name(xp),rank_name(threshold(50)))
        self.assertEqual(next_rank(threshold(74)), (100,'★2｜俱樂部會員',threshold(100)-threshold(74)))
        self.assertIn(1322903114696622122, config.VC_LIMIT_LEVEL_ROLE_IDS)
        self.assertNotIn(1363122324064305232, config.VC_LIMIT_LEVEL_ROLE_IDS)
