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
        await self.click('🌱 我的第一局')
        body = self.body()
        self.assertIn('只報名', body)
        self.assertIn('First', body)
        self.assertNotIn('Here', body)
        self.assertNotIn('Apex Legends', body)
        await self.click('重新整理')
        self.assertIn('我的第一局', self.body())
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
                for label in ('更多今晚約局', '同遊戲配對／撤回', '返回俱樂部', '重新整理', '🌱 我的第一局'):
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

    async def test_linked_room_and_restricted_sessions(self):
        p = self.plan('Linked', beginner=True)
        p.update(voice=201, status='live', session='s201')
        self.voice(201, plan_id=p['id'], destination=p['channel'], message=p['message'])
        for n, flags in enumerate([{'ended': 123}, {'missing_card': True}, {'fc_drop_in': False},
                                    {'voice_invite': {'state': 'active'}}, {'missing': 0}, {'test': True}]):
            self.voice(210+n, game='Excluded', **flags)
        self.voice(220, game='Excluded').user_limit = 1
        self.voice(221, game='Excluded').members = [N(bot=True)]
        await self.open()
        self.assertIn('Linked', self.body())
        self.assertNotIn('Excluded', self.body())
        self.text(102).fetch_message.assert_not_awaited()
        await self.open(beginner=True)
        self.assertIn('Linked', self.body())
        self.book.state['plans'][p['id']]['status'] = 'ended'
        await self.click('重新整理')
        self.assertNotIn('Linked', self.body())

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
        self.assertIn('至少 15 分鐘', self.body())
        self.assertIn('可先商量', self.body())
        self.assertIn('/100/901', self.body())
        self.assertNotIn(10, peer['members'])
        peer['start'] += 1
        self.book.state['plans'][mine['id']]['members'] = [11]
        await self.click('重新整理')
        self.assertIn('只差 1 人', self.body())
        self.assertNotIn('可先商量', self.body())
        await self.click('🌱 我的第一局')
        self.assertNotIn('我的招募', self.body())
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
        self.assertIn('<id:customize>', self.result()['content'])
        self.assertIsNone(self.result()['view'])
        self.assertEqual(self.book.interests(), [])
