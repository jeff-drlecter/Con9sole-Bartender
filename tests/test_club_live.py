"""Exercise the club's private entry with synthetic cards, roles, voice states and consent."""
import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as N
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from core.private_source import Source
from features import club_live, tonight_matching
from features.squad_plans import HK, PlanBook, tonight_end
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


class ClubLive(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(tonight_matching, 'STATS_DB', path / 'stats.db'))
        self.now = datetime(2026, 12, 10, 22, tzinfo=HK).timestamp()
        self.enterContext(patch('features.tonight_matching.time.time', side_effect=lambda: self.now))
        self.book = PlanBook(path / 'plans.json', clock=lambda: self.now)
        self.guild = N(id=config.GUILD_ID)
        self.people = {uid: member(uid, guild=self.guild) for uid in (10, 11)}
        for uid, user in self.people.items():
            user.pending = False
            user.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)]
            user.display_name = f'Private Name {uid}'
        self.i = interaction(self.people[10], guild=self.guild)
        self.i.guild_id = self.guild.id = config.GUILD_ID
        self.i.type = discord.InteractionType.component
        self.i.message.flags = discord.MessageFlags(ephemeral=True)
        attach(self.i, self.people)
        self.channels = {}
        self.sessions = {}
        self.cards = N(state={'sessions': self.sessions})
        self.bot = N(get_cog={'SquadCards': self.cards}.get, get_channel=self.channels.get,
                     user=N(id=500), is_ready=lambda: True)
        self.cog = N(bot=self.bot, book=self.book)
        self.text(100, self.i.channel)
        self.guild.fetch_channel.side_effect = self.channels.__getitem__
        self.source = Source(10, self.guild.id, 100)

    def text(self, channel_id, channel=None):
        if channel_id not in self.channels:
            channel = channel or MagicMock(spec=discord.TextChannel)
            channel.guild, channel.id = self.guild, channel_id
            channel.permissions_for.return_value = discord.Permissions.all()
            channel.fetch_message = AsyncMock(return_value=N(author=self.bot.user))
            self.channels[channel_id] = channel
        return self.channels[channel_id]

    def plan(self, game, dest=101, *, offset=600, beginner=False, owner=None):
        self.text(dest)
        p = self.book.create(guild=self.guild.id, channel=dest, owner=owner or (1000+len(self.book.all())),
                             game=game, mode='PC', start=self.now+offset, party=1, capacity=3,
                             play_style='beginner' if beginner else None, owner_label='Hidden Owner')
        self.book.publish(p['id'], 900+len(self.book.all()))
        return self.book.state['plans'][p['id']]

    def voice(self, vid=200, **kwargs):
        self.text(102)
        voice = MagicMock(spec=discord.VoiceChannel)
        voice.id, voice.guild, voice.user_limit = vid, self.guild, 6
        voice.members = [self.people[11]]
        voice.permissions_for.return_value = discord.Permissions.all()
        voice.name, voice.category = 'Private Room Name', N(name='Apex Legends')
        self.channels[vid] = voice
        session = dict(id=f's{vid}', message=vid+500, destination=102, mode='PC',
                       participants={'11': 'Private Name 11'})
        session.update(kwargs)
        self.sessions[str(vid)] = session
        return voice

    def result(self):
        result = self.i.edit_original_response.await_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.i.followup.send.assert_not_awaited()
        return result

    def body(self):
        body = str(self.result()['embed'].to_dict())
        for forbidden in ('Private Name', 'Private Room Name', 'Hidden Owner', '@everyone', '<@123456789012345678>'):
            self.assertNotIn(forbidden, body)
        return body

    async def open(self, **kwargs):
        self.i.response.is_done.return_value = False
        await club_live.open_live(self.cog, self.i, **kwargs)

    async def click(self, label):
        self.i.response.is_done.return_value = False
        button = next(b for b in self.result()['view'].children if b.label == label)
        await button.callback(self.i)

    def welcome_context(self):
        self.enterContext(patch.object(config, 'WELCOME_CHANNEL_ID', 100))
        self.i.client = self.bot
        self.i.app_permissions = discord.Permissions.all()
        self.bot.get_cog = {'SquadCards': self.cards, 'SquadPlans': self.cog}.get
        self.cog.lock = asyncio.Lock()
        self.people[500] = N(id=500, bot=True, pending=False)
        self.guild.fetch_member = AsyncMock(side_effect=self.people.__getitem__)

    async def welcome_click(self):
        from cogs.member_entry import MemberEntryView
        self.welcome_context()
        self.enterContext(patch.object(config, 'FC_WELCOME_PILOT_START', 0))
        self.i.message.flags = discord.MessageFlags(ephemeral=False)
        self.i.message.author, self.i.message.webhook_id = self.bot.user, None
        panel = MemberEntryView(welcome=True)
        self.assertEqual(len(panel.children), 8)
        button = next(b for b in panel.children if b.custom_id == 'entry:fc-tonight:v1')
        self.assertEqual(button.label, '今晚玩什麼？')
        await button.callback(self.i)
        self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.i.message.flags = discord.MessageFlags(ephemeral=True)
        return button

    async def verified_guide(self):
        from features.welcome_verification import VerifiedSteps
        self.welcome_context()
        self.game_route()
        self.i.channel.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        self.assertFalse(self.i.user.guild_permissions.administrator)
        steps = VerifiedSteps(self.i.user.id, False, newcomer=True)
        self.assertTrue(await steps.interaction_check(self.i))
        await steps.first_game.callback(self.i)
        self.assertIn('先查看現有招募', self.body())
        self.assertIn('歡迎卡「我是人類」', self.body())
        self.assertFalse(self.result()['view'].welcome)
        self.assertIn('今晚有空', [b.label for b in self.result()['view'].children])
        return self.text(112)

    def assert_private_only(self):
        self.assertFalse(self.book.interests())
        self.assertFalse(tonight_matching.STATS_DB.exists())
        for ch in self.channels.values():
            ch.send.assert_not_awaited()
        self.i.user.send.assert_not_awaited()
        self.i.message.edit.assert_not_awaited()
        self.i.response.edit_message.assert_not_awaited()
        self.assertTrue(all(c.kwargs['ephemeral'] for c in self.i.response.defer.await_args_list))

    async def test_verified_guide_finds_existing_non_beginner_card_without_signup(self):
        plan = self.plan('Apex Legends', 112)
        before = self.book.path.read_bytes()
        ch = await self.verified_guide()
        self.assertNotIn('/112/', self.body())
        await self.click('先揪人，時間再夾')
        picker = self.result()['view']
        self.assertEqual([o.label for o in picker.pick.options], ['Apex Legends'])
        picker.pick._values = ['112']
        await picker.pick.callback(self.i)
        ch.fetch_message.assert_awaited_with(plan['message'])
        self.assertIn(f"https://discord.com/channels/{self.guild.id}/112/{plan['message']}", self.body())
        self.assertIsNone(self.result()['view'])
        self.assertEqual(before, self.book.path.read_bytes())
        self.assert_private_only()

    async def test_verified_guide_expiry_refreshes_only_then_empty_game_previews_privately(self):
        await self.verified_guide()
        await self.click('全部遊戲')
        self.now += 180
        await self.click('先揪人，時間再夾')
        self.assertIn('已過期', self.result()['content'])
        self.assertIn('先查看現有招募', self.body())
        await self.click('先揪人，時間再夾')
        picker = self.result()['view']
        self.now += 180
        picker.pick._values = ['112']
        await picker.pick.callback(self.i)
        self.assertIn('重新選擇', self.result()['content'])
        self.assertIn('首局指南', self.result()['content'])
        self.assertIn('歡迎卡「我是人類」', self.result()['content'])
        fresh = self.result()['view']
        self.assertIsNot(fresh, picker)
        fresh.pick._values = ['112']
        self.i.message.id = 9901
        self.i.edit_original_response.return_value = N(id=9901)
        await fresh.pick.callback(self.i)
        self.assertIn('私人預覽', self.result()['content'])
        self.assertIn('<#112>', self.result()['content'])
        self.assertIsNotNone(self.result()['view'].confirm)
        self.assertFalse(self.book.all())
        self.assert_private_only()

    async def test_verified_guide_filters_unavailable_destinations(self):
        ch = await self.verified_guide()
        board = self.result()['view']
        for perms, test_id in [(discord.Permissions.none(), 0),
                               (discord.Permissions(view_channel=True, read_message_history=True), 0),
                               (discord.Permissions.all(), 112)]:
            ch.permissions_for.return_value = perms
            with patch.object(config, 'SQUAD_TEST_CHANNEL_ID', test_id):
                await board.gather.callback(self.i)
            self.assertIsNone(self.result()['view'])
            self.assertIn('<id:customize>', self.result()['content'])
            self.assertNotIn('Apex', self.result()['content'])
        self.assert_private_only()

    async def test_verified_guide_drops_stale_destination_during_final_source_check(self):
        target = await self.verified_guide()
        board = self.result()['view']
        for update in ('view_channel', 'read_message_history', 'send_messages', 'missing', 'foreign', 'other_id'):
            current = MagicMock(spec=discord.TextChannel)
            current.id = 113 if update == 'other_id' else target.id
            current.guild = N(id=999) if update == 'foreign' else self.guild
            current.name, current.category_id, current.category = target.name, target.category_id, target.category
            current.permissions_for.return_value = discord.Permissions.all()
            if update not in ('missing', 'foreign', 'other_id'):
                setattr(current.permissions_for.return_value, update, False)
            seen = []

            async def fetch(cid):
                seen.append(cid)
                if cid == 100 and 112 in seen:
                    self.channels[112] = None if update == 'missing' else current
                return self.channels[cid]

            self.guild.fetch_channel.side_effect = fetch
            await board.gather.callback(self.i)
            self.assertEqual(seen, [100, 112, 100])
            self.assertIsNone(self.result()['view'], update)
            self.assertNotIn('Apex', self.result()['content'])
            self.channels[112] = target
        self.assert_private_only()

    async def test_verified_guide_rejects_other_member_and_rechecks_before_showing_card(self):
        self.plan('Apex Legends', 112)
        ch = await self.verified_guide()
        await self.click('先揪人，時間再夾')
        picker = self.result()['view']
        picker.pick._values = ['112']
        self.i.edit_original_response.reset_mock()
        with patch.object(self.i, 'user', self.people[11]):
            await picker.pick.callback(self.i)
        self.i.edit_original_response.assert_not_awaited()
        self.assertTrue(self.i.response.send_message.await_args.kwargs['ephemeral'])
        for revoked in (self.i.channel, ch):
            with patch.object(revoked, 'permissions_for', return_value=discord.Permissions.none()):
                await picker.pick.callback(self.i)
            self.assertIsNone(self.result()['view'])
            self.assertIsNone(self.result()['embed'])
            self.assertNotIn('/112/', self.result()['content'])
        ch.fetch_message.assert_not_awaited()
        self.assert_private_only()

    async def test_expired_private_board_refreshes_only_and_keeps_filters(self):
        self.i.user.roles.append(N(id=55, managed=False, permissions=discord.Permissions.none(), name='語境偏好｜香港'))
        old = self.plan('Old', beginner=True)
        await self.open(beginner=True)
        await self.click('全部遊戲')
        view = self.result()['view']
        self.assertGreater(view.timeout, 180)
        self.assertIn('Old', self.body())
        self.assertIn('我的俱樂部 → 即時看板', self.body())
        old['status'] = 'ended'
        self.now += 180
        self.plan('New', beginner=True)
        self.plan('Other')
        before = self.book.path.read_bytes()
        with patch.object(club_live, 'open_matching', new_callable=AsyncMock) as matching:
            await self.click('今晚有空')
            matching.assert_not_awaited()
        self.i.response.defer.assert_awaited_with(ephemeral=True, thinking=False)
        self.assertIn('再揀一次', self.result()['content'])
        self.assertIn('New', self.body())
        self.assertNotIn('Old', self.body())
        self.assertNotIn('Other', self.body())
        current = self.result()['view']
        self.assertIsNot(current, view)
        self.assertTrue(current.beginner and current.all_games)
        await self.click('全部風格')
        self.assertIsNone(self.result()['content'])
        self.assertIn('Other', self.body())
        self.assertEqual(before, self.book.path.read_bytes())
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_expired_welcome_board_checks_source_before_refresh_and_revocation(self):
        self.plan('Private')
        await self.welcome_click()
        self.assertIn('今晚玩什麼？', self.body())
        view = self.result()['view']
        self.now += 181
        self.guild.fetch_member.reset_mock()
        for attr, replacement in [('user', self.people[11]), ('channel_id', 101), ('guild_id', 1),
                                  ('message', N(flags=discord.MessageFlags(ephemeral=False)))]:
            with patch.object(self.i, attr, replacement):
                self.assertFalse(await view.interaction_check(self.i))
                self.assertTrue(self.i.response.send_message.await_args.kwargs['ephemeral'])
        self.guild.fetch_member.assert_not_awaited()
        self.i.edit_original_response.assert_awaited_once()
        self.i.user.pending = True
        self.assertFalse(await view.interaction_check(self.i))
        self.assertIsNone(self.result()['embed'])
        self.assertIsNone(self.result()['view'])
        self.assertEqual(self.result()['attachments'], [])
        self.assertIn('我是人類', self.result()['content'])
        self.i.message.edit.assert_not_awaited()
        self.i.response.edit_message.assert_not_awaited()

    async def test_expired_picker_rechecks_choices_and_never_replays_selection(self):
        self.game_route()
        self.i.user.roles.append(N(id=55, managed=False, permissions=discord.Permissions.none(), name='語境偏好｜台灣'))
        await self.welcome_click()
        await self.click('先揪人，時間再夾')
        picker = self.result()['view']
        self.assertGreater(picker.timeout, 180)
        self.assertIn('3 分鐘', self.result()['content'])
        self.assertIn('今晚玩什麼？', self.result()['content'])
        picker.pick._values = ['112']
        self.now += 180
        with patch('features.club_gather.preview', new_callable=AsyncMock) as preview:
            with patch.object(self.i, 'user', self.people[11]):
                await picker.pick.callback(self.i)
            self.assertEqual(self.i.edit_original_response.await_count, 2)
            await picker.pick.callback(self.i)
            self.i.response.defer.assert_awaited_with(ephemeral=True, thinking=False)
            self.assertIn('重新選擇', self.result()['content'])
            self.assertIn('揪團', self.result()['content'])
            fresh = self.result()['view']
            self.assertIsNot(fresh, picker)
            self.assertEqual(fresh.choices, {112: 'Apex Legends'})
            fresh.pick._values = ['112']
            self.text(112).permissions_for.return_value.send_messages = False
            self.now += 181
            await fresh.pick.callback(self.i)
            preview.assert_not_awaited()
        self.assertIsNone(self.result()['view'])
        self.assertIn('<id:customize>', self.result()['content'])
        self.text(112).send.assert_not_awaited()
        self.i.message.edit.assert_not_awaited()
        self.assertFalse(self.book.interests())
        self.assertFalse(self.book.all())

    async def test_four_am_forces_refresh_before_first_action_even_before_three_minutes(self):
        self.game_route()
        self.now = tonight_end(self.now) - 10
        await self.welcome_click()
        board = self.result()['view']
        await self.click('先揪人，時間再夾')
        picker = self.result()['view']
        self.now += 10
        picker.pick._values = ['112']
        await picker.pick.callback(self.i)
        self.assertIn('重新選擇', self.result()['content'])
        self.assertFalse(await board.interaction_check(self.i))
        self.assertIn('已過期', self.result()['content'])
        self.assertTrue(self.result()['view'].welcome)
        self.i.message.edit.assert_not_awaited()
        self.assertFalse(self.book.interests())

    async def test_welcome_to_game_comparison_is_a_separate_private_response(self):
        self.enterContext(patch.object(config, 'GAME_DISCOVERY_ENABLED', True))
        before = self.book.all()
        self.guild.roles = [N(id=1464936601825316878, name='Monster Hunter', managed=False)]
        user = self.people[10]
        user.activities = [discord.Game(name='Monster Hunter Wilds')]
        user.status = discord.Status.online
        self.guild.query_members = AsyncMock(return_value=[user])
        self.bot.intents = discord.Intents.all()
        await self.welcome_click()
        await self.click('重新整理')
        self.guild.query_members.assert_not_called()
        view = self.result()['view']
        await self.click('比對目前遊戲')
        self.i.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
        self.assertIn('Monster Hunter', self.result()['content'])
        self.assertIn('<id:customize>', self.result()['content'])
        self.assertFalse(view.is_finished())
        self.i.message.edit.assert_not_awaited()
        self.i.response.edit_message.assert_not_awaited()
        self.assertEqual(self.book.all(), before)

    async def test_legacy_welcome_after_cutoff_real_art_and_private_refresh(self):
        self.game_route()
        self.plan('Apex Legends', 112)
        before = self.book.path.read_bytes()
        button = await self.welcome_click()
        self.assertIn('Apex Legends', self.body())
        self.assertEqual(self.result()['attachments'][0].filename, 'con9sole-harbour.jpg')
        await self.click('重新整理')
        self.i.response.defer.assert_awaited_with(ephemeral=True, thinking=False)
        self.assertEqual(self.book.path.read_bytes(), before)
        self.i.message.edit.assert_not_awaited()
        self.i.response.edit_message.assert_not_awaited()
        self.i.message.flags = discord.MessageFlags(ephemeral=False)
        self.i.message.author = self.i.user
        self.i.edit_original_response.reset_mock()
        await button.callback(self.i)
        self.i.edit_original_response.assert_not_awaited()
        self.assertTrue(self.i.response.send_message.await_args.kwargs['ephemeral'])

    async def test_real_section_and_role_can_have_different_labels(self):
        role = self.game_route()
        role.id, role.name = 1460889317604986880, 'EA FC'
        channel = self.text(112)
        channel.category.name = '⚽｜EA SPORTS FC'
        channel.name, channel.id = 'fc-吹水組隊💬', 1564314780989268048
        self.cards.state['settings']['routes']['333'] = channel.id
        from features.club_live_preferences import priorities
        self.assertEqual(priorities(self.cog, self.i.user, self.i.channel).selected, {channel.id})
        role.permissions = discord.Permissions(read_message_history=True)
        self.cards.state['settings']['routes'].clear()
        self.assertEqual(priorities(self.cog, self.i.user, self.i.channel).selected, {channel.id})
        role.permissions.manage_roles = True
        self.assertFalse(priorities(self.cog, self.i.user, self.i.channel).selected)
        role.permissions.manage_roles = False
        role.id = 500
        self.assertFalse(priorities(self.cog, self.i.user, self.i.channel).selected)

    async def test_unknown_channel_and_unrouted_game_never_become_picker_targets(self):
        self.game_route()
        self.guild.fetch_channels = AsyncMock(side_effect=discord.InvalidData("Unknown channel type 20"))
        self.guild.text_channels.append(self.text(115))
        self.guild.text_channels[-1].name = 'fc-吹水組隊'
        await self.welcome_click()
        async def incoming(cid):
            if cid == 112:
                raise discord.InvalidData("Channel type changed")
            self.assertEqual(cid, 100)
            return self.i.channel
        self.guild.fetch_channel.side_effect = incoming
        await self.click('先揪人，時間再夾')
        self.guild.fetch_channels.assert_not_awaited()
        self.assertIn("核對", self.result()['content'])
        self.assertIsNone(self.result().get('view'))
        self.assertFalse(self.book.interests())

    async def picker(self):
        self.game_route()
        ch = self.text(112)
        ch.send = AsyncMock(return_value=N(id=700))
        self.guild.fetch_channels = AsyncMock(side_effect=discord.InvalidData("Unknown channel type 20"))
        await self.welcome_click()
        await self.click('先揪人，時間再夾')
        self.guild.fetch_channels.assert_not_awaited()
        picker = self.result()['view']
        self.assertEqual([o.label for o in picker.pick.options], ['Apex Legends'])
        self.i.message.id = 9901
        self.i.edit_original_response.return_value = N(id=9901)
        picker.pick._values = ['112']
        await picker.pick.callback(self.i)
        ch.send.assert_not_awaited()
        self.assertFalse(self.book.interests())
        return ch, self.result()['view']

    async def test_welcome_sees_only_visible_approved_games_and_previews_tft(self):
        from features.squad_game_chat import GATHER_ROUTES
        from core.squad_modes import DOUBLE_UP, TFT
        self.game_route()
        self.guild.text_channels = []
        self.cards.state['settings']['routes'].clear()
        expected = []
        for cid, (parent, slug, game) in GATHER_ROUTES.items():
            ch = self.text(cid)
            ch.name, ch.category_id = 'latest-開黑', parent
            ch.type = discord.ChannelType.text
            ch.category = N(id=parent, name=game)
            self.guild.text_channels.append(ch)
            if game == 'GTA':
                ch.permissions_for.return_value = discord.Permissions.none()
            else:
                expected.append(game)
            if game == TFT:
                target = ch
        await self.welcome_click()
        await self.click('先揪人，時間再夾')
        picker = self.result()['view']
        self.assertCountEqual([o.label for o in picker.pick.options], expected)
        picker.pick._values = [str(target.id)]
        self.i.message.id = 9901
        self.i.edit_original_response.return_value = N(id=9901)
        await picker.pick.callback(self.i)
        preview = self.result()['view']
        preview.pick._values = [DOUBLE_UP]
        await preview.pick.callback(self.i)
        self.assertEqual(self.result()['view'].mode, DOUBLE_UP)
        self.assertIn(DOUBLE_UP, self.result()['content'])
        self.assertFalse(self.book.interests())
        self.assertFalse(self.book.all())
        target.send.assert_not_awaited()
        self.i.message.edit.assert_not_awaited()

    async def test_game_choice_requires_explicit_confirmation_and_rechecks_access(self):
        ch, preview = await self.picker()
        self.assertIn('<#112>', self.result()['content'])
        ch.permissions_for.return_value = discord.Permissions.none()
        await preview.confirm.callback(self.i)
        ch.send.assert_not_awaited()
        self.assertFalse(self.book.interests())

    async def test_welcome_intent_reuses_night_receipt_and_no_signup(self):
        ch, preview = await self.picker()
        await preview.confirm.callback(self.i)
        await preview.confirm.callback(self.i)
        ch.send.assert_awaited_once()
        self.assertTrue(ch.send.await_args.kwargs['silent'])
        self.assertEqual(ch.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(len(self.book.interests()), 1)
        self.assertFalse(self.book.all())
        self.assertFalse(tonight_matching.STATS_DB.exists())

    def test_four_compact_cards_with_alt_text(self):
        from features.card_art import banner_file
        from tests.image_checks import check_jpeg
        for key in ('arena', 'jade', 'lounge', 'harbour'):
            art = banner_file(discord.Embed(), key, discord.Permissions.all())
            self.assertTrue(art.description)
            self.assertLess(len(art.fp.getvalue()), 100_000)
            check_jpeg(self, art.fp.getvalue(), 1200, 300)
            self.assertIsNone(banner_file(discord.Embed(), key, discord.Permissions.none()))

    def game_route(self):
        role = N(id=212, name='Apex Legends', managed=False, permissions=discord.Permissions.none())
        self.i.user.roles.append(role)
        self.guild.default_role = N(id=self.guild.id, name='@everyone')
        self.guild.roles = [role, self.guild.default_role]
        self.guild.fetch_roles.return_value = self.guild.roles
        self.cards.state['settings'] = {'routes': {'333': 112}}
        channel = self.text(112)
        channel.name, channel.category_id = 'apex-吹水組隊', 333
        channel.category = N(id=333, name='Apex Legends',
                             overwrites_for=lambda target: discord.PermissionOverwrite(view_channel=target.id == role.id))
        self.guild.text_channels = [channel, self.i.channel]
        self.i.channel.category_id = 222
        return role

    async def test_role_and_current_section_before_caps_and_all_games_toggle(self):
        role = self.game_route()
        for n in range(6):
            self.plan('Early', 101, offset=60+n)
            self.voice(200+n, game='Early room')
        self.plan('Apex Legends', 112, offset=900)
        self.voice(210, game='Apex room', destination=112)
        local = self.text(113)
        local.category_id = self.i.channel.category_id
        self.guild.text_channels.append(local)
        self.plan('Same section', 113, offset=1200)
        self.voice(211, game='Local room', destination=113)
        before = self.book.path.read_bytes()
        await self.open()
        body = self.body()
        self.assertLess(body.index('Same section'), body.index('Apex Legends'))
        self.assertLess(body.index('Apex Legends'), body.index('Early'))
        self.assertLess(body.index('Local room'), body.index('Apex room'))
        self.assertIn('你選擇的遊戲', body)
        self.assertEqual(sum(self.text(cid).fetch_message.await_count for cid in (101, 102, 112, 113)),
                         club_live.PLAN_CHECKS + club_live.ROOM_CHECKS)
        await self.click('全部遊戲')
        self.assertNotIn('Apex', self.body())
        self.assertIn('所有可查看', self.body())
        await self.click('🌱 首局指南 (Beta)')
        self.assertIn('所有可查看', self.body())
        await self.click('全部風格')
        await self.click('返回推薦')
        self.assertIn('Apex Legends', self.body())
        self.i.user.roles.remove(role)
        await self.click('重新整理')
        self.assertNotIn('Apex', self.body())
        self.assertIn('<id:customize>', self.body())
        self.assertEqual(before, self.book.path.read_bytes())
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_no_name_guessing_generic_access_or_staff_preferences(self):
        role = self.game_route()
        for n in range(5):
            self.plan('Earlier', offset=60+n)
        self.plan('Picked', 112, offset=900)
        channel = self.text(112)
        for obj, field, value in (
            (role, 'managed', True), (role, 'permissions', discord.Permissions.all()),
            (role, 'id', config.MOD_ROLE_ID), (role, 'id', config.VERIFIED_ROLE_ID),
            (role, 'name', 'Apex'), (channel, 'name', 'apex'),
            (self.guild, 'roles', [role, N(name=role.name, id=300)]),
            (channel.category, 'overwrites_for', lambda _: discord.PermissionOverwrite(view_channel=True)),
            (channel.category, 'overwrites_for', lambda _: discord.PermissionOverwrite(view_channel=False)),
        ):
            with self.subTest(field=field, value=value), patch.object(obj, field, value):
                await self.open()
                self.assertNotIn('Picked', self.body())
                self.assertIn('<id:customize>', self.body())
        self.cards.state['settings']['routes'].clear()
        await self.open()
        self.assertNotIn('Picked', self.body())
        self.text(112).fetch_message.assert_not_awaited()

    async def test_selected_game_never_grants_access_and_uses_private_wording(self):
        self.game_route()
        self.plan('Hidden', 112)
        self.voice(210, game='Hidden room', destination=112)
        self.text(112).permissions_for.return_value = discord.Permissions.none()
        tw = N(id=51, managed=False, permissions=discord.Permissions.none(), name='語境偏好｜台灣')
        hk = N(id=52, managed=False, permissions=discord.Permissions.none(), name='語境偏好｜香港')
        self.i.user.roles.append(tw)
        await self.open()
        self.assertIn('你選取的遊戲', self.body())
        self.assertNotIn('Hidden', self.body())
        self.i.user.roles.append(hk)
        await self.click('重新整理')
        self.assertIn('你選擇的遊戲', self.body())
        self.i.user.roles.remove(tw)
        await self.click('重新整理')
        self.assertIn('你揀嘅遊戲', self.body())
        self.assertNotIn('Hidden', self.body())
        self.text(112).fetch_message.assert_not_awaited()

    async def test_private_harbour_banner_and_fallback_cleanup(self):
        from features import card_art
        self.i.app_permissions = discord.Permissions.all()
        with patch.dict(card_art.BANNER_DESCRIPTIONS, harbour='海港'), patch.object(
                card_art, '_banner_bytes', return_value=b'fixture') as load:
            await self.open()
            load.assert_called_once_with('harbour')
            self.assertIn('attachment://con9sole-harbour.jpg', self.body())
            self.assertEqual(self.result()['attachments'][0].description, '海港')
            self.i.app_permissions.attach_files = False
            await self.click('重新整理')
            self.assertNotIn('attachment://', self.body())
            self.assertEqual(self.result()['attachments'], [])
            self.i.user.pending = True
            await self.click('重新整理')
            self.assertEqual(self.result()['attachments'], [])
            self.assertIsNone(self.result()['view'])

    async def test_public_welcome_creates_private_board_only_and_rechecks(self):
        self.i.message.flags = discord.MessageFlags(ephemeral=False)
        self.plan('Visible')
        async def fetch(uid):
            self.assertTrue(self.i.response.is_done())
            return self.people[uid]
        self.guild.fetch_member.side_effect = fetch
        with patch.object(config, 'WELCOME_CHANNEL_ID', 100):
            await self.open(welcome=True)
            self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            self.assertIn('Visible', self.body())
            self.assertIn('意向卡', self.body())
            self.assertNotIn('同遊戲配對', self.body())
            labels = {b.label for b in self.result()['view'].children}
            self.assertFalse({'同遊戲配對／撤回', '返回俱樂部'} & labels)
            self.assertIn('先揪人，時間再夾', labels)
            for label in labels:
                await self.click(label)
            self.i.edit_original_response.assert_awaited_once()
            self.i.message.flags = discord.MessageFlags(ephemeral=True)
            await self.click('全部遊戲')
            self.assertIn('Visible', self.body())
            self.assertNotIn('同遊戲配對', self.body())
            gather = AsyncMock()
            with patch.dict('sys.modules', {'features.welcome_board': N(gather=gather)}):
                await self.click('先揪人，時間再夾')
                gather.assert_awaited_once_with(self.cog, self.i, self.source, verified_guide=False)
            self.i.user.pending = True
            await self.click('重新整理')
            self.assertIn('我是人類', self.result()['content'])
            self.assertIsNone(self.result()['embed'])
            self.i.response.edit_message.assert_not_awaited()
            self.i.message.edit.assert_not_awaited()
            self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_public_welcome_rejects_wrong_channel_unverified_and_late_loss(self):
        self.i.message.flags = discord.MessageFlags(ephemeral=False)
        await self.open(welcome=True)
        self.i.response.defer.assert_not_awaited()
        self.i.edit_original_response.assert_not_awaited()
        self.plan('Hidden')
        with patch.object(config, 'WELCOME_CHANNEL_ID', 100):
            with patch.object(self.i.user, 'roles', []):
                await self.open(welcome=True)
                self.assertIn('我是人類', self.result()['content'])
                self.text(101).fetch_message.assert_not_awaited()
            async def revoke(mid):
                self.i.user.pending = True
                return N(author=self.bot.user)
            self.text(101).fetch_message.side_effect = revoke
            await self.open(welcome=True)
            self.assertIsNone(self.result()['embed'])
            self.assertIsNone(self.result()['view'])
            self.i.response.edit_message.assert_not_awaited()

    async def test_private_priority_and_first_game_no_writes(self):
        for day in (2, 1):
            self.now -= day * 86400
            self.plan('History', 103, owner=10)
            self.now += day * 86400
        self.plan('Elsewhere', offset=60)
        self.plan('First', 104, beginner=True)
        self.plan('Frequent', 103, offset=800)
        self.plan('Here', 100, offset=900)
        self.plan('Mine', owner=10)
        self.plan('Full')['party'] = 3
        self.plan('Late', offset=tonight_end(self.now)-self.now)
        self.plan('Joined')['members'] = [10]
        self.plan('Ended')['status'] = 'ended'
        self.voice()
        before = self.book.path.read_bytes()
        await self.open()
        self.i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        body = self.body()
        self.assertLess(body.index('Here'), body.index('Frequent'))
        self.assertLess(body.index('Frequent'), body.index('First'))
        self.assertIn('尚有 2 個名額', body)
        self.assertIn('Apex Legends', body)
        self.assertIn(f'https://discord.com/channels/{self.guild.id}/102/700', body)
        self.assertIn('請先向房主確認', body)
        for label in ('Elsewhere', 'History', 'Late', 'Joined', 'Mine', 'Full', 'Ended'):
            self.assertNotIn(label, body)
        await self.click('🌱 首局指南 (Beta)')
        body = self.body()
        self.assertIn('只報名', body)
        self.assertIn('First', body)
        self.assertNotIn('Here', body)
        self.assertNotIn('Apex Legends', body)
        await self.click('重新整理')
        self.assertIn('首局指南 (Beta)', self.body())
        await self.click('更多今晚約局')
        self.assertTrue(self.result()['view'].beginner and self.result()['view'].tonight)
        self.assertEqual(before, self.book.path.read_bytes())
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_binding_public_foreign_and_revoked_access(self):
        self.plan('Hidden')
        await self.open()
        for attr, replacement in [('user', self.people[11]), ('channel_id', 101), ('guild_id', 1),
                                  ('message', N(flags=discord.MessageFlags(ephemeral=False)))]:
            with patch.object(self.i, attr, replacement):
                for label in ('更多今晚約局', '同遊戲配對／撤回', '返回俱樂部', '重新整理', '🌱 首局指南 (Beta)'):
                    await self.click(label)
                    self.assertTrue(self.i.response.send_message.await_args.kwargs['ephemeral'])
        self.i.edit_original_response.assert_awaited_once()
        self.i.user.roles = []
        await self.click('重新整理')
        self.assertIsNone(self.result()['view'])
        self.assertIsNone(self.result()['embed'])
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_changed_plan_permission_author_replacement_and_departure(self):
        plan = self.plan('Changed')
        voice = self.voice()
        await self.open()
        self.assertIn('Changed', self.body())
        self.assertIn('Apex Legends', self.body())
        self.text(101).permissions_for.return_value.send_messages = False
        voice.permissions_for.return_value.connect = False
        await self.click('重新整理')
        self.assertNotIn('Changed', self.body())
        self.assertNotIn('Apex Legends', self.body())
        self.text(101).permissions_for.return_value.send_messages = True
        voice.permissions_for.return_value.connect = True
        self.text(102).fetch_message.return_value = N(author=N(id=9999))
        self.text(101).fetch_message.return_value = N(author=N(id=9999))
        await self.click('重新整理')
        self.assertNotIn('Changed', self.body())
        self.assertNotIn('Apex Legends', self.body())
        self.text(102).fetch_message.return_value = N(author=self.bot.user)
        async def replace_card(mid):
            plan['message'] += 1
            voice.members.clear()
            return N(author=self.bot.user)
        self.text(101).fetch_message.side_effect = replace_card
        await self.click('重新整理')
        self.assertNotIn('Changed', self.body())
        self.assertNotIn('Apex Legends', self.body())

    async def test_opt_in_preferences_follow_the_authorized_plan_and_linked_room(self):
        scheduled = self.plan('EA SPORTS FC')
        scheduled.update(team_context=dict(voice='mandarin', detail='CAM'))
        linked = self.plan('Monster Hunter', dest=103)
        linked.update(voice=201, status='live', session='s201', team_context=dict(tags=['mic'], detail='HR 40'))
        room = self.voice(201, plan_id=linked['id'], destination=linked['channel'], message=linked['message'])
        await self.open()
        self.assertIn('國語（普通話） · 招募位置：CAM', self.body())
        self.assertIn('可不開麥 · 任務進度：HR 40', self.body())
        self.text(101).permissions_for.return_value.send_messages = False
        room.permissions_for.return_value.connect = False
        await self.click('重新整理')
        self.assertNotIn('CAM', self.body())
        self.assertNotIn('HR 40', self.body())

    async def test_linked_room_and_restricted_sessions(self):
        p = self.plan('Linked', beginner=True)
        p.update(voice=201, status='live', session='s201')
        self.voice(201, plan_id=p['id'], destination=p['channel'], message=p['message'])
        for n, flags in enumerate([{'ended': 123}, {'missing_card': True}, {'dirty': True},
                                    {'voice_invite': {'state': 'active'}}, {'share_waiting': True}, {'test': True}]):
            self.voice(210+n, game='Excluded', **flags)
        self.voice(221, game='Excluded').members = [N(bot=True)]
        await self.open()
        self.assertIn('Linked', self.body())
        self.assertIn('約局尚有 2 個名額', self.body())
        self.assertIn('新手友善', self.body())
        self.assertNotIn('Excluded', self.body())
        self.text(102).fetch_message.assert_not_awaited()
        await self.open(beginner=True)
        self.assertIn('Linked', self.body())
        self.book.state['plans'][p['id']]['status'] = 'ended'
        await self.click('重新整理')
        self.assertNotIn('Linked', self.body())

    async def test_live_availability_before_cap_and_voice_capacity_is_not_game_capacity(self):
        self.enterContext(patch.object(config, 'FC_WELCOME_PILOT_CHANNEL_ID', 102))
        self.enterContext(patch('features.welcome_fc_pilot.pilot_active', return_value=True))
        self.voice(200, game='Full voice').user_limit = 1
        self.voice(201, game='Full team', missing=0)
        self.voice(202, game='Closed', fc_drop_in=False)
        self.voice(203, game='Ask', missing=1, fc_drop_in=True)
        room = self.voice(204, game='EA SPORTS FC', mode='Clubs Rush', fc_drop_in=True,
                          missing=2, play_style='beginner')
        room.category = N(name='EA SPORTS FC')
        await self.open()
        self.assert_room_numbers([1, 2, None])
        body = self.body()
        self.assertLess(body.index('可中途加入'), body.index('請先向房主確認'))
        self.assertLess(body.index('請先向房主確認'), body.index('暫不接受中途加入'))
        self.assertNotIn('Full', body)
        self.assertIn('Clubs Rush', body)
        self.assertIn('新手友善', body)
        self.assertIn('語音房內 1 位玩家（上限 6 人） · 招募尚缺 2 人', body)
        self.assertNotIn('尚缺 5 人', body)
        self.assertEqual(self.text(102).fetch_message.await_count, club_live.ROOM_CHECKS)
        self.text(102).send.assert_not_awaited()
        self.assertFalse(self.book.all())
        self.assertFalse(tonight_matching.STATS_DB.exists())

    def assert_room_numbers(self, expected, label='核對房況'):
        result = self.result()
        rooms = [f for f in result['embed'].fields if f.name.startswith('🎧')]
        self.assertEqual(len(rooms), len(expected))
        for field, number in zip(rooms, expected):
            prefix = f'{number} · ' if number else ''
            self.assertTrue(field.name.startswith(f'🎧 {prefix}語音房進行中 · '), field.name)
        buttons = [b for b in result['view'].children if b.row == 2]
        self.assertEqual([b.label for b in buttons], [f'{label} · {n}' for n in expected if n])
        return rooms, buttons

    async def test_room_numbers_follow_visible_order_and_expiry(self):
        await self.open()
        self.assert_room_numbers([])
        first = self.voice(200, game='Apex Legends', mode='Ranked')
        await self.click('重新整理')
        self.assert_room_numbers([1])
        self.voice(201, game='Apex Legends', mode='Casual')
        await self.click('全部遊戲')
        fields, buttons = self.assert_room_numbers([1, 2])
        self.assertIn('Casual', fields[1].value)
        await buttons[1].callback(self.i)
        reply = self.i.followup.send.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.assertIn('/102/701)', reply.args[0])
        self.assertNotIn('/102/700)', reply.args[0])
        self.assertNotIn('加入語音', reply.args[0])
        self.i.followup.send.reset_mock()
        first.user_limit = 1
        self.voice(202, game='Apex Legends', fc_drop_in=False)
        self.now += 180
        await buttons[0].callback(self.i)
        fields, _ = self.assert_room_numbers([1, None, None])
        self.assertIn('已過期', self.result()['content'])
        self.assertIn('Casual', fields[0].value)
        self.assertIn('暫不接受', fields[1].name)
        self.assertIn('已滿', fields[2].name)

    async def test_missing_middle_binding_keeps_original_room_and_card_numbers(self):
        from features import club_room_check

        self.plan('Upcoming')
        for vid in (200, 201, 202):
            self.voice(vid, game='Apex Legends')
        add = club_room_check.add_checks

        def missing_middle(view, i, rooms):
            items = [dict(room) for room in rooms]
            items[1].pop('source')
            return add(view, i, items)

        with patch.object(club_room_check, 'add_checks', missing_middle):
            for language, label in [('香港', '睇房況'), ('台灣', '核對房況')]:
                self.i.user.roles[1:] = [N(id=55, managed=False, permissions=discord.Permissions.none(),
                                            name='語境偏好｜' + language)]
                await self.open()
                self.assertIn('📅 今晚約局 · Upcoming', self.body())
                fields, buttons = self.assert_room_numbers([1, None, 3], label)
                self.assertIn('/102/702)', fields[2].value)
                await buttons[1].callback(self.i)
                reply = self.i.followup.send.await_args
                self.assertTrue(reply.kwargs['ephemeral'])
                self.assertIn('/102/702)', reply.args[0])
                self.assertNotIn('加入語音', reply.args[0])
                self.i.followup.send.reset_mock()

    async def test_shared_middle_room_has_no_number_and_recovery_restores_it(self):
        for vid in (200, 201, 202):
            self.voice(vid, game='Apex Legends', mode=f'Mode {vid}')
        # The fourth room shares the second card but is beyond the lookup cap.
        self.voice(203, game='Apex Legends', message=701)
        await self.open()
        fields, buttons = self.assert_room_numbers([1, 3])
        self.assertIn('Mode 202', fields[1].value)
        self.assertNotIn('/102/701', self.body())
        self.assertNotIn('Mode 201', self.body())
        self.assertEqual(self.body().count('暫時無法核對房況'), 1)
        await buttons[1].callback(self.i)
        self.assertIn('/102/702)', self.i.followup.send.await_args.args[0])
        self.i.followup.send.reset_mock()
        self.sessions['203']['ended'] = self.now
        await self.click('重新整理')
        fields, _ = self.assert_room_numbers([1, 2, 3])
        self.assertIn('Mode 201', fields[1].value)

    async def test_private_recheck_open_full_replaced_and_revoked(self):
        self.enterContext(patch.object(config, 'FC_WELCOME_PILOT_CHANNEL_ID', 102))
        self.enterContext(patch('features.welcome_fc_pilot.pilot_active', return_value=True))
        voice = self.voice(game='EA SPORTS FC', mode='Clubs Rush', fc_drop_in=True, missing=2)
        voice.category = N(name='EA SPORTS FC')
        await self.open()
        button = next(b for b in self.result()['view'].children if b.row == 2)
        for case in ['open', 'full', 'replaced', 'revoked', 'closed']:
            voice.user_limit = 1 if case == 'full' else 6
            self.sessions['200']['id'] = 'different' if case == 'replaced' else 's200'
            self.sessions['200']['fc_drop_in'] = case != 'closed'
            voice.permissions_for.return_value.connect = case != 'revoked'
            await button.callback(self.i)
            sent = self.i.followup.send.await_args
            self.assertEqual('/200)' in sent.args[0], case == 'open')
            self.assertTrue(sent.kwargs['ephemeral'])
            self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(self.i.edit_original_response.await_count, 1)
        self.assertFalse(self.book.all())

    def fc_room(self, vid, **kwargs):
        voice = self.voice(vid, game='EA SPORTS FC', fc_drop_in=True, missing=2, **kwargs)
        voice.category = N(name='EA SPORTS FC')
        return voice

    def room_buttons(self):
        return {b.label: b for b in self.result()['view'].children if b.row == 2}

    async def test_shared_card_hides_both_actions_and_keeps_third_room_position(self):
        self.enterContext(patch.object(config, 'FC_WELCOME_PILOT_CHANNEL_ID', 102))
        self.enterContext(patch('features.welcome_fc_pilot.pilot_active', return_value=True))
        self.fc_room(201, mode='Clubs Rush', message=700)
        self.fc_room(200, mode='Clubs 球會')
        self.fc_room(202, mode='Clubs Rush')
        await self.open()
        self.assertNotIn('/102/700', self.body())
        self.assertEqual(self.body().count('暫時無法核對房況'), 2)
        self.assert_room_numbers([3])
        self.assertEqual(list(self.room_buttons()), ['核對房況 · 3'])
        await self.room_buttons()['核對房況 · 3'].callback(self.i)
        self.assertIn('/202)', self.i.followup.send.await_args.args[0])
        self.assert_private_only()

    async def test_shared_card_outside_filter_and_lookup_cap_still_blocks_link(self):
        self.voice(200, play_style='beginner')
        self.voice(201, play_style='beginner')
        self.voice(202, play_style='beginner')
        self.voice(203, message=700, mode='Hidden')
        await self.open(beginner=True)
        self.assertNotIn('Hidden', self.body())
        self.assertNotIn('/102/700', self.body())
        self.assertEqual(list(self.room_buttons()), ['核對房況 · 2', '核對房況 · 3'])
        await self.open()
        self.assertNotIn('/102/700', self.body())
        self.sessions['203']['ended'] = self.now
        await self.click('重新整理')
        self.assertIn('/102/700', self.body())
        self.assertIn('核對房況 · 1', self.room_buttons())

    async def test_room_check_after_reorder_and_late_duplicate(self):
        self.enterContext(patch.object(config, 'FC_WELCOME_PILOT_CHANNEL_ID', 102))
        self.enterContext(patch('features.welcome_fc_pilot.pilot_active', return_value=True))
        self.fc_room(200, mode='Clubs Rush')
        self.fc_room(201, mode='Clubs 球會')
        await self.open()
        self.sessions['200'] = self.sessions.pop('200')
        await self.click('重新整理')
        buttons = self.room_buttons()
        self.sessions['201'] = self.sessions.pop('201')
        await buttons['核對房況 · 2'].callback(self.i)
        self.assertIn('/200)', self.i.followup.send.await_args.args[0])
        self.sessions['201']['message'] = 700
        for button in buttons.values():
            await button.callback(self.i)
            sent = self.i.followup.send.await_args
            self.assertNotIn('https://', sent.args[0])
            self.assertIn('重新整理', sent.args[0])
            self.assertTrue(sent.kwargs['ephemeral'])
        self.assert_private_only()

    async def test_shared_card_during_ask_recheck_suppresses_original_link(self):
        self.voice(200)
        self.voice(201)
        await self.open()
        button = self.room_buttons()['核對房況 · 2']
        async def duplicate(mid):
            self.sessions['200']['message'] = 701
            return N(author=self.bot.user)
        self.text(102).fetch_message.side_effect = duplicate
        await button.callback(self.i)
        reply = self.i.followup.send.await_args.args[0]
        self.assertIn('重新整理', reply)
        self.assertNotIn('https://', reply)

    async def test_hidden_first_room_does_not_disambiguate_shared_card(self):
        hidden = self.voice(200, mode='Hidden')
        hidden.permissions_for.return_value.connect = False
        self.voice(201, message=700)
        self.text(103)
        self.voice(202, destination=103, message=700)
        await self.open()
        self.assertNotIn('Hidden', self.body())
        self.assertNotIn('/102/700', self.body())
        self.assertIn('/103/700', self.body())
        self.assertEqual(list(self.room_buttons()), ['核對房況 · 2'])
        await self.room_buttons()['核對房況 · 2'].callback(self.i)
        reply = self.i.followup.send.await_args.args[0]
        self.assertIn('/103/700)', reply)
        self.assertNotIn('/202)', reply)

    async def test_ask_first_has_no_direct_join(self):
        self.voice()
        await self.open()
        button = next(b for b in self.result()['view'].children if b.row == 2)
        await button.callback(self.i)
        text = self.i.followup.send.await_args.args[0]
        self.assertIn('詢問房主',text)
        self.assertNotIn('/200)',text)

    async def test_room_full_and_team_full_are_separate_and_private(self):
        room = self.voice(200, game='Apex Legends')
        room.members.append(N(bot=True))
        room.user_limit = 2
        self.voice(201, game='GTA', missing=0)
        await self.open()
        self.assertIn('Apex Legends · 語音房已滿', self.body())
        self.assertIn('GTA · 招募已滿', self.body())
        self.assertIn('語音房內 1 位玩家', self.body())
        self.assertNotIn('可中途加入', self.body())
        self.text(102).permissions_for.return_value.read_message_history = False
        await self.click('重新整理')
        self.assertNotIn('GTA', self.body())
        self.assertNotIn('Apex Legends', self.body())

    async def test_room_current_auth_and_session_facts_change_while_other_cards_load(self):
        self.plan('Upcoming')
        room = self.voice(200, game='Hidden', missing=2)
        async def change(mid):
            self.sessions['200']['missing'] = 1
            return N(author=self.bot.user)
        self.text(101).fetch_message.side_effect = change
        await self.open()
        self.assertNotIn('Hidden', self.body())
        self.text(101).fetch_message.side_effect = None
        self.i.user.roles.append(N(id=55, managed=False, permissions=discord.Permissions.none(), name='語境偏好｜香港'))
        await self.click('重新整理')
        self.assertIn('請先問房主', self.body())
        self.assertIn('招募仲欠 1 人', self.body())
        self.i.user.roles[-1].name = '語境偏好｜台灣'
        await self.click('重新整理')
        self.assertIn('請先向房主確認', self.body())
        self.assertIn('招募尚缺 1 人', self.body())
        self.assertNotIn('仲欠', self.body())
        room.permissions_for.return_value.connect = False
        await self.click('重新整理')
        self.assertNotIn('Hidden', self.body())

    async def test_scoped_rooms_filter_before_cap_and_recheck_after_lookup(self):
        from features.club_live_preferences import ALL_GAMES
        for n in range(5):
            self.voice(200+n, game='GTA')
        self.text(112)
        self.voice(211, game='GTA', destination=112)
        room = self.voice(212, game='Apex Legends', destination=112, mode='積分聯賽')
        checked = await club_live.check_rooms(self.cog, self.i, self.cards, False, ALL_GAMES,
                                             channel_id=112, game='Apex Legends')
        self.text(102).fetch_message.assert_not_awaited()
        self.text(112).fetch_message.assert_awaited_once_with(712)
        member, _ = await club_live.plans.fresh_source(self.guild, self.i.user.id, 100)
        def current():
            return club_live.current_rooms(self.cog, self.cards, checked, False, member)
        row, = current()
        self.assertEqual((row['channel'], row['mode'], row['availability']), (112, '積分聯賽', 'ask'))
        self.assertNotIn('Private', str(row))
        replacement = MagicMock(spec=discord.TextChannel)
        replacement.guild = self.guild
        replacement.permissions_for.return_value = discord.Permissions.none()
        with patch.dict(self.channels, {112: replacement}):
            self.assertEqual(current(), [])
        room.user_limit = 1
        self.assertEqual(current(), [])
        self.bot.is_ready = lambda: False
        self.assertIsNone(current())

    async def test_bounded_checks_and_text(self):
        for n in range(12):
            self.plan('@everyone <@123456789012345678>' + 'a'*300)
            self.voice(200+n, mode='@everyone '+'b'*300)
        await self.open()
        self.assertEqual(self.text(101).fetch_message.await_count, club_live.PLAN_CHECKS)
        self.assertEqual(self.text(102).fetch_message.await_count, club_live.ROOM_CHECKS)
        self.assertEqual(len(self.result()['embed'].fields), 6)
        self.assertLess(len(self.result()['embed']), 6000)
        self.body()

    async def test_failed_checks_not_empty_and_04_boundary(self):
        self.plan('Later')
        self.voice()
        self.text(101).fetch_message.side_effect = OSError()
        await self.open()
        self.assertIn('暫時無法核對', self.body())
        self.assertIn('Apex Legends', self.body())
        self.assertNotIn('未找到合適推薦', self.body())
        async def advance(mid):
            self.now = tonight_end(self.now)
            return N(author=self.bot.user)
        self.text(101).fetch_message.side_effect = advance
        await self.click('重新整理')
        self.assertIsNone(self.result()['embed'])
        self.assertIsNone(self.result()['view'])
        self.assertIn('時段', self.result()['content'])

    async def test_empty_hk_language_match_opt_in_and_withdraw(self):
        self.i.user.roles.append(N(id=55, managed=False, permissions=discord.Permissions.none(), name='語境偏好｜香港'))
        until = tonight_end(self.now)
        peer = Source(11, self.guild.id, 100)
        tonight_matching.snapshot(peer, until, change=(0, 'Apex'))
        await self.open()
        self.assertIn('未搵到', self.body())
        await self.click('同遊戲配對／撤回')
        self.assertNotIn('Private Name', self.result()['content'])
        await self.click('選擇／更改遊戲')
        modal = self.i.response.send_modal.await_args.args[0]
        modal.game._value = 'Apex'
        self.i.response.is_done.return_value = False
        await modal.on_submit(self.i)
        self.assertFalse(tonight_matching.snapshot(self.source, until)['enabled'])
        await self.click('同意並登記')
        self.assertIn('Private Name 11', self.result()['content'])
        await self.click('撤回登記')
        self.assertNotIn('Private Name', self.result()['content'])
        self.assertFalse(tonight_matching.snapshot(peer, until)['peers'])
        self.assertFalse(self.book.all())

    async def test_lost_game_role_at_final_check_hides_plan(self):
        self.plan('LimitedGame')
        calls = []
        self.i.user.roles.append(N(id=1212, name='Game', managed=True))

        def permitted(person):
            return discord.Permissions.all() if any(r.id == 1212 for r in person.roles) else discord.Permissions.none()

        async def fetch_member(uid):
            if calls.count(101) >= 2:
                self.i.user.roles = [r for r in self.i.user.roles if r.id != 1212]
            return self.i.user

        self.guild.fetch_member.side_effect = fetch_member
        async def fetch(cid):
            calls.append(cid)
            return self.channels[cid]

        self.guild.fetch_channel.side_effect = fetch
        self.text(101).permissions_for.side_effect = permitted
        await self.open()
        self.assertGreaterEqual(calls.count(101), 2)
        self.assertFalse(any(r.id == 1212 for r in self.i.user.roles))
        self.assertNotIn('LimitedGame', self.body())
        self.assertNotIn('/101/901', self.body())

    async def test_room_replacement_and_source_revoked_after_card_checks(self):
        self.plan('Checked')
        self.voice()
        async def replace_room(mid):
            self.sessions['200']['message'] += 1
            return N(author=self.bot.user)
        self.text(101).fetch_message.side_effect = replace_room
        await self.open()
        self.assertIn('Checked', self.body())
        self.assertNotIn('Apex Legends', self.body())
        async def revoke_entry(mid):
            self.text(100).permissions_for.return_value.view_channel = False
            return N(author=self.bot.user)
        self.text(101).fetch_message.side_effect = revoke_entry
        await self.click('重新整理')
        self.assertIsNone(self.result()['embed'])
        self.assertIsNone(self.result()['view'])

    async def test_timeout_closes_private_board_without_retry_or_stale_results(self):
        self.voice()
        await self.open()
        self.assertIn('Apex Legends', self.body())
        async def pending(mid):
            await asyncio.Event().wait()
        self.text(102).fetch_message.side_effect = pending
        with patch.object(club_live, 'BOARD_TIMEOUT', 0):
            await self.click('重新整理')
        self.assertIsNone(self.result()['embed'])
        self.assertIsNone(self.result()['view'])
        self.assertIn('重新開啟', self.result()['content'])
        self.assertEqual(self.text(102).fetch_message.await_count, 2)

    async def test_host_tip_is_read_only_and_uses_current_same_mode_cards(self):
        mine = self.plan('Apex', 100, owner=10)
        mine['created_at'] = self.now - 900
        peer = self.plan('Apex', 100, offset=2400)
        await self.open()
        self.assertEqual(self.body().count('(Beta)'), 1)
        self.assertIn('📣 我的招募 · 救場建議 (Beta)', self.body())
        self.assertIn('至少 15 分鐘', self.body())
        self.assertIn('可先商量', self.body())
        self.assertIn('/100/901', self.body())
        self.assertNotIn(10, peer['members'])
        peer['start'] += 1
        self.book.state['plans'][mine['id']]['members'] = [11]
        await self.click('重新整理')
        self.assertIn('救場建議 (Beta)', self.body())
        self.assertIn('只差 1 人', self.body())
        self.assertNotIn('可先商量', self.body())
        await self.click('🌱 首局指南 (Beta)')
        self.assertNotIn('我的招募', self.body())
        self.assertNotIn('救場建議', self.body())
        self.assertEqual(self.body().count('(Beta)'), 1)
        self.assertEqual(self.result()['embed'].title, '🌱 首局指南 (Beta)')
        self.assertIn('先揪人', self.body())
        self.assertIn('今晚有空', [b.label for b in self.result()['view'].children])
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_stale_or_forged_host_card_does_not_offer_rescue(self):
        mine = self.plan('Apex', 100, owner=10)
        mine['capacity'] = 2
        self.text(100).fetch_message.return_value = N(author=N(id=999))
        await self.open()
        self.assertNotIn('我的招募', self.body())
        async def signup(mid):
            mine['members'] = [11]
            return N(author=self.bot.user)
        self.text(100).fetch_message.side_effect = signup
        await self.click('重新整理')
        self.assertNotIn('我的招募', self.body())

    async def test_no_route_shows_private_guidance_without_posting(self):
        self.cards.state['settings'] = {}
        self.people[500] = self.bot.user
        await self.open(beginner=True)
        await self.click('先揪人，時間再夾')
        self.assertIn('首局指南 (Beta)」', self.result()['content'])
        self.assertIn('<id:customize>', self.result()['content'])
        self.assertIsNone(self.result()['view'])
        self.assertEqual(self.book.interests(), [])

    def history(self):
        from features.community_outcomes import Outcomes
        self.stamp = self.now - 28 * 86400
        store = Outcomes(self.book.path.with_name('history.db'), clock=lambda: self.stamp)
        self.outcomes = N(store=store, excluded=set())
        self.bot.get_cog = {'SquadCards': self.cards, 'CommunityOutcomes': self.outcomes}.get
        self.text(145).name = '組隊'
        voice = self.voice(245)
        self.sessions.clear()
        return voice

    def observe(self, day, *, hour=23, game='GTA', people=(10,), key=None, test=False, guild=None):
        self.stamp = self.now - day * 86400 + (hour - 22) * 3600
        self.outcomes.store.observe(guild or self.guild.id, key or f'private-{day}', None,
            [self.people[uid] for uid in people], source=dict(origin='linked', channel=145,
            voice=245, game=game), test=test)

    async def test_private_game_and_hour_order_with_opt_out_and_expiry(self):
        self.history()
        self.game_route()
        self.plan('GTA', offset=420)
        self.plan('GTA', offset=3700)
        self.plan('Apex Legends', 112, offset=3900)
        self.plan('Monster Hunter', offset=360)
        for day in (1, 2):
            self.observe(day)
        before = self.book.path.read_bytes(), self.outcomes.store.path.read_bytes()
        await self.open()
        body = self.body()
        self.assertLess(body.index('Apex Legends'), body.index('GTA'))
        self.assertLess(body.index('/101/902'), body.index('/101/901'))
        self.assertNotIn('Monster Hunter', body)
        self.assertNotIn('private-', body)
        with patch.object(club_live.club_live_affinity, 'prepare', new_callable=AsyncMock) as prepare:
            await self.click('全部遊戲')
            prepare.assert_not_awaited()
        body = self.body()
        self.assertLess(body.index('Monster Hunter'), body.index('GTA'))
        self.assertLess(body.index('/101/901'), body.index('/101/902'))
        await self.click('返回推薦')
        self.assertNotIn('Monster Hunter', self.body())
        self.now += 180
        self.text(145).permissions_for.return_value.view_channel = False
        await self.click('更多今晚約局')
        self.assertIn('過期', self.result()['content'])
        self.assertIn('Monster Hunter', self.body())
        self.assertEqual(before, (self.book.path.read_bytes(), self.outcomes.store.path.read_bytes()))
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_sparse_duplicate_unknown_or_unavailable_history_uses_normal_order(self):
        self.history()
        self.plan('Monster Hunter', offset=60)
        self.plan('GTA', offset=3700)
        await self.open()
        self.assertLess(self.body().index('Monster Hunter'), self.body().index('GTA'))
        for key in ('a', 'b', 'a'):
            self.observe(1, key=key)
        self.observe(2, test=True)
        self.observe(3, people=(11,))
        self.observe(4, guild=1)
        self.observe(0, hour=21)
        self.observe(29)
        await self.click('重新整理')
        self.assertLess(self.body().index('Monster Hunter'), self.body().index('GTA'))
        self.observe(28, game=None)
        await self.click('重新整理')
        self.assertLess(self.body().index('GTA'), self.body().index('Monster Hunter'))
        self.outcomes.excluded.add(245)
        await self.click('重新整理')
        self.assertLess(self.body().index('Monster Hunter'), self.body().index('GTA'))
        self.outcomes.excluded.clear()
        self.outcomes.store.path = self.book.path.with_name('missing.db')
        await self.click('重新整理')
        self.assertLess(self.body().index('Monster Hunter'), self.body().index('GTA'))
        self.assertFalse(self.outcomes.store.path.exists())

    async def test_closed_room_requires_own_sent_readable_ticket_and_matched_sample(self):
        import sqlite3
        self.history()
        self.plan('Early', offset=60)
        self.plan('Later', owner=11, offset=3600)
        self.observe(1, people=(10, 11))
        del self.channels[245]
        stats = self.book.path.with_name('closed.db')
        self.enterContext(patch('core.storage_paths.STATS_DB', stats))
        db = sqlite3.connect(stats)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE squad_card_posts(session_id, destination, message_id, state, stamp);
            CREATE TABLE squad_participant_snapshots(message_id, channel_id, guild_id, names);
            INSERT INTO squad_card_posts VALUES ('private-1:footprint',145,87,'sent',30);
        """)
        db.execute('INSERT INTO squad_participant_snapshots VALUES(87,145,?,?)',
                   (self.guild.id, '{"10":"Private Name 10","11":"Hidden Owner"}'))
        db.commit()
        msg = N(id=87, author=self.bot.user, embeds=[N(title='🎟️ 本局紀念票 · 已結束')])
        self.text(145).fetch_message.return_value = msg
        await self.open()
        self.assertLess(self.body().index('Later'), self.body().index('Early'))
        msg.author = N(id=999)
        await self.click('重新整理')
        self.assertLess(self.body().index('Early'), self.body().index('Later'))
        msg.author = self.bot.user
        db.execute("UPDATE squad_participant_snapshots SET names='{}'")
        db.commit()
        await self.click('重新整理')
        self.assertLess(self.body().index('Early'), self.body().index('Later'))
        db.execute('UPDATE squad_participant_snapshots SET names=?', ('{"10":"Private Name 10"}',))
        db.commit()
        self.text(145).permissions_for.return_value.read_message_history = False
        await self.click('重新整理')
        self.assertLess(self.body().index('Early'), self.body().index('Later'))

    async def test_history_requires_current_source_and_connect_permissions(self):
        voice = self.history()
        self.plan('Monster Hunter', offset=60)
        self.plan('GTA', offset=3700)
        for day in (1, 2):
            self.observe(day)
        await self.open()
        self.assertLess(self.body().index('GTA'), self.body().index('Monster Hunter'))
        async def revoke(cid):
            if cid == 245:
                self.text(145).permissions_for.return_value.read_message_history = False
            return self.channels[cid]
        self.guild.fetch_channel.side_effect = revoke
        await self.click('重新整理')
        self.assertLess(self.body().index('Monster Hunter'), self.body().index('GTA'))
        self.guild.fetch_channel.side_effect = self.channels.__getitem__
        self.text(145).permissions_for.return_value.read_message_history = True
        voice.permissions_for.return_value.connect = False
        await self.click('重新整理')
        self.assertLess(self.body().index('Monster Hunter'), self.body().index('GTA'))

    async def test_shared_sample_prioritizes_host_privately_without_contact(self):
        self.history()
        self.plan('Early', offset=60)
        self.plan('Later', owner=11, offset=3600)
        self.observe(1, people=(10, 11))
        before = self.book.path.read_bytes(), self.outcomes.store.path.read_bytes()
        await self.open()
        body = self.body()
        self.assertLess(body.index('Later'), body.index('Early'))
        self.assertNotIn('private-', body)
        self.assertNotIn('GTA', body)
        self.assertNotIn('245', body)
        self.assertNotIn('145', body)
        self.assertFalse(hasattr(self.result()['view'], 'evidence'))
        self.text(101).send.assert_not_called()
        self.i.followup.send.assert_not_awaited()
        await self.click('全部遊戲')
        self.assertLess(self.body().index('Early'), self.body().index('Later'))
        self.text(145).permissions_for.return_value.view_channel = False
        await self.click('返回推薦')
        self.assertLess(self.body().index('Early'), self.body().index('Later'))
        self.assertEqual(before, (self.book.path.read_bytes(), self.outcomes.store.path.read_bytes()))
        self.assertFalse(tonight_matching.STATS_DB.exists())

    async def test_same_session_different_times_and_same_time_other_sessions_are_unknown(self):
        self.history()
        self.plan('Early', offset=60)
        self.plan('Later', owner=11, offset=3600)
        self.observe(1, hour=14)
        self.observe(1, people=(11,), hour=17)
        self.observe(1, key='separate', people=(11,), hour=14)
        self.observe(2, people=(10, 11), test=True)
        self.observe(3, people=(10, 11), guild=2)
        self.observe(29, people=(10, 11))
        await self.open()
        self.assertLess(self.body().index('Early'), self.body().index('Later'))
        # Daily visits can provide a shared sample after different first days.
        self.observe(4, people=(11,), key='return', hour=18)
        self.observe(3, people=(10, 11), key='return', hour=18)
        await self.click('重新整理')
        self.assertLess(self.body().index('Later'), self.body().index('Early'))

    async def test_gateway_revocation_during_optional_history_lookup_hides_candidate(self):
        self.history()
        self.plan('Original', offset=60)
        self.plan('Revoked', dest=103, owner=11, offset=3600)
        self.observe(1, people=(10, 11))

        async def fetch(cid):
            if cid == 245:
                previous = self.channels.pop(103)
                self.text(103).permissions_for.return_value.send_messages = False
                previous.fetch_message.assert_awaited_once()
            return self.channels[cid]

        self.guild.fetch_channel.side_effect = fetch
        await self.open()
        self.assertIn('Original', self.body())
        self.assertNotIn('Revoked', self.body())
        self.assertNotIn('/103/', self.body())
