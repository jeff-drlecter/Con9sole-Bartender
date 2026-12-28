"""02 security/UI contract tests. Fake 03 service is NOT 03 integration evidence."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import config
from cogs.squad_cards import FootprintView, ParticipantPages, InterestRosterPages
from core.private_source import Source, SourceUnavailable
from core.newcomer_routes import show_next_steps, show_route
from features import squad_interest as interest, squad_participants as participants
from features.notification_center import show_center, CenterView
from features.plan_reminder_client import query, ReminderUnavailable
from features.notification_words import text, COPY


class Fake03:
    version=1
    def __init__(self,rows):self.rows=rows;self.writes=[]
    async def list_for_member(self,guild,actor):
        assert actor==10 and guild.id==config.GUILD_ID
        return {'rows':copy.deepcopy(self.rows),'complete':True}
    async def set_for_member(self,guild,actor,key,*,enabled,expected_version):
        self.writes.append((actor,key,enabled,expected_version))
        row=next(r for r in self.rows if r['id']==key)
        if row['version']!=expected_version:return {'status':'conflict'}
        row.update(enabled=enabled,version=row['version']+'x')
        return {'status':'updated'}


class PrivateCenterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();db=Path(self.tmp.name)/'test.db'
        self.patches=[patch.object(interest,'STATS_DB',db),patch.object(participants,'STATS_DB',db)]
        for p in self.patches:p.start()
        self.members={uid:N(id=uid,bot=False,display_name=f'User {uid}',roles=[]) for uid in range(10,61)}
        self.guild=N(id=config.GUILD_ID)
        self.permissions={uid:discord.Permissions(view_channel=True,read_message_history=True,send_messages=False) for uid in self.members}
        self.channel=MagicMock(spec=discord.TextChannel);self.channel.id=100;self.channel.guild=self.guild;self.channel.nsfw=False
        self.channel.permissions_for.side_effect=lambda m:self.permissions[m.id]
        self.message=N(id=500,author=N(id=99),channel=self.channel,embeds=[])
        self.channel.fetch_message=AsyncMock(return_value=self.message)
        self.guild.fetch_roles=AsyncMock(return_value=[])
        self.guild.fetch_channel=AsyncMock(return_value=self.channel)
        async def fetch(uid):
            if uid not in self.members:raise discord.NotFound(N(status=404,reason='gone'),{'message':'gone'})
            return self.members[uid]
        self.guild.fetch_member=AsyncMock(side_effect=fetch)
        self.api=Fake03([])
        self.client=N(user=N(id=99),get_cog=lambda name:N(personal_reminders_v1=self.api) if name=='SquadPlans' else None)
        self.cog=N(lock=asyncio.Lock())
        self.topic=interest.topic(self.guild.id,'Game @everyone 原名');interest.remember(self.topic)
        interest.track_card(self.topic['id'],100,500)

    def tearDown(self):
        for p in self.patches:p.stop()
        self.tmp.cleanup()

    def i(self):
        return N(user=self.members[10],guild=self.guild,guild_id=self.guild.id,channel=self.channel,channel_id=100,message=self.message,client=self.client,
            response=N(is_done=lambda:False,defer=AsyncMock(),send_message=AsyncMock(),edit_message=AsyncMock()),
            followup=N(send=AsyncMock()),edit_original_response=AsyncMock(),permissions=self.permissions[10])

    def plan(self):
        return dict(id='p',game='Game 03 原名',start=2000000000,status='due',enabled=True,can_enable=False,can_disable=True,version='registration-1:revision-0',url=f'https://discord.com/channels/{self.guild.id}/100/500')

    async def test_both_rosters_revoke_then_move_and_refresh_never_emit_old_snapshot(self):
        for uid in self.members:interest.toggle(self.topic['id'],self.guild.id,uid)
        participants.save(500,self.guild.id,100,{str(uid):'old' for uid in self.members})
        i=self.i();footprint=FootprintView(None,self.topic)
        for pages in [ParticipantPages(i),InterestRosterPages(10,[],self.topic['label'],source_view=footprint,source_message=self.message)]:
            self.permissions[10].view_channel=True
            await pages.load(i);self.assertIn('<@10>',pages.embed().description)
            self.permissions[10].view_channel=False
            await pages.move(i,1)
            kw=i.edit_original_response.call_args.kwargs
            self.assertIsNone(kw['embed']);self.assertIsNone(kw['view']);self.assertEqual(pages.pages,[''])
            await pages.move(i,0);self.assertIsNone(i.edit_original_response.call_args.kwargs['embed'])

    async def test_membership_and_source_changes_are_refiltered_not_cached(self):
        participants.save(500,self.guild.id,100,{'10':'old','11':'left','12':'hidden','13':'bot'})
        i=self.i();pages=ParticipantPages(i);await pages.load(i)
        del self.members[11];self.permissions[12].view_channel=False;self.members[13].bot=True
        self.members[10].display_name='Changed @everyone'
        await pages.move(i,0)
        body=i.edit_original_response.call_args.kwargs['embed'].description
        self.assertIn('Changed',body);self.assertNotIn('@everyone',body)
        for uid in (11,12,13):self.assertNotIn(f'<@{uid}>',body)
        self.channel.fetch_message.side_effect=discord.NotFound(N(status=404,reason='gone'),{'message':'gone'})
        await pages.move(i,0);self.assertIsNone(i.edit_original_response.call_args.kwargs['embed'])

    async def test_roster_toggle_denies_before_store_write_after_revocation(self):
        i=self.i();view=FootprintView(None,self.topic)
        pages=InterestRosterPages(10,[],self.topic['label'],source_view=view,source_message=self.message)
        await pages.load(i);self.permissions[10].read_message_history=False
        await pages.children[-1].callback(i)
        self.assertEqual(interest.preferences(self.topic['id']),{})
        self.assertIsNone(i.edit_original_response.call_args.kwargs['embed'])

    async def test_four_consent_combinations_and_missing_service_are_distinct(self):
        for has_plan,has_game in [(False,False),(True,False),(False,True),(True,True)]:
            self.api.rows=[self.plan()] if has_plan else []
            interest.cancel(self.topic['id'],self.guild.id,10)
            if has_game:interest.toggle(self.topic['id'],self.guild.id,10)
            i=self.i();await show_center(self.cog,i)
            fields=i.followup.send.call_args.kwargs['embed'].fields
            self.assertEqual([f.value for f in fields],[str(int(has_plan)),str(int(has_game))])
        self.client.get_cog=lambda _:None
        i=self.i();await show_center(self.cog,i)
        self.assertIn('不代表',i.followup.send.call_args.kwargs['embed'].fields[0].value)

    def panel_click(self):
        i = self.i()
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.response.is_done = lambda: i.response.edit_message.called or i.response.defer.called
        return i

    async def test_private_navigation_acknowledges_first_and_checks_source_twice(self):
        i = self.panel_click()
        events = []
        i.response.edit_message.side_effect = lambda **kwargs: events.append('loading')
        async def fetch(channel_id):
            events.append('source')
            return self.channel
        self.guild.fetch_channel.side_effect = fetch
        home = CenterView(self.cog, Source(10, self.guild.id, 100), i.user)
        await home.children[0].callback(i)
        self.assertEqual(events, ['loading', 'source', 'source'])
        ack = i.response.edit_message.await_args.kwargs
        self.assertIsNone(ack['view'])
        self.assertIsNone(ack['embed'])
        self.assertIn('正在', ack['content'])
        self.assertEqual(ack['allowed_mentions'].to_dict(), {'parse': []})
        i.response.defer.assert_not_awaited()
        i.followup.send.assert_not_awaited()
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['view'].section, 'plans')
        self.assertIsNone(result['content'])

    async def test_navigation_drops_revoked_results_and_never_edits_a_public_card(self):
        i = self.panel_click()
        self.api.rows = [self.plan()]
        home = CenterView(self.cog, Source(10, self.guild.id, 100), i.user)
        self.guild.fetch_channel.side_effect = [self.channel, OSError('lost access')]
        await home.open(i, 'plans')
        result = i.edit_original_response.await_args.kwargs
        self.assertIsNone(result['view'])
        self.assertIsNone(result['embed'])
        self.assertNotIn('Game 03', result['content'])
        self.guild.fetch_channel.reset_mock(side_effect=True)
        for owner, private in [(11, True), (10, False)]:
            i = self.i()
            i.user = self.members[owner]
            i.type = discord.InteractionType.component
            i.message.flags = discord.MessageFlags(ephemeral=private)
            await home.open(i, 'games')
            i.response.edit_message.assert_not_awaited()
            i.edit_original_response.assert_not_awaited()
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        self.guild.fetch_channel.assert_not_awaited()

    async def test_home_counts_own_subscriptions_without_looking_up_cards(self):
        for index, label in enumerate(('Synthetic game A', 'Synthetic game B', 'Another member only')):
            topic = interest.topic(self.guild.id, label)
            interest.remember(topic)
            interest.track_card(topic['id'], 200 + index, 600 + index)
            interest.toggle(topic['id'], self.guild.id, 10 if index < 2 else 11)

        interaction = self.i()
        with patch.object(interest, 'cards', wraps=interest.cards) as cards:
            await show_center(self.cog, interaction)

        embed = interaction.followup.send.call_args.kwargs['embed']
        self.assertEqual([field.value for field in embed.fields], ['0', '2'])
        self.assertNotIn('Synthetic game', str(embed.to_dict()))
        cards.assert_not_called()
        self.assertEqual(
            [call.args for call in self.guild.fetch_channel.await_args_list],
            [(interaction.channel_id,), (interaction.channel_id,)],
        )

    async def test_game_visibility_lookup_is_page_local_and_rechecked_when_returning(self):
        keys = []
        for n in range(42):
            topic = interest.topic(self.guild.id, f'Example {n:02d}')
            interest.remember(topic)
            interest.track_card(topic['id'], 100, 1200 + n)
            interest.toggle(topic['id'], self.guild.id, 10)
            keys.append(topic['id'])
        i = self.panel_click()
        with patch.object(interest, 'cards', wraps=interest.cards) as cards:
            await show_center(self.cog, i)
            home = i.followup.send.await_args.kwargs['embed']
            self.assertIn('1/1', home.footer.text)
            self.assertEqual(home.fields[1].value, '42')
            cards.assert_not_called()
            await show_center(self.cog, i, section='games', page=99)
            view = i.followup.send.await_args.kwargs['view']
            self.assertEqual([c.args[0] for c in cards.call_args_list], keys[40:])
            self.assertEqual([r['id'] for r in view.rows], keys[40:])
            self.assertIn('3/3', view.embed().footer.text)
            self.assertIn('Example 40', view.embed().description)
            self.assertEqual([(o.label, o.description) for o in view.children[0].options],
                             [('Example 40', '下次通知'), ('Example 41', '下次通知')])
            cards.reset_mock()
            await next(b for b in view.children if getattr(b, 'label', '') == '上一頁').callback(i)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertEqual([c.args[0] for c in cards.call_args_list], keys[20:40])
            cards.reset_mock()
            with patch('features.notification_center.fresh_access', side_effect=SourceUnavailable):
                await next(b for b in view.children if getattr(b, 'label', '') == '下一頁').callback(i)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertEqual([c.args[0] for c in cards.call_args_list], keys[40:])
            self.assertNotIn('Example', view.embed().description)
            self.assertEqual([(o.value, o.label, o.description) for o in view.children[0].options],
                             [(key, '無法查看來源的遊戲訂閱', '下次通知') for key in keys[40:]])

    async def test_same_game_reminders_show_local_date_and_state_before_selection(self):
        self.api.rows = [dict(self.plan(), id='late', start=1798732800, status='open'),
                         dict(self.plan(), id='early', start=1798729200, status='due', enabled=False)]
        i = self.panel_click()
        await show_center(self.cog, i, section='plans')
        select = i.followup.send.await_args.kwargs['view'].children[0]
        first, second = select.options
        self.assertEqual(first.label, second.label)
        self.assertIn('01/01 00:00', first.description)
        self.assertIn('UTC+8', first.description)
        self.assertIn('已開啟', first.description)
        self.assertIn('31/12 23:00', second.description)
        self.assertIn('未開啟', second.description)
        self.assertLessEqual(len(first.description), 100)
        with patch.object(type(select), 'values', new=property(lambda _: ['early'])):
            await select.callback(i)
        self.assertEqual(i.edit_original_response.await_args.kwargs['view'].selected['id'], 'early')
        self.assertEqual(self.api.writes, [])

    async def test_reminder_picker_keeps_unknown_time_and_status_safe(self):
        self.api.rows = [dict(self.plan(), start=None, status='history'),
                         dict(self.plan(), id='other', start=1e30, status='page')]
        i = self.i()
        await show_center(self.cog, i, section='plans')
        panel = i.followup.send.await_args.kwargs['view']
        history, other = panel.children[0].options
        self.assertIn('歷史', history.description)
        self.assertIn('狀態未能確認', other.description)
        self.assertNotIn('<t:', panel.embed().description)
        self.assertNotIn('1970', history.description)

    async def test_last_finished_reminder_withdrawal_retains_success_on_empty_list(self):
        self.api.rows = [dict(self.plan(), status='ended')]
        i = self.panel_click()
        await show_center(self.cog, i, section='detail', key='p')
        detail = i.followup.send.await_args.kwargs['view']
        async def disable(*args, **kwargs):
            self.api.rows.clear()
            return {'status': 'updated'}
        with patch.object(self.api, 'set_for_member', side_effect=disable) as write:
            await detail.set_plan(i, False)
            write.assert_awaited_once()
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['content'], text(i.user, 'saved'))
        self.assertEqual(result['view'].section, 'plans')
        self.assertIn('我的約局', result['embed'].description)
        self.assertIsNone(result['view'].selected)

    async def test_plan_detail_toggle_and_back_keep_page_and_reload_current_rows(self):
        self.api.rows = [dict(self.plan(), id=f'p{n}') for n in range(25)]
        i = self.panel_click()
        await show_center(self.cog, i, section='plans', page=1)
        listing = i.followup.send.await_args.kwargs['view']
        pick = listing.children[0]
        with patch.object(type(pick), 'values', new=property(lambda _: ['p23'])):
            await pick.callback(i)
        detail = i.edit_original_response.await_args.kwargs['view']
        self.assertEqual(detail.selected['id'], 'p23')
        self.assertEqual(detail.page, 1)
        await detail.set_plan(i, False)
        changed = i.edit_original_response.await_args.kwargs['view']
        self.assertFalse(changed.selected['enabled'])
        self.api.rows.pop()
        await next(b for b in changed.children if b.label == '返回').callback(i)
        listing = i.edit_original_response.await_args.kwargs['view']
        self.assertEqual([o.value for o in listing.children[0].options], ['p20','p21','p22','p23'])
        self.assertEqual(len(self.api.writes), 1)

    async def test_game_cancel_stays_on_page_until_last_item_removed(self):
        for n in range(22):
            topic = interest.topic(self.guild.id, f'Game {n}')
            interest.remember(topic)
            interest.toggle(topic['id'], self.guild.id, 10)
        i = self.i()
        await show_center(self.cog, i, section='games', page=1)
        view = i.followup.send.await_args.kwargs['view']
        for page, count in [(1, 1), (0, 20)]:
            await view.cancel_game(i, view.children[0].options[0].value)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertEqual(view.page, page)
            self.assertEqual(len(view.children[0].options), count)
        self.assertEqual(len(interest.own_preferences(self.guild.id, 10)), 20)

    async def test_mutations_are_separate_and_stale_03_version_is_forwarded_unchanged(self):
        self.api.rows=[self.plan()];interest.toggle(self.topic['id'],self.guild.id,10,'always')
        i=self.i();await show_center(self.cog,i,section='detail',key='p')
        view=i.followup.send.call_args.kwargs['view']
        self.api.rows[0].update(version='rejoined:revision-1',enabled=False)
        await view.set_plan(i,True)
        self.assertEqual(self.api.writes[-1][-1],'registration-1:revision-0')
        self.assertFalse(self.api.rows[0]['enabled']);self.assertEqual(interest.preferences(self.topic['id']),{10:'always'})
        await view.cancel_game(i,self.topic['id'])
        self.assertFalse(self.api.rows[0]['enabled']);self.assertEqual(interest.preferences(self.topic['id']),{})
        self.assertEqual(len(self.api.writes),1)

    async def test_masked_subscriptions_can_be_cancelled_by_kind_in_either_order(self):
        self.api.rows = [self.plan()]
        keys = []
        for name in ('Alpha', 'Bravo'):
            topic = interest.topic(self.guild.id, name)
            interest.remember(topic)
            keys.append(topic['id'])
            interest.toggle(topic['id'], self.guild.id, 11, 'always')
        for region, hidden in [('香港', '睇唔到來源嘅遊戲訂閱'), ('台灣', '無法查看來源的遊戲訂閱')]:
            self.members[10].roles = [N(name='語境偏好｜' + region, managed=False,
                                        permissions=discord.Permissions.none())]
            for long_index in (0, 1):
                with self.subTest(region=region, long_index=long_index):
                    ongoing, once = keys[long_index], keys[1 - long_index]
                    for key in keys:
                        interest.cancel(key, self.guild.id, 10)
                    interest.toggle(ongoing, self.guild.id, 10, 'always')
                    interest.toggle(once, self.guild.id, 10, 'once')
                    i = self.panel_click()
                    await show_center(self.cog, i)
                    home = i.followup.send.await_args.kwargs
                    self.assertTrue(home['ephemeral'])
                    button = next(b for b in home['view'].children if b.label == '遊戲訂閱')
                    click = self.panel_click()
                    await button.callback(click)
                    panel = click.edit_original_response.await_args.kwargs
                    pick = panel['view'].children[0]
                    self.assertEqual([o.value for o in pick.options], keys)
                    labels = ['下次通知', '下次通知']
                    labels[long_index] = '長期跟局'
                    self.assertEqual([(o.label, o.description) for o in pick.options],
                                     [(hidden, label) for label in labels])
                    self.assertEqual(panel['embed'].description.splitlines(),
                                     [f'• {hidden} · {label}' for label in labels])
                    pick._values = [o.value for o in pick.options if o.description == '長期跟局']
                    await pick.callback(self.panel_click())
                    self.assertEqual(interest.preferences(ongoing), {11: 'always'})
                    self.assertEqual(interest.preferences(once), {10: 'once', 11: 'always'})
                    self.assertEqual(self.api.writes, [])
                    self.assertEqual(self.api.rows, [self.plan()])

    async def test_revoked_panel_cannot_cancel_from_old_game_option(self):
        key = self.topic['id']
        interest.toggle(key, self.guild.id, 10)
        i = self.panel_click()
        await show_center(self.cog, i, section='games')
        pick = i.followup.send.await_args.kwargs['view'].children[0]
        pick._values = [pick.options[0].value]
        self.permissions[10].view_channel = False
        click = self.panel_click()
        await pick.callback(click)
        self.assertIsNone(click.edit_original_response.await_args.kwargs['view'])
        self.assertEqual(interest.preferences(key), {10: 'once'})

    async def test_hidden_game_label_redacted_cancel_still_only_withdraws_own_consent(self):
        interest.toggle(self.topic['id'],self.guild.id,10);interest.toggle(self.topic['id'],self.guild.id,11)
        hidden=MagicMock(spec=discord.TextChannel);hidden.guild=self.guild
        hidden.permissions_for.return_value=discord.Permissions.none()
        # Source panel remains visible; tracked card channel loses access.
        interest.track_card(self.topic['id'],200,500)
        self.guild.fetch_channel.side_effect=lambda cid:self.channel if cid==100 else hidden
        i=self.i();await show_center(self.cog,i,section='games')
        view=i.followup.send.call_args.kwargs['view']
        self.assertNotIn('Game',view.embed().description)
        await view.cancel_game(i,self.topic['id'])
        self.assertEqual(interest.preferences(self.topic['id']),{11:'once'})

    async def test_no_role_bypass_and_errors_do_not_return_empty_success(self):
        for role in ('Member','Helpers','Tester'):
            self.members[10].roles=[N(name=role,managed=True)]
            self.permissions[10].read_message_history=False
            i=self.i();await show_center(self.cog,i)
            self.assertIsNone(i.followup.send.call_args.kwargs['embed'])
        self.permissions[10].read_message_history=True
        self.guild.fetch_member.side_effect=OSError('offline')
        i=self.i();await show_center(self.cog,i)
        self.assertIsNone(i.followup.send.call_args.kwargs['embed'])

    async def test_next_steps_owner_bound_no_hidden_help_and_return_callback(self):
        self.permissions[10].send_messages=False
        i=self.i();back=AsyncMock();await show_next_steps(i,return_to=back)
        view=i.followup.send.call_args.kwargs['view']
        self.assertEqual([b.label for b in view.children],['選擇遊戲','找 Helper','先觀望','返回'])
        await view.children[1].callback(i)
        self.assertNotIn('<#',i.edit_original_response.call_args.kwargs['content'])
        await view.back(i);back.assert_awaited_once()
        i.user=self.members[11];self.assertFalse(await view.interaction_check(i))

    async def test_language_matrix_only_translates_bot_copy_and_failure_is_private(self):
        for code,name in [('neutral',None),('hk','語境偏好｜香港'),('tw','語境偏好｜台灣')]:
            m=self.members[10];m.roles=[] if not name else [N(name=name,managed=False,permissions=discord.Permissions.none())]
            for key in COPY:self.assertTrue(text(m,key,page=1,total=2))
            self.api.rows=[self.plan()]
            i=self.i();await show_center(self.cog,i,section='plans')
            self.assertIn('Game 03 原名',i.followup.send.call_args.kwargs['embed'].description)
            self.assertTrue(i.followup.send.call_args.kwargs['ephemeral'])
            await show_route(i,'games')
            content=i.followup.send.call_args.kwargs['content']
            self.assertIn('揀遊戲' if code=='hk' else '選擇遊戲',content)

    async def test_pending_game_is_reported_without_creating_plan_consent(self):
        interest.toggle(self.topic['id'],self.guild.id,10,'always')
        interest.reserve('s',self.topic['id'],[10])
        i=self.i();await show_center(self.cog,i,section='games')
        self.assertIn('待處理',i.followup.send.call_args.kwargs['embed'].description)
        self.assertEqual(i.followup.send.await_args.kwargs['view'].children[0].options[0].description,
                         '長期跟局 · 待處理')
        self.assertEqual(self.api.writes,[])

    async def test_reserved_plan_only_game_only_both_and_neither_are_separate(self):
        for session,plan,game in [('plan',True,False),('game',False,True),('both',True,True),('neither',False,False)]:
            interest.cancel(self.topic['id'],self.guild.id,10)
            if game:interest.toggle(self.topic['id'],self.guild.id,10)
            self.api.rows=[self.plan()] if plan else []
            interest.reserve(session,self.topic['id'],[10],plan_users={10} if plan else set())
            i=self.i();await show_center(self.cog,i)
            self.assertEqual([f.value for f in i.followup.send.call_args.kwargs['embed'].fields],
                             [str(int(plan)),str(int(game))])
            interest.end_session(session)

    async def test_game_withdrawal_retains_independent_plan_receipt_across_retry(self):
        interest.toggle(self.topic['id'],self.guild.id,10)
        interest.reserve('both',self.topic['id'],[10],plan_users={10})
        interest.cancel(self.topic['id'],self.guild.id,10)
        rev=interest.claim_delivery('both',self.topic['id'],0)
        # This is receipt provenance, NOT a substitute for 03's current consent check.
        self.assertEqual(interest.delivery_users('both',self.topic['id'],0,rev),[10])
        self.assertEqual(interest.own_preferences(self.guild.id,10),[])
        interest.finish_delivery('both',self.topic['id'],0,retry=True,expected_revision=rev)
        rev=interest.claim_delivery('both',self.topic['id'],0)
        self.assertEqual(interest.delivery_users('both',self.topic['id'],0,rev),[10])
        interest.end_session('both')
        self.assertEqual(interest.delivery_users('both',self.topic['id'],0,rev),[])

    async def test_legacy_receipts_are_unknown_not_game_subscriptions_or_empty_success(self):
        interest.reserve('legacy',self.topic['id'],[10],plan_users={10})
        from core.sqlite_storage import connect_sqlite
        with connect_sqlite(interest.STATS_DB) as conn:
            conn.execute("UPDATE squad_interest_delivery SET origins='{}'")
        i=self.i();await show_center(self.cog,i,section='games')
        e=i.followup.send.call_args.kwargs['embed']
        self.assertIn('未能確認',e.description);self.assertNotIn('目前沒有',e.description)
        self.assertEqual(interest.own_preferences(self.guild.id,10),[])
        self.assertEqual(interest.unattributed_deliveries(self.guild.id,10),1)

    async def test_uncertain_game_receipt_never_claims_pending_success(self):
        interest.toggle(self.topic['id'],self.guild.id,10)
        interest.reserve('uncertain',self.topic['id'],[10])
        interest.claim_delivery('uncertain',self.topic['id'],0)
        i=self.i();await show_center(self.cog,i,section='games')
        self.assertIn('結果未確認',i.followup.send.call_args.kwargs['embed'].description)
        self.assertEqual(i.followup.send.await_args.kwargs['view'].children[0].options[0].description,
                         '處理中／結果未確認')
        self.assertEqual(interest.pending_deliveries('uncertain',self.topic['id']),[])

    async def test_wrong_owner_guild_channel_and_private_thread_membership_fail_closed(self):
        source=Source(10,self.guild.id,100,500)
        for attr,value in [('user',self.members[11]),('guild_id',0),('channel_id',200)]:
            i=self.i();setattr(i,attr,value)
            with self.assertRaises(SourceUnavailable):await source.resolve(i)
        thread=MagicMock(spec=discord.Thread);thread.id=100;thread.guild=self.guild;thread.parent_id=200
        thread.permissions_for.side_effect=self.channel.permissions_for.side_effect
        thread.is_private.return_value=True
        thread.fetch_member=AsyncMock(side_effect=discord.NotFound(N(status=404,reason='gone'),{'message':'gone'}))
        self.guild.fetch_channel.side_effect=lambda cid:thread if cid==100 else self.channel
        with self.assertRaises(SourceUnavailable):await source.resolve(self.i())

    async def test_rest_role_revocation_wins_over_stale_gateway_permissions(self):
        client=discord.Client(intents=discord.Intents.none())
        state=client._connection
        gid=self.guild.id
        allowed=discord.Permissions(view_channel=True,read_message_history=True).value
        data={'id':str(gid),'name':'fixture','owner_id':'999','roles':[
            {'id':str(gid),'name':'@everyone','permissions':'0'},
            {'id':'77','name':'Member','permissions':str(allowed)}]}
        guild=discord.Guild(data=data,state=state)
        member=discord.Member(data={'user':{'id':'10','username':'member','discriminator':'0','avatar':None},'roles':['77'],'joined_at':None,'flags':0},guild=guild,state=state)
        channel=discord.TextChannel(state=state,guild=guild,data={'id':'100','name':'private','type':0,'position':0,'permission_overwrites':[]})
        self.assertTrue(channel.permissions_for(member).view_channel)
        revoked=discord.Role(guild=guild,state=state,data={'id':'77','name':'Member','permissions':'0'})
        i=self.i();i.guild=guild
        with patch.object(discord.Guild,'fetch_member',AsyncMock(return_value=member)), \
             patch.object(discord.Guild,'fetch_channel',AsyncMock(return_value=channel)), \
             patch.object(discord.Guild,'fetch_roles',AsyncMock(return_value=[guild.default_role,revoked])):
            with self.assertRaises(SourceUnavailable):await Source(10,gid,100).resolve(i)
        # The permission snapshot never mutates the shared gateway objects.
        self.assertTrue(channel.permissions_for(member).view_channel)

    async def test_paused_squad_feature_offers_checked_next_steps(self):
        from features.drink_views import FeatureButton
        self.client.get_cog=lambda _:None
        for name in ('SquadCards','SquadPlans'):
            i=self.i()
            await FeatureButton(label='entry',emoji='🎮',cog=name,method='menu_entry',row=0).callback(i)
            result=i.followup.send.call_args.kwargs
            self.assertIn('暫時',result['content'])
            self.assertEqual([b.label for b in result['view'].children],['選擇遊戲','找 Helper','先觀望','返回'])
