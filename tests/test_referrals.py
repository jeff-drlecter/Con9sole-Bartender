import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from features.community_levels import Ledger, calendar
from features.referrals import Referrals, INVITE_XP, match_batch, month_start
from core.sqlite_storage import connect_sqlite


class ReferralTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger=Ledger(Path(self.temp.name)/'xp.sqlite3')
        self.ledger.configure(1,mode='active')
        self.store=Referrals(self.ledger)
        self.store.save_link(1,10,'personal')

    def test_batch_only_unambiguous_deltas(self):
        self.assertEqual(match_batch({'a':1},{'a':3},2),'a')
        for before,after,count in [({'a':1},{'a':2,'b':1},2),({'a':1},{'a':3},1),({'a':1},{},1),({'a':1},{'a':1},1)]:
            self.assertIsNone(match_batch(before,after,count))

    def test_atomic_reward_is_durable_and_not_repeated_on_rejoin(self):
        self.store.joined(1,20,100,'personal')
        self.assertEqual(self.store.reward(1,20,100,200),(10,(0,INVITE_XP)))
        self.assertIsNone(Referrals(self.ledger).reward(1,20,100,201))
        self.store.departed(1,20,100,210)
        self.store.joined(1,20,300,'personal')
        self.assertIsNone(self.store.reward(1,20,300,301))
        self.assertEqual(self.store.board(1),[(10,1,INVITE_XP)])
        self.assertEqual(self.ledger.profile(1,10)['total'],INVITE_XP)
        self.assertEqual(self.ledger.leaderboard(1,calendar(200)[1]),[(10,INVITE_XP)])
        self.assertEqual(self.store.sources(1),[('personal',2,1,1)])

    def test_pause_retry_self_unknown_existing_departed(self):
        self.store.seed(1,[30])
        for user,code in [(30,'personal'),(10,'personal'),(40,None)]:
            self.store.joined(1,user,100,code)
            self.assertIsNone(self.store.reward(1,user,100,200))
        self.store.joined(1,50,100,'personal')
        self.ledger.configure(1,mode='off')
        self.assertIsNone(self.store.reward(1,50,100,200))
        self.ledger.configure(1,mode='active')
        self.assertIsNotNone(self.store.reward(1,50,100,201))
        self.store.joined(1,60,100,'personal')
        self.store.departed(1,60,100,150)
        self.assertIsNone(self.store.reward(1,60,100,200))

    def test_old_level_members_cannot_earn_referral_credit(self):
        self.ledger.ensure_membership(1,90,10,10)
        self.ledger.configure(1,member_lifecycles={'90':{'joined':10,'departed':True}})
        self.store.seed(1,[])
        self.store.joined(1,90,100,'personal')
        self.assertIsNone(self.store.reward(1,90,100,200))

    def test_concurrent_reward_attempts_commit_once(self):
        from concurrent.futures import ThreadPoolExecutor
        self.store.joined(1,20,100,'personal')
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:self.store.reward(1,20,100,200),range(8)))
        self.assertEqual(sum(r is not None for r in results),1)
        self.assertEqual(self.ledger.profile(1,10)['total'],INVITE_XP)
        self.assertEqual(self.store.board(1),[(10,1,INVITE_XP)])

    def test_platform_list_reads_live_codes_and_excludes_personal_links(self):
        from features.referrals import source_invites
        invites=[SimpleNamespace(code='live-platform',channel=SimpleNamespace(name='threads-invitation')),
                 SimpleNamespace(code='personal',channel=SimpleNamespace(name='rules')),
                 SimpleNamespace(code='unrelated',channel=SimpleNamespace(name='chat'))]
        self.assertEqual([(name,i.code) for name,i in source_invites(invites,{'personal'})],
                         [('Threads','live-platform')])

    def test_month_uses_hong_kong(self):
        from datetime import datetime,timezone
        now=datetime(2026,11,30,16,tzinfo=timezone.utc).timestamp()
        self.assertEqual(month_start(now),now)


class ReferralUI(unittest.IsolatedAsyncioTestCase):
    async def test_menu_layout_and_persistent_ids(self):
        from features.menu_views import LegacyMenuView,HomeMenuView,SectionMenuView,AdminToolView
        from cogs.invites import InviteView
        for view in [LegacyMenuView(MagicMock(),'quick'),LegacyMenuView(MagicMock(),'home'),SectionMenuView(MagicMock(),'social')]:
            invite=next(b for b in view.children if hasattr(b, 'item') and b.item.id=='invite')
            if not isinstance(view,LegacyMenuView):
                self.assertEqual(invite.row,0)
            self.assertEqual(invite.label,'邀請朋友')
            self.assertTrue(view.is_persistent())
            view.stop()
        view=InviteView(MagicMock())
        self.assertTrue(view.is_persistent());view.stop()

    async def test_old_invite_entry_routes_to_personal_link_without_format_step(self):
        from features.invite_tools import create_invite_link_from_button
        cog=SimpleNamespace(menu_entry=AsyncMock())
        inter=MagicMock();inter.client.get_cog.return_value=cog
        await create_invite_link_from_button(inter,can_use_admin_func=lambda _:False)
        cog.menu_entry.assert_awaited_once_with(inter)

    async def test_platform_entry_rechecks_authority(self):
        from cogs.invites import Invites
        cog=Invites(MagicMock());inter=MagicMock();inter.response.send_message=AsyncMock()
        with patch('cogs.invites.is_server_admin',return_value=False):
            await cog.platform_entry(inter)
        self.assertNotIn('view',inter.response.send_message.call_args.kwargs)

    async def test_pending_or_unverified_join_does_not_award(self):
        from cogs.invites import Invites
        cog=Invites(MagicMock());cog.store=MagicMock()
        member=SimpleNamespace(bot=False,pending=True)
        await cog.try_reward(member)
        cog.store.reward.assert_not_called()

    async def test_concurrent_clicks_reuse_one_invite(self):
        from cogs.invites import Invites
        import config
        with tempfile.TemporaryDirectory() as folder:
            ledger=Ledger(Path(folder)/'xp');store=Referrals(ledger)
            cog=Invites(MagicMock());cog.store=store
            channel=MagicMock();channel.permissions_for.return_value.view_channel=True
            created=[]
            async def create(**kwargs):
                invite=SimpleNamespace(code='new-code',uses=0);created.append(invite);return invite
            channel.create_invite=AsyncMock(side_effect=create)
            guild=MagicMock();guild.get_channel.return_value=channel
            guild.invites=AsyncMock(side_effect=lambda:list(created))
            def interaction():
                return SimpleNamespace(guild_id=config.GUILD_ID,guild=guild,user=SimpleNamespace(id=10,bot=False),
                    response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
            first, repeat = interaction(), interaction()
            await asyncio.gather(cog.menu_entry(first), cog.menu_entry(repeat))
            for inter in (first, repeat):
                reply = inter.followup.send.await_args
                self.assertIn('你的專屬邀請連結', reply.args[0])
                self.assertIn('https://discord.gg/new-code', reply.args[0])
                self.assertTrue(reply.kwargs['ephemeral'])
            channel.create_invite.assert_awaited_once()
            self.assertEqual(store.link(config.GUILD_ID,10),'new-code')
            self.assertEqual(cog.snapshots[config.GUILD_ID]['new-code'],0)

    async def test_disconnect_between_queued_join_and_baseline_cannot_credit_old_batch(self):
        from cogs.invites import Invites
        import config
        cog=Invites(MagicMock());cog.store=MagicMock();cog.store.joined=MagicMock()
        guild=MagicMock();guild.id=config.GUILD_ID
        guild.invites=AsyncMock(return_value=[SimpleNamespace(code='other',uses=1)])
        member=SimpleNamespace(guild=guild,id=10,joined_at=SimpleNamespace(timestamp=lambda:100))
        cog.pending_joins=[(member,1)]
        cog.ready=True;cog.epoch=2;cog.snapshots={config.GUILD_ID:{'other':0}}
        cog.try_reward=AsyncMock()
        with patch('cogs.invites.asyncio.sleep',new=AsyncMock()):
            await cog.process_batch()
        self.assertIsNone(cog.store.joined.call_args.args[-1])

    async def test_platform_dropdown_callback_checks_authority_again(self):
        from cogs.invites import PlatformSelect
        select=PlatformSelect(MagicMock(),[('Test',SimpleNamespace(code='fake',uses=1))])
        inter=MagicMock();inter.response.send_message=AsyncMock()
        with patch('cogs.invites.is_server_admin',return_value=False):
            await select.callback(inter)
        inter.guild.invites.assert_not_called()
        self.assertTrue(inter.response.send_message.call_args.kwargs['ephemeral'])


class InviteCopyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import config
        import discord
        from cogs.invites import Invites
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cog = Invites(MagicMock())
        self.cog.store = Referrals(Ledger(Path(tmp.name) / 'xp'))
        self.owner = SimpleNamespace(id=21, bot=False, roles=[])
        self.channel = MagicMock(id=config.INVITE_CHANNEL_ID)
        self.channel.permissions_for.return_value.view_channel = True
        self.invite = SimpleNamespace(code='Test-code', channel=self.channel, max_uses=0, uses=1, expires_at=None)
        self.guild = MagicMock(id=config.GUILD_ID)
        self.guild.invites = AsyncMock(return_value=[self.invite])
        self.guild.get_channel.return_value = self.channel
        self.cog.store.save_link(config.GUILD_ID, 21, self.invite.code)
        self.inter = SimpleNamespace(guild=self.guild, guild_id=self.guild.id, user=self.owner,
            type=discord.InteractionType.component, message=SimpleNamespace(flags=discord.MessageFlags(ephemeral=True)),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))
        await self.cog.menu_entry(self.inter)
        reply = self.inter.followup.send.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.panel = reply.kwargs['view']
        self.button = next(b for b in self.panel.children if b.label == '邀請短句')
        self.inter.followup.send.reset_mock()
        self.inter.response.defer.reset_mock()
        self.guild.invites.reset_mock()

    async def test_copy_is_private_neutral_and_never_creates_or_sends_invites(self):
        import discord
        from cogs.invites import InviteView
        self.assertEqual(self.panel.timeout, 900)
        self.assertTrue(InviteView(self.cog).is_persistent())
        self.assertNotIn('Test-code', str(self.panel.to_components()))
        self.assertFalse(any(b.label == '邀請短句' for b in InviteView(self.cog).children))
        for role in ('香港', '台灣', None):
            self.owner.roles = [SimpleNamespace(name='語境偏好｜'+role, managed=False,
                               permissions=discord.Permissions.none())] if role else []
            await self.button.callback(self.inter)
            sent = self.inter.followup.send.await_args
            self.assertTrue(sent.kwargs['ephemeral'])
            self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})
            body = sent.args[0]
            self.assertEqual(body.count('https://discord.gg/Test-code'), 1)
            self.assertIn('我是人類', body)
            self.assertIn('/menu', body)
            self.assertNotIn('EXP', body)
            self.assertNotIn('@', body)
            self.assertEqual('唔會' in body, role == '香港')
            self.assertNotIn('唔會', body.split('```')[1])
        self.channel.create_invite.assert_not_called()
        self.channel.send.assert_not_called()
        self.assertEqual(self.cog.store.link(self.guild.id, 21), 'Test-code')

    async def test_other_member_guild_and_public_copy_fail_before_lookup(self):
        for changes in (dict(user=SimpleNamespace(id=22, bot=False)), dict(guild_id=5),
                        dict(message=SimpleNamespace(flags=SimpleNamespace(ephemeral=False)))):
            other = SimpleNamespace(**{**vars(self.inter), **changes})
            await self.button.callback(other)
            self.assertTrue(other.response.send_message.await_args.kwargs['ephemeral'])
        self.assertEqual(self.inter.response.send_message.await_count, 3)
        self.guild.invites.assert_not_awaited()
        self.inter.followup.send.assert_not_awaited()

    async def test_stale_private_or_unavailable_link_never_replaced_or_revealed(self):
        import datetime
        for change in (dict(channel=None), dict(channel=SimpleNamespace(id=999)),
                       dict(max_uses=1, uses=None), dict(max_uses=1, uses=1),
                       dict(expires_at=datetime.datetime.now(datetime.timezone.utc))):
            self.guild.invites.return_value = [SimpleNamespace(**{**vars(self.invite), **change})]
            await self.assert_unavailable()
        self.guild.invites.return_value = []
        await self.assert_unavailable()
        self.guild.invites.return_value = [self.invite]
        self.channel.permissions_for.return_value.view_channel = False
        await self.assert_unavailable()
        self.channel.permissions_for.return_value.view_channel = True
        self.guild.invites.side_effect = OSError()
        await self.assert_unavailable()
        self.guild.invites.side_effect = None
        self.cog.store.save_link(self.guild.id, 21, 'replacement')
        await self.assert_unavailable()

    async def assert_unavailable(self):
        self.inter.followup.send.reset_mock()
        await self.button.callback(self.inter)
        self.inter.followup.send.assert_awaited_once()
        reply = self.inter.followup.send.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.assertNotIn('discord.gg', reply.args[0])
        self.channel.create_invite.assert_not_called()
        self.channel.send.assert_not_called()
