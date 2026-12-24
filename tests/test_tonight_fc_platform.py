"""Tonight via both private entry points, with real plan storage and synthetic Discord."""
import tempfile
from pathlib import Path
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs.squad_plans import PlanMenu, SquadPlans, card
from features.menu_views import QuickBarView
from features.plan_browse_ui import browse
from features.plan_delivery import options
from features.plan_services import query
from features.squad_plans import PLAY_STYLES, PlanBook


LABEL = '伺服器／跨平台（自報） · '


class TonightPlatform(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 10000
        self.book = PlanBook(Path(self.enterContext(tempfile.TemporaryDirectory())) / 'plans.json',
                             clock=lambda: self.now)
        self.guild = N(id=config.GUILD_ID, unavailable=False)
        self.bot = N(user=N(id=9), get_cog=lambda _: None)
        self.cog = N(book=self.book, bot=self.bot)
        self.cog.tonight_entry = SquadPlans.tonight_entry.__get__(self.cog)
        verified = N(id=config.VERIFIED_ROLE_ID, name='Member', managed=False, permissions=discord.Permissions.none())
        self.user = Mock(spec=discord.Member, id=2, bot=False, pending=False, guild=self.guild,
                         roles=[verified], guild_permissions=discord.Permissions.none())
        self.channel = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
        self.perms = discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        self.channel.permissions_for.return_value = self.perms
        self.messages = {}
        self.channel.fetch_message = AsyncMock(side_effect=self.messages.__getitem__)
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.guild.fetch_roles = AsyncMock(return_value=[verified])
        self.guild.fetch_member = AsyncMock(return_value=self.user)
        self.guild.get_channel = lambda cid: self.channel if self.channel.id == cid else None
        self.guild.get_member = {2: self.user}.get

    def plan(self, server='FC27 限PS5', mode='Clubs 球會', game='EA SPORTS FC', start=10100, mid=None):
        n = len(self.messages)
        context = dict(tags=['mic'], voice='either')
        if server is not None:
            context['server'] = server
        p = self.book.create(guild=self.guild.id, channel=self.channel.id, owner=100+n, game=game, mode=mode,
                             start=start, party=4, capacity=6, play_style='beginner',
                             delivery_options=options(4, 6, minimum=5), team_context=context)
        mid = mid or 901+n
        self.book.publish(p['id'], mid)
        self.messages[mid] = N(id=mid, channel=self.channel, author=self.bot.user, embeds=[card(self.book.get(p['id']))])
        return p['id']

    async def show(self, entry='quick', **kwargs):
        i = N(user=self.user, guild=self.guild, guild_id=self.guild.id, channel_id=self.channel.id, channel=self.channel,
              client=N(get_cog={'SquadPlans': self.cog}.get), response=N(defer=AsyncMock(), send_message=AsyncMock()),
              edit_original_response=AsyncMock())
        i.response.is_done = lambda: bool(i.response.defer.await_count)
        if entry == 'quick':
            await next(b for b in QuickBarView(N()).children if b.custom_id == 'bartender:quick:tonight').callback(i)
        elif entry == 'menu':
            view = PlanMenu(self.cog, 2)
            self.assertTrue(await view.interaction_check(i))
            await view.tonight.callback(i)
        elif entry == 'browse':
            await browse(self.cog, i, **kwargs)
        else:
            await entry.callback(i)
        self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
        self.channel.send.assert_not_called()
        i.edit_original_response.assert_awaited_once()
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        return result['embed'], result['view']

    async def test_same_time_cards_differ_in_all_locales_and_filters(self):
        servers = ['FC27 限PS5', 'FC27 PC可跨平台']
        for value in servers:
            self.plan(value)
        before = self.book.path.read_bytes()
        for language in ('中性', '香港', '台灣'):
            self.user.roles[1:] = [N(name='語境偏好｜'+language, managed=False, permissions=discord.Permissions.none())]
            for game in ('', 'FC'):
                for beginner in (False, True):
                    with self.subTest(language=language, game=game, beginner=beginner):
                        embed, _ = await self.show('browse', tonight=True, game=game, beginner=beginner)
                        self.assertEqual(len(embed.fields), 2)
                        for field in embed.fields:
                            index = int(field.value.split('/')[-1].rstrip(')'))-901
                            self.assertIn(LABEL + servers[index] + '\n', field.value)
                            self.assertNotIn(servers[1-index], field.value)
                            self.assertIn('新手友善 · 可不開麥', field.value)
                            self.assertNotIn('廣東話', field.value)
        self.assertEqual(self.book.path.read_bytes(), before)
        self.assertEqual(self.channel.fetch_message.await_count, 24)

    async def test_both_entries_and_refresh(self):
        self.plan()
        for entry in ('quick', 'menu'):
            embed, view = await self.show(entry)
            self.assertIn(LABEL, embed.fields[0].value)
        self.perms.read_message_history = False
        embed, _ = await self.show(next(b for b in view.children if b.label == '刷新'))
        self.assertFalse(embed.fields)

    async def test_only_list_gets_the_validated_text(self):
        self.plan(mode='Clubs Rush', game='FC27')
        self.plan(None)
        self.plan(mode='UT Rush')
        self.plan(mode='友誼賽')
        self.plan(game='其他 FC')
        rows = await query(self.cog, self.guild, 2, tonight=True, fc_platform=True)
        self.assertEqual([r['server'] for r in rows if 'server' in r], ['FC27 限PS5'])
        self.assertTrue(all('team_context' not in r and 'voice' not in r for r in rows))
        for kwargs in ({}, {'tonight': True}, {'fc_platform': True}):
            self.assertTrue(all('server' not in r for r in await query(self.cog, self.guild, 2, **kwargs)))
        plain, _ = await self.show('browse')
        self.assertNotIn(LABEL, str(plain.to_dict()))
        mine = await query(self.cog, self.guild, 100, mine=True, tonight=True, fc_platform=True)
        self.assertNotIn('server', mine[0])

    async def test_missing_invalid_or_unpublished_never_leak(self):
        key = self.plan()
        record = self.book.state['plans'][key]
        for value in ('@everyone', 'x'*19, '[link](url)', 'PC\nPS5', 12, 'PC'):
            with self.subTest(value=value):
                # Even valid PC is not on the posted PS5 card.
                record['team_context']['server'] = value
                embed, _ = await self.show()
                self.assertNotIn(LABEL, embed.fields[0].value)
        record['team_context']['server'] = 'FC27 限PS5'
        for scope in (None, ['EA SPORTS FC', 'Clubs Rush']):
            record['recruit_scope'] = scope
            self.assertNotIn(LABEL, (await self.show())[0].fields[0].value)
        record['recruit_scope'] = [record['game'], record['mode']]
        message = self.messages[901]
        message.embeds[0].description = '🎮 平台／模式：Clubs Rush'
        self.assertNotIn(LABEL, (await self.show())[0].fields[0].value)
        message.embeds = []
        self.assertNotIn(LABEL, (await self.show())[0].fields[0].value)
        message.author = N(id=999)
        self.assertFalse((await self.show())[0].fields)

    async def test_later_card_lookup_cannot_carry_forward_stale_platform(self):
        key = self.plan()
        self.plan(None, start=10200)
        record = self.book.state['plans'][key]
        original = record.copy()
        for change in (dict(revision=2), dict(game='FC'), dict(mode='Clubs Rush'), dict(start=10300),
                       dict(message=888), dict(status='expired'), dict(team_context={'server': 'Changed'})):
            with self.subTest(change=change):
                record.update(original)

                async def during_fetch(mid):
                    if mid == 902:
                        record.update(change)
                    return self.messages[mid]

                self.channel.fetch_message.side_effect = during_fetch
                embed, _ = await self.show()
                self.assertNotIn(LABEL, str(embed.to_dict()))
                if 'message' in change or 'status' in change:
                    self.assertEqual(len(embed.fields), 1)

    async def test_cached_or_later_permission_loss(self):
        self.plan()
        self.plan(None, start=10200)
        hidden = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
        hidden.permissions_for.return_value = discord.Permissions.none()
        self.guild.get_channel = {30: hidden}.get
        self.assertNotIn(LABEL, str((await self.show())[0].to_dict()))
        self.guild.get_channel = {30: self.channel}.get
        self.guild.fetch_channel.side_effect = [self.channel, hidden]
        self.assertNotIn(LABEL, str((await self.show())[0].to_dict()))

    async def test_time_passes_or_original_card_is_missing(self):
        self.plan()
        self.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='deleted'), '')
        self.assertFalse((await self.show())[0].fields)

        async def at_start(mid):
            self.now = 10100
            return self.messages[mid]

        self.channel.fetch_message.side_effect = at_start
        self.assertFalse((await self.show())[0].fields)

    async def test_ten_rows_keep_links_and_labels_when_paging(self):
        server = 'PC／PS5＋Xbox Series'
        self.now = 1786492800
        self.channel.id = 1234567890123456789
        first_id = 1234567890123456700
        self.user.roles.append(N(name='語境偏好｜香港', managed=False, permissions=discord.Permissions.none()))
        for n in range(11):
            self.plan(server, start=self.now+100+n, mid=first_id+n)
        with patch.dict(PLAY_STYLES, beginner='新手友善'*60):
            embed, view = await self.show()
            self.assertLessEqual(len(embed), 6000)
            self.assertEqual(len(embed.fields), 10)
            for n, field in enumerate(embed.fields):
                self.assertLessEqual(len(field.value), 440)
                for item in ('Clubs 球會', '差你一個', '5 人成局', '尚有 2 個名額', '新手友善', '可不開麥', LABEL + server):
                    self.assertIn(item, field.value)
                self.assertTrue(field.value.endswith(f'/{self.channel.id}/{first_id+n})'))
            second, view = await self.show(next(b for b in view.children if b.label == '下一頁'))
            self.assertIn(LABEL + server, second.fields[0].value)
            self.assertTrue(second.fields[0].value.endswith(f'/{self.channel.id}/{first_id+10})'))
            first, _ = await self.show(next(b for b in view.children if b.label == '上一頁'))
            self.assertEqual(first.fields, embed.fields)
