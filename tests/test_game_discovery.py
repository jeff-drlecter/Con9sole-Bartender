"""No Discord, real members or live credentials. Exercise the actual private button."""
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch

import discord

import config
from core.private_source import Source
from features import club_live, game_discovery as discovery
from features.club_live_preferences import GAME_ACCESS
from features.language_preferences import ROLE_NAMES
from private_ui_fakes import attach
from quick_bar_fakes import interaction, member


def role(rid, name='test'):
    return N(id=rid, name=name, managed=False, permissions=discord.Permissions.none())


class Discovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, 'GAME_DISCOVERY_ENABLED', True))
        guild = N(id=config.GUILD_ID)
        self.user = member(10, guild=guild)
        self.user.pending = False
        self.user.roles = [role(config.VERIFIED_ROLE_ID)]
        self.i = i = attach(interaction(self.user, guild=guild))
        i.guild_id = guild.id = config.GUILD_ID
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.channel.permissions_for.return_value = discord.Permissions.all()
        guild.roles = [role(k) for k in GAME_ACCESS.values()] + self.user.roles
        guild.fetch_roles.return_value = guild.roles
        self.playing = member(10, guild=guild)
        self.playing.roles = self.user.roles.copy()
        self.playing.pending = False
        self.playing.status = discord.Status.online
        self.playing.activities = [discord.Game(name='Monster Hunter Wilds')]
        guild.query_members = AsyncMock(return_value=[self.playing])
        i.client.intents = discord.Intents.all()
        self.source = Source(10, guild.id, i.channel_id)

    def board(self, **kwargs):
        return club_live.LiveBoard(N(), self.source, False, **kwargs)

    async def check(self, **kwargs):
        board = self.board(**kwargs)
        button = next(b for b in board.children if b.label == '比對目前遊戲')
        await button.callback(self.i)
        self.i.message.edit.assert_not_awaited()
        self.i.response.edit_message.assert_not_awaited()
        self.i.followup.send.assert_not_awaited()
        self.i.channel.send.assert_not_called()
        for person in (self.user, self.playing):
            person.add_roles.assert_not_called()
            person.remove_roles.assert_not_called()
            person.send.assert_not_called()
        if self.i.response.send_message.called:
            args = self.i.response.send_message.await_args
            self.assertTrue(args.kwargs['ephemeral'])
            self.i.edit_original_response.assert_not_called()
            return args.args[0]
        self.i.response.defer.assert_awaited_with(ephemeral=True, thinking=True)
        reply = self.i.edit_original_response.await_args.kwargs
        self.assertEqual(reply['allowed_mentions'].to_dict(), {'parse': []})
        return reply['content']

    async def test_rollout_switch_and_no_lookup_on_board_render(self):
        with patch.object(config, 'GAME_DISCOVERY_ENABLED', False):
            self.assertNotIn('比對目前遊戲', [b.label for b in self.board().children])
            self.assertNotIn('比對目前遊戲', club_live.board(self.i, False, [], []).description)
        self.assertIn('比對目前遊戲', club_live.board(self.i, False, [], []).description)
        self.i.guild.query_members.assert_not_called()
        self.i.client.intents.presences = False
        self.assertIn('核對', await self.check())
        self.i.guild.query_members.assert_not_called()

    async def test_all_routes_playing_only(self):
        examples = ('HELLDIVERS™ 2', 'The First Descendant', 'MONSTER HUNTER WILDS',
                    'Grand Theft Auto V Enhanced', 'Apex Legends™', 'NBA 2K27', 'EA SPORTS FC™ 27',
                    '燕雲十六聲', 'Battlefield™ 6', 'Delta Force', '聯盟戰棋')
        seen = set()
        for title in examples:
            with self.subTest(title=title):
                self.playing.activities = [discord.Game(name=title)]
                rid, label = discovery.ROUTES[discovery.normalized(title)]
                seen.add(rid)
                self.assertIn(label, await self.check())
        self.assertEqual(seen, set(GAME_ACCESS.values()))
        self.assertTrue(all(c.kwargs == dict(user_ids=[10], limit=5, presences=True, cache=False)
                            for c in self.i.guild.query_members.await_args_list))

    async def test_welcome_and_duplicate_titles_show_only_new_sections(self):
        self.user.roles += [role(discovery.ROUTES['apex legends'][0]), role(123, ROLE_NAMES['hk'])]
        self.playing.activities.extend([discord.Game(name='Apex Legends'), discord.Game(name='MONSTER HUNTER WILDS')])
        body = await self.check(welcome=True)
        self.assertIn('仲未揀', body)
        self.assertEqual(body.count('Monster Hunter'), 1)
        self.assertNotIn('Apex', body)
        self.assertIn('<id:customize>', body)
        self.user.roles.append(role(discovery.ROUTES['monster hunter wilds'][0]))
        self.assertIn('揀晒', await self.check())

    async def test_taiwan_conflict_and_missing_role(self):
        self.user.roles.append(role(124, ROLE_NAMES['tw']))
        self.assertIn('遊戲身分組', await self.check())
        self.user.roles.append(role(123, ROLE_NAMES['hk']))
        self.assertIn('遊戲專區', await self.check())
        self.i.guild.roles.clear()
        self.assertNotIn('Monster Hunter', await self.check())

    async def test_no_guessing_or_echo_of_untrusted_data(self):
        self.playing.activities = [
            discord.CustomActivity(name='Monster Hunter Wilds'),
            discord.Activity(type=discord.ActivityType.streaming, name='Delta Force'),
            discord.Game(name='League of Legends'), discord.Game(name='EA SPORTS FC 27 <@123>'),
            discord.Game(name='Apex Legends @everyone'), discord.Game(name='Riot Client')]
        self.assertIn('沒有可辨識', await self.check())
        self.playing.activities = [discord.Game(name='Apex Legends')]
        for status in (discord.Status.offline, discord.Status.invisible):
            self.playing.status = status
            self.assertIn('沒有可辨識', await self.check())

    async def test_invalid_source_or_owner_never_queries(self):
        self.i.message.flags = discord.MessageFlags(ephemeral=False)
        self.assertIn('私人選單', await self.check())
        self.i.message.flags = discord.MessageFlags(ephemeral=True)
        self.i.user = member(11, guild=self.i.guild)
        self.assertIn('私人選單', await self.check())
        self.i.guild.query_members.assert_not_called()

    async def test_verification_and_permissions(self):
        self.user.pending = True
        self.assertIn('核對', await self.check())
        self.user.pending = False
        self.i.channel.permissions_for.return_value = discord.Permissions.none()
        self.assertIn('核對', await self.check())
        self.i.channel.permissions_for.return_value = discord.Permissions.all()
        self.user.roles.clear()
        self.user.guild_permissions = discord.Permissions.all()
        self.assertIn('核對', await self.check())
        self.i.guild.query_members.assert_not_called()

    async def test_revoke_during_lookup(self):
        async def revoke(**kwargs):
            self.user.roles.clear()
            return [self.playing]
        self.i.guild.query_members.side_effect = revoke
        self.assertIn('核對', await self.check())
        self.assertEqual(self.i.guild.fetch_member.await_count, 2)

    async def test_gateway_errors_and_mismatched_member(self):
        self.i.guild.query_members.side_effect = TimeoutError()
        self.assertIn('核對', await self.check())
        self.i.guild.query_members.side_effect = None
        self.playing.id = 11
        self.assertIn('核對', await self.check())
        self.i.guild.query_members.return_value = []
        self.assertIn('核對', await self.check())


class DiscoveryStartup(unittest.TestCase):
    def test_gateway_payloads_remain_private_even_during_app_debugging(self):
        probe = """
import bot, logging
print(bot.intents.presences)
for name in ('discord.gateway', 'discord.http', 'discord.webhook.async_'):
    logging.getLogger(name).debug('Synthetic private activity')
    logging.getLogger(name).info('Synthetic transport info')
logging.getLogger('con9sole-bartender').debug('App debug')
"""
        with tempfile.TemporaryDirectory() as path:
            for switch, level in [('1', 'DEBUG'), ('1', 'WARNING'), ('yes', 'DEBUG'), ('', 'DEBUG')]:
                with self.subTest(switch=switch, level=level):
                    check = subprocess.run(
                        [sys.executable, '-c', probe], cwd=Path(__file__).resolve().parents[1],
                        env=dict(DRINK_DATA_DIR=path, GAME_DISCOVERY_ENABLED=switch, LOG_LEVEL=level),
                        capture_output=True, text=True, check=True, timeout=15)
                    self.assertEqual(check.stdout.strip(), str(switch == '1'))
                    if switch == '1':
                        self.assertNotIn('Synthetic private activity', check.stderr)
                    self.assertEqual('App debug' in check.stderr, level == 'DEBUG')
                    self.assertEqual('Synthetic transport info' in check.stderr, level == 'DEBUG')
