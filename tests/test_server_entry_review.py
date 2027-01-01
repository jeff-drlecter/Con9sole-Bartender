"""Exercise read-only entry, public/private wording and ended-plan access."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from cogs.member_entry import ENTRY_COPY, MemberEntry, MemberEntryView
from cogs.member_entry import game_entry_moves
from cogs.squad_plans import SquadPlans, PlanView, card
from cogs.welcome_log import welcome_message
from core.secret_redaction import redact_credentials
from features.squad_plans import PlanBook
from features.language_preferences import language, localize_menu, ROLE_NAMES
from features.menu_embeds import build_quick_bar_embed


def channel(ident, name, writable=True, visible=True):
    value = MagicMock(spec=discord.TextChannel)
    value.id, value.name, value.category = ident, name, None
    perms = discord.Permissions(view_channel=visible, read_message_history=visible,
                                send_messages=writable, embed_links=True)
    value.permissions_for.return_value = perms
    return value


def interaction(source):
    return N(user=N(id=3, roles=[]), channel=source, channel_id=source.id, guild_id=config.GUILD_ID,
             response=N(send_message=AsyncMock(), defer=AsyncMock()), followup=N(send=AsyncMock()))


class ServerEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_guide_and_mention_hints_match_the_public_menu(self):
        from features.assistant_intro import GUIDE
        from features.member_hints import TIPS
        from features.menu_actions import send_public_entry
        message = N(reply=AsyncMock())
        await send_public_entry(message)
        reply = message.reply.await_args.kwargs
        menu = next(b for b in reply['view'].children if b.custom_id == 'entry:menu:v2')
        self.assertIn(f'「{menu.label}」', GUIDE)
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        tips = [tip for tip in TIPS if tip.kind == 'mention']
        self.assertTrue(tips)
        for tip in tips:
            for code in ('hk', 'tw', 'neutral'):
                text = tip.text(code)
                self.assertRegex(text, r'@Con9sole[， ]')
                self.assertNotIn('<@', text)
                if tip.key == 'mention_open':
                    self.assertIn(f'「{menu.label}」', text)

    async def test_mention_fallback_uses_shared_welcome_controls(self):
        from bot import Bot
        user = N(id=99)
        for menu in (None, N(send_mention_menu=AsyncMock(side_effect=ValueError('test')))):
            message = N(author=N(bot=False), guild=N(), mentions=[user], content='<@99>', reply=AsyncMock())
            bot = N(user=user, get_cog=lambda _: menu, process_commands=AsyncMock())
            await Bot.on_message(bot, message)
            kwargs = message.reply.await_args.kwargs
            self.assertFalse(kwargs['mention_author'])
            self.assertEqual([b.custom_id for b in kwargs['view'].children],
                             ['entry:plan:v2', 'entry:entertainment:v2', 'entry:menu:v2', 'entry:help:v2'])

    async def test_read_only_guide_routes_only_to_accessible_writable_destinations(self):
        source = channel(1, '組隊與語音指南', writable=False)
        target = channel(2, 'fc-吹水組隊')
        hidden = channel(4, 'gta-吹水組隊', visible=False)
        read_only = channel(5, 'bf-吹水組隊', writable=False)
        i = interaction(source)
        i.guild = N(text_channels=[source, target, hidden, read_only], me=N(id=99))
        with patch('cogs.squad_plans.is_verified_member', return_value=True):
            await SquadPlans.choose_destination(N(), i)
        picker = i.response.send_message.await_args.kwargs['view']
        self.assertEqual([option.value for option in picker.children[0].options], ['2'])
        self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        target.send.assert_not_called()

    async def test_no_destination_provides_game_selection_instead_of_bypassing_permissions(self):
        source = channel(1, '組隊與語音指南', writable=False)
        i = interaction(source)
        i.user.bot=False
        i.response.is_done=lambda:False
        i.edit_original_response=AsyncMock()
        i.guild = N(id=config.GUILD_ID,text_channels=[], me=N(id=99),fetch_member=AsyncMock(return_value=i.user),fetch_roles=AsyncMock(return_value=[]),fetch_channel=AsyncMock(return_value=source))
        source.guild=i.guild
        with patch('cogs.squad_plans.is_verified_member', return_value=True):
            await SquadPlans.choose_destination(N(), i)
        result=i.followup.send.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        self.assertEqual([b.label for b in result['view'].children],['選擇遊戲','找 Helper','先觀望','返回'])
        await result['view'].children[0].callback(i)
        self.assertIn('<id:customize>',i.edit_original_response.await_args.kwargs['content'])

    async def test_ended_plan_roster_is_read_only_and_rechecks_source_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            book = PlanBook(Path(folder) / 'plans.json', clock=lambda: 100)
            p = book.create(guild=config.GUILD_ID, channel=2, owner=3, game='FC', mode='PS5／Clubs', start=200, party=1, capacity=3)
            book.publish(p['id'], 9)
            book.clock = lambda: 7401
            book.expire()
            cog = N(book=book, lock=asyncio.Lock())
            i = interaction(channel(2, 'fc-吹水組隊', writable=False))
            i.message = N(id=9)
            i.guild = N(id=config.GUILD_ID, get_member=lambda _: None)
            view = PlanView(cog, book.get(p['id']))
            self.assertEqual([b.disabled for b in view.children], [True, True, False, True, False, False])
            with patch('cogs.squad_plans.is_verified_member', return_value=True):
                await view.handle(i, 'manage')
            roster_view = i.response.send_message.await_args.kwargs['view']
            self.assertEqual([b.custom_id for b in roster_view.children], ['entry:menu:v2'])
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            self.assertEqual(book.get(p['id'])['status'], 'expired')
            i.response.send_message.reset_mock()
            i.channel.permissions_for.return_value.view_channel = False
            with patch('cogs.squad_plans.is_verified_member', return_value=True):
                await view.handle(i, 'manage')
            self.assertNotIn('view', i.response.send_message.await_args.kwargs)

    async def test_no_view_response_reaches_real_discord_serializer(self):
        # discord.py sends a response and then calls view.is_finished() when a view
        # argument is present. An AsyncMock alone cannot catch view=None failures.
        from discord.webhook.async_ import async_context
        adapter = N(create_interaction_response=AsyncMock(return_value={
            'interaction': {'id': '123456789012345678', 'type': 3, 'response_message_id': '223456789012345678'}}))
        parent = MagicMock()
        parent.id, parent.token, parent.application_id = 123456789012345678, 'synthetic', 99
        parent._state.allowed_mentions = None
        parent._state._interaction_token_expiry = {}
        response = discord.InteractionResponse(parent)
        token = async_context.set(adapter)
        try:
            await response.send_message('原有 4 人；按卡加入 0 人。', ephemeral=True)
            adapter.create_interaction_response.assert_awaited_once()
        finally:
            async_context.reset(token)

    async def test_public_entry_is_persistent_and_opens_private_personal_menu(self):
        view = MemberEntryView()
        self.assertTrue(view.is_persistent())
        self.assertEqual([b.label for b in view.children], ['', '', '開啟主選單', '聯絡 Helper'])
        self.assertIn(f'<#{config.RULES_CHANNEL_ID}>', ENTRY_COPY)
        bot = N(add_view=MagicMock(), tree=MagicMock())
        await MemberEntry(bot).cog_load()
        registered = [call.args[0] for call in bot.add_view.call_args_list]
        self.assertTrue(all(v.is_persistent() for v in registered))
        self.assertCountEqual([b.custom_id for v in registered for b in v.children],
                              [f'entry:{action}:v2' for action in ('games', 'plan', 'entertainment', 'menu', 'help')]
                              + ['entry:intro:v2', 'entry:invite:v2', 'entry:verify:v1', 'entry:fc-tonight:v1']
                              + ['member:my-card:v1', 'member:my-ids:v1']
                              + [f'ai:{action}:v1' for action in ('new', 'list', 'wallet', 'boost')]
                              + [f'entry:{action}:v1' for action in
                                 ('games', 'menu', 'plan', 'language', 'help', 'observe')])
        i = interaction(channel(2, 'bartender使用指南', writable=False))
        menu = N(open_main_menu=AsyncMock())
        i.client = N(get_cog=lambda name: menu if name == 'Menu' else None)
        await next(b for b in view.children if b.custom_id == "entry:menu:v2").callback(i)
        menu.open_main_menu.assert_awaited_once_with(i)
        i.user.bot=False
        i.response.is_done=lambda:False
        i.guild=N(id=config.GUILD_ID,fetch_roles=AsyncMock(return_value=[]),fetch_member=AsyncMock(return_value=i.user),fetch_channel=AsyncMock(return_value=i.channel))
        i.channel.guild=i.guild
        await view.open(i, 'games')
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])

    async def test_short_emoji_entries_route_plan_and_private_entertainment(self):
        i = interaction(channel(2, '指南', writable=False))
        menu = N(open_entertainment_menu=AsyncMock())
        plans = N(menu_entry=AsyncMock())
        i.client = N(get_cog={'Menu': menu, 'SquadPlans': plans}.get)
        view = MemberEntryView()
        self.assertEqual([(b.label, str(b.emoji)) for b in view.children[:2]], [('', '📅'), ('', '🎲')])
        self.assertNotIn('entry:games:v2', {b.custom_id for b in view.children})
        for button in view.children[:2]:
            await button.callback(i)
        plans.menu_entry.assert_awaited_once_with(i)
        menu.open_entertainment_menu.assert_awaited_once_with(i)
        old_games = MemberEntryView(previous=True)
        with patch('core.newcomer_routes.show_route', new_callable=AsyncMock) as route:
            await old_games.children[0].callback(i)
        route.assert_awaited_once_with(i, 'games')
        i.channel.permissions_for.return_value.view_channel = False
        menu.open_entertainment_menu.reset_mock()
        await view.children[1].callback(i)
        menu.open_entertainment_menu.assert_not_awaited()
        self.assertTrue(i.response.send_message.call_args.kwargs['ephemeral'])

    async def test_welcome_invite_routes_the_clicking_member_to_personal_invites(self):
        i = interaction(channel(2, 'welcome', writable=False))
        invites = N(menu_entry=AsyncMock())
        i.client = N(get_cog={'Invites': invites}.get)
        button = next(b for b in MemberEntryView(welcome=True).children if b.custom_id == 'entry:invite:v2')
        await button.callback(i)
        invites.menu_entry.assert_awaited_once_with(i)

    async def test_legacy_entry_buttons_still_dispatch_to_their_original_actions(self):
        view = MemberEntryView(legacy=True)
        i = interaction(channel(2, '指南', writable=False))
        menu, plans, language_cog = N(open_main_menu=AsyncMock()), N(menu_entry=AsyncMock()), N(menu_entry=AsyncMock())
        cogs = {'Menu': menu, 'SquadPlans': plans, 'LanguagePreferences': language_cog}
        i.client = N(get_cog=cogs.get)
        with patch('core.newcomer_routes.show_route', new_callable=AsyncMock) as route:
            for button in view.children:
                await button.callback(i)
        self.assertEqual([call.args for call in route.await_args_list],
                         [(i, 'games'), (i, 'help'), (i, 'observe')])
        menu.open_main_menu.assert_awaited_once_with(i)
        plans.menu_entry.assert_awaited_once_with(i)
        language_cog.menu_entry.assert_awaited_once_with(i)

    async def test_public_card_is_compact_and_unknown_language_is_neutral(self):
        p = dict(game='FC', mode='PS5／Clubs', start=200, party=1, members=[4], capacity=4, owner=3, status='open')
        embed = card(p)
        self.assertIn('尚欠 2 人', embed.description)
        self.assertIn('PS5／Clubs', embed.description)
        self.assertNotIn('<@4>', str(embed.to_dict()))
        member = N(id=3, mention='<@3>', guild=N(name='Con9sole'), roles=[])
        self.assertEqual(language(member), 'neutral')
        localized, _ = localize_menu(member, build_quick_bar_embed(member))
        self.assertNotIn('嘢', localized.description)
        neutral = welcome_message(member, '<#1>', '<@99>')
        for locales in (['hk'], ['tw'], ['hk', 'tw']):
            with self.subTest(locales=locales):
                member.roles = [N(name=ROLE_NAMES[locale], managed=False, permissions=discord.Permissions.none())
                                for locale in locales]
                self.assertEqual(welcome_message(member, '<#1>', '<@99>'), neutral)
        self.assertNotRegex(neutral, '[喺嘅撳搵揀]')
        self.assertIn('<#1>', neutral)
        self.assertIn('聯絡 Helper', neutral)

    async def test_trial_instructions_stay_on_fixed_entry_not_each_newcomer_card(self):
        member = N(mention='<@3>', guild=N(name='Con9sole'), roles=[])
        self.assertNotIn('遊戲開發與試玩', welcome_message(member, '<#1>', '<@99>'))
        self.assertIn('找人試玩／參加試玩', ENTRY_COPY)
        self.assertIn('<id:customize> 的額外選項選擇「遊戲開發與試玩」', ENTRY_COPY)
        self.assertIn('兩者共用同一身分組', ENTRY_COPY)
        self.assertLess(len(ENTRY_COPY), 2000)
        # The guidance uses Discord's existing selector, not a new role-grant control.
        view = MemberEntryView(welcome=True)
        self.assertEqual([b.custom_id for b in view.children],
                         ['entry:plan:v2', 'entry:entertainment:v2', 'entry:menu:v2',
                          'entry:help:v2', 'entry:fc-tonight:v1', 'entry:intro:v2', 'entry:invite:v2', 'entry:verify:v1'])


class CredentialTests(unittest.TestCase):
    def test_game_order_excludes_only_archive_and_template_category_names(self):
        excluded_names = ('封存', '🗄️｜封存', 'sample-template', '🧩｜sample-template')
        active_names = ('FC', '封存遊戲', '遊戲封存', 'sample-template-game',
                        'my-sample-template', '🗄️｜封存遊戲', '🧩｜sample-template-game')
        for name in excluded_names + active_names:
            for chat_name in ('fc-吹水組隊', 'fc-吹水組隊💬'):
                with self.subTest(category=name, chat=chat_name):
                    first = N(id=1, name='官方更新-fc', position=0, _sorting_bucket=0)
                    chat = N(id=2, name=chat_name, position=1, _sorting_bucket=0)
                    category = N(id=7, name=name, text_channels=[first, chat], channels=[first, chat])
                    targets = game_entry_moves(N(categories=[category]))
                    self.assertEqual(targets, [] if name in excluded_names else [chat])

    def test_game_order_excludes_templates_and_ambiguous_categories(self):
        def category(ident, names):
            children = [N(id=n, name=name, position=n, _sorting_bucket=0) for n, name in enumerate(names, 1)]
            return N(id=ident, name='game', text_channels=children, channels=children)
        live = category(1, ['官方更新-fc', 'fc-吹水組隊'])
        template = category(config.TEMPLATE_CATEGORY_ID, ['官方更新-sample', 'sample-吹水組隊'])
        ambiguous = category(2, ['a-吹水組隊', 'b-吹水組隊'])
        already = category(3, ['bf-吹水組隊', '官方更新-bf'])
        targets = game_entry_moves(N(categories=[live, template, ambiguous, already]))
        self.assertEqual(targets, [live.channels[1]])

    def test_audit_redacts_credentials_before_escaping_or_truncating(self):
        fake = 'oauth:' + 'a' * 30
        text = '{"twitch_oauth":"' + fake + '","discord_channel_id":"123456789012345678"}'
        result = redact_credentials(text)
        self.assertNotIn(fake, result)
        self.assertIn('123456789012345678', result)
        self.assertEqual(redact_credentials('今晚玩 token hunter？'), '今晚玩 token hunter？')
        from cogs.community_audit import preview
        self.assertNotIn(fake, preview(N(content=fake, channel=N(is_nsfw=lambda: False))))
        self.assertNotIn('abcdef0123456789', redact_credentials('TWITCH_CLIENT_SECRET="abcdef0123456789"'))
