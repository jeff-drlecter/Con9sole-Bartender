"""Synthetic Welcome button -> private discovery -> explicit silent interest only."""
import asyncio
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import config
from cogs.member_entry import MemberEntryView
from features import welcome_fc_pilot as pilot
from features.plan_services import AccessError
from features.squad_interest_card import InterestView
from features.squad_plans import PlanBook, tonight_end
import test_squad_chat_prompt as chat_fixture


class WelcomePilot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        chat_fixture.ChatFlow.setUp(self)
        self.guild.text_channels = [self.channel]
        self.cog.lock = asyncio.Lock()
        self.guild.fetch_member = AsyncMock(return_value=N(id=9))
        self.channel.permissions_for.return_value.embed_links = True
        self.channel.send = AsyncMock(return_value=N(id=901))
        self.client = N(get_cog=lambda name: self.cog if name == 'SquadPlans' else None)
        self.welcome = N(id=config.WELCOME_CHANNEL_ID)
        for target, value in (('FC_WELCOME_PILOT_START', self.now), ('FC_WELCOME_PILOT_CHANNEL_ID', self.channel.id)):
            p = patch.object(config, target, value, create=True)
            p.start(); self.addCleanup(p.stop)
        p = patch.object(pilot.time, 'time', side_effect=lambda: self.now)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(pilot, 'fresh_source', new=AsyncMock(return_value=(self.user,self.channel)))
        self.pilot_source = p.start(); self.addCleanup(p.stop)

    plan = chat_fixture.ChatFlow.plan

    def interaction(self, **changes):
        return chat_fixture.ChatFlow.interaction(self, id=1001, client=self.client,
            channel=self.welcome, channel_id=self.welcome.id, **changes)

    async def open(self, i=None):
        i = i or self.interaction()
        button = next(b for b in MemberEntryView(welcome=True).children if b.custom_id == pilot.BUTTON_ID)
        await button.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return i.edit_original_response.await_args.kwargs

    async def test_refresh_only_updates_an_ephemeral_source(self):
        view = (await self.open())['view']
        for ephemeral in (False, True):
            i = self.interaction()
            i.message = N(flags=N(ephemeral=ephemeral))
            await view.refresh.callback(i)
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=not ephemeral)
            self.assertIsNotNone(i.edit_original_response.await_args.kwargs['view'])
        self.channel.send.assert_not_awaited()

    async def test_welcome_entry_lists_verified_live_clubs_without_signup_or_notifications(self):
        from features import squad_card_fc as fc
        import discord
        from unittest.mock import MagicMock
        old_view = (await self.open())['view']
        room = MagicMock(spec=discord.VoiceChannel)
        room.id, room.guild = 42, self.guild
        room.category, room.user_limit = N(name='EA SPORTS FC'), 4
        room.members = [N(id=55, bot=False)]
        room.permissions_for.return_value = N(view_channel=True, connect=True)
        self.user.guild = self.guild
        self.guild.fetch_channel = AsyncMock(return_value=room)
        session = dict(id='room', destination=30, message=800, mode='Clubs 球會',
            play_style='beginner', fc_drop_in=True, missing=2)
        cards = N(state={'sessions': {'42':session}}, bot=N(get_channel=lambda key: room))
        self.client.get_cog = lambda name: {'SquadPlans': self.cog, 'SquadCards': cards}.get(name)
        with patch.object(fc, 'source', new=AsyncMock(return_value=(self.user, self.channel))):
            result = await self.open()
            old_click = self.interaction()
            await old_view.gather.callback(old_click)
            self.assertIn('/30/800', old_click.edit_original_response.await_args.kwargs['content'])
            self.channel.send.assert_not_awaited()
            self.assertEqual(len(result['embed'].fields), 1)
            text = result['embed'].fields[0].value
            self.assertIn('新手友善', text)
            self.assertIn('房間空位 3', text)
            self.assertIn(f'/channels/{self.guild.id}/30/800', text)
            self.assertEqual([b.label for b in result['view'].children], ['重新查看今晚約局'])
            self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
            self.assertEqual(self.book.all(), [])
            self.assertEqual(self.book.interests(), [])
            session['fc_drop_in'] = False
            self.assertEqual(len((await self.open())['embed'].fields), 0)
            original_query = fc.query_rooms

            async def room_opens_during_lookup(*args):
                checked = await original_query(*args)
                session['fc_drop_in'] = True
                return checked

            with patch.object(fc, 'query_rooms', room_opens_during_lookup):
                await old_view.gather.callback(self.interaction())
            self.assertEqual(self.book.interests(), [])
        self.channel.send.assert_not_awaited()

    async def test_live_room_failure_is_unavailable_not_empty_or_new_gather_prompt(self):
        with patch('features.squad_card_fc.query_rooms', new=AsyncMock(side_effect=AccessError('temporary_failure'))):
            result = await self.open()
        self.assertIsNone(result['embed'])
        self.assertIsNone(result['view'])
        self.channel.send.assert_not_awaited()

    async def test_window_off_future_boundary_restart_and_old_buttons(self):
        for start, now, enabled in ((0,10000,False), (10001,10000,False),
                (10000,10000,True), (10000,10000+pilot.DURATION-1,True),
                (10000,10000+pilot.DURATION,False), (True,10000,False), (float('nan'),10000,False)):
            with patch.object(config, 'FC_WELCOME_PILOT_START', start):
                self.assertEqual(pilot.pilot_active(now),enabled)
        first = MemberEntryView(welcome=True)
        ids = {b.custom_id for b in first.children}
        self.assertTrue({'entry:plan:v2','entry:menu:v2','entry:invite:v2',pilot.BUTTON_ID} <= ids)
        self.now += pilot.DURATION
        self.assertNotIn(pilot.BUTTON_ID,{b.custom_id for b in MemberEntryView(welcome=True).children})
        i = self.interaction()
        await next(b for b in first.children if b.custom_id == pilot.BUTTON_ID).callback(i)
        self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
        self.pilot_source.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_private_only_future_available_links_no_signup(self):
        key = self.plan(game='EA SPORTS FC')
        self.plan(game='EA SPORTS FC',channel=31)
        self.plan(game='EA SPORTS FC',status='live')
        full = self.plan(game='EA SPORTS FC',capacity=2)
        self.book.act(full,3,'join')
        self.plan(game='EA SPORTS FC',owner=2)
        self.plan(game='EA SPORTS FC',start=tonight_end(self.now))
        past = self.plan(game='EA SPORTS FC')
        self.book.state['plans'][past]['start'] = self.now-10
        result = await self.open()
        self.assertEqual(len(result['embed'].fields),1)
        self.assertIn(str(self.book.get(key)['message']),result['embed'].fields[0].value)
        self.assertEqual([b.label for b in result['view'].children],['重新查看今晚約局'])
        self.assertEqual(result['allowed_mentions'].to_dict(),{'parse':[]})
        self.assertTrue(all(2 not in p['members'] for p in self.book.all()))
        self.channel.send.assert_not_awaited()

    async def test_empty_explicit_silent_card_once_restart_and_withdraw_controls(self):
        result = await self.open()
        self.assertIn('靜默意向卡',result['embed'].description)
        self.channel.send.assert_not_awaited()
        view = result['view']
        self.assertIn('先揪人，時間再夾',[b.label for b in view.children])
        await view.gather.callback(self.interaction())
        self.cog.book = PlanBook(self.book.path,clock=lambda:self.now)
        reopened = (await self.open())['view']
        await reopened.gather.callback(self.interaction())
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.await_args.kwargs
        self.assertTrue(sent['silent'])
        self.assertEqual(sent['allowed_mentions'].to_dict(),{'parse':[]})
        self.assertIsInstance(sent['view'],InterestView)
        row = self.cog.book.interest(sent['view'].key)
        self.assertEqual((row['channel'],row['owner'],row['members']),(30,2,[]))
        self.assertIn('撤回興趣',[b.label for b in sent['view'].children])
        self.assertEqual(self.cog.book.all(),[])

    async def test_unknown_send_is_not_retried_after_restart(self):
        view = (await self.open())['view']
        self.channel.send.side_effect = OSError('synthetic lost response')
        await view.gather.callback(self.interaction())
        self.cog.book = PlanBook(self.book.path,clock=lambda:self.now)
        reopened = (await self.open())['view']
        await reopened.gather.callback(self.interaction())
        self.channel.send.assert_awaited_once()

    async def test_revoked_access_route_and_wrong_owner_fail_closed(self):
        view = (await self.open())['view']
        for change in ('owner','source','route','expiry','cutoff'):
            with self.subTest(change=change):
                self.now = 10000
                self.routes['50'] = 30
                self.pilot_source.side_effect = None
                i = self.interaction(user=N(id=88,roles=[])) if change == 'owner' else self.interaction()
                if change == 'source': self.pilot_source.side_effect = AccessError('denied')
                if change == 'route': self.routes.clear()
                if change == 'expiry': self.now += 600
                if change == 'cutoff': self.now += pilot.DURATION
                await view.gather.callback(i)
                self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
                self.channel.send.assert_not_awaited()
        self.assertEqual(self.book.all(),[])

    async def test_lookup_failure_is_not_empty_or_gather(self):
        self.plan()
        self.source.side_effect = AccessError('temporary_failure')
        result = await self.open()
        self.assertIsNone(result['view'])
        self.assertIsNone(result['embed'])
        self.assertIn('無法核對',result['content'])
        self.channel.send.assert_not_awaited()

    async def test_withdrawal_during_card_lookup_and_last_seat_taken(self):
        key = self.plan(capacity=2)
        async def take_seat(*args):
            self.book.act(key,3,'join')
        self.source.side_effect = take_seat
        result = await self.open()
        self.assertFalse(result['embed'].fields)
        self.source.side_effect = None
        self.book.act(key,3,'leave')
        async def revoke(*args):
            self.pilot_source.side_effect = AccessError('denied')
        self.source.side_effect = revoke
        result = await self.open()
        self.assertIsNone(result['view'])

    async def test_channel_allowlist_and_other_guild_denied(self):
        with patch.object(config,'FC_WELCOME_PILOT_CHANNEL_ID',31):
            result = await self.open()
            self.assertIsNone(result['view'])
        result = await self.open(self.interaction(guild_id=42))
        self.assertIsNone(result['view'])
        self.channel.send.assert_not_awaited()

    async def test_cutoff_during_bot_lookup_never_sends(self):
        view = (await self.open())['view']
        async def expire(*args):
            self.now += pilot.DURATION
            return N(id=9)
        self.guild.fetch_member.side_effect = expire
        await view.gather.callback(self.interaction())
        self.channel.send.assert_not_awaited()

    async def test_private_locale_and_conflict_default(self):
        from features.language_preferences import ROLE_NAMES
        for chosen, title in ((('hk',),'有咩玩'),(('tw',),'玩什麼'),(('hk','tw'),'玩什麼'),((),'玩什麼')):
            self.user.roles = [N(name=ROLE_NAMES[key],managed=False,permissions=N(value=0)) for key in chosen]
            result = await self.open()
            self.assertIn(title,result['embed'].title)
        self.channel.send.assert_not_awaited()

    async def test_private_controls_expire_and_cross_channel_default_stays_restricted(self):
        from features.squad_interest_card import destination
        view = (await self.open())['view']
        with self.assertRaises(AccessError):
            await destination(self.cog,self.interaction(),self.channel.id)
        self.now += 600
        i = self.interaction()
        await view.refresh.callback(i)
        self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
        self.channel.send.assert_not_awaited()

    async def test_bot_cannot_send_is_not_an_interest_card(self):
        view = (await self.open())['view']
        self.channel.permissions_for.return_value.embed_links = False
        await view.gather.callback(self.interaction())
        self.channel.send.assert_not_awaited()

    def existing_interest(self, *, channel=30, owner=55, message=910):
        row, _ = self.book.begin_interest(guild=self.guild.id, channel=channel, owner=owner,
            prompt=123+message, game='EA SPORTS FC')
        self.book.publish_interest(row['id'],message)
        return row['id']

    async def test_existing_intent_link_suppresses_new_card_and_excludes_other_sources(self):
        self.existing_interest()
        self.existing_interest(channel=31,message=911)
        expired = self.existing_interest(message=912)
        self.book.state['interests'][expired]['expires'] = self.now
        result = await self.open()
        self.assertEqual(len(result['embed'].fields),1)
        self.assertIn('/30/910',result['embed'].fields[0].value)
        self.assertIn('時間待定',result['embed'].fields[0].value)
        self.assertIn('表態不等於報名',result['embed'].fields[0].value)
        self.assertNotIn('先揪人，時間再夾',[b.label for b in result['view'].children])
        self.channel.send.assert_not_awaited()

    async def test_existing_own_intent_keeps_source_link_instead_of_duplicate_offer(self):
        self.existing_interest(owner=self.user.id)
        result = await self.open()
        self.assertEqual(len(result['embed'].fields),1)
        self.assertNotIn('先揪人，時間再夾',[b.label for b in result['view'].children])

    async def test_intent_source_failure_conversion_and_replacement_rechecked(self):
        key = self.existing_interest()
        self.source.side_effect = AccessError('temporary_failure')
        result = await self.open()
        self.assertIsNone(result['view'])
        for mutation in ({'status':'converted'}, {'message':999}):
            self.book.state['interests'][key].update(status='open',message=910)
            async def mutate(*args):
                self.book.state['interests'][key].update(mutation)
            self.source.side_effect = mutate
            result = await self.open()
            self.assertFalse(result['embed'].fields)
        self.channel.send.assert_not_awaited()

    async def test_intent_created_after_empty_preview_prevents_new_card(self):
        view = (await self.open())['view']
        self.existing_interest()
        i = self.interaction()
        await view.gather.callback(i)
        self.channel.send.assert_not_awaited()
        self.assertIn('/30/910',i.edit_original_response.await_args.kwargs['content'])
        self.assertIn('未建立新卡',i.edit_original_response.await_args.kwargs['content'])

    async def test_same_channel_non_fc_plan_is_not_discovered(self):
        for game in ('Apex Legends', 'EA SPORTS FC / Apex'):
            self.plan(game=game)
        result = await self.open()
        self.assertFalse(result['embed'].fields)
        self.assertIn('先揪人，時間再夾',[b.label for b in result['view'].children])
        self.channel.send.assert_not_awaited()

    async def test_new_fc_plan_after_empty_preview_prevents_intent_send(self):
        view = (await self.open())['view']
        key = self.plan()
        i = self.interaction()
        await view.gather.callback(i)
        self.channel.send.assert_not_awaited()
        self.assertIn(str(self.book.get(key)['message']),i.edit_original_response.await_args.kwargs['content'])
        self.assertIn('未建立新卡',i.edit_original_response.await_args.kwargs['content'])

    async def test_four_am_boundary_requires_new_private_page(self):
        cutoff = tonight_end(self.now)
        self.now = cutoff - 60
        view = (await self.open())['view']
        self.now = cutoff + 60
        for button in (view.refresh,view.gather):
            i = self.interaction()
            await button.callback(i)
            self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
        self.channel.send.assert_not_awaited()
        fresh = (await self.open())['view']
        self.assertEqual(fresh.prompt_id,tonight_end(self.now))

    async def test_plan_game_changed_during_final_authorization_is_not_shown(self):
        key = self.plan()
        calls = 0
        async def change_game(*args):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.book.state['plans'][key]['game'] = 'Apex Legends'
            return self.user,self.channel
        self.pilot_source.side_effect = change_game
        result = await self.open()
        self.assertFalse(result['embed'].fields)
        self.channel.send.assert_not_awaited()

    async def test_four_am_crossed_during_permission_lookup_never_sends(self):
        cutoff = tonight_end(self.now)
        self.now = cutoff - 60
        view = (await self.open())['view']
        async def cross_boundary(*args):
            self.now = cutoff
            return N(id=9)
        self.guild.fetch_member.side_effect = cross_boundary
        await view.gather.callback(self.interaction())
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())

    async def test_new_plan_check_failure_does_not_create_interest(self):
        view = (await self.open())['view']
        self.plan()
        self.source.side_effect = AccessError('temporary_failure')
        await view.gather.callback(self.interaction())
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())
