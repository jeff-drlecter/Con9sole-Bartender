import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import config
from features.squad_plans import PlanBook
from features.plan_services import PersonalReminders, query, AccessError, contract
from features.plan_browse_ui import InstantDraft, browse
from cogs.squad_plans import SquadPlans

class Services(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.book=PlanBook(Path(self.tmp.name)/'p.json',clock=lambda:10000)
        self.cog=N(book=self.book,lock=asyncio.Lock(),bot=N(user=N(id=9),get_cog=lambda _:None))
        self.guild=N(id=config.GUILD_ID,fetch_member=AsyncMock(return_value=N(id=2,bot=False)))
        self.api=PersonalReminders(self.cog)
        self.src=patch('features.plan_services.source',new=AsyncMock(return_value=(N(id=2),N(id=30))))
        self.source=self.src.start();self.addCleanup(self.src.stop)
    def create(self,owner=1):
        p=self.book.create(guild=self.guild.id,channel=30,owner=owner,game='FC',mode='PC',start=10100,party=1,capacity=2)
        self.book.publish(p['id'],99);return p['id']
    async def test_consent_idempotent_stale_epoch_restart_and_withdrawal(self):
        k=self.create();self.book.act(k,2,'join')
        row=(await self.api.read_for_member(self.guild,2,k))['row']
        r=await self.api.set_for_member(self.guild,2,k,enabled=True,expected_version=row['version'])
        self.assertEqual(r['status'],'updated')
        r2=await self.api.set_for_member(self.guild,2,k,enabled=True,expected_version=r['version'])
        self.assertEqual(r2['reason'],'unchanged')
        self.book.act(k,2,'leave');self.book.act(k,2,'join')
        self.cog.book=PlanBook(self.book.path,clock=lambda:10000)
        self.assertEqual((await self.api.set_for_member(self.guild,2,k,enabled=True,expected_version=r['version']))['status'],'conflict')
        self.source.side_effect=AccessError('denied')
        self.assertEqual((await self.api.list_for_member(self.guild,2))['rows'],[])
    async def test_pages_over_twenty_full_and_revoked(self):
        # Tied start times sort by random plan ID; no row may be owned by joiner 2.
        for uid in range(100,125):self.create(uid)
        rows=await query(self.cog,self.guild,2)
        self.assertEqual(len(rows),25)
        self.book.act(rows[0]['id'],2,'join')
        self.assertEqual((await query(self.cog,self.guild,2))[0]['remaining'],0)
        i=N(guild=self.guild,guild_id=self.guild.id,user=N(id=2,roles=[]),response=N(is_done=lambda:False,defer=AsyncMock()),edit_original_response=AsyncMock())
        await browse(self.cog,i,page=2)
        self.assertEqual(len(i.edit_original_response.await_args.kwargs['embed'].fields),5)
        view=i.edit_original_response.await_args.kwargs['view']
        self.source.side_effect=AccessError('denied')
        await view.children[0].callback(i)
        self.assertEqual(len(i.edit_original_response.await_args.kwargs['embed'].fields),0)
    async def test_withdrawal_while_checking_another_card_removes_my_row(self):
        key = self.create()
        self.book.act(key, 2, 'join')
        other = self.create(2)
        async def withdraw(cog, guild, actor, plan):
            if plan['id'] == other:
                self.book.act(key, actor, 'leave')
        self.source.side_effect = withdraw
        self.assertEqual([row['id'] for row in await query(self.cog, self.guild, 2, mine=True)], [other])

    async def test_cancel_or_replace_while_loading_is_not_an_open_listing(self):
        key = self.create()
        async def cancel(*args):
            self.book.act(key, 1, 'cancel')
        self.source.side_effect = cancel
        self.assertEqual(await query(self.cog, self.guild, 2), [])
        other = self.create()
        async def replace(*args):
            self.book.state['plans'][other]['message'] = 88
        self.source.side_effect = replace
        self.assertEqual(await query(self.cog, self.guild, 2), [])

    async def test_legacy_card_removed_during_fetch_and_foreign_author_are_excluded(self):
        def old(mid):
            return N(guild_id=self.guild.id, leader_id=2, join_now=[], join_later=[], mode='PC',
                     message_id=mid, channel_id=30, cancelled=False)
        teams = N(states={n: old(n) for n in (11, 12, 13)}, is_state_expired=lambda obj: False)
        self.cog.bot.get_cog = lambda _: teams
        async def fetch(mid):
            if mid == 11:
                teams.states.pop(mid)
            return N(author=N(id=8 if mid == 12 else 9))
        with patch('features.plan_services.fresh_source', return_value=(None, N(fetch_message=fetch))):
            rows = await query(self.cog, self.guild, 2, mine=True)
            self.assertEqual([row['id'] for row in rows], ['legacy:13'])
            self.assertEqual(await query(self.cog, self.guild, 2, mine=True, game='FC'), [])

    async def test_cancel_draft_no_write(self):
        draft=InstantDraft(self.cog,N(id=30),2,dict(game='FC',mode='',party=1,missing=2))
        i=N(user=N(id=2),response=N(edit_message=AsyncMock(),send_message=AsyncMock()))
        await draft.cancel.callback(i)
        self.assertEqual(self.book.all(),[])
        self.assertFalse(await draft.interaction_check(i))
    async def test_deleted_forbidden_temporary_unknown_keep_lifecycle(self):
        k=self.create();p=self.book.get(k)
        for exc,expected in [(discord.NotFound(N(status=404,reason='missing'),''),'card_deleted'),(discord.Forbidden(N(status=403,reason='denied'),''),'denied'),(discord.HTTPException(N(status=500,reason='fail'),''),'temporary_failure'),(TimeoutError(),'unknown_result')]:
            ch=N(fetch_message=AsyncMock(side_effect=exc))
            self.cog.bot.get_channel=lambda _:ch
            self.assertFalse(await SquadPlans.refresh(self.cog,p))
            self.assertEqual(self.book.get(k)['availability'],expected)
            self.assertEqual(self.book.get(k)['status'],'open')
        self.assertEqual(contract(self.book.get(k))['origin'],'scheduled')
    async def test_source_errors_and_latest_role_snapshot(self):
        from features.plan_services import fresh_source,source
        channel=N(id=30,guild=self.guild,permissions_for=lambda m:N(view_channel=True,read_message_history=True))
        self.guild.fetch_channel=AsyncMock(return_value=channel)
        self.guild.fetch_roles=AsyncMock(return_value=[N(id=1)])
        with patch('cogs.squad_plans.can_read',return_value=True):
            member,fresh=await fresh_source(self.guild,2,30)
            self.assertIsNot(fresh,channel)
            self.assertEqual(set(member.guild._roles),{1})
        with patch('cogs.squad_plans.can_read',return_value=False):
            with self.assertRaises(AccessError):await fresh_source(self.guild,2,30)
        self.guild.fetch_channel.side_effect=discord.NotFound(N(status=404,reason='missing'),'')
        with self.assertRaises(AccessError) as caught:await fresh_source(self.guild,2,30)
        self.assertEqual(caught.exception.reason,'source_deleted')
    async def test_partial_list_failure_is_not_empty_success(self):
        k=self.create();self.book.act(k,2,'join')
        self.source.side_effect=AccessError('temporary_failure')
        self.assertFalse((await self.api.list_for_member(self.guild,2))['complete'])

    async def test_community_staff_access_is_opt_in_and_keeps_visibility(self):
        from features.plan_services import fresh_source
        member = MagicMock(spec=discord.Member)
        member.id, member.bot = 2, False
        member.guild_permissions = discord.Permissions.none()
        member.roles = [N(id=8, name='helpers')]
        self.guild.fetch_member.return_value = member
        self.guild.fetch_roles = AsyncMock(return_value=member.roles)
        channel = MagicMock(spec=discord.TextChannel)
        channel.id, channel.guild = 30, self.guild
        channel.permissions_for.return_value = N(view_channel=True, read_message_history=True)
        self.guild.fetch_channel = AsyncMock(return_value=channel)
        with self.assertRaises(AccessError):
            await fresh_source(self.guild, 2, 30)
        actor, _ = await fresh_source(self.guild, 2, 30, community_staff=True)
        self.assertEqual(set(actor.guild._roles), {8})
        for field in ('view_channel', 'read_message_history'):
            setattr(channel.permissions_for.return_value, field, False)
            with self.assertRaises(AccessError):
                await fresh_source(self.guild, 2, 30, community_staff=True)
            setattr(channel.permissions_for.return_value, field, True)
        member.roles = []
        with self.assertRaises(AccessError):
            await fresh_source(self.guild, 2, 30, community_staff=True)
    async def test_original_button_and_center_share_revision(self):
        from cogs.squad_plans import ReminderView
        k=self.create();self.book.act(k,2,'join')
        user=N(id=2,roles=[])
        view=ReminderView(self.cog,k,user)
        row=(await self.api.read_for_member(self.guild,2,k))['row']
        i=N(user=user,guild=self.guild,response=N(edit_message=AsyncMock(),send_message=AsyncMock()))
        await view.children[0].callback(i)
        self.assertIn(2,self.book.get(k)['reminders'])
        result=await self.api.set_for_member(self.guild,2,k,enabled=False,expected_version=row['version'])
        self.assertEqual(result['status'],'conflict')
        row=(await self.api.read_for_member(self.guild,2,k))['row']
        self.assertEqual((await self.api.set_for_member(self.guild,2,k,enabled=False,expected_version=row['version']))['status'],'updated')
        await view.children[0].callback(i)
        self.assertNotIn(2,self.book.get(k)['reminders'])
