import asyncio
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from features.community_levels import Ledger, battle_identity, calendar, level_for, next_rank, threshold
from cogs.community_levels import CommunityLevels, eligible, voice_members, guide_starter_id
from core.sqlite_storage import connect_sqlite


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'levels.sqlite3'
        self.store=Ledger(self.path)
        self.store.configure(1,mode='preview')

    def tearDown(self): self.tmp.cleanup()

    def test_off_and_restart_and_no_cross_guild_leak(self):
        self.assertIsNone(self.store.award(2,10,'text','m1',100))
        self.assertEqual(self.store.award(1,10,'text','m1',100),(0,1))
        self.assertEqual(Ledger(self.path).profile(1,10)['total'],1)
        self.assertEqual(self.store.profile(2,10)['total'],0)

    def test_shared_cooldown_receipt_consumed_during_cooldown_and_restart(self):
        self.store.award(1,10,'text','m1',100)
        self.assertIsNone(self.store.award(1,10,'activity','m2',110))
        self.assertIsNone(Ledger(self.path).award(1,10,'activity','m2',180))
        self.assertEqual(self.store.award(1,10,'activity','m3',180),(1,2))
        self.assertEqual(self.store.profile(1,10)['activity'],1)

    def test_concurrent_writers_and_daily_cap(self):
        self.store.configure(1,activity_daily_cap=1)
        def award(_): return Ledger(self.path).award(1,10,'activity','same',100)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(award,range(4)))
        self.assertEqual(sum(r is not None for r in results),1)
        self.assertIsNone(self.store.award(1,10,'activity','next',200))
        self.assertIsNotNone(self.store.award(1,10,'activity','tomorrow',100+86400))

    def test_default_bot_path_uses_text_cooldown_without_extra_daily_cap(self):
        for i in range(65):
            self.assertIsNotNone(self.store.award(1,10,'activity',f'bot{i}',100+i*60))
        self.assertIsNone(self.store.award(1,10,'text','text-too-soon',100+64*60+59))
        self.assertIsNotNone(self.store.award(1,10,'text','text-ready',100+65*60))
        self.assertIsNotNone(self.store.award(1,10,'voice','voice',100+65*60))
        self.assertIsNone(self.store.award(1,10,'voice','voice-early',100+65*60+299))
        self.assertIsNotNone(self.store.award(1,10,'voice','voice-ready',100+65*60+300))

    def test_booster_voice_is_independent_and_weekly_admin_points_excluded(self):
        self.assertEqual(self.store.award(1,10,'text','m1',100,multiplier=2),(0,2))
        self.assertEqual(self.store.award(1,10,'voice','v1',101,multiplier=2),(2,27))
        self.store.adjust(1,10,99,100,'correction',102)
        self.assertEqual(self.store.leaderboard(1,calendar(100)[1]),[(10,27)])
        self.assertEqual(self.store.leaderboard(1,calendar(100+8*86400)[1]),[])

    def test_curve_boundaries_and_import_level_baseline_preserves_earned(self):
        for level in [0,1,5,15,100,400,10000]:
            self.assertEqual(level_for(threshold(level)),level)
            if level: self.assertEqual(level_for(threshold(level)-1),level-1)
        self.store.award(1,10,'text','m1',100)
        self.assertEqual(self.store.import_levels(1,[(10,15)],100),1)
        self.assertEqual(self.store.profile(1,10)['total'],1)
        self.store.import_levels(1,[(10,15)],100,commit=True)
        self.assertEqual(self.store.profile(1,10)['total'],threshold(15)+1)
        with self.assertRaises(ValueError): self.store.import_levels(1,[(10,15)],100,commit=True)

    def test_next_different_title_skips_repeated_names_and_has_exact_xp(self):
        for level, target, title in (
                (0,1,'俱樂部新朋友'), (1,5,'俱樂部新秀'), (5,10,'俱樂部熟客'),
                (10,15,'俱樂部會員'), (15,50,'★1｜俱樂部會員'),
                (30,50,'★1｜俱樂部會員'), (50,100,'★2｜俱樂部會員'),
                (75,100,'★2｜俱樂部會員'), (399,400,'★8｜俱樂部會員')):
            with self.subTest(level=level):
                total=threshold(level)
                self.assertEqual(next_rank(total),(target,title,threshold(target)-total))
                self.assertEqual(next_rank(threshold(target)-1),(target,title,1))
        for level in (400,401,10000):
            self.assertIsNone(next_rank(threshold(level)))

    def test_import_validation_is_atomic_and_bindings_are_scoped(self):
        for rows in [[],[(10,5),(10,6)],[(10,-1)]]:
            with self.assertRaises(ValueError): self.store.import_levels(1,rows,100,commit=True)
        self.assertEqual(self.store.profile(1,10)['total'],0)
        self.store.bind(1,20,'example',10)
        self.assertEqual(self.store.resolve(1,20,'example'),10)
        self.assertIsNone(self.store.resolve(2,20,'example'))
        self.assertIsNone(self.store.resolve(1,21,'example'))

    def test_calendar_is_hong_kong_monday(self):
        from datetime import datetime,timezone
        before=datetime(2026,11,8,15,59,tzinfo=timezone.utc).timestamp()
        self.assertEqual(calendar(before)[1],'2026-W45')
        self.assertEqual(calendar(before+60)[1],'2026-W46')

    def test_durable_repair_queue_backoff_and_newer_version_not_cleared(self):
        self.store.configure(1,mode='active')
        self.store.award(1,10,'text','first',100)
        self.store.award(1,11,'text','other',100)
        self.assertEqual(self.store.pending_roles(1,1,now=100),[(10,1,0)])
        self.store.defer_repair(1,10,100)
        self.assertEqual(Ledger(self.path).pending_roles(1,1,now=101),[(11,1,0)])
        self.store.award(1,10,'text','second',200)
        self.store.mark_repaired(1,10,1)
        self.assertIn((10,2,0),self.store.pending_roles(1,now=300))
        self.store.mark_repaired(1,10,2)
        self.assertNotIn(10,[r[0] for r in self.store.pending_roles(1,now=300)])

    def test_personal_rank_and_paginated_total_board_have_stable_ties(self):
        for uid in range(10,22):self.store.award(1,uid,'text',f'm{uid}',100)
        self.assertEqual(self.store.rank_position(1,10),1)
        self.assertEqual(self.store.rank_position(1,21),12)
        self.assertEqual(self.store.leaderboard(1,page=2),[(20,1),(21,1)])
        self.assertIsNone(self.store.rank_position(1,999))

    def test_battle_parser_handles_player_pet_death_and_ignores_unrelated(self):
        header={'author':{'name':'example'},'description':'<@10> (Member)'}
        result={'title':'Tharok the Vaultwarden attack!','fields':[{'name':'You','value':'HP: 10\nDamage Taken: 10'}]}
        self.assertEqual(battle_identity([header,result]),(10,'example'))
        self.assertEqual(battle_identity([{'description':"*example's pet attacking*"},result]),(None,'example'))
        result['fields']=[];result['description']='You tried attacking Tharok but they killed you.'
        self.assertEqual(battle_identity([header,result]),(10,'example'))
        self.assertIsNone(battle_identity([header,{'title':'Inventory','description':'Damage Taken'}]))
        self.assertIsNone(battle_identity([dict(header,description='<@10> <@11>'),result]))

    def test_real_game_card_projections_with_player_identity_redacted(self):
        # Captured via OFF diagnostics on 2026-11-07; account identity replaced.
        normal=[{'title':'player','description':'<@10> (👑 Member)\n⬆️ **Level:** 100\n\n🔶 **Experience:** 999 / 999'},
            {'title':'Tharok the Vaultwarden attack!','fields':[
                {'name':'You','value':'\n**❤️ HP:** 10,168 / 19,488\n**🗡️ Damage Taken:** 1,966\n\n','inline':False},
                {'name':'Tharok the Vaultwarden','value':'\n**❤️ HP:** 4,850,898 / 6,425,000\n**🗡️ Damage Taken:** 139,773','inline':False}]}]
        pet=[{'title':'Emerald Whelp 🐾','description':"*player's pet attacking*\n⬆️ **Level:** 10\n\nEmerald Whelp (* Epic*)"},
            {'title':'Tharok the Vaultwarden attack!','description':'**You casted 🐾 Emerald Whelp Attack**!\n',
             'fields':[{'name':'Tharok the Vaultwarden','value':'\n**❤️ HP:** 4,388,298 / 6,425,000\n**🗡️ Damage Taken:** 462,600','inline':False}]}]
        self.assertEqual(battle_identity(normal),(10,'player'))
        self.assertEqual(battle_identity(pet),(None,'player'))
        pet[0]['description']='<@11>\n'+pet[0]['description']
        self.assertNotEqual(battle_identity(pet),(None,'player'))

    def test_event_proof_reads_only_recorded_awards_and_stays_guild_scoped(self):
        self.store.award(1,10,'activity','m:123',100)
        self.assertEqual(self.store.event_proof(1,'m:123'),(10,1,100))
        self.assertIsNone(self.store.event_proof(2,'m:123'))
        self.assertIsNone(self.store.event_proof(1,'m:456'))


class GuideLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'guide.sqlite3'
        self.store = Ledger(self.path)
        self.store.start_guide_bonus(1, 100)
        self.store.configure(1, mode='preview')

    def tearDown(self):
        self.tmp.cleanup()

    def test_extra_fifty_is_fixed_earned_text_and_ignores_engagement_cooldown(self):
        self.assertEqual(self.store.award(1, 10, 'text', 'm:1000', 101, multiplier=2), (0, 2))
        self.assertEqual(self.store.guide_bonus(1, 10, 1000, 101), (2, 52))
        self.assertIsNone(self.store.award(1, 10, 'text', 'reply', 102))
        self.assertEqual(self.store.guide_bonus(1, 10, 1001, 102), (52, 102))
        self.assertEqual(self.store.profile(1, 10), dict(total=102, text=102, activity=0, voice=0, imported=0))
        self.assertEqual(self.store.leaderboard(1, calendar(101)[1]), [(10, 102)])
        self.assertEqual(self.store.daily_task_count(1, 10, 'text', 200), 1)
        self.assertEqual(self.store.engagement_events(1, 0, 200), [('m:1000', 10, 101)])
        self.assertEqual(set(self.store.engagement_inventory(1, 0, 200)['retained']), {'m:1000'})
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM adjustments').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM role_jobs').fetchone()[0], 0)

    def test_first_start_cutoff_is_durable_and_off_or_old_items_never_award(self):
        self.assertEqual(Ledger(self.path).start_guide_bonus(1, 200)['guide_bonus_started_at'], 100)
        self.assertIsNone(self.store.guide_bonus(1, 10, 1000, 99))
        self.assertIsNone(self.store.guide_bonus(2, 10, 1000, 101))
        self.store.configure(1, mode='off')
        self.assertIsNone(self.store.guide_bonus(1, 10, 1001, 101))
        self.store.configure(1, mode='preview', cutover_at=110)
        self.assertIsNone(self.store.guide_bonus(1, 10, 1002, 109))
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM guide_receipts').fetchone()[0], 0)
        self.assertEqual(self.store.guide_bonus(1, 10, 1003, 110), (0, 50))

    def test_concurrent_restart_replay_and_receipt_pruning_remain_once_per_thread(self):
        def award(_):
            return Ledger(self.path).guide_bonus(1, 10, 1000, 101)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(award, range(8)))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.store.award(1, 10, 'text', 'prune-short-receipts', 101 + 8 * 86400)
        # Migration may prune xp_events; the independent durable thread receipt survives.
        with connect_sqlite(self.path) as db:
            db.execute('DELETE FROM receipts')
            db.execute('DELETE FROM xp_events')
        self.assertIsNone(Ledger(self.path).guide_bonus(1, 10, 1000, 101))
        self.assertIsNone(Ledger(self.path).guide_bonus(1, 11, 1000, 101))
        self.assertEqual(self.store.profile(1, 10)['total'], 51)
        self.assertEqual(self.store.profile(1, 11)['total'], 0)

    def test_active_roles_weekly_boundary_and_membership_reset_do_not_reaward(self):
        stamp = datetime(2026, 12, 6, 15, 59, tzinfo=timezone.utc).timestamp()
        self.store.configure(1, mode='active')
        self.assertEqual(self.store.guide_bonus(1, 10, 1000, stamp), (0, 50))
        self.assertEqual(self.store.pending_roles(1), [(10, 50, 0)])
        self.assertEqual(self.store.guide_bonus(1, 10, 1001, stamp + 60), (50, 100))
        self.assertEqual(self.store.leaderboard(1, calendar(stamp)[1]), [(10, 50)])
        self.assertEqual(self.store.leaderboard(1, calendar(stamp + 60)[1]), [(10, 50)])
        self.store.ensure_membership(1, 10, stamp - 100, stamp)
        self.store.member_left(1, 10, stamp + 70, stamp - 100)
        self.store.ensure_membership(1, 10, stamp + 100, stamp + 100)
        self.assertIsNone(Ledger(self.path).guide_bonus(1, 10, 1000, stamp))
        self.assertEqual(self.store.profile(1, 10)['total'], threshold(5))

    def test_failed_transaction_rolls_back_receipt_and_all_accounting(self):
        with connect_sqlite(self.path) as db:
            db.execute("CREATE TRIGGER fail_guide BEFORE INSERT ON periods BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.guide_bonus(1, 10, 1000, 101)
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM guide_receipts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM xp_events').fetchone()[0], 0)
            db.execute('DROP TRIGGER fail_guide')
        self.assertEqual(self.store.profile(1, 10)['total'], 0)
        self.assertEqual(self.store.guide_bonus(1, 10, 1000, 101), (0, 50))


class GuideCogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cog = CommunityLevels(MagicMock())
        self.cog.ledger = Ledger(Path(self.tmp.name) / 'db')
        self.cog.ledger.start_guide_bonus(1, 100)
        self.cog.cfg = self.cog.ledger.configure(1, mode='preview')
        self.guild = types.SimpleNamespace(id=1)
        self.member = MagicMock(spec=discord.Member)
        self.member.id, self.member.bot, self.member.roles = 10, False, []
        self.member.guild, self.member.premium_since = self.guild, None
        self.member.joined_at = datetime.fromtimestamp(50, timezone.utc)
        self.guild.get_member = lambda uid: self.member if uid == 10 else None
        self.forum = MagicMock(spec=discord.ForumChannel)
        self.forum.id, self.forum.guild = 30, self.guild
        self.thread = MagicMock(spec=discord.Thread)
        self.thread.id, self.thread.owner_id = 1000, 10
        self.thread.parent_id, self.thread.category_id = 30, 40
        self.thread.parent, self.thread.guild = self.forum, self.guild
        self.thread.type = discord.ChannelType.public_thread
        self.thread.created_at = datetime.fromtimestamp(101, timezone.utc)
        self.message = types.SimpleNamespace(id=1000, author=self.member, channel=self.thread,
            guild=self.guild, type=discord.MessageType.default, webhook_id=None, content='合成攻略',
            attachments=[], created_at=self.thread.created_at)
        self.thread.starter_message = None
        self.thread.fetch_message = AsyncMock(return_value=self.message)
        self.cog.apply_rewards = AsyncMock()
        self.cog.task_credit = AsyncMock()
        self.patches = (patch('config.GUILD_ID', 1), patch('config.GAME_GUIDE_FORUM_IDS', frozenset({30})))
        for p in self.patches: p.start()

    async def asyncTearDown(self):
        for p in self.patches: p.stop()
        self.tmp.cleanup()

    async def test_both_discord_creation_entry_points_concurrent_and_replayed(self):
        await asyncio.gather(self.cog.on_message(self.message), self.cog.on_thread_create(self.thread))
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 51)
        self.thread.starter_message = self.message
        await self.cog.on_thread_create(self.thread)
        await self.cog.on_message(self.message)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 51)
        self.cog.apply_rewards.assert_not_awaited()

    async def test_thread_create_without_message_event_and_booster_fixed_bonus(self):
        self.member.premium_since = self.thread.created_at
        await self.cog.on_thread_create(self.thread)
        self.thread.fetch_message.assert_awaited_once_with(1000)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 52)
        self.assertEqual(self.cog.ledger.event_proof(1, 'guide:1000'), (10, 50, 101))

    async def test_active_combines_transition_once_and_bonus_does_not_complete_extra_task(self):
        self.cog.cfg = self.cog.ledger.configure(1, mode='active')
        with patch('features.daily_bar.get_daily_bar_task', return_value=types.SimpleNamespace(key='text')):
            await self.cog.on_thread_create(self.thread)
        self.cog.apply_rewards.assert_awaited_once_with(self.member, (0, 51))
        self.cog.task_credit.assert_awaited_once()
        self.assertEqual(self.cog.ledger.daily_task_count(1, 10, 'text', 200), 1)
        self.assertEqual(self.cog.ledger.pending_roles(1), [(10, 51, 0)])

    async def test_cooldown_blocked_normal_starter_still_earns_bonus(self):
        self.cog.ledger.award(1, 10, 'text', 'other', 100)
        await self.cog.on_thread_create(self.thread)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 51)
        self.cog.task_credit.assert_not_awaited()

    async def test_replies_and_edits_never_get_guide_bonus(self):
        self.message.id = 1001
        await self.cog.on_message(self.message)
        await self.cog.on_raw_message_edit(types.SimpleNamespace(guild_id=1, channel_id=1000, message_id=1000))
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 1)

    async def test_old_starter_and_old_thread_join_never_backfilled(self):
        self.message.created_at = self.thread.created_at = datetime.fromtimestamp(99, timezone.utc)
        await self.cog.on_thread_create(self.thread)
        self.thread.fetch_message.assert_not_awaited()
        await self.cog.on_message(self.message)
        self.assertIsNone(self.cog.ledger.event_proof(1, 'guide:1000'))
        self.assertNotIn('on_thread_join', CommunityLevels.__dict__)

    async def test_exclusions_and_off_preserve_existing_text_gate(self):
        for changes in (dict(mode='off'), dict(mode='preview', excluded_channels=[30]),
                        dict(mode='preview', excluded_channels=[40]), dict(mode='preview', excluded_channels=[1000]),
                        dict(mode='preview', excluded_channels=[], excluded_roles=[20])):
            self.cog.cfg = self.cog.ledger.configure(1, **changes)
            self.member.roles = [types.SimpleNamespace(id=20)]
            await self.cog.on_message(self.message)
            await self.cog.on_thread_create(self.thread)
            self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 0)

    async def test_private_normal_or_unverified_forum_and_spoofs_do_not_get_bonus(self):
        for change, value in (('type', discord.ChannelType.private_thread), ('parent_id', 31), ('owner_id', 11)):
            original = getattr(self.thread, change)
            setattr(self.thread, change, value)
            self.assertIsNone(guide_starter_id(self.message))
            setattr(self.thread, change, original)
        for field, value in (('webhook_id', 999), ('type', discord.MessageType.thread_starter_message)):
            original = getattr(self.message, field)
            setattr(self.message, field, value)
            self.assertIsNone(guide_starter_id(self.message))
            setattr(self.message, field, original)
        self.member.bot = True
        self.assertIsNone(guide_starter_id(self.message))
        self.member.bot = False
        self.thread.parent = MagicMock(spec=discord.TextChannel)
        self.thread.parent.id = 30
        self.assertIsNone(guide_starter_id(self.message))
        self.thread.parent = self.forum
        self.forum.id = 31  # A normal forum cannot spoof eligibility by its name.
        self.forum.name = 'fc27-攻略庫'
        await self.cog.on_message(self.message)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 1)

    async def test_unverified_author_allowed_under_existing_text_policy_and_attachments_count(self):
        self.member.roles = []
        self.message.content, self.message.attachments = '', [object()]
        await self.cog.on_message(self.message)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 51)

    async def test_empty_missing_foreign_and_pre_membership_starters_fail_closed(self):
        self.message.content = ''
        await self.cog.on_message(self.message)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 0)
        self.thread.fetch_message.side_effect = discord.NotFound(MagicMock(status=404, reason='missing'), 'missing')
        await self.cog.on_thread_create(self.thread)
        self.message.content = '合成攻略'
        self.guild.id = 2
        await self.cog.on_message(self.message)
        self.guild.id = 1
        self.member.joined_at = datetime.fromtimestamp(102, timezone.utc)
        await self.cog.on_message(self.message)
        self.assertEqual(self.cog.ledger.profile(1, 10)['total'], 0)


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def test_activity_check_never_reads_history_without_both_permissions(self):
        self.cog.guard=AsyncMock(return_value=True)
        inter=types.SimpleNamespace(guild_id=1,user=types.SimpleNamespace(),followup=types.SimpleNamespace(send=AsyncMock()))
        channel=MagicMock(spec=discord.Thread)
        channel.guild=self.guild
        self.cog.bot.get_channel.return_value=channel
        for view,history in [(False,True),(True,False)]:
            channel.permissions_for.return_value=types.SimpleNamespace(view_channel=view,read_message_history=history)
            await self.cog.activity_check.callback(self.cog,inter)
        channel.history.assert_not_called()

    async def test_application_response_identity_rejects_incoming_webhook_spoofs(self):
        from cogs.community_levels import original_bot_message
        msg=types.SimpleNamespace(author=types.SimpleNamespace(bot=True,id=20),webhook_id=20,application_id=20)
        self.assertTrue(original_bot_message(msg))
        for app,webhook,author in [(None,20,20),(20,21,20),(21,21,20),(20,20,21)]:
            msg.application_id, msg.webhook_id, msg.author.id=app,webhook,author
            self.assertFalse(original_bot_message(msg))
        msg.webhook_id=None
        self.assertTrue(original_bot_message(msg))
        msg.author.bot=False
        self.assertFalse(original_bot_message(msg))

    async def test_ready_restores_only_live_same_guild_threads_and_continues_after_failure(self):
        active=MagicMock(spec=discord.Thread)
        active.guild=types.SimpleNamespace(id=1)
        active.archived=False
        active.join=AsyncMock()
        archived=MagicMock(spec=discord.Thread)
        archived.guild=types.SimpleNamespace(id=1)
        archived.archived=True
        archived.join=AsyncMock()
        foreign=MagicMock(spec=discord.Thread)
        foreign.guild=types.SimpleNamespace(id=2)
        foreign.archived=False
        foreign.join=AsyncMock()
        self.cog.cfg['sources']=[{'bot':20,'channel':i} for i in (30,31,32,33)]
        self.cog.bot.get_channel=lambda cid:{30:archived,32:foreign,33:active}.get(cid)
        self.cog.bot.fetch_channel=AsyncMock(side_effect=discord.NotFound(MagicMock(status=404,reason='missing'),'missing'))
        await self.cog.on_ready()
        active.join.assert_awaited_once()
        archived.join.assert_not_awaited()
        foreign.join.assert_not_awaited()
        self.assertTrue(self.cog.gateway_confirmed)

    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.cog=CommunityLevels(MagicMock())
        self.cog.ledger=Ledger(Path(self.tmp.name)/'db')
        self.cog.cfg=self.cog.ledger.configure(1,mode='preview',sources=[{'bot':20,'channel':30}])
        self.guild=types.SimpleNamespace(id=1)
        self.member=types.SimpleNamespace(id=10,name='example',bot=False,roles=[],guild=self.guild,premium_since=None)
        self.guild.get_member=lambda uid:self.member if uid==10 else None
        self.channel=types.SimpleNamespace(id=30,parent_id=None,category_id=None)
        self.config_patch=patch('config.GUILD_ID',1);self.config_patch.start()

    async def asyncTearDown(self):
        self.config_patch.stop(); self.tmp.cleanup()

    async def test_self_menu_and_explicit_rank_share_balance_after_settlement(self):
        from datetime import datetime, timezone
        from features.daily_checkin import CheckinStore
        from features.drink_views import MemberCardView
        store=CheckinStore(Path(self.tmp.name)/'checkin.sqlite3')
        store.claim(1,10,100,datetime(2026,12,2,tzinfo=timezone.utc))
        with patch('features.daily_checkin.secrets.randbelow',return_value=0):
            store.play_dice(1,10,101,'big',5)
        self.cog.bot.get_cog=lambda name:types.SimpleNamespace(store=store) if name=='DailyCheckin' else None
        self.member.mention='<@10>'
        self.member.display_avatar=discord.Asset(state=None,
            url='https://cdn.discordapp.com/avatars/10/synthetic.png',key='synthetic',animated=False)
        cards=[]
        with patch('features.collection_milestones.collection_snapshot',return_value={
                'names':[],'awards':[],'selected':None}):
            for target in (None,self.member):
                inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=self.member,
                    response=types.SimpleNamespace(defer=AsyncMock()),followup=types.SimpleNamespace(send=AsyncMock()))
                inter.app_permissions = discord.Permissions(attach_files=True)
                if target is None:await self.cog.menu_entry(inter)
                else:await self.cog.rank.callback(self.cog,inter,target)
                inter.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
                sent=inter.followup.send.call_args.kwargs
                self.assertTrue(sent['ephemeral'])
                self.assertIsInstance(sent['view'],MemberCardView)
                banner, = sent['files']
                self.assertEqual(sent['embed'].image.url, f'attachment://{banner.filename}')
                self.assertEqual(sent['allowed_mentions'].to_dict()['parse'],[])
                from features.game_id_ui import ManageButton
                self.assertTrue(any(isinstance(b, ManageButton) and b.owner == 10 for b in sent['view'].children))
                fields={field.name:field.value for field in sent['embed'].fields}
                self.assertEqual(fields['🪙 俱樂部幣餘額'],'5 俱樂部幣')
                self.assertEqual(sent['embed'].thumbnail.url,self.member.display_avatar.url)
                self.assertIn('距離 Lv.1 還差 **1 XP**',sent['embed'].description)
                self.assertEqual(fields['下一個不同稱號'],'Lv.1 · 俱樂部新朋友\n還差 1 XP')
                cards.append(sent['embed'].to_dict())
        self.assertEqual(cards[0],cards[1])

    async def test_card_level_boundaries_last_title_and_member_facing_mode_notes(self):
        self.member.mention='<@10>'
        self.cog.bot.get_cog=lambda name:None
        inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=self.member)
        with patch('features.collection_milestones.collection_snapshot',return_value={
                'names':['合成收藏'],'awards':[],'selected':None}):
            for level in (0,1,2,15,30,50,75,399,400,401):
                for total in {threshold(level),threshold(level+1)-1}:
                    with self.subTest(level=level,total=total):
                        profile=dict(total=total,text=0,activity=0,voice=0,imported=0)
                        with patch.object(self.cog.ledger,'profile',return_value=profile):
                            card=await self.cog.member_card(inter)
                        embed=card['embed']
                        self.assertIn(f'距離 Lv.{level+1} 還差 **{threshold(level+1)-total:,} XP**',embed.description)
                        fields={f.name:f.value for f in embed.fields}
                        if level>=400:
                            self.assertNotIn('下一個不同稱號',fields)
                            self.assertIn('仍可繼續累積 XP 及升級',fields['等級稱號進度'])
                        self.assertEqual(fields['🍾 酒吧收藏'],'已收藏 1 款酒')
                        self.assertNotIn('解鎖',str(embed.to_dict()))
                        self.assertIn('試行／暫停資料',embed.footer.text)
                        self.assertNotIn('模式：',embed.footer.text)
            self.cog.cfg['mode']='active'
            card=await self.cog.member_card(inter)
            self.assertIn('依自己的步調參與',card['embed'].footer.text)
            self.assertNotIn('正式接管',card['embed'].footer.text)
            self.assertNotIn('試行',card['embed'].footer.text)
            from features.drink_views import MemberCardView
            from features.wording import view_copy
            expected=view_copy(self.member,MemberCardView(owner_id=self.member.id))
            self.assertEqual([(child.label,getattr(child,"cog_name",None),getattr(child,"method",None),child.row) for child in card['view'].children],
                             [(child.label,getattr(child,"cog_name",None),getattr(child,"method",None),child.row) for child in expected.children])

    async def test_hidden_title_manual_removal_is_visible_only_on_own_card(self):
        self.member.mention='<@10>'
        self.member.roles=[types.SimpleNamespace(id=50)]
        titles=types.SimpleNamespace(managed={50}, status=AsyncMock(return_value="需手動處理"))
        self.cog.bot.get_cog=lambda name: titles if name=="TitleRoles" else None
        other=types.SimpleNamespace(id=11,display_name='Other',mention='<@11>',joined_at=None)
        inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=self.member)
        with patch('features.collection_milestones.collection_snapshot', return_value={
                'names': [], 'awards': [], 'selected': None}):
            own=await self.cog.member_card(inter)
            foreign=await self.cog.member_card(inter,other)
        self.assertIn('需手動處理', str(own['embed'].to_dict()))
        self.assertNotIn('需手動處理', str(foreign['embed'].to_dict()))
        titles.status.assert_awaited_once()

    async def test_member_card_own_entry_and_other_card_never_load_private_ids(self):
        from features.game_id_ui import ManageButton
        self.member.mention = '<@10>'
        from features.recruit_rank import declaration
        ranks = {'1/10/solo': declaration('solo','翡翠'), '1/11/solo': declaration('solo','宗師')}
        self.cog.bot.get_cog = lambda name: types.SimpleNamespace(state={'recruit_ranks': ranks}) if name == 'SquadCards' else None
        other = types.SimpleNamespace(id=11, display_name='Other', mention='<@11>', joined_at=None)
        inter = types.SimpleNamespace(guild_id=1, guild=self.guild, user=self.member)
        with patch('features.collection_milestones.collection_snapshot', return_value={
                'names': [], 'awards': [], 'selected': None}), \
                patch('features.game_ids.own', side_effect=AssertionError('private ID lookup')):
            own = await self.cog.member_card(inter)
            foreign = await self.cog.member_card(inter, other)
        self.assertEqual([b.owner for b in own['view'].children if isinstance(b, ManageButton)], [10])
        self.assertFalse(any(isinstance(b, ManageButton) for b in foreign['view'].children))
        self.assertIn('翡翠', str(own['embed'].to_dict()))
        self.assertNotIn('宗師', str(foreign['embed'].to_dict()))
        self.assertNotIn('PSN', str(own['embed'].to_dict()))
        self.assertNotIn('EA ID', str(foreign['embed'].to_dict()))

    async def test_avatar_uses_existing_asset_or_default_without_lookup(self):
        self.member.mention='<@10>'
        self.cog.bot.get_cog=lambda name:None
        inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=self.member)
        assets=(None,'https://example.invalid/not-discord.png',discord.Asset(state=None,
            url='https://cdn.discordapp.com/embed/avatars/0.png',key='0',animated=False))
        with patch('features.collection_milestones.collection_snapshot',return_value={
                'names':[],'awards':[],'selected':None}):
            # Missing display_avatar is supported by existing synthetic members.
            self.assertNotIn('thumbnail',(await self.cog.member_card(inter))['embed'].to_dict())
            for avatar in assets:
                self.member.display_avatar=avatar
                card=await self.cog.member_card(inter)
                if isinstance(avatar,discord.Asset):
                    self.assertEqual(card['embed'].thumbnail.url,avatar.url)
                else:
                    self.assertNotIn('thumbnail',card['embed'].to_dict())
        self.cog.bot.fetch_user.assert_not_called()
        self.cog.bot.fetch_guild.assert_not_called()

    async def test_checkin_duplicate_entry_keeps_shared_card_private_without_new_send_or_xp(self):
        from datetime import datetime, timezone
        from cogs.daily_checkin import DailyCheckin
        from features.daily_checkin import CheckinStore
        when=datetime(2026,12,10,tzinfo=timezone.utc)
        checkin=object.__new__(DailyCheckin)
        checkin.store=CheckinStore(Path(self.tmp.name)/'checkin.sqlite3')
        checkin.store.claim(1,10,100,when)
        checkin.store.delivered(1,10,when,55)
        checkin.bot=self.cog.bot
        self.cog.bot.get_cog=lambda name:checkin if name=='DailyCheckin' else self.cog if name=='CommunityLevels' else None
        self.member.mention='<@10>'
        self.member.pending=False
        self.member.display_avatar=discord.Asset(state=None,
            url='https://cdn.discordapp.com/embed/avatars/0.png',key='0',animated=False)
        self.guild.me=types.SimpleNamespace(id=50)
        self.guild.fetch_member=AsyncMock(return_value=self.member)
        channel=MagicMock(spec=discord.TextChannel)
        channel.id=30
        channel.guild=self.guild
        channel.permissions_for.return_value=discord.Permissions(view_channel=True,send_messages=True,use_application_commands=True)
        channel.send=AsyncMock()
        inter=types.SimpleNamespace(id=101,guild_id=1,guild=self.guild,user=self.member,
            channel=channel,channel_id=30,created_at=when,
            response=types.SimpleNamespace(defer=AsyncMock()),edit_original_response=AsyncMock())
        inter.app_permissions = discord.Permissions(attach_files=True)
        with patch('config.DAILY_CHECKIN_CHANNEL_ID',30), \
                patch('cogs.daily_checkin.is_verified_member',return_value=True), \
                patch('features.collection_milestones.collection_snapshot',return_value={
                    'names':[],'awards':[],'selected':None}):
            await DailyCheckin.checkin.callback(checkin,inter)
        inter.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
        sent=inter.edit_original_response.call_args.kwargs
        banner, = sent['attachments']
        self.assertEqual(sent['embed'].image.url, f'attachment://{banner.filename}')
        self.assertEqual(sent['embed'].thumbnail.url,self.member.display_avatar.url)
        self.assertIn('距離 Lv.1 還差 **1 XP**',sent['embed'].description)
        self.assertEqual(sent['allowed_mentions'].to_dict()['parse'],[])
        from features.game_id_ui import ManageButton
        self.assertTrue(any(isinstance(b, ManageButton) and b.owner == 10 for b in sent['view'].children))
        channel.send.assert_not_awaited()
        self.assertEqual(self.cog.ledger.profile(1,10)['total'],0)
        self.assertEqual(checkin.store.balance(1,10),10)

    async def test_other_member_rank_never_reads_or_exposes_checkin_earnings(self):
        store=types.SimpleNamespace(balance=MagicMock(side_effect=AssertionError('private balance queried')))
        self.cog.bot.get_cog=MagicMock(return_value=types.SimpleNamespace(store=store))
        target=types.SimpleNamespace(id=11,display_name='Other',mention='<@11>')
        inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=self.member,
            response=types.SimpleNamespace(defer=AsyncMock()),followup=types.SimpleNamespace(send=AsyncMock()))
        with (
            patch.object(self.cog.ledger, 'profile', side_effect=AssertionError('private profile read')),
            patch.object(self.cog.ledger, 'rank_position', side_effect=AssertionError('position read')),
            patch('features.collection_milestones.collection_snapshot', side_effect=AssertionError('reconcile')),
            patch('features.member_keepsake.display_title', return_value='酒譜新星'),
            patch('features.member_keepsake.collection_size', return_value=12),
        ):
            await self.cog.rank.callback(self.cog,inter,target)
        store.balance.assert_not_called()
        self.cog.bot.get_cog.assert_not_called()
        sent=inter.followup.send.call_args.kwargs
        self.assertTrue(sent['ephemeral'])
        self.assertNotIn('俱樂部幣',str(sent['embed'].to_dict()))
        self.assertNotIn('簽到',str(sent['embed'].to_dict()))

        self.assertEqual(sent['allowed_mentions'].to_dict()['parse'], [])
        self.assertEqual(sent['files'], [])
        data = str(sent['embed'].to_dict())
        for item in ('Other', '酒譜新星', '已收藏 **12** 款酒', 'Lv.1 · 俱樂部新朋友'):
            self.assertIn(item, data)
        for secret in ('XP', 'EXP', '還差', '▰', '▱', '排名', '同步', '<@'):
            self.assertNotIn(secret, data)

    async def test_unavailable_own_coin_and_collection_data_keep_existing_rank_card(self):
        self.member.mention='<@10>'
        self.cog.bot.get_cog=lambda name:None
        inter=types.SimpleNamespace(guild_id=1,guild=self.guild,user=self.member,
            response=types.SimpleNamespace(defer=AsyncMock()),followup=types.SimpleNamespace(send=AsyncMock()))
        with patch('features.collection_milestones.collection_snapshot',side_effect=OSError('offline')):
            with self.assertLogs('cogs.community_levels',level='ERROR'):
                await self.cog.menu_entry(inter)
        card=inter.followup.send.call_args.kwargs['embed']
        self.assertIn('0 XP',card.description)
        fields={field.name:field.value for field in card.fields}
        self.assertIn('稍後再試',fields['🪙 俱樂部幣餘額'])
        self.assertIn('稍後再試',fields['🍾 酒吧收藏'])

    async def test_untrusted_bot_cannot_award_and_preview_never_changes_roles(self):
        embeds=[discord.Embed.from_dict({'author':{'name':'example'},'description':'<@10>'}),
                discord.Embed(title='Enemy attack!',description='Damage Taken: 10')]
        msg=types.SimpleNamespace(author=types.SimpleNamespace(bot=True,id=99),webhook_id=None,
                                  channel=self.channel,guild=self.guild,embeds=embeds,id=123,created_at=types.SimpleNamespace(timestamp=lambda:100))
        self.cog.apply_rewards=AsyncMock()
        await self.cog.observe_battle(msg)
        self.assertEqual(self.cog.ledger.profile(1,10)['total'],0)
        msg.author.id=20
        await self.cog.observe_battle(msg)
        self.assertEqual(self.cog.ledger.profile(1,10)['activity'],1)
        self.cog.apply_rewards.assert_not_awaited()
        msg.webhook_id=20;msg.id=124
        await self.cog.observe_battle(msg)
        self.assertEqual(self.cog.ledger.profile(1,10)['total'],1)

    async def test_excluded_parent_and_role_and_voice_bot_deaf_filters(self):
        cfg=dict(self.cog.cfg,excluded_channels=[40])
        self.channel.parent_id=40
        self.assertFalse(eligible(self.member,self.channel,cfg))
        self.channel.parent_id=None
        self.member.voice=types.SimpleNamespace(self_deaf=False,deaf=False,afk=False,suppress=False)
        self.channel.members=[self.member,types.SimpleNamespace(bot=True,roles=[])]
        self.assertEqual(voice_members(self.channel,self.cog.cfg),[self.member])
        self.member.voice.self_deaf=True
        self.assertEqual(voice_members(self.channel,self.cog.cfg),[])

    async def test_failed_and_unknown_pet_identity_does_not_award(self):
        self.cog.credit=AsyncMock()
        msg=types.SimpleNamespace(author=types.SimpleNamespace(bot=True,id=20),webhook_id=None,
            channel=self.channel,guild=self.guild,id=123,
            embeds=[discord.Embed(description="*stranger's pet attacking*"),discord.Embed(title='Enemy attack!',description='Damage Taken: 1')])
        await self.cog.observe_battle(msg)
        self.cog.credit.assert_not_awaited()

    async def test_role_adjustment_below_first_reward_removes_only_configured_roles(self):
        role=MagicMock();role.id=99
        other=MagicMock();other.id=100
        self.cog.cfg['mode']='active'
        member=types.SimpleNamespace(id=10,roles=[role,other],guild=MagicMock(),
                                     add_roles=AsyncMock(),remove_roles=AsyncMock())
        member.guild.id=1
        member.guild.get_role.return_value=role
        member.guild.get_channel.return_value=None
        self.cog.cfg['rewards']={'5':99}
        await self.cog.apply_rewards(member,(threshold(5),0))
        member.remove_roles.assert_awaited_once_with(role,reason='Con9sole 等級角色替換')
        member.add_roles.assert_not_awaited()

    async def test_inspector_never_exports_untrusted_or_unrecognized_message(self):
        self.cog.guard=AsyncMock(return_value=True)
        inter=types.SimpleNamespace(guild_id=1,user=types.SimpleNamespace(),followup=types.SimpleNamespace(send=AsyncMock()))
        self.channel.permissions_for=lambda _:types.SimpleNamespace(view_channel=True,read_message_history=True)
        message=types.SimpleNamespace(author=types.SimpleNamespace(bot=True,id=99),channel=self.channel,
            webhook_id=None,embeds=[discord.Embed(description='private content')])
        self.channel.fetch_message=AsyncMock(return_value=message)
        await self.cog.inspect.callback(self.cog,inter,self.channel,'123')
        self.assertNotIn('file',inter.followup.send.call_args.kwargs)
        self.assertNotIn('private content',inter.followup.send.call_args.args[0])
        message.author.id=20
        inter.followup.send.reset_mock()
        await self.cog.inspect.callback(self.cog,inter,self.channel,'123')
        self.assertNotIn('file',inter.followup.send.call_args.kwargs)
        self.assertNotIn('private content',inter.followup.send.call_args.args[0])

    async def test_raw_inspector_requires_admin_and_both_read_permissions(self):
        self.cog.guard=AsyncMock(return_value=True)
        inter=types.SimpleNamespace(guild_id=1,user=types.SimpleNamespace(guild_permissions=types.SimpleNamespace(administrator=False)),followup=types.SimpleNamespace(send=AsyncMock()))
        self.channel.permissions_for=lambda _:types.SimpleNamespace(view_channel=True,read_message_history=True)
        message=types.SimpleNamespace(author=types.SimpleNamespace(bot=True,id=20),channel=self.channel,
            webhook_id=None,embeds=[discord.Embed(description='private content')])
        self.channel.fetch_message=AsyncMock(return_value=message)
        await self.cog.inspect.callback(self.cog,inter,self.channel,'123',raw_private=True)
        self.assertNotIn('file',inter.followup.send.call_args.kwargs)
        self.channel.fetch_message.reset_mock()
        self.channel.permissions_for=lambda _:types.SimpleNamespace(view_channel=False,read_message_history=True)
        await self.cog.inspect.callback(self.cog,inter,self.channel,'123',raw_private=True)
        self.channel.fetch_message.assert_not_awaited()

    async def test_message_link_resolves_uncached_thread_and_checks_scope(self):
        thread=MagicMock(spec=discord.Thread)
        thread.guild=types.SimpleNamespace(id=1)
        thread.permissions_for.return_value=types.SimpleNamespace(view_channel=True,read_message_history=True)
        thread.fetch_message=AsyncMock(return_value='card')
        self.cog.bot.get_channel.return_value=None
        self.cog.bot.fetch_channel=AsyncMock(return_value=thread)
        inter=types.SimpleNamespace(user=self.member)
        actual,message=await self.cog.resolve_card_link(inter,'https://discord.com/channels/1/30/123')
        self.assertIs(actual,thread);self.assertEqual(message,'card')
        self.cog.bot.fetch_channel.assert_awaited_once_with(30)
        for link in ('https://evil.com/channels/1/30/123','https://discord.com/channels/2/30/123'):
            with self.assertRaises(ValueError):await self.cog.resolve_card_link(inter,link)
        thread.permissions_for.return_value.view_channel=False
        thread.fetch_message.reset_mock()
        with self.assertRaises(ValueError):await self.cog.resolve_card_link(inter,'https://discord.com/channels/1/30/123')
        thread.fetch_message.assert_not_awaited()

    async def test_wrong_guild_never_credits(self):
        self.member.guild=types.SimpleNamespace(id=2)
        await self.cog.credit(self.member,self.channel,'activity','i1')
        self.assertEqual(self.cog.ledger.profile(1,10)['total'],0)


if __name__=='__main__': unittest.main()
