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
    async def test_reminder_list_removes_withdrawal_during_later_source_check(self):
        key = self.create()
        other = self.create(3)
        for k in (key, other):
            self.book.act(k, 2, 'join')
        async def withdraw(cog, guild, actor, plan):
            if plan['id'] == other:
                self.book.act(key, actor, 'leave')
        self.source.side_effect = withdraw
        result = await self.api.list_for_member(self.guild, 2)
        self.assertTrue(result['complete'])
        self.assertEqual([row['id'] for row in result['rows']], [other])

    async def test_reminder_read_rejects_replaced_source_during_check(self):
        key = self.create()
        self.book.act(key, 2, 'join')
        async def replace(*args):
            self.book.state['plans'][key]['message'] = 101
        self.source.side_effect = replace
        result = await self.api.read_for_member(self.guild, 2, key)
        self.assertEqual(result, dict(status='unavailable', reason='source_mismatch'))

    async def test_reminder_read_handles_plan_removed_during_check(self):
        key = self.create()
        self.book.act(key, 2, 'join')
        async def remove(*args):
            self.book.state['plans'].pop(key)
        self.source.side_effect = remove
        result = await self.api.read_for_member(self.guild, 2, key)
        self.assertEqual(result, dict(status='denied', reason='not_found'))

    async def test_reminder_set_rejects_replaced_source_without_write(self):
        key = self.create()
        self.book.act(key, 2, 'join')
        version = str(self.book.get(key)['revision'])
        async def replace(*args):
            self.book.state['plans'][key]['message'] = 101
        self.source.side_effect = replace
        result = await self.api.set_for_member(self.guild, 2, key, enabled=True, expected_version=version)
        self.assertEqual(result, dict(status='unavailable', reason='source_mismatch'))
        self.assertNotIn(2, self.book.get(key)['reminders'])
        self.assertEqual(str(self.book.get(key)['revision']), version)

    async def test_reminder_missing_plan_is_denied_without_fetch(self):
        self.assertEqual(await self.api.read_for_member(self.guild, 2, 'missing'),
                         dict(status='denied', reason='not_found'))
        self.source.assert_not_awaited()

    async def test_reminder_list_rejects_earlier_source_replacement(self):
        for field, replacement in [('message', 101), ('channel', 31)]:
            with self.subTest(field=field):
                self.book.state['plans'].clear()
                key, other = self.create(), self.create(3)
                for k in (key, other):
                    self.book.act(k, 2, 'join')
                async def replace(cog, guild, actor, plan):
                    if plan['id'] == other:
                        self.book.state['plans'][key][field] = replacement
                self.source.side_effect = replace
                self.assertEqual(await self.api.list_for_member(self.guild, 2),
                                 dict(complete=False, rows=[], reason='source_mismatch'))

    async def test_reminder_list_omits_plan_removed_during_later_check(self):
        key, other = self.create(), self.create(3)
        for k in (key, other):
            self.book.act(k, 2, 'join')
        async def remove(cog, guild, actor, plan):
            if plan['id'] == other:
                self.book.state['plans'].pop(key)
        self.source.side_effect = remove
        result = await self.api.list_for_member(self.guild, 2)
        self.assertTrue(result['complete'])
        self.assertEqual([row['id'] for row in result['rows']], [other])

    async def test_reminder_list_uses_final_consent_lifecycle_and_revision(self):
        key, other = self.create(), self.create(3)
        for k in (key, other):
            self.book.act(k, 2, 'join')
        async def enable_and_start(cog, guild, actor, plan):
            if plan['id'] == other:
                self.book.set_reminder(key, actor, True, expected_revision=self.book.get(key)['revision'])
                self.book.state['plans'][key]['status'] = 'live'
        self.source.side_effect = enable_and_start
        result = await self.api.list_for_member(self.guild, 2)
        row = next(r for r in result['rows'] if r['id'] == key)
        self.assertEqual((row['status'], row['enabled'], row['can_enable'], row['can_disable']),
                         ('live', True, False, True))
        self.assertEqual(row['version'], str(self.book.get(key)['revision']))
        self.source.side_effect = None
        before = self.book.get(key)
        denied = await self.api.set_for_member(self.guild, 2, key, enabled=True, expected_version='1')
        self.assertEqual(denied['status'], 'conflict')
        self.assertEqual(self.book.get(key), before)
        disabled = await self.api.set_for_member(self.guild, 2, key, enabled=False, expected_version=row['version'])
        self.assertEqual(disabled['status'], 'updated')
        self.assertNotIn(2, self.book.get(key)['reminders'])
        denied = await self.api.set_for_member(self.guild, 2, key, enabled=True, expected_version=disabled['version'])
        self.assertEqual(denied, dict(status='denied', reason='state_changed'))

    async def test_reminder_list_refreshes_edited_content_and_reconfirmation(self):
        key, other = self.create(), self.create(3)
        for k in (key, other):
            self.book.act(k, 2, 'join')
        async def edit(cog, guild, actor, plan):
            if plan['id'] == other:
                self.book.act(key, 1, 'edit', changes=dict(game='Apex', mode='PC', start=10200, party=1, capacity=2))
        self.source.side_effect = edit
        result = await self.api.list_for_member(self.guild, 2)
        row = next(r for r in result['rows'] if r['id'] == key)
        self.assertEqual((row['game'], row['start'], row['status'], row['can_enable']),
                         ('Apex', 10200, 'unconfirmed', False))
        self.assertEqual(row['version'], str(self.book.get(key)['revision']))

    async def test_reminder_later_source_failure_discards_checked_rows(self):
        key, other = self.create(), self.create(3)
        for k in (key, other):
            self.book.act(k, 2, 'join')
        for error in (AccessError('temporary_failure'), OSError('offline fixture')):
            async def fail(cog, guild, actor, plan):
                if plan['id'] == other:
                    raise error
            self.source.side_effect = fail
            self.assertEqual(await self.api.list_for_member(self.guild, 2),
                             dict(complete=False, rows=[], reason='temporary_failure'))

    async def test_reminder_list_skips_many_terminal_records_before_source_checks(self):
        historical = []
        for number in range(60):
            key = self.create(100 + number)
            self.book.act(key, 2, 'join')
            self.book.state['plans'][key]['status'] = ('ended', 'expired', 'cancelled', 'history')[number % 4]
            historical.append(key)
        current = self.create(200)
        self.book.act(current, 2, 'join')
        before = self.book.all()
        async def only_current(cog, guild, actor, plan):
            if plan['id'] in historical:
                raise AccessError('temporary_failure')
        self.source.side_effect = only_current
        result = await self.api.list_for_member(self.guild, 2)
        self.assertTrue(result['complete'])
        self.assertEqual([row['id'] for row in result['rows']], [current])
        self.assertEqual(self.source.await_count, 1)
        self.assertEqual(self.book.all(), before)

    async def test_reminder_terminal_enabled_rows_stay_revocable_and_history_unchanged(self):
        keys = []
        for number, status in enumerate(('ended', 'expired', 'cancelled', 'history')):
            key = self.create(100 + number)
            self.book.act(key, 2, 'join')
            self.book.set_reminder(key, 2, True, expected_revision=self.book.get(key)['revision'])
            self.book.state['plans'][key]['status'] = status
            keys.append(key)
        result = await self.api.list_for_member(self.guild, 2)
        self.assertEqual([row['id'] for row in result['rows']], keys)
        self.assertEqual(self.source.await_count, 4)
        for row in result['rows']:
            self.assertTrue(row['enabled'])
            self.assertTrue(row['can_disable'])
            self.assertFalse(row['can_enable'])
        cancelled = result['rows'][2]
        result = await self.api.set_for_member(self.guild, 2, cancelled['id'], enabled=False,
                                               expected_version=cancelled['version'])
        self.assertEqual(result['status'], 'updated')
        self.assertEqual(len((await self.api.list_for_member(self.guild, 2))['rows']), 3)
        # Direct API reads and My Plans retain history; only the center list is narrowed.
        self.assertEqual((await self.api.read_for_member(self.guild, 2, cancelled['id']))['status'], 'ok')
        self.assertEqual({row['id'] for row in await query(self.cog, self.guild, 2, mine=True)}, set(keys))

    async def test_reminder_list_keeps_current_live_and_unconfirmed_without_reminders(self):
        keys = []
        for number, status in enumerate(('open', 'due', 'gathering', 'live', 'open')):
            key = self.create(100 + number)
            self.book.act(key, 2, 'join')
            self.book.state['plans'][key]['status'] = status
            if number == 4:
                self.book.state['plans'][key]['unconfirmed'] = [2]
            keys.append(key)
        result = await self.api.list_for_member(self.guild, 2)
        self.assertEqual([row['id'] for row in result['rows']], keys)
        self.assertEqual(self.source.await_count, 5)
        self.assertEqual([row['status'] for row in result['rows']], ['open', 'due', 'gathering', 'live', 'unconfirmed'])
        self.assertTrue(all(not row['enabled'] for row in result['rows']))

    async def test_reminder_list_rechecks_terminal_and_withdrawn_after_later_await(self):
        ended, retained, withdrawn, other = [self.create(100 + n) for n in range(4)]
        for key in (ended, retained, withdrawn, other):
            self.book.act(key, 2, 'join')
        for key in (retained, withdrawn):
            self.book.set_reminder(key, 2, True, expected_revision=self.book.get(key)['revision'])
        self.book.state['plans'][withdrawn]['status'] = 'ended'
        async def drift(cog, guild, actor, plan):
            if plan['id'] == other:
                self.book.state['plans'][ended]['status'] = 'ended'
                self.book.state['plans'][retained]['status'] = 'cancelled'
                self.book.set_reminder(withdrawn, actor, False, expected_revision=self.book.get(withdrawn)['revision'])
        self.source.side_effect = drift
        result = await self.api.list_for_member(self.guild, 2)
        self.assertTrue(result['complete'])
        self.assertEqual([row['id'] for row in result['rows']], [retained, other])
        self.assertTrue(result['rows'][0]['can_disable'])
        self.assertEqual(self.source.await_count, 4)

    async def test_reminder_list_rechecks_later_plan_before_its_source_fetch(self):
        first, later = self.create(), self.create(3)
        for key in (first, later):
            self.book.act(key, 2, 'join')
        async def end_later(cog, guild, actor, plan):
            if plan['id'] == first:
                self.book.state['plans'][later]['status'] = 'expired'
            else:
                raise AssertionError('Terminal plan no longer needs a source lookup')
        self.source.side_effect = end_later
        result = await self.api.list_for_member(self.guild, 2)
        self.assertEqual([row['id'] for row in result['rows']], [first])
        self.assertEqual(self.source.await_count, 1)

    async def test_reminder_scope_uses_actor_consent_and_not_elapsed_time(self):
        terminal = self.create()
        self.book.state['plans'][terminal]['capacity'] = 3
        for actor in (2, 3):
            self.book.act(terminal, actor, 'join')
        self.book.set_reminder(terminal, 3, True, expected_revision=self.book.get(terminal)['revision'])
        self.book.state['plans'][terminal]['status'] = 'ended'
        self.assertEqual(await self.api.list_for_member(self.guild, 2), dict(complete=True, rows=[]))
        self.source.assert_not_awaited()
        self.assertEqual([row['id'] for row in (await self.api.list_for_member(self.guild, 3))['rows']], [terminal])
        # A date/deadline alone is not a definitive terminal state.
        current = self.create(4)
        self.book.act(current, 2, 'join')
        self.book.clock = lambda: 30000
        result = await self.api.list_for_member(self.guild, 2)
        self.assertEqual([row['id'] for row in result['rows']], [current])
        self.assertFalse(result['rows'][0]['can_enable'])

    async def test_reminder_terminal_with_enabled_consent_still_reports_source_failure(self):
        key = self.create()
        self.book.act(key, 2, 'join')
        self.book.set_reminder(key, 2, True, expected_revision=self.book.get(key)['revision'])
        self.book.state['plans'][key]['status'] = 'ended'
        self.source.side_effect = AccessError('temporary_failure')
        self.assertEqual(await self.api.list_for_member(self.guild, 2),
                         dict(complete=False, rows=[], reason='temporary_failure'))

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

    async def test_channel_filter_applies_to_modern_and_legacy_without_changing_default(self):
        local = self.create(2)
        other = self.create(2)
        self.book.state['plans'][other]['channel'] = 31
        def old(mid, channel):
            return N(guild_id=self.guild.id, leader_id=2, join_now=[], join_later=[], mode='PC',
                     message_id=mid, channel_id=channel, cancelled=False)
        teams = N(states={11: old(11,30), 12: old(12,31)}, is_state_expired=lambda obj: False)
        self.cog.bot.get_cog = lambda _: teams
        channel = N(fetch_message=AsyncMock(return_value=N(author=N(id=9))))
        with patch('features.plan_services.fresh_source', new=AsyncMock(return_value=(None,channel))) as fresh:
            for scope, expected in ((30,{local,'legacy:11'}), (31,{other,'legacy:12'}),
                                    (32,set()), (None,{local,other,'legacy:11','legacy:12'})):
                with self.subTest(scope=scope):
                    fresh.reset_mock()
                    kwargs = {} if scope is None else dict(channel_id=scope)
                    rows = await query(self.cog,self.guild,2,mine=True,**kwargs)
                    self.assertEqual({row['id'] for row in rows},expected)
                    self.assertEqual({call.args[2] for call in fresh.await_args_list},
                                     {30,31} if scope is None else {scope} if expected else set())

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
