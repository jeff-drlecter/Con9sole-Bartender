"""Offline dispatch of game chat, including the original Discord callbacks."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import discord
from core.squad_modes import DOUBLE_UP, PLAN_MODES, TFT
from features.squad_chat_prompt import Prompts, configured_game, intent
from features.squad_game_chat import GATHER_ROUTES, MODES, SPORTS
from features.squad_phrase_rules import PhraseRules
from test_squad_interest_card import InterestFixture

EXAMPLES = {
    'Helldivers 2': ('今晚有冇人刷樣本', '有人要一起收集樣本嗎？', '收集樣本'),
    'The First Descendant': ('今晚有冇人推主線？', '有人要一起解任務嗎', '任務推進'),
    'Monster Hunter': ('今晚打龍？', '有人要一起狩獵嗎？', '任務求援'),
    'GTA': ('而家有冇人打劫案', '今晚有人要一起打搶劫嗎？', '搶劫任務'),
    'Apex Legends': ('今晚有冇人打Rank', '有人一起打積分嗎？', '積分聯賽'),
    'Where Winds Meet': ('今晚有冇人打本', '有人要一起打副本嗎？', '多人挑戰'),
    'Battlefield 6': ('有冇人打征服', '有人要一起玩征服嗎', '征服'),
    'Delta Force': ('今晚有冇人摸金', '有人要一起玩烽火地帶嗎？', '烽火地帶'),
    TFT: ('今晚有冇人雙排', '有人要一起玩 Double Up 嗎？', DOUBLE_UP),
}


def examples():
    for cid, (parent, slug, game) in GATHER_ROUTES.items():
        yield cid, parent, slug, game, *EXAMPLES[game]


class GameSections(InterestFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.rules = PhraseRules(self.path.with_suffix('.sqlite3'))
        self.enterContext(patch('features.squad_chat_prompt.get_rules', return_value=self.rules))
        self.enterContext(patch('features.squad_chat_prompt.fresh_source', side_effect=self.fresh_source))
        self.enterContext(patch('cogs.squad_plans.can_read', return_value=True))
        self.guild.get_channel = lambda cid: self.channel if cid == self.channel.id else None
        self.guild.get_member = lambda uid: self.owner
        self.cog.chat_prompts = Prompts(clock=lambda: self.now)

    def configure(self, cid, parent, slug, game):
        self.channel.id, self.channel.category_id = cid, parent
        self.channel.name, self.channel.category = slug + '-吹水組隊💬', N(id=parent, name='🎮｜' + game)
        self.channel.type = discord.ChannelType.text
        self.cog.chat_prompts = Prompts(clock=lambda: self.now)

    async def receive(self, text):
        from cogs.squad_plans import SquadPlans
        m = N(id=self.channel.id + 1, guild=self.guild, channel=self.channel, author=self.owner, content=text,
              created_at=datetime.fromtimestamp(self.now, timezone.utc), type=discord.MessageType.default, reply=AsyncMock())
        await SquadPlans.on_message(self.cog, m)
        return m.reply

    def test_phrases_and_negatives(self):
        self.assertEqual(len(GATHER_ROUTES), 9)
        self.assertEqual(set(MODES), set(EXAMPLES))
        for cid, parent, slug, game, hk, tw, mode in examples():
            self.assertLessEqual(set(MODES[game]), set(PLAN_MODES[game]))
            for text in (hk, tw):
                with self.subTest(text=text):
                    self.assertEqual(intent(text, game).mode, mode)
            for text in ('今晚有冇人踢', '今晚有人打本', '今晚打龍', '我想知今晚有冇人摸金',
                         '今晚有冇人刷素材教學', '今晚有冇人睇波', '雙人搭檔', '打Rank好攰', '今晚有冇更新',
                         '今晚有冇人打Rank，我唔玩', '雙人搭檔欠2人', '今晚有人雙排直播嗎', '今晚有冇人打本\n算了'):
                self.assertIsNone(intent(text, game), (text, game))
        self.assertEqual(intent('今晚有冇人玩TFT？', TFT).kind, 'interest')
        self.assertIsNone(intent('今晚有冇人玩TFT？', 'Monster Hunter'))
        self.assertIsNone(intent('今晚有冇人打本', TFT))
        self.assertIsNone(intent('今晚有冇人摸金', 'Monster Hunter'))
        self.assertEqual(intent('今晚雙人搭檔缺1位', TFT).missing, 1)
        self.assertEqual(intent('今晚征服欠2人', 'Battlefield 6').missing, 2)

    async def test_same_title_in_legacy_route_cannot_trigger_new_mode_flow(self):
        for _, _, _, game, hk, tw, _ in examples():
            with self.subTest(game=game):
                self.configure(30, 50, 'copy', game)
                self.assertEqual(configured_game(self.cog, self.channel), game)
                for phrase in (hk, tw):
                    (await self.receive(phrase)).assert_not_awaited()
                (await self.receive('今晚？')).assert_awaited_once()
                self.channel.send.assert_not_awaited()
                self.assertFalse(self.book.interests())

    async def test_opaque_names_across_all_private_previews(self):
        from cogs.squad_plans import squad_channel
        from cogs.member_entry import game_entry_moves
        for cid, (parent, slug, game) in {**GATHER_ROUTES, **SPORTS}.items():
            with self.subTest(game=game):
                self.configure(cid, parent, slug, game)
                self.channel.name = '搵人開黑🎮'
                if cid in SPORTS:
                    self.assertFalse(configured_game(self.cog, self.channel))
                    self.routes[str(parent)] = cid
                    text = {'fc': '今晚有冇人踢 Clubs', '2k': '今晚REC差一個'}[slug]
                else:
                    text = EXAMPLES[game][0]
                self.assertEqual(configured_game(self.cog, self.channel), game)
                self.assertTrue(squad_channel(self.channel, self.cog))
                self.channel.position, self.channel._sorting_bucket = 2, 0
                first = N(id=12, name='一般', position=1, _sorting_bucket=0, category_id=parent)
                cat = self.channel.category
                cat.channels = cat.text_channels = [first, self.channel]
                self.assertEqual(game_entry_moves(N(categories=[cat])), [self.channel])
                result = await self.receive(text)
                result.assert_awaited_once()
                self.channel.name = '夜更-集合'
                self.assertIsNotNone((await self.preview(result.await_args.kwargs['view']))['view'])
                self.channel.send.assert_not_awaited()
                with patch.dict(self.routes, {str(parent): 999}):
                    self.assertFalse(configured_game(self.cog, self.channel))
                for key, value in [('category_id', 123), ('type', discord.ChannelType.news),
                                   ('category', None), ('guild', N(id=888)),
                                   ('category', N(id=parent, name='封存 ' + game))]:
                    with patch.object(self.channel, key, value):
                        self.assertFalse(squad_channel(self.channel, self.cog))
                        self.assertFalse(configured_game(self.cog, self.channel))
                for name in ('搵人開黑🎮', slug + '-吹水組隊💬', slug + '-聊天組隊💬'):
                    with patch.multiple(self.channel, id=888, name=name):
                        self.assertFalse(squad_channel(self.channel, self.cog))
                        self.assertFalse(configured_game(self.cog, self.channel))

    def test_test_markers_do_not_override_a_verified_game_channel_id(self):
        from features.community_outcomes import test_channel
        for cid, (parent, slug, game) in {**GATHER_ROUTES, **SPORTS}.items():
            self.configure(cid, parent, slug, game)
            for name in ('latest-開黑', 'tft-contest', 'sandbox', '測試組合'):
                with self.subTest(game=game, name=name):
                    self.channel.name = name
                    self.assertFalse(test_channel(self.channel))
                    with patch.object(self.channel, 'id', 888):
                        self.assertTrue(test_channel(self.channel))
                    with patch.object(self.channel, 'category', N(id=parent, name='功能測試區')):
                        self.assertTrue(test_channel(self.channel))

    async def test_existing_settings_and_category_checks(self):
        for cid, parent, slug, game, *_ in examples():
            self.configure(cid, parent, slug, game)
            self.assertEqual(configured_game(self.cog, self.channel), game)
            for key, value in [('id', 34), ('category', N(id=parent, name='封存 ' + game)), ('category_id', 2),
                               ('category', N(name='🧩｜sample-template'))]:
                with patch.object(self.channel, key, value):
                    self.assertFalse(configured_game(self.cog, self.channel))
            with patch.dict(self.routes, {str(parent): 22}):
                self.assertFalse(configured_game(self.cog, self.channel))
            with patch.object(self.bot, 'get_cog', return_value=None):
                self.assertFalse(configured_game(self.cog, self.channel))
            self.rules.save(cid, EXAMPLES[game][0], 'interest', None, False, expected=0)
            (await self.receive(EXAMPLES[game][0])).assert_not_awaited()

    async def test_custom_routes_keep_old_name_but_cannot_opt_into_rename(self):
        from cogs.squad_plans import squad_channel, same_chat_destination
        from features.squad_game_chat import chat_identity
        for slug, game in [('fc', 'EA SPORTS FC'), ('tft', TFT), ('2k27', 'NBA 2K')]:
            with self.subTest(slug=slug):
                self.configure(30, 50, slug, game)
                self.assertTrue(squad_channel(self.channel, self.cog))
                self.assertEqual(configured_game(self.cog, self.channel), game)
                old = chat_identity(self.channel)
                self.channel.name = slug + '-聊天組隊💬'
                self.assertFalse(configured_game(self.cog, self.channel))
                self.assertFalse(squad_channel(self.channel, self.cog))
                self.assertFalse(same_chat_destination(self.cog, old, self.channel))
                (await self.receive('今晚？')).assert_not_awaited()
                renamed = chat_identity(self.channel)
                self.channel.name = slug + '-吹水組隊💬'
                self.assertFalse(same_chat_destination(self.cog, renamed, self.channel))

    def test_renamed_sports_route_needs_settings_and_correct_game(self):
        from cogs.squad_plans import squad_channel, same_chat_destination
        from features.squad_game_chat import chat_identity
        for slug in ('fc', '2k'):
            cid = self.sports(slug)
            self.channel.name = slug + '-聊天組隊💬'
            initial = chat_identity(self.channel)
            self.assertTrue(same_chat_destination(self.cog, initial, self.channel))
            for routes in ({}, {**self.routes, '999': cid}):
                with self.subTest(slug=slug, routes=routes), patch.dict(self.routes, routes, clear=True):
                    self.assertFalse(squad_channel(self.channel, self.cog))
                    self.assertFalse(same_chat_destination(self.cog, initial, self.channel))
        self.sports()
        self.channel.name = 'fc-聊天組隊💬'
        self.assertTrue(squad_channel(self.channel, self.cog))
        self.assertEqual(configured_game(self.cog, self.channel), 'EA SPORTS FC')
        with patch.dict(self.routes, clear=True):
            self.assertFalse(squad_channel(self.channel, self.cog))
        for key, value in [('category', N(id=self.channel.category_id, name=TFT)), ('category', N(name='封存 FC')),
                           ('category', N(name='FC 功能測試區')), ('category_id', 51), ('id', 31)]:
            with self.subTest(value=value), patch.object(self.channel, key, value):
                self.assertFalse(squad_channel(self.channel, self.cog))
                self.assertFalse(configured_game(self.cog, self.channel))

    async def test_renamed_channels_still_require_exact_routes_and_existing_permissions(self):
        for cid, (parent, slug, game) in {**GATHER_ROUTES, **SPORTS}.items():
            with self.subTest(slug=slug):
                self.configure(cid, parent, slug, game)
                if cid in SPORTS:
                    self.channel.name = slug + '-聊天組隊💬'
                    self.assertFalse(configured_game(self.cog, self.channel))
                    self.routes[str(parent)] = cid
                for suffix in ('-聊天組隊', '-聊天組隊 💬', '-聊天組隊💬'):
                    self.channel.name = slug + suffix
                    self.assertEqual(configured_game(self.cog, self.channel), game)
                for key, value in [('id', 34), ('category_id', 2), ('category', N(id=parent, name='測試 ' + game))]:
                    with patch.object(self.channel, key, value):
                        self.assertFalse(configured_game(self.cog, self.channel))
                with patch.dict(self.routes, {'999': cid}):
                    self.assertFalse(configured_game(self.cog, self.channel))
        self.sports()
        self.channel.name = 'fc-聊天組隊💬'
        with patch('cogs.squad_plans.can_read', return_value=False):
            (await self.receive('今晚有冇波')).assert_not_awaited()
        reply = await self.receive('今晚有冇波')
        reply.assert_awaited_once()
        self.assertTrue(reply.await_args.kwargs['silent'])
        self.assertIsNotNone((await self.preview(reply.await_args.kwargs['view']))['view'])
        self.channel.send.assert_not_awaited()

    async def test_scheduled_confirm_only_follows_a_same_route_rename(self):
        from features.plan_delivery_ui import Draft
        cid = 1580883346966183936
        self.configure(cid, *GATHER_ROUTES[cid])
        data = dict(game=TFT, mode=DOUBLE_UP, party=1, capacity=2, start=int(self.now + 3600))
        for before, after, change, valid in (
            ('聊天', 'fc-聊天組隊💬', {}, True),
            ('聊天', 'tft-聊天組隊💬', {'category_id': 778}, False),
            ('聊天', 'tft-聊天組隊💬', {'category': N(name='封存')}, False),
            ('聊天', 'tft-聊天組隊💬', {'id': 888}, False),
            ('聊天', '一般', {}, True),
            ('聊天', '搵人開黑🎮', {}, True),
            ('聊天', 'latest-開黑', {}, True),
            ('吹水', 'tft-聊天組隊💬', {}, True),
            ('聊天', 'tft-吹水組隊💬', {}, True),
        ):
            with self.subTest(before=before, after=after, change=change):
                original = N(id=cid, category_id=self.channel.category_id, category=self.channel.category,
                             name=f'tft-{before}組隊💬')
                draft = Draft(self.cog, original, self.owner, data)
                with patch.multiple(self.channel, name=after, **change), \
                        patch('cogs.squad_plans.parse_start', return_value=data['start']), \
                        patch.object(self.book, 'create', side_effect=ValueError('stop before send')) as create:
                    await draft.publish.callback(self.interaction(channel_id=cid))
                    self.assertEqual(create.call_count, int(valid))
                    if valid:
                        self.assertFalse(create.call_args.kwargs['analytics_test'])
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.all())

    async def test_scheduled_confirm_rechecks_admin_route_and_mutable_channel(self):
        from features.plan_delivery_ui import Draft
        cid = self.sports()
        data = dict(game='EA SPORTS FC', mode='Clubs 球會', party=1, capacity=2, start=int(self.now + 3600))
        with patch('cogs.squad_plans.parse_start', return_value=data['start']), \
                patch.object(self.book, 'create', side_effect=ValueError('stop before send')) as create:
            self.channel.name = 'fc-聊天組隊💬'
            draft = Draft(self.cog, self.channel, self.owner, data)
            with patch.dict(self.routes, clear=True):
                await draft.publish.callback(self.interaction(channel_id=cid))
            draft = Draft(self.cog, self.channel, self.owner, data)
            self.channel.category_id = 51
            await draft.publish.callback(self.interaction(channel_id=cid))
            create.assert_not_called()
        self.channel.send.assert_not_awaited()

    async def test_sports_both_drafts_recheck_live_route_before_creation(self):
        from features.plan_browse_ui import InstantDraft
        from features.plan_delivery_ui import Draft
        self.enterContext(patch('features.plan_browse_ui.fresh_source', side_effect=self.fresh_source))
        for slug, game, mode in [('fc', 'EA SPORTS FC', 'Clubs 球會'), ('2k', 'NBA 2K', 'REC')]:
            cid = self.sports(slug)
            seed = dict(game=game, mode=mode, party=1, missing=1)
            data = dict(game=game, mode=mode, party=1, capacity=2, start=int(self.now + 3600))
            for instant in (False, True):
                for valid in (False, True):
                    self.channel.name = '搵人開黑🎮'
                    draft = (InstantDraft(self.cog, self.channel, self.owner.id, seed.copy(), self.owner)
                             if instant else Draft(self.cog, self.channel, self.owner, data.copy()))
                    self.channel.name = slug + ('-吹水組隊💬' if instant else '-聊天組隊💬')
                    with self.subTest(slug=slug, instant=instant, valid=valid), \
                            patch.dict(self.routes, clear=not valid), \
                            patch('cogs.squad_plans.parse_start', return_value=data['start']), \
                            patch.object(self.book, 'create', side_effect=ValueError('stop before send')) as create:
                        await draft.publish.callback(self.interaction(channel_id=cid))
                        self.assertEqual(create.call_count, int(valid))
            self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.all())

    async def test_route_changes_inside_mode_and_instant_menus(self):
        from cogs.squad_plans import GameModeChoices, InstantChoices, ScheduledChoices
        from features.plan_browse_ui import InstantDraft
        cid = 1580883346966183936
        self.configure(cid, *GATHER_ROUTES[cid])
        self.channel.name = 'tft-聊天組隊💬'
        self.enterContext(patch('features.plan_browse_ui.fresh_source', side_effect=self.fresh_source))
        args = (self.cog, self.channel, self.owner.id)
        for view in (GameModeChoices(*args, False, TFT), InstantChoices(*args),
                     ScheduledChoices(*args, [], {}, personal=False)):
            for key, invalid in (('category_id', 99), ('category', None)):
                with self.subTest(view=type(view).__name__, key=key), patch.object(self.channel, key, invalid):
                    i = self.interaction(channel_id=cid)
                    await view.children[0].callback(i)
                    i.response.send_modal.assert_not_awaited()
                    self.assertIsNone(i.response.send_message.await_args.kwargs.get('view'))
        seed = dict(game=TFT, mode='積分對戰', party=1, missing=1)
        with patch.object(self.book, 'create', side_effect=ValueError('stop before send')) as create:
            for edit in (False, True):
                draft = InstantDraft(*args, seed, self.owner)
                if edit:
                    i = self.interaction(channel_id=cid)
                    await draft.edit.callback(i)
                    modal = i.response.send_modal.await_args.args[0]
                    await modal.on_submit(i)
                    draft = i.response.send_message.await_args.kwargs['view']
                with patch.object(self.channel, 'category_id', 999):
                    await draft.publish.callback(self.interaction(channel_id=cid))
                create.assert_not_called()
            draft = InstantDraft(*args, seed, self.owner)
            with patch.object(self.channel, 'name', '搵人開黑🎮'):
                await draft.publish.callback(self.interaction(channel_id=cid))
            create.assert_called_once()
        self.channel.send.assert_not_awaited()

    async def test_gateway_private_preview_and_silent_publish(self):
        for cid, parent, slug, game, hk, tw, mode in examples():
            with self.subTest(game=game):
                self.configure(cid, parent, slug, game)
                self.channel.send.reset_mock()
                response = await self.receive(hk)
                response.assert_awaited_once()
                params = response.await_args.kwargs
                self.assertIn(mode, response.await_args.args[0])
                self.assertFalse(params['mention_author'])
                self.assertTrue(params['silent'])
                self.assertEqual(params['allowed_mentions'].to_dict(), {'parse': []})
                (await self.receive(tw)).assert_not_awaited()
                prompt = params['view']
                invite = self.interaction(channel_id=cid)
                await prompt.draft.callback(invite)
                modal = invite.response.send_modal.await_args.args[0]
                self.assertEqual(modal.mode.default, mode)
                self.assertEqual(modal.missing.default, '1' if mode == DOUBLE_UP else '')
                click = self.interaction(channel_id=cid)
                click.edit_original_response.return_value = N(id=400)
                await prompt.gather.callback(click)
                click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                view = click.edit_original_response.await_args.kwargs['view']
                self.assertEqual(view.mode, mode)
                self.channel.send.assert_not_awaited()
                private = self.private()
                private.channel_id = cid
                private.message.id = 400
                await view.confirm.callback(private)
                await view.confirm.callback(private)
                self.channel.send.assert_awaited_once()
                data = self.channel.send.await_args.kwargs
                self.assertTrue(data['silent'])
                self.assertEqual(data['allowed_mentions'].to_dict(), {'parse': []})
                self.assertIn(mode, str(data['embed'].to_dict()))
                saved, = [r for r in self.book.interests() if r['channel'] == cid]
                self.assertEqual((saved['mode'], saved['members']), (mode, []))
                self.assertFalse(self.book.all())
                again = self.interaction(channel_id=cid)
                await prompt.gather.callback(again)
                self.assertIn(mode, str(again.edit_original_response.await_args.kwargs['embed'].to_dict()))
                self.channel.send.assert_awaited_once()

    def sports(self, slug='fc'):
        cid, (parent, slug, game) = next((k, v) for k, v in SPORTS.items() if v[1] == slug)
        self.configure(cid, parent, slug, game)
        self.routes[str(parent)] = cid
        return cid

    async def preview(self, prompt):
        i = self.interaction(channel_id=self.channel.id)
        i.edit_original_response.return_value = N(id=400)
        await prompt.gather.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return i.edit_original_response.await_args.kwargs

    async def test_sports_authorized_route_and_overrides(self):
        for slug, text, mode in [('fc', '今晚有冇人踢 Clubs', 'Clubs 球會'), ('2k', '今晚REC差一個', 'REC')]:
            cid = self.sports(slug)
            parent = str(self.channel.category_id)
            with patch.dict(self.routes, clear=True):
                (await self.receive(text)).assert_not_awaited()
            with patch.dict(self.routes, {'999': cid}):
                (await self.receive(text)).assert_not_awaited()
            with patch.object(self.channel, 'category_id', 999):
                (await self.receive(text)).assert_not_awaited()
            result = await self.receive(text)
            self.assertTrue(result.await_args.kwargs['silent'])
            self.assertEqual(result.await_args.kwargs['view'].request.mode, mode)
            self.sports(slug)
            self.rules.save(cid, text, 'interest', None, False, expected=0)
            (await self.receive(text)).assert_not_awaited()
            self.assertEqual(self.routes[parent], cid)
        self.sports()
        view = (await self.receive('今晚有冇波')).await_args.kwargs['view']
        self.assertIsNone(view.request.mode)
        self.assertIsNotNone((await self.preview(view))['view'])
        self.channel.send.assert_not_awaited()

    async def test_position_preview_and_one_confirm_preserve_only_canonical_data(self):
        from features.squad_interest_card_form import InterestForm
        from features.squad_plans import PlanBook
        cid = self.sports()
        original = '今晚有冇人打 Clubs，欠個龍門'
        result = await self.receive(original)
        view = result.await_args.kwargs['view']
        self.assertEqual(view.children[0], view.browse)
        self.assertNotIn('龍門', result.await_args.args[0])
        draft = self.interaction(channel_id=cid)
        await view.draft.callback(draft)
        self.assertEqual(draft.response.send_modal.await_args.args[0].mode.default, 'Clubs 球會 · 守門員')
        response = await self.preview(view)
        self.assertIn('守門員', response['content'])
        self.assertIn('尚缺 1 人', response['content'])
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())
        click = self.private()
        click.channel_id = cid
        confirm = response['view'].confirm
        await confirm.callback(click)
        await confirm.callback(click)
        self.channel.send.assert_awaited_once()
        self.assertTrue(self.channel.send.await_args.kwargs['silent'])
        saved, = PlanBook(self.path, clock=lambda: self.now).interests()
        self.assertEqual((saved['members'], saved['focus'], saved['needed']), ([], '守門員', 1))
        self.assertNotIn(original, str(saved))
        modal = InterestForm(self.cog, self.channel, saved)
        self.assertEqual((modal.mode.default, modal.missing.default), ('Clubs 球會 · 守門員', '1'))
        self.assertFalse(self.book.all())

    async def test_mode_change_clears_keeper_and_vacancy(self):
        cid = self.sports()
        view = (await self.receive('Clubs欠個龍門')).await_args.kwargs['view']
        confirm = (await self.preview(view))['view']
        click = self.private()
        click.channel_id = cid
        click.edit_original_response.return_value = N(id=401)
        confirm.pick._values = ['UT Rush']
        await confirm.pick.callback(click)
        result = click.edit_original_response.await_args.kwargs
        self.assertNotIn('守門員', result['content'])
        self.assertFalse(result['view'].context)
        await confirm.confirm.callback(click)
        replacement = result['view']
        replacement.pick._values = ['Clubs 球會']
        click.message.id = 401
        await replacement.pick.callback(click)
        self.assertFalse(click.edit_original_response.await_args.kwargs['view'].context)
        self.assertNotIn('守門員', click.edit_original_response.await_args.kwargs['content'])
        self.channel.send.assert_not_awaited()

    async def test_help_request_prefers_checked_friendly_team_without_adding_member(self):
        cid = 1345409820802547794
        self.configure(cid, *GATHER_ROUTES[cid])
        for n, (mode, style) in enumerate([('新手同行', 'beginner'), ('收集素材', None), ('PC／收集素材', 'beginner')]):
            p = self.book.create(guild=self.guild.id, channel=cid, owner=30 + n, game='Monster Hunter',
                                 mode=mode, start=int(self.now + 3600 + n * 600), party=1, capacity=4, play_style=style)
            self.book.publish(p['id'], 310 + n)
        view = (await self.receive('今晚想刷下素材，有冇大佬帶，無咪')).await_args.kwargs['view']
        self.assertEqual(view.request.label, '收集素材 · 希望有人帶領 · 不開麥')
        click = self.interaction(channel_id=cid)
        with patch('features.plan_services.source', new=AsyncMock()) as source:
            await view.browse.callback(click)
            self.assertEqual(source.await_count, 3)
            self.assertIsNone((await self.preview(view))['view'])
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = click.edit_original_response.await_args.kwargs
        self.assertNotIn(result['view'].gather, result['view'].children)
        fields = result['embed'].fields
        self.assertIn('/312)', fields[0].value)
        self.assertIn('新手友善', fields[0].name)
        self.assertIn('其他', fields[2].name)
        self.assertFalse(self.book.interests())
        self.assertTrue(all(not p['members'] for p in self.book.all()))
        self.channel.send.assert_not_awaited()

    async def test_room_appears_after_preview_or_during_final_check(self):
        from features.plan_services import AccessError
        from features.squad_recommend import visible_rooms
        cid = self.sports()
        view = (await self.receive('今晚有冇人踢 Clubs')).await_args.kwargs['view']
        confirm = (await self.preview(view))['view']
        click = self.private()
        click.channel_id = cid
        with patch('features.squad_recommend.openings', return_value={('1', 'new', 555)}):
            with self.assertRaises(AccessError):
                visible_rooms(self.cog, (cid, 'EA SPORTS FC', set(), None), self.owner)
        room = dict(game='EA SPORTS FC', mode='Clubs 球會', availability='open', humans=1, limit=0,
                    occupied=1, missing=None, linked=False, url='https://discord.com/channels/1/2/555')
        with patch('features.squad_recommend.visible_rooms', return_value=[room]):
            await confirm.confirm.callback(click)
        self.assertIn('/555)', str(click.edit_original_response.await_args.kwargs['embed'].to_dict()))
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())

    def test_text_boundaries_and_validated_context(self):
        from features.squad_recommend import same_mode
        from features.squad_interest_card_state import valid_context
        self.assertFalse(same_mode({'mode': 'RECORD'}, 'REC'))
        self.assertTrue(same_mode({'mode': 'PC／一般對戰／練習陣容'}, '一般對戰／練習陣容'))
        self.assertTrue(valid_context('積分聯賽', '金牌 · 不開麥', 2))
        self.assertFalse(valid_context('REC', '守門員', 1))
        self.assertFalse(valid_context('REC', '@everyone', 1))
        self.assertFalse(valid_context('REC', None, True))
        self.assertIsNone(intent('今晚有冇人打本，我唔玩', 'Where Winds Meet'))
        self.assertIsNone(intent('今晚有冇波', 'Monster Hunter'))
        self.assertTrue(intent('今晚想刷素材，有人可以帶我嗎？', 'Monster Hunter').beginner)

    async def test_tft_quiet_and_guided_duo_still_needs_one_after_restart(self):
        from features.squad_interest_card_form import InterestForm
        from features.squad_plans import PlanBook
        cid = 1580883346966183936
        self.configure(cid, *GATHER_ROUTES[cid])
        prompt = (await self.receive('今晚有冇人雙排，無咪')).await_args.kwargs['view']
        confirm = (await self.preview(prompt))['view']
        click = self.private()
        click.channel_id = cid
        await confirm.confirm.callback(click)
        row, = PlanBook(self.path, clock=lambda: self.now).interests()
        self.assertEqual(row['focus'], '不開麥')
        for focus in ('希望有人帶領', '不開麥', '希望有人帶領 · 不開麥'):
            form = InterestForm(self.cog, self.channel, dict(row, focus=focus))
            self.assertEqual(form.mode.default, DOUBLE_UP + ' · ' + focus)
            self.assertEqual(form.missing.default, '1')

    async def test_uncertain_open_room_never_publishes_or_leaks_source(self):
        import config
        from unittest.mock import MagicMock
        from features.plan_services import AccessError
        cid = self.sports()
        self.enterContext(patch.object(config, 'FC_WELCOME_PILOT_CHANNEL_ID', cid))
        self.enterContext(patch('features.welcome_fc_pilot.pilot_active', return_value=True))
        self.owner.guild = self.guild
        voice = MagicMock(spec=discord.VoiceChannel)
        voice.id, voice.guild, voice.user_limit = 777, self.guild, 6
        voice.category, voice.members = self.channel.category, [self.owner]
        voice.permissions_for.return_value = discord.Permissions.all()
        self.guild.fetch_channel = AsyncMock(return_value=voice)
        self.bot.get_channel = {777: voice, cid: self.channel}.get
        cards = self.bot.get_cog('SquadCards')
        self.bot.get_cog = {'SquadCards': cards}.get
        for change in ('missing', 'members', 'mode', 'source_mismatch', 'card_deleted', 'unchanged'):
            self.sports()
            cards.state['sessions'] = {}
            voice.members = [self.owner]
            prompt = (await self.receive('今晚有冇人踢Clubs')).await_args.kwargs['view']
            confirm = (await self.preview(prompt))['view']
            session = dict(id='abc', destination=cid, message=558, game='EA SPORTS FC',
                           mode='Clubs 球會', fc_drop_in=True, missing=2)
            cards.state['sessions']['777'] = session

            async def source(*args):
                if change == 'missing':
                    session['missing'] = 1
                elif change == 'members':
                    voice.members.append(N(bot=False))
                elif change == 'mode':
                    session['mode'] = 'Clubs Rush'
                elif change != 'unchanged':
                    raise AccessError(change)
                return self.owner, self.channel

            click = self.private()
            click.channel_id = cid
            with patch('features.plan_services.source', side_effect=source) as lookup:
                await confirm.confirm.callback(click)
                lookup.assert_awaited_once()
            self.channel.send.assert_not_awaited()
            self.assertFalse(self.book.interests())
            result = click.edit_original_response.await_args.kwargs
            if change == 'unchanged':
                self.assertIn('/558)', str(result['embed'].to_dict()))
            else:
                self.assertIsNone(result.get('embed'))
                self.assertNotIn('558', result['content'])
