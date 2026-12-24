"""Private event templates, real plan drafts and synthetic Discord transport."""
import asyncio
from datetime import datetime
from functools import partial
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from features.club_events import WEEKLY, next_slot, open_events
from features.plan_delivery_ui import Draft
from features.squad_plans import HK, PlanBook, parse_start


class ClubEventsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2030, 1, 2, 12, tzinfo=HK)
        self.enterContext(patch('cogs.squad_plans.parse_start', partial(parse_start, now=self.now)))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'plans.json'
        self.cog = SimpleNamespace(book=PlanBook(path, clock=lambda: self.now.timestamp()),
                                   lock=asyncio.Lock(), bot=SimpleNamespace(user=SimpleNamespace(id=99)))
        role = SimpleNamespace(id=config.VERIFIED_ROLE_ID, name='會員', managed=False,
                               permissions=discord.Permissions.none())
        self.guild = SimpleNamespace(id=config.GUILD_ID, fetch_roles=AsyncMock(return_value=[role]),
                                     create_scheduled_event=AsyncMock())
        self.owner, self.other, self.guild.me = [MagicMock(spec=discord.Member) for _ in range(3)]
        members = {1: self.owner, 2: self.other, 99: self.guild.me}
        for uid, actor in members.items():
            actor.id, actor.roles, actor.guild, actor.bot = uid, [role], self.guild, uid == 99
            actor.guild_permissions = discord.Permissions.none()
        self.guild.fetch_member = AsyncMock(side_effect=members.__getitem__)
        self.channels = {}
        for event, slug, name in zip(WEEKLY, ('tft', 'fc', 'mh'),
                                     ('♟️｜聯盟戰棋 TFT', '⚽｜EA SPORTS FC', '⚔️｜Monster Hunter')):
            ch = MagicMock(spec=discord.TextChannel)
            ch.id, ch.guild = event.channel_id, self.guild
            ch.category_id = {'tft': 1580883344453931161, 'fc': 1395299532904075386,
                              'mh': 1464936604907864184}[slug]
            ch.name, ch.category = f'{slug}-吹水組隊💬', SimpleNamespace(id=ch.category_id, name=name)
            ch.type = discord.ChannelType.text
            ch.permissions_for.return_value = discord.Permissions(
                view_channel=True, read_message_history=True, send_messages=True, embed_links=True)
            ch.fetch_message.return_value = SimpleNamespace(author=self.guild.me)
            self.channels[ch.id] = ch
        self.guild.fetch_channel = AsyncMock(side_effect=self.channels.__getitem__)
        self.routes = {'1395299532904075386': WEEKLY[1].channel_id}
        cards = SimpleNamespace(state={'settings': {'routes': self.routes}})
        self.cog.bot.get_cog = lambda name: cards if name == 'SquadCards' else None
        self.tft = self.channels[WEEKLY[0].channel_id]
        self.addCleanup(self.guild.create_scheduled_event.assert_not_awaited)
        for ch in self.channels.values():
            self.addCleanup(ch.send.assert_not_awaited)

    def click(self, user=None):
        response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), edit_message=AsyncMock())
        response.is_done = lambda: bool(response.defer.await_count or response.send_message.await_count)
        return SimpleNamespace(guild=self.guild, guild_id=self.guild.id, user=user or self.owner,
                               channel=self.tft, channel_id=self.tft.id, response=response,
                               edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))

    async def events(self):
        i = self.click()
        await open_events(self.cog, i)
        args = i.response.send_message.await_args
        self.assertTrue(args.kwargs['ephemeral'])
        self.assertEqual(args.kwargs['allowed_mentions'].to_dict()['parse'], [])
        self.assertIn('建議時段', args.args[0])
        return args.kwargs['view'].children

    async def select(self, index=0):
        button = (await self.events())[index]
        click = self.click()
        await button.callback(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return click.edit_original_response.await_args.kwargs

    def seed(self, *, publish=True, mode='Double Up', capacity=2):
        p = self.cog.book.create(guild=self.guild.id, channel=self.tft.id, owner=2,
                                 game=WEEKLY[0].game, mode=mode, party=1, capacity=capacity,
                                 start=int(next_slot(self.now.timestamp(), 2).timestamp()))
        if publish:
            self.cog.book.publish(p['id'], 555)
        return p['id']

    async def test_fixed_dates_and_optional_drafts_through_private_button(self):
        buttons = await self.events()
        self.assertEqual([b.label[:6] for b in buttons], ['01月02日', '01月04日', '01月05日', '01月06日'])
        self.guild.fetch_channel.assert_not_awaited()
        for index, event in enumerate(WEEKLY):
            args = await self.select(index)
            draft = args['view']
            self.assertIsInstance(draft, Draft)
            self.assertEqual((draft.channel.id, draft.data['game'], draft.data['mode']),
                             (event.channel_id, event.game, event.mode))
            self.assertEqual(draft.data['capacity'], [2, None, 4][index])
            self.assertEqual(draft.data['play_style'], 'beginner' if index == 2 else None)
            self.assertEqual(datetime.fromtimestamp(draft.data['start'], HK).hour, 21)
            self.assertFalse(draft.settings['auto_event'] or draft.settings['host_notices'] or draft.assembly_host)
            self.assertIn(f'<#{event.channel_id}>', args['content'])
            self.assertFalse(await draft.interaction_check(self.click(self.other)))
            close = self.click()
            await draft.cancel.callback(close)
            close.response.edit_message.assert_awaited_once_with(content='草稿已取消。', view=None)
        self.assertEqual(self.cog.book.all(), [])

    async def test_renamed_game_keeps_existing_card_link(self):
        self.seed()
        self.tft.name = 'tft-contest'
        args = await self.select()
        self.assertIn(f'/{self.tft.id}/555', args['content'])
        self.assertEqual(len(self.cog.book.all()), 1)

    async def test_renamed_event_rechecks_identity_and_category_before_creation(self):
        draft = (await self.select())['view']
        self.tft.name = 'tft-contest'
        draft.check_slot_before_write(self.tft, draft.data['start'])
        for key, value in (('id', 123), ('category_id', 1395299532904075386)):
            with patch.object(self.tft, key, value):
                self.assertIsNone((await self.select())['view'])
                with self.assertRaises(ValueError):
                    draft.check_slot_before_write(self.tft, draft.data['start'])
        self.assertEqual(self.cog.book.all(), [])

    async def test_monthly_forum_handoff_and_clock_rollover(self):
        handoff = AsyncMock()
        with patch.dict(sys.modules, {'features.club_showcase': SimpleNamespace(open_playtest=handoff)}):
            click = self.click()
            await (await self.events())[3].callback(click)
            handoff.assert_awaited_once_with(click)
        self.now = self.now.replace(day=6, hour=21)
        self.assertEqual((await self.events())[3].label[:6], '02月03日')
        self.now = datetime(2030, 12, 31, 23, tzinfo=HK)
        self.assertEqual(next_slot(self.now.timestamp(), 6, monthly=True), datetime(2031, 1, 5, 21, tzinfo=HK))
        self.assertEqual(self.cog.book.all(), [])

    async def test_foreign_owner_wrong_guild_and_expired_button(self):
        first = (await self.events())[0]
        for i in (self.click(self.other), self.click()):
            if i.user is self.owner:
                i.guild_id = 123
            await first.callback(i)
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        self.now = self.now.replace(hour=21)
        await first.callback(self.click())
        self.guild.fetch_channel.assert_not_awaited()
        self.assertEqual((await self.events())[0].label[:6], '01月09日')

    async def test_fc_route_revoked_after_rename_blocks_event_and_pending_draft(self):
        channel = self.channels[WEEKLY[1].channel_id]
        channel.name = '週末開波'
        draft = (await self.select(1))['view']
        self.assertIsInstance(draft, Draft)
        channel.name = 'fc-吹水組隊💬'
        self.routes.clear()
        self.assertIsNone((await self.select(1))['view'])
        with patch.object(self.cog.book, 'create') as create:
            await draft.publish.callback(self.click())
            create.assert_not_called()

    async def test_source_and_route_denials_do_not_offer_a_draft(self):
        self.channels[WEEKLY[1].channel_id].category.name = 'NBA 2K'
        self.assertIsNone((await self.select(1))['view'])
        self.channels[WEEKLY[2].channel_id].permissions_for.return_value.embed_links = False
        self.assertIsNone((await self.select(2))['view'])
        self.owner.roles = []
        click = self.click()
        await open_events(self.cog, click)
        self.assertNotIn('view', click.response.send_message.await_args.kwargs)

    async def test_existing_original_full_then_cancelled_and_unrelated_mode(self):
        key = self.seed()
        self.cog.book.act(key, 3, 'join')
        result = await self.select()
        self.assertIsNone(result['view'])
        self.assertIn('已滿', result['content'])
        self.assertIn(f'/channels/{self.guild.id}/{self.tft.id}/555', result['content'])
        self.assertEqual(self.cog.book.get(key)['members'], [3])
        self.cog.book.act(key, 2, 'cancel')
        self.seed(mode='積分對戰')
        self.assertIsInstance((await self.select())['view'], Draft)

    async def test_card_mutation_and_uncertain_post_fail_closed_after_restart(self):
        key = self.seed()
        self.tft.fetch_message.return_value = SimpleNamespace(author=self.other)
        self.assertNotIn('https://', (await self.select())['content'])

        async def cancel_during_read(_):
            self.cog.book.act(key, 2, 'cancel')
            return SimpleNamespace(author=self.guild.me)
        self.tft.fetch_message.side_effect = cancel_during_read
        self.assertIsNone((await self.select())['view'])
        self.seed(publish=False)
        self.cog.book = PlanBook(self.cog.book.path, clock=lambda: self.now.timestamp())
        self.assertIsNone((await self.select())['view'])

    async def test_recheck_on_confirm_including_existing_card_and_permission_loss(self):
        draft = (await self.select())['view']
        self.seed()
        i = self.click()
        await draft.publish.callback(i)
        self.assertIn('查看原卡', i.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(len(self.cog.book.all()), 1)
        draft = (await self.select(1))['view']
        self.channels[WEEKLY[1].channel_id].permissions_for.return_value.send_messages = False
        i = self.click()
        await draft.publish.callback(i)
        self.assertIn('無法核對', i.edit_original_response.await_args.kwargs['content'])

    async def test_other_modes_and_dates_are_not_suggested_as_the_same_game(self):
        for index, unrelated, actual in ((1, 'Clubs Rush', 'PS5／Clubs'), (2, '任務求援', '新手同行')):
            event = WEEKLY[index]
            start = int(next_slot(self.now.timestamp(), event.weekday).timestamp())
            for offset, mode in ((60, actual), (0, unrelated), (0, actual)):
                p = self.cog.book.create(guild=self.guild.id, channel=event.channel_id, owner=index+10,
                                         game=event.game, mode=mode, party=1, capacity=4, start=start+offset)
                self.cog.book.publish(p['id'], 500 + index)
                args = await self.select(index)
                if offset or mode == unrelated:
                    self.assertIsInstance(args['view'], Draft)
                else:
                    self.assertIn('招募中', args['content'])
                    self.assertIn(f'/{event.channel_id}/{500 + index}', args['content'])

    async def test_cancel_during_confirmation_and_original_form_recheck(self):
        draft = (await self.select())['view']

        async def cancel_during_check(channel_id):
            await draft.cancel.callback(self.click())
            return self.channels[channel_id]

        self.guild.fetch_channel.side_effect = cancel_during_check
        i = self.click()
        await draft.publish.callback(i)
        self.assertIn('已關閉', i.edit_original_response.await_args.kwargs['content'])
        self.guild.fetch_channel.side_effect = [self.tft, self.tft, OSError()]
        draft = (await self.select())['view']
        i = self.click()
        await draft.publish.callback(i)
        self.assertIn('未發起約局', i.edit_original_response.await_args.kwargs['content'])
        i.response.defer.assert_awaited_once()
        self.assertEqual(self.cog.book.all(), [])

    async def test_recheck_private_edits_during_slot_lookup(self):
        from features.recruit_rank import declaration
        for field, value in (('recruit_rank', declaration('duo', '翡翠')), ('rank_busy', True),
                             ('team_context', {'voice': 'mandarin'})):
            draft = (await self.select())['view']

            async def update_during_lookup(*args):
                setattr(draft, field, value)
                return True

            i = self.click()
            with patch('features.club_events.lookup', side_effect=update_during_lookup), \
                 patch('cogs.squad_plans.PlanForm.on_submit') as submit:
                await draft.publish.callback(i)
                self.assertIn('重新確認', i.edit_original_response.await_args.kwargs['content'])
                submit.assert_not_called()
            self.assertFalse(draft.used)
        self.assertFalse(self.cog.book.all())

    async def test_ordinary_plan_created_during_last_check_blocks_duplicate(self):
        draft = (await self.select())['view']
        calls = 0
        self.cog.bot.get_cog = lambda name: None

        async def insert_during_recheck(channel_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.seed()
            return self.channels[channel_id]

        self.guild.fetch_channel.side_effect = insert_during_recheck
        i = self.click()
        await draft.publish.callback(i)
        self.assertIn('已有約局', i.followup.send.await_args.args[0])
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        self.assertEqual([p['message'] for p in self.cog.book.all()], [555])

    async def test_simultaneous_confirms_delegate_to_existing_form_only_once(self):
        drafts = [(await self.select())['view'] for _ in range(2)]
        entered, resume = asyncio.Event(), asyncio.Event()

        async def intercept(form, i):
            self.assertTrue(form.confirmed)
            self.assertEqual(form.start.default, '2030-01-02 21:00')
            entered.set()
            await resume.wait()

        with patch('cogs.squad_plans.PlanForm.on_submit', intercept):
            first = asyncio.create_task(drafts[0].publish.callback(self.click()))
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                i = self.click()
                await drafts[1].publish.callback(i)
                self.assertIn('確認中', i.response.send_message.await_args.args[0])
            finally:
                resume.set()
                await first
        self.assertTrue(drafts[0].used)
        self.assertFalse(drafts[1].used)
        self.assertEqual(self.cog.book.all(), [])
