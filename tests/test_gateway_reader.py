"""Exercise discord.py's actual cache projections with no client or network."""

from types import SimpleNamespace
import unittest
from unittest.mock import PropertyMock, patch

import discord

from core.gateway_reader import human_count


ROOMS = (('voice', 101), ('stage', 102), ('voice', 103))


def fixture(*occupants):
    """Synthetic Guild payload, independent of the manifest passed to the reader."""
    state = SimpleNamespace(self_id=10, user=SimpleNamespace(id=10),
                            cache_guild_expressions=False,
                            member_cache_flags=discord.MemberCacheFlags.all())
    state.store_user = lambda data: discord.User(state=state, data=data)
    return discord.Guild(state=state, data={
        'id': 1, 'afk_channel_id': 103,
        'roles': [{'id': 1, 'name': '@everyone', 'permissions': discord.Permissions(view_channel=True).value}],
        'channels': [
            dict(id=cid, type=kind, name='room', position=0, bitrate=64000, user_limit=0)
            for cid, kind in ((101, 2), (102, 13), (103, 2))
        ],
        'members': [
            dict(user=dict(id=uid, bot=uid in (10, 11), username='fixture',
                           discriminator='0', avatar=None), roles=[], flags=0)
            for uid in (10, 11, 12, 13, 14)
        ],
        'voice_states': [dict(user_id=uid, channel_id=cid, suppress=cid == 102,
                              self_deaf=cid == 101) for uid, cid in occupants],
    })


class GatewayReaderTests(unittest.TestCase):
    def test_unverified_private_projection_is_unknown(self):
        with patch.object(discord, '__version__', '2.8.0'):
            self.assertIsNone(human_count(fixture(), 1, ROOMS))

    def test_counts_non_exp_stage_and_afk_but_never_bots(self):
        for occupants, count in (
            ((), 0), (((10, 101), (11, 102)), 0),
            (((12, 101),), 1), (((12, 102),), 1), (((12, 103),), 1),
            (((12, 101), (13, 102), (14, 103), (11, 103)), 3),
        ):
            with self.subTest(count=count, occupants=occupants):
                guild = fixture(*occupants)
                before = guild._voice_states.copy()
                result = human_count(guild, 1, ROOMS[::-1])
                self.assertIs(type(result), int)
                self.assertEqual(result, count)
                self.assertEqual(before, guild._voice_states)

    def test_inventory_must_be_complete_unambiguous_and_immutable(self):
        guild = fixture()
        for inventory in (
            None, (), list(ROOMS), (list(ROOMS[0]), *ROOMS[1:]), ROOMS[:2],
            ROOMS + (ROOMS[0],), ROOMS + (('stage', 101),), ROOMS + (('voice', 104),),
            (('stage', 101), *ROOMS[1:]), (('text', 101), *ROOMS[1:]),
            (('voice', 101.0), *ROOMS[1:]), (('voice',), *ROOMS[1:]),
        ):
            with self.subTest(inventory=inventory):
                self.assertIsNone(human_count(guild, 1, inventory))
        for bad in (2, True, None, 1.0):
            self.assertIsNone(human_count(guild, bad, ROOMS))
        for value in (True, None, 0):
            guild.unavailable = value
            self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_missing_hidden_or_duplicate_rooms_and_wrong_cache_identity(self):
        guild = fixture()
        guild._channels.pop(102)
        self.assertIsNone(human_count(guild, 1, ROOMS))
        guild = fixture()
        with patch.object(discord.StageChannel, 'permissions_for',
                          return_value=discord.Permissions.none()) as permission:
            self.assertIsNone(human_count(guild, 1, ROOMS))
            permission.assert_called_once_with(guild.me)
        for channels in (guild.voice_channels * 2, [fixture().get_channel(101), guild.afk_channel]):
            with patch.object(discord.Guild, 'voice_channels', new_callable=PropertyMock,
                              return_value=channels):
                self.assertIsNone(human_count(guild, 1, ROOMS))
        with patch.object(discord.StageChannel, 'type', new_callable=PropertyMock,
                          return_value=discord.ChannelType.voice):
            self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_unknown_bot_identity_and_unresolved_member(self):
        for uid, value in ((10, False), (11, None), (11, 1)):
            guild = fixture((11, 101))
            guild.get_member(uid)._user.bot = value
            self.assertIsNone(human_count(guild, 1, ROOMS))
        for missing in (10, 12):
            guild = fixture((12, 102))
            guild._members.pop(missing)
            self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_afk_must_resolve_to_a_known_voice_room_or_be_unset(self):
        guild = fixture()
        for value in (102, 999, 103.0, False):
            guild._afk_channel_id = value
            self.assertIsNone(human_count(guild, 1, ROOMS))
        guild._afk_channel_id = None
        self.assertEqual(human_count(guild, 1, ROOMS), 0)

    def test_two_members_cannot_share_one_state_even_if_both_appear_to_be_bots(self):
        guild = fixture((10, 101), (11, 101))
        guild._voice_states[11] = guild._voice_states[10]
        self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_guild_wide_orphans_cannot_look_empty(self):
        guild = fixture((12, 999))
        self.assertTrue(all(not room.voice_states for room in guild.voice_channels + guild.stage_channels))
        self.assertIsNone(human_count(guild, 1, ROOMS))
        guild = fixture((11, 101))
        guild._voice_states[11].channel = fixture().get_channel(101)
        self.assertIsNone(human_count(guild, 1, ROOMS))
        guild = fixture((11, 101))
        guild._voice_states[11.0] = guild._voice_states.pop(11)
        self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_missing_guild_map_is_unknown_even_if_room_views_look_complete(self):
        guild = fixture()
        del guild._voice_states
        with (patch('discord.channel.VocalGuildChannel.members', new_callable=PropertyMock, return_value=[]),
              patch('discord.channel.VocalGuildChannel.voice_states', new_callable=PropertyMock, return_value={})):
            self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_room_member_and_state_views_must_agree(self):
        guild = fixture((12, 102), (13, 102))
        one = guild.get_member(12)
        for prop, value in (('members', [one, one]), ('members', []),
                            ('voice_states', {12: object(), 13: guild.get_member(13).voice})):
            with patch.object(discord.StageChannel, prop, new_callable=PropertyMock, return_value=value):
                self.assertIsNone(human_count(guild, 1, ROOMS))
        with patch.object(discord.Member, 'voice', new_callable=PropertyMock, return_value=None):
            self.assertIsNone(human_count(guild, 1, ROOMS))

    def test_cache_errors_after_seen_human_remain_unknown(self):
        guild = fixture((12, 101))
        with patch.object(discord.StageChannel, 'permissions_for', side_effect=RuntimeError):
            self.assertIsNone(human_count(guild, 1, ROOMS))
