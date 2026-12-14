"""Offline dispatch of game chat, including the original Discord callbacks."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import discord
from core.squad_modes import DOUBLE_UP, PLAN_MODES, TFT
from features.squad_chat_prompt import Prompts, configured_game, intent
from features.squad_game_chat import GATHER_ROUTES, MODES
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
        self.channel.name, self.channel.category = slug + '-吹水組隊💬', N(name='🎮｜' + game)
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

    async def test_existing_settings_and_category_checks(self):
        for cid, parent, slug, game, *_ in examples():
            self.configure(cid, parent, slug, game)
            self.assertEqual(configured_game(self.cog, self.channel), game)
            for key, value in [('id', 34), ('name', 'copy-吹水組隊'), ('category_id', 2),
                               ('category', N(name='🧩｜sample-template'))]:
                with patch.object(self.channel, key, value):
                    self.assertFalse(configured_game(self.cog, self.channel))
            with patch.dict(self.routes, {str(parent): 22}):
                self.assertFalse(configured_game(self.cog, self.channel))
            with patch.object(self.bot, 'get_cog', return_value=None):
                self.assertFalse(configured_game(self.cog, self.channel))
            self.rules.save(cid, EXAMPLES[game][0], 'interest', None, False, expected=0)
            (await self.receive(EXAMPLES[game][0])).assert_not_awaited()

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
