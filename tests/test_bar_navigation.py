import asyncio
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.community_directory import CommunityDirectory
from cogs.menu import Menu
from cogs.rss_delivery import RSSDelivery
from core.card_navigation import MainMenuButton
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class BarNavigationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch('config.GUILD_ID', 1))
        self.enterContext(patch('features.menu_actions.record_usage', new=AsyncMock()))
        self.enterContext(patch('features.menu_actions.add_member_hint', new=AsyncMock()))
        # Another suite reloads the cog. Exercise the real role check even when
        # this fixture still holds the class imported before that reload.
        self.enterContext(patch('config.VERIFIED_ROLE_ID', 789))
        self.scope = self.enterContext(patch('features.community_scope.directory_games', return_value=('EA SPORTS FC',)))
        self.bot = MagicMock()
        self.user = member()
        self.user.roles = [N(id=789, name='Verified')]
        self.bot.fetch_guild = AsyncMock(return_value=N(fetch_member=AsyncMock(return_value=self.user)))
        self.directory = CommunityDirectory(self.bot)
        self.directory.directory = MagicMock()
        self.directory.directory.details.read.return_value = {}
        cards = [dict(key=str(x), name=f'Club{x}', game='FC27', archived=False, notes='',
                      status='open', pic_id=11) for x in range(11)]
        self.directory.directory.cards.return_value = cards
        self.directory.directory.get.side_effect = lambda key: cards[int(key)]
        self.news = RSSDelivery.__new__(RSSDelivery)
        self.news.preferences = self.news.store = object()
        self.news.digest_config = N(channel_id=3)
        self.news.public_personal = True
        self.news.store_news_scope = lambda i: 'fixtures'
        menu = Menu.__new__(Menu)
        menu.bot = self.bot
        menu.record_usage = AsyncMock()
        self.cogs = dict(Menu=menu, CommunityDirectory=self.directory, RSSDelivery=self.news)
        self.bot.get_cog.side_effect = self.cogs.get
        self.public = public = self.click(public=True)
        await MainMenuButton().callback(public)
        public.edit_original_response.assert_not_called()
        public.response.edit_message.assert_not_called()
        public.response.send_message.assert_awaited_once()
        start = public.response.send_message.await_args.kwargs
        self.assertTrue(start['ephemeral'])
        self.assertIn('file', start)
        self.view = start['view']

    def click(self, *, public=False):
        i = interaction(user=self.user)
        i.client = self.bot
        i.type = discord.InteractionType.component
        i.app_permissions = discord.Permissions(attach_files=True)
        i.channel.permissions_for.return_value = i.permissions
        i.message = N(id=111 if public else 222, flags=discord.MessageFlags(ephemeral=not public),
                      interaction_metadata=N(user=self.user))
        i.guild.fetch_member = AsyncMock(return_value=member(11))
        i.response.type = discord.InteractionResponseType.deferred_message_update
        return i

    def find(self, key):
        return next(b for b in self.view.children if getattr(getattr(b, 'item', None), 'id', None) == key
                    or getattr(b, 'label', None) == key or key == 'select' and isinstance(b, discord.ui.Select))

    async def go(self, key, *, art=False, click=None):
        button = self.find(key)
        if key == 'select':
            button._values = ['10']
        i = click or self.click()
        i.data = {'custom_id': button.custom_id}
        self.assertTrue(await self.view.interaction_check(i))
        await button.callback(i)
        i.response.send_message.assert_not_called()
        i.followup.send.assert_not_called()
        i.channel.send.assert_not_called()
        i.response.defer.assert_awaited_once_with()
        i.edit_original_response.assert_awaited_once()
        self.assertEqual(i.message.id, 222)
        panel = i.edit_original_response.await_args.kwargs
        self.assertEqual(len(panel['attachments']), int(art))
        self.view = panel['view']
        return panel

    async def test_preferences_keep_directory_page_and_independent_actions(self):
        from cogs.language_preferences import LanguagePreferences
        self.cogs['LanguagePreferences'] = LanguagePreferences(self.bot)
        await self.go('guild_cards')
        self.assertIn('2／2', (await self.go('下一頁'))['embed'].footer.text)
        await self.go('返回主選單', art=True)
        self.assertEqual(self.find('menu_search').label, '搜尋功能或遊戲頻道')
        await self.go('news')
        await self.go('返回主選單', art=True)
        for _ in range(2):
            panel = await self.go('info')
            self.assertIn('偏好', panel['embed'].title)
            self.assertIn('/menu', panel['embed'].footer.text)
            actions = {'language', 'customize', 'squad_subscriptions', 'news_channels', 'intelligence_settings'}
            self.assertEqual({b.custom_id for b in self.view.children if b.item.id != 'quick_bar'},
                             {f'bartender:info:{name}' for name in actions})
            i = self.click()
            await self.find('language').callback(i)
            i.response.send_message.assert_awaited_once()
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            i.edit_original_response.assert_not_called()
            i.response.edit_message.assert_not_called()
            await self.go('quick_bar', art=True)
        self.assertEqual(self.cogs['Menu'].record_usage.await_count, 2)
        self.assertIn('2／2', (await self.go('guild_cards'))['embed'].footer.text)
        self.user.add_roles.assert_not_called()
        self.user.remove_roles.assert_not_called()
        self.public.response.send_message.assert_awaited_once()
        self.public.edit_original_response.assert_not_called()
        self.public.response.edit_message.assert_not_called()

    async def test_preferences_ignore_repeated_and_stale_navigation(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(*args):
            entered.set()
            await release.wait()

        self.cogs['Menu'].record_usage.side_effect = slow
        old = self.find('info')
        task = asyncio.create_task(self.go('info'))
        await asyncio.wait_for(entered.wait(), 2)
        for _ in range(2):
            i = self.click()
            await old.callback(i)
            i.response.defer.assert_awaited_once()
            i.edit_original_response.assert_not_called()
            i.followup.send.assert_not_called()
            if not release.is_set():
                release.set()
                await task
                await self.go('quick_bar', art=True)
        self.cogs['Menu'].record_usage.assert_awaited_once()
        self.assertNotEqual(old.custom_id, self.find('info').custom_id)

    async def test_preferences_guard_back_and_expire_during_open(self):
        await self.go('info')
        for case in ('foreign', 'public', 'access'):
            i = self.click(public=case == 'public')
            if case == 'foreign':
                i.user = member(25)
            elif case == 'access':
                i.permissions.view_channel = False
            await self.find('quick_bar').callback(i)
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            i.edit_original_response.assert_not_called()
            i.response.edit_message.assert_not_called()
        await self.go('quick_bar', art=True)
        with patch('features.bar_navigation.time') as clock:
            clock.monotonic.side_effect = [0, float('inf')]
            self.assertIn('/menu', (await self.go('info'))['content'])
        self.assertIsNone(self.view)

    async def test_preferences_return_expires_while_recording_usage(self):
        await self.expire_preferences_return('record_usage')

    async def test_preferences_return_expires_while_awaiting_hint(self):
        await self.expire_preferences_return('add_member_hint')

    async def expire_preferences_return(self, operation):
        await self.go('info')
        with patch('features.bar_navigation.time') as clock:
            clock.monotonic.return_value = 0

            async def expire(*args, **kwargs):
                clock.monotonic.return_value = float('inf')

            with patch('features.menu_actions.' + operation, side_effect=expire) as waiting:
                response = await self.go('quick_bar')
                waiting.assert_awaited_once()
        self.assertIsNone(response['view'])
        self.assertIsNone(response['embed'])
        self.assertIn('/menu', response['content'])

    async def test_shared_preferences_entry_keeps_legacy_private_reply(self):
        from features.menu_views import QuickBarView
        legacy = QuickBarView(self.cogs['Menu'])
        button = next(b for b in legacy.children if b.item.id == 'info')
        self.assertEqual(button.custom_id, 'bartender:quick:info')
        i = self.click(public=True)
        await button.callback(i)
        i.response.edit_message.assert_not_called()
        i.edit_original_response.assert_not_called()
        i.response.send_message.assert_awaited_once()
        reply = i.response.send_message.await_args.kwargs
        self.assertTrue(reply['ephemeral'])
        self.assertIn('bartender:info:quick_bar', {b.custom_id for b in reply['view'].children})

    def club_click(self):
        i = self.click()
        i.user.pending = False
        i.user.display_name = 'FixtureMember'
        i.user.joined_at = None
        i.channel.category = N(name='⚽｜EA SPORTS FC')
        i.permissions.read_message_history = True
        return attach(i)

    async def test_club_twice_updates_same_private_message_and_restores_home(self):
        for _ in range(2):
            hub = await self.go('club_hub', click=self.club_click())
            self.assertIsNone(hub['embed'])
            self.assertIn('FixtureMember', hub['content'])
            self.assertIn('EA SPORTS FC', hub['content'])
            self.assertEqual(hub['allowed_mentions'].to_dict()['parse'], [])
            self.assertIn(self.view.guided, self.view.children)
            home = await self.go('返回主選單', art=True)
            self.assertIsNone(home['content'])
            self.assertIn('(Beta)', home['embed'].footer.text)
        self.public.response.send_message.assert_awaited_once()
        self.public.edit_original_response.assert_not_called()
        self.public.response.edit_message.assert_not_called()

    async def test_club_rechecks_access_and_clears_previous_panel(self):
        await self.go('club_hub', click=self.club_click())
        await self.go('返回主選單', art=True)
        for loss in ('role', 'history', 'pending'):
            i = self.club_click()
            if loss == 'role':
                i.guild.fetch_member = AsyncMock(return_value=member(i.user.id))
                i.guild.fetch_member.return_value.pending = False
            elif loss == 'history':
                i.permissions.read_message_history = False
            else:
                i.user.pending = True
            rejected = await self.go('club_hub', click=i)
            self.assertNotIn('FixtureMember', rejected['content'])
            self.assertIn('請在可讀', rejected['content'])
            self.assertIsNone(rejected['embed'])
            self.assertEqual([b.label for b in self.view.children], ['返回主選單'])
            await self.go('返回主選單', art=True)

    async def test_club_expiring_during_member_lookup_does_not_show_profile(self):
        i = self.club_click()
        with patch('features.bar_navigation.time') as clock:
            clock.monotonic.return_value = 0

            async def expire(uid):
                clock.monotonic.return_value = float('inf')
                return self.user

            i.guild.fetch_member.side_effect = expire
            expired = await self.go('club_hub', click=i)
        self.assertNotIn('FixtureMember', expired['content'])
        self.assertIn('/menu', expired['content'])
        self.assertIsNone(self.view)

    async def test_longer_back_timeout_does_not_extend_real_hub_actions(self):
        panel = await self.go('club_hub', click=self.club_click())
        self.assertIn('(Beta)', panel['content'])
        i = self.click()
        i.data = {'custom_id': self.view.squad.custom_id}
        self.assertTrue(await self.view.interaction_check(i))
        self.assertEqual(self.view.action_timeout, 300)
        self.view.actions_until = 0
        self.assertFalse(await self.view.interaction_check(i))
        self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        await self.go('返回主選單', art=True)

    async def test_club_never_edits_public_or_someone_elses_panel(self):
        for public in (True, False):
            i = self.click(public=public)
            if not public:
                i.user = member(99)
            await self.find('club_hub').callback(i)
            i.guild.fetch_member.assert_not_awaited()
            i.edit_original_response.assert_not_called()
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])

    async def test_club_repeat_stale_and_expired_clicks(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(uid):
            entered.set()
            await release.wait()
            return self.user

        i = self.club_click()
        i.guild.fetch_member.side_effect = slow
        old = self.find('club_hub')
        task = asyncio.create_task(self.go('club_hub', click=i))
        await asyncio.wait_for(entered.wait(), 2)
        for _ in range(2):
            duplicate = self.club_click()
            await old.callback(duplicate)
            duplicate.response.defer.assert_awaited_once_with()
            duplicate.guild.fetch_member.assert_not_awaited()
            duplicate.edit_original_response.assert_not_called()
            duplicate.followup.send.assert_not_called()
            release.set()
            await task
        with patch('features.bar_navigation.time', monotonic=lambda: float('inf')):
            expired = await self.go('返回主選單')
        self.assertIsNone(self.view)
        self.assertIn('/menu', expired['content'])
        self.assertNotIn('FixtureMember', expired['content'])

    async def test_one_private_message_roundtrip_and_resume(self):
        await self.go('guild_cards')
        page = await self.go('下一頁')
        self.assertIn('2／2', page['embed'].footer.text)
        await self.go('select')
        self.assertIn('2／2', (await self.go('返回目錄'))['embed'].footer.text)
        await self.go('返回主選單', art=True)
        panel = await self.go('news')
        self.assertIsNone(panel['embed'])
        self.assertIn('(Beta)', panel['content'])
        self.news.public_personal = False
        await self.go('返回主選單', art=True)
        self.assertIn('2／2', (await self.go('guild_cards'))['embed'].footer.text)
        self.scope.return_value = ()
        self.assertFalse((await self.go('上一頁'))['embed'].fields)

    async def test_foreign_public_or_wrong_message_never_edited(self):
        for attr in ('public', 'owner', 'metadata', 'id', 'channel'):
            i = self.click(public=attr == 'public')
            if attr == 'owner':
                i.user = member(22)
            if attr == 'metadata':
                i.message.interaction_metadata.user = member(22)
            if attr == 'channel':
                i.channel_id = 9
            if attr == 'id':
                await self.go('guild_cards')
                await self.go('返回主選單', art=True)
                i.message.id = 555
            await self.find('news').callback(i)
            i.edit_original_response.assert_not_called()
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])

    async def test_expiry_and_access_loss_in_place(self):
        self.user.roles = []
        self.assertIn('已驗證', (await self.go('guild_cards'))['content'])
        await self.go('返回主選單', art=True)
        self.news.public_personal = False
        self.assertNotIn('fixtures', (await self.go('news'))['content'])
        await self.go('返回主選單', art=True)
        with patch('features.bar_navigation.time', monotonic=lambda: float('inf')):
            self.assertIn('/menu', (await self.go('news'))['content'])
        self.assertIsNone(self.view)

    async def test_delayed_and_repeated_clicks_cannot_overwrite(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(_):
            entered.set()
            await release.wait()
            return N(fetch_member=AsyncMock(return_value=self.user))

        self.bot.fetch_guild.side_effect = slow
        old = self.find('news')
        task = asyncio.create_task(self.go('guild_cards'))
        await asyncio.wait_for(entered.wait(), 2)
        for _ in range(2):
            i = self.click()
            await old.callback(i)
            i.response.defer.assert_awaited_once()
            i.edit_original_response.assert_not_called()
            i.followup.send.assert_not_called()
            release.set()
            await task

    async def test_slash_entries_remain_separate(self):
        i = self.click()
        i.type = discord.InteractionType.application_command
        await self.directory.list_directory(i)
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        i.edit_original_response.assert_not_called()
        i = self.click()
        i.type = discord.InteractionType.application_command
        await RSSDelivery.news.callback(self.news, i)
        self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        i.edit_original_response.assert_not_called()

    async def test_revocation_while_resolving_contact_clears_directory(self):
        await self.go('guild_cards')
        await self.go('下一頁')
        self.bot.fetch_guild.return_value.fetch_member.side_effect = [self.user, member(self.user.id)]
        result = await self.go('select')
        self.assertIsNone(result['embed'])
        self.assertIn('已驗證', result['content'])

    async def test_return_keeps_member_hint_and_expiry(self):
        await self.go('news')

        async def hint(bot, interaction, embed, **kwargs):
            embed.set_footer(text=(embed.footer.text or '') + '\n💡 已保留提示')

        with patch('features.menu_actions.add_member_hint', new=hint):
            panel = await self.go('返回主選單', art=True)
        self.assertIn('已保留提示', panel['embed'].footer.text)
        self.assertIn('/menu', panel['embed'].footer.text)
