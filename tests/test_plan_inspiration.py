import time
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.squad_plans import SquadPlans
from core.rss_preferences import DEFAULT
from features.plan_delivery_ui import Draft
from features.plan_inspiration import Ideas, GAMES, ranked_games


class Inspiration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, 'PUBLIC_CHAT_CHANNEL_ID', 30))
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.name, self.channel.category_id = 30, '公海吹水💬', 2
        self.channel.type, self.channel.nsfw = discord.ChannelType.text, False
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.guild = N(id=config.GUILD_ID, text_channels=[self.channel], me=N(id=9))
        self.channel.guild = self.guild
        self.i = N(guild=self.guild, guild_id=self.guild.id, user=N(id=42, roles=[]),
                   channel=self.channel, channel_id=30,
                   response=N(send_message=AsyncMock(), defer=AsyncMock(), is_done=lambda: False,
                              edit_message=AsyncMock(), send_modal=AsyncMock()),
                   edit_original_response=AsyncMock())
        self.rss = N(public_personal=True, store=True, preferences=MagicMock(), digest_config=N(score=lambda _: 1))
        self.snap = dict(asof=time.time(), fetched=time.time(),
                         rows=[dict(appid=570, name='Dota 2', rank=2), dict(appid=123, name='@everyone', rank=1)])
        self.rss.preferences.get_chart.return_value = self.snap
        self.rss.preferences.get.return_value = DEFAULT
        self.cog = N(bot=N(get_cog=lambda name: self.rss if name == 'RSSDelivery' else None), menu_entry=AsyncMock())
        verify = patch('cogs.squad_plans.is_verified_member', return_value=True)
        verify.start()
        self.addCleanup(verify.stop)

    async def test_menu_to_steam_card_to_prefilled_private_preview_never_sends(self):
        i = self.i
        await SquadPlans.menu_entry(self.cog, i)
        menu = i.response.send_message.await_args.kwargs
        self.assertTrue(menu['ephemeral'])
        self.assertTrue(await menu['view'].interaction_check(i))
        await menu['view'].ideas.callback(i)
        self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['embed'].title, 'Dota 2')
        self.assertIn('#2', result['embed'].footer.text)
        self.assertIn('/570/header.jpg', result['embed'].image.url)
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        deck = result['view']
        self.assertTrue(await deck.interaction_check(i))
        await deck.draft.callback(i)
        form = i.response.send_modal.await_args.args[0]
        self.assertEqual(form.game.default, 'Dota 2')
        self.assertEqual(form.channel_id, 30)
        with patch('features.plan_services.fresh_source', AsyncMock(return_value=(i.user, self.channel))), \
                patch('cogs.squad_plans.parse_start', return_value=1900003600):
            await form.on_submit(i)
        preview = i.edit_original_response.await_args.kwargs
        self.assertIsInstance(preview['view'], Draft)
        self.assertIn('<#30>', preview['content'])
        self.assertIn('招募人數不限', preview['content'])
        self.assertNotIn('最高 不限', preview['content'])
        preview['view'].data['capacity'] = 4
        self.assertIn('最高 4 人', preview['view'].summary())
        self.channel.send.assert_not_called()

    async def test_private_deck_wraps_without_reusing_other_game_or_contacting_steam(self):
        deck = Ideas(self.cog, self.i, {})
        titles = []
        for _ in GAMES:
            titles.append(deck.card(self.i).title)
            self.assertNotIn('榜', deck.card(self.i).footer.text)
            await deck.more.callback(self.i)
            deck = self.i.response.edit_message.await_args.kwargs['view']
        self.assertEqual(len(set(titles)), len(GAMES))
        self.assertEqual(deck.card(self.i).title, titles[0])
        self.rss.preferences.get_chart.assert_not_called()
        await deck.back.callback(self.i)
        self.cog.menu_entry.assert_awaited_once()

    async def test_direct_choice_preserves_rank_order_and_binds_draft_to_visible_game(self):
        i = self.i
        original = Ideas(self.cog, i, {570: (2, '08/12')})
        rows = original.to_components()
        self.assertEqual([len(row['components']) for row in rows], [4, 1])
        self.assertEqual([o.value for o in original.choose.options], [str(app) for app in original.order])
        self.assertEqual([o.value for o in original.choose.options if o.default], ['570'])
        with patch.object(discord.ui.Select, 'values', new=['230410']):
            await original.choose.callback(i)
        result = i.response.edit_message.await_args.kwargs
        deck = result['view']
        self.assertEqual(result['embed'].title, 'Warframe')
        self.assertEqual([o.value for o in deck.choose.options if o.default], ['230410'])
        self.assertIn('/230410/header.jpg', result['embed'].image.url)
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(original.app, 570)
        self.rss.preferences.get_chart.assert_not_called()
        i.response.send_modal.assert_not_awaited()
        await deck.draft.callback(i)
        self.assertEqual(i.response.send_modal.await_args.args[0].game.default, 'Warframe')
        self.channel.send.assert_not_called()

    async def test_coop_options_explain_play_and_open_matching_private_drafts(self):
        i = self.i
        deck = Ideas(self.cog, i, {})
        options = {o.value: o for o in deck.choose.options}
        self.assertLessEqual(len(options), 25)
        for option in options.values():
            self.assertTrue(option.description)
            self.assertLessEqual(len(option.description), 100)
        for app, title, hint in (
            ('413150', 'Stardew Valley', '農場'),
            ('2325290', 'Sky: Children of the Light', '探索'),
            ('2868840', 'Slay the Spire 2', '爬塔'),
        ):
            with self.subTest(game=title), patch.object(discord.ui.Select, 'values', new=[app]):
                self.assertIn(hint, options[app].description)
                await deck.choose.callback(i)
                result = i.response.edit_message.await_args.kwargs
                card = result['embed']
                self.assertEqual(card.title, title)
                self.assertIn(options[app].description, card.description)
                self.assertIn(f'/{app}/header.jpg', card.image.url)
                self.assertIn('俱樂部選介', card.footer.text)
                self.assertEqual([b.url for b in result['view'].children if getattr(b, 'url', None)],
                                 [f'https://store.steampowered.com/app/{app}/'])
                await result['view'].draft.callback(i)
                self.assertEqual(i.response.send_modal.await_args.args[0].game.default, title)
        self.assertEqual(i.response.send_modal.await_count, 3)
        self.channel.send.assert_not_called()

    async def test_direct_choice_rejects_bad_values_and_revoked_access(self):
        i = self.i
        deck = Ideas(self.cog, i, {})
        for values in ([], ['123'], ['570', '730'], ['@everyone']):
            with patch.object(discord.ui.Select, 'values', new=values):
                await deck.choose.callback(i)
                self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        with patch.object(discord.ui.Select, 'values', new=['570']):
            i.user.id = 99
            await deck.choose.callback(i)
            i.user.id = 42
            self.channel.permissions_for.return_value = discord.Permissions.none()
            await deck.choose.callback(i)
        self.assertEqual(i.response.send_message.await_count, 6)
        i.response.edit_message.assert_not_awaited()
        i.response.send_modal.assert_not_awaited()
        self.channel.send.assert_not_called()

    def test_game_renamed_to_lobby_never_becomes_public(self):
        from features.plan_inspiration import lobby
        game = MagicMock(spec=discord.TextChannel)
        game.id, game.name = 1580883346966183936, '公海吹水'
        game.category_id = 1580883344453931161
        game.category = N(id=game.category_id, name='聯盟戰棋 TFT')
        game.guild, game.type = self.guild, discord.ChannelType.text
        game.permissions_for.return_value = discord.Permissions.all()
        self.guild.text_channels.append(game)
        self.assertIs(lobby(self.i), self.channel)
        self.guild.text_channels = [game]
        self.assertIsNone(lobby(self.i))

    async def test_permissions_and_target_drift(self):
        deck = Ideas(self.cog, self.i, {})
        self.i.user.id = 4
        self.assertFalse(await deck.interaction_check(self.i))
        self.i.user.id = 42
        self.i.guild_id = 1
        self.assertFalse(await deck.interaction_check(self.i))
        self.i.guild_id = config.GUILD_ID
        self.channel.id = 32
        await deck.draft.callback(self.i)
        self.i.response.send_modal.assert_not_awaited()
        self.channel.permissions_for.return_value = discord.Permissions.none()
        self.assertFalse(await deck.interaction_check(self.i))
        hidden = Ideas(self.cog, self.i, {})
        self.assertNotIn(hidden.draft, hidden.children)

    async def test_chart_age_preferences_and_failed_cache(self):
        self.assertEqual(set(ranked_games(self.rss, 42)), {570})
        self.rss.preferences.get.return_value = dict(DEFAULT, exclude=['dota'])
        self.assertEqual(ranked_games(self.rss, 42), {})
        self.rss.preferences.get.return_value = DEFAULT
        self.snap['fetched'] -= 90000
        self.assertEqual(ranked_games(self.rss, 42), {})
        self.rss.preferences.get_chart.side_effect = OSError()
        from features.plan_inspiration import inspire
        await inspire(self.cog, self.i)
        self.assertNotIn('榜', self.i.edit_original_response.await_args.kwargs['embed'].footer.text)
