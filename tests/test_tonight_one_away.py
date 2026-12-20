"""Exercise the private quick-bar button and real plan store with synthetic Discord transport."""
import tempfile
from pathlib import Path
from types import SimpleNamespace as N
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import discord

import config
from cogs.squad_plans import SquadPlans
from features.menu_views import QuickBarView
from features.plan_browse_ui import browse
from features.plan_delivery import options
from features.plan_services import query
from features.squad_plans import PLAY_STYLES, PlanBook


class TonightOneAway(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 10000
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'plans.json'
        self.book = PlanBook(path, clock=lambda: self.now)
        self.bot = N(user=N(id=9), get_cog=lambda _: None)
        self.cog = N(book=self.book, bot=self.bot)
        self.cog.tonight_entry = SquadPlans.tonight_entry.__get__(self.cog)
        self.guild = N(id=config.GUILD_ID, unavailable=False)
        verified = N(id=config.VERIFIED_ROLE_ID, name='Member', managed=False, permissions=discord.Permissions.none())
        self.members = {uid: Mock(spec=discord.Member, id=uid, bot=False, pending=False, guild=self.guild,
                                  roles=[verified], guild_permissions=discord.Permissions.none())
                        for uid in (2, 3, 4, 5, 100)}
        self.channel = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
        self.perms = discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        self.channel.permissions_for.return_value = self.perms
        self.channel.fetch_message = AsyncMock(return_value=N(author=self.bot.user))
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.guild.get_channel = {30: self.channel}.get
        self.guild.fetch_roles = AsyncMock(return_value=[verified])
        self.guild.fetch_member = AsyncMock(side_effect=self.members.get)
        self.guild.get_member = self.members.get

    def plan(self, *, party=4, minimum=5, capacity=11, mode='Clubs'):
        num = len(self.book.all())
        p = self.book.create(guild=self.guild.id, channel=30, owner=100+num, game='FC', mode=mode,
                             start=10100+num, party=party, capacity=capacity,
                             delivery_options=options(party, capacity, minimum=minimum),
                             play_style='beginner', team_context={'tags': ['mic']})
        self.book.publish(p['id'], 901+num)
        return p['id']

    async def open(self, *, actor=2, refresh=None, ordinary=False):
        i = N(user=self.members[actor], guild=self.guild, guild_id=self.guild.id, channel_id=30,
              channel=self.channel, client=N(get_cog={'SquadPlans': self.cog}.get),
              response=N(defer=AsyncMock(), send_message=AsyncMock()), edit_original_response=AsyncMock())
        i.response.is_done = lambda: bool(i.response.defer.await_count)
        if refresh:
            await next(b for b in refresh.children if b.label == '刷新').callback(i)
        elif ordinary:
            await browse(self.cog, i)
        else:
            button = next(b for b in QuickBarView(N()).children if b.custom_id == 'bartender:quick:tonight')
            await button.callback(i)
        self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
        i.response.send_message.assert_not_called()
        self.channel.send.assert_not_called()
        i.edit_original_response.assert_awaited_once()
        result = i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        return result['embed'], result['view']

    async def test_threshold_crossing_refresh_and_no_browse_writes(self):
        key = self.plan(party=3)
        self.book.act(key, 3, 'late')
        self.members[2].roles.append(N(id=8, name='語境偏好｜香港', managed=False, permissions=discord.Permissions.none()))
        before = self.book.path.read_bytes(), self.book.all()
        embed, view = await self.open()
        line = embed.fields[0].value
        self.assertIn('差你一個就夠人！** 預計 4 人 · 5 人成局 · 上限 11 人', line)
        self.assertIn('尚有 7 個名額', line)
        self.assertIn('可不開麥', line)
        self.assertTrue(line.endswith(f'[前往原卡報名](https://discord.com/channels/{self.guild.id}/30/901)'))
        self.assertEqual((self.book.path.read_bytes(), self.book.all()), before)
        self.guild.fetch_member.assert_awaited_once_with(2)
        self.channel.fetch_message.assert_awaited_once_with(901)
        self.book.act(key, 4, 'join')
        embed, view = await self.open(refresh=view)
        self.assertNotIn('成局', embed.fields[0].value)
        self.book.act(key, 4, 'leave')
        self.assertIn('差你一個', (await self.open())[0].fields[0].value)
        self.assertNotIn('成局', (await self.open(ordinary=True))[0].fields[0].value)
        self.assertNotIn('one_away_minimum', (await query(self.cog, self.guild, 2, tonight=True))[0])

    async def test_capacity_alone_or_unreliable_threshold_never_prompts(self):
        self.plan(party=10)
        self.plan(party=4, minimum=None, capacity=5)
        self.plan(party=2)
        for bad in (True, 5.0, '5', 12, -1):
            key = self.plan()
            self.book.state['plans'][key]['delivery']['settings']['minimum'] = bad
        key = self.plan(capacity=5)
        self.book.state['plans'][key].pop('delivery')
        embed, _ = await self.open()
        self.assertEqual(len(embed.fields), 9)
        self.assertNotIn('成局', str(embed.to_dict()))

    async def test_no_prompt_for_withdrawn_access_or_uncertain_roster(self):
        key = self.plan(party=3)
        self.book.act(key, 3, 'join')
        self.perms.send_messages = False
        self.assertNotIn('成局', (await self.open())[0].fields[0].value)
        self.perms.send_messages = True
        self.assertIn('成局', (await self.open())[0].fields[0].value)
        self.members[3].roles = []
        self.assertNotIn('成局', (await self.open())[0].fields[0].value)
        del self.members[3]
        self.assertNotIn('成局', (await self.open())[0].fields[0].value)
        _, view = await self.open()
        self.perms.read_message_history = False
        embed, _ = await self.open(refresh=view)
        self.assertFalse(embed.fields)

    async def test_latest_source_or_cached_permission_loss_blocks_the_prompt(self):
        self.plan()
        self.plan()
        readonly = discord.Permissions(view_channel=True, read_message_history=True)
        other = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
        other.permissions_for.return_value = readonly
        other.fetch_message = AsyncMock(return_value=N(author=self.bot.user))
        self.guild.fetch_channel.side_effect = [self.channel, other]
        embed, _ = await self.open()
        self.assertEqual(len(embed.fields), 2)
        self.assertNotIn('成局', str(embed.to_dict()))
        self.guild.fetch_channel.side_effect = None
        self.guild.get_channel = {30: other}.get
        self.assertNotIn('成局', str((await self.open())[0].to_dict()))
        self.guild.get_channel = {}.get
        self.assertNotIn('成局', str((await self.open())[0].to_dict()))

    async def test_deleted_second_card_does_not_preserve_earlier_send_access(self):
        self.plan()
        self.plan()
        other = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
        other.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        other.fetch_message = AsyncMock(side_effect=discord.NotFound(N(status=404, reason='deleted'), 'deleted'))
        self.guild.fetch_channel.side_effect = [self.channel, other]
        embed, _ = await self.open()
        self.assertEqual(len(embed.fields), 1)
        self.assertNotIn('成局', embed.fields[0].value)

    async def test_later_guild_role_snapshot_applies_across_channels(self):
        self.plan()
        other_key = self.plan()
        self.book.state['plans'][other_key]['channel'] = 31
        other = Mock(spec=discord.TextChannel, guild=self.guild, id=31)
        other.permissions_for.return_value = self.perms
        other.fetch_message = AsyncMock(return_value=N(author=self.bot.user))
        self.guild.get_channel = {30: self.channel, 31: other}.get
        permit = N(id=8, name='FC', managed=False, permissions=discord.Permissions.none())
        verified = self.members[2].roles[0]
        self.members[2].roles.append(permit)
        self.guild.fetch_roles.return_value = [verified, permit]
        readonly = discord.Permissions(view_channel=True, read_message_history=True)
        self.channel.permissions_for.side_effect = lambda m: self.perms if permit in m.roles else readonly
        restricted = self.channel
        for roles, overwrite_changed in (([], False), ([verified], False), ([verified], True)):
            with self.subTest(roles=roles, overwrite_changed=overwrite_changed):
                original = restricted
                if overwrite_changed:
                    # REST saw the new member roles but Gateway only got the new channel overwrite.
                    original = Mock(spec=discord.TextChannel, guild=self.guild, id=30)
                    original.permissions_for.return_value = self.perms
                    original.fetch_message = AsyncMock(return_value=N(author=self.bot.user))
                later = Mock(spec=discord.Member, id=2, bot=False, pending=False, guild=self.guild,
                             roles=roles, guild_permissions=discord.Permissions.none())
                self.guild.fetch_member.side_effect = [self.members[2], later]
                self.guild.fetch_channel.side_effect = [original, other]
                embed, _ = await self.open()
                self.assertNotIn('成局', embed.fields[0].value)
                self.assertEqual(len(embed.fields), 2 if roles else 1)
                if roles:
                    self.assertIn('成局', embed.fields[1].value)

    async def test_owner_registered_pending_cancelled_full_and_expired(self):
        key = self.plan(party=3)
        self.book.act(key, 3, 'join')
        for uid in (100, 3):
            self.assertFalse((await self.open(actor=uid))[0].fields)
        self.book.state['plans'][key]['unconfirmed'] = [3]
        self.assertFalse((await self.open(actor=3))[0].fields)
        self.assertNotIn('成局', (await self.open())[0].fields[0].value)
        self.book.act(key, 100, 'cancel')
        full = self.plan(capacity=5)
        self.book.act(full, 4, 'join')
        self.assertFalse((await self.open())[0].fields)
        self.plan()
        self.now = 10102
        self.assertFalse((await self.open())[0].fields)

    async def test_final_state_after_lookup_and_no_capacity_inference(self):
        key = self.plan(capacity=None)

        async def change(_):
            self.book.act(key, 3, 'join')
            return N(author=self.bot.user)

        self.channel.fetch_message.side_effect = change
        self.assertNotIn('成局', (await self.open())[0].fields[0].value)
        self.channel.fetch_message.side_effect = None
        self.book.act(key, 3, 'leave')
        line = (await self.open())[0].fields[0].value
        self.assertIn('5 人成局', line)
        self.assertNotIn('上限', line)
        self.assertIn('招募人數不限', line)

    async def test_ten_long_rows_order_links_and_badges(self):
        for _ in range(10):
            self.plan(mode='** @everyone' * 100)
        with patch.dict(PLAY_STYLES, beginner='新手友善' * 50):
            embed, _ = await self.open()
        self.assertEqual(len(embed.fields), 10)
        self.assertLessEqual(len(embed), 6000)
        for n, field in enumerate(embed.fields):
            self.assertLessEqual(len(field.value), 440)
            self.assertIn('5 人成局', field.value)
            self.assertIn('可不開麥', field.value)
            self.assertTrue(field.value.endswith(f'/30/{901+n})'))
