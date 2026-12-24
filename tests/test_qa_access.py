"""Offline QA access checks with discord.py guild, member and channel objects."""
import unittest

import discord

from features.qa_guard import can_open, designated, room_overwrites, secure_room
from features.qa_layout import ACTIVE_CATEGORY_ID, GAME_ROLES, GUILD_ID, HUB_CATEGORY_ID, HUBS, SAMPLE_IDS

BOT, USER, OTHER = 101, 102, 103
HUB, SECOND = list(HUBS)[:2]
ROLE = GAME_ROLES[HUB]
CONNECT = discord.Permissions(connect=True).value
VIEW = discord.Permissions(view_channel=True).value
BOT_ALLOW = discord.Permissions(view_channel=True, connect=True, move_members=True, manage_channels=True).value


def grant(target, kind, allow, deny=0):
    return dict(id=str(target), type=kind, allow=str(allow), deny=str(deny))


def acl(role=ROLE):
    return [grant(role, 0, CONNECT), grant(BOT, 1, BOT_ALLOW), grant(GUILD_ID, 0, VIEW, CONNECT)]


def account(uid):
    return dict(id=str(uid), username="fixture", discriminator="0", avatar=None, bot=uid == BOT)


def fixture(hub=HUB):
    state = discord.Client(intents=discord.Intents(guilds=True, members=True))._connection
    state.user = discord.ClientUser(state=state, data=account(BOT))
    guild = discord.Guild(state=state, data=dict(
        id=str(GUILD_ID), owner_id="104",
        roles=[dict(id=str(GUILD_ID), name="@everyone", permissions=str(VIEW)),
               *[dict(id=str(role), name="game", permissions="0") for role in GAME_ROLES.values()]],
        members=[dict(user=account(uid), roles=[] if uid == BOT else [str(GAME_ROLES[hub])], flags=0)
                 for uid in (BOT, USER, OTHER)],
        channels=[dict(id=str(cid), type=4, name="category", position=1,
                       permission_overwrites=[grant(BOT, 1, BOT_ALLOW)])
                  for cid in (HUB_CATEGORY_ID, ACTIVE_CATEGORY_ID)],
    ))
    for cid, role in GAME_ROLES.items():
        channel = room(guild, acl(role), cid, HUB_CATEGORY_ID)
        channel.name = HUBS[cid] + " 開房"
    return guild


def room(guild, entries, cid=999, parent=ACTIVE_CATEGORY_ID):
    channel = discord.VoiceChannel(guild=guild, state=guild._state, data=dict(
        id=str(cid), name="room", position=1, type=2, parent_id=str(parent),
        permission_overwrites=entries, bitrate=64000, user_limit=0,
    ))
    guild._add_channel(channel)
    return channel


class AccessTests(unittest.TestCase):
    def test_all_game_roles_allow_any_ordinary_member_with_the_matching_role(self):
        self.assertEqual(set(HUBS), set(GAME_ROLES))
        self.assertEqual(len(set(GAME_ROLES.values())), 11)
        for hub, role_id in GAME_ROLES.items():
            with self.subTest(hub=hub):
                guild = fixture(hub)
                member = guild.get_member(USER)
                self.assertEqual([key for key in HUBS if can_open(guild, member, key)], [hub])
                self.assertTrue(can_open(guild, guild.get_member(OTHER), hub))
                self.assertFalse(can_open(guild, guild.me, hub))
                channel = room(guild, acl(role_id))
                self.assertEqual(room_overwrites(guild, hub), channel.overwrites)
                self.assertTrue(secure_room(channel, hub))
                self.assertTrue(channel.permissions_for(member).connect)
                self.assertTrue(channel.permissions_for(guild.get_member(OTHER)).connect)
                self.assertFalse(channel.permissions_for(guild.default_role).connect)
                self.assertTrue(channel.permissions_for(guild.default_role).view_channel)
                self.assertEqual(channel.permissions_for(guild.me).value, BOT_ALLOW)

    def test_no_category_connect_grant_except_bot(self):
        for cid in (HUB_CATEGORY_ID, ACTIVE_CATEGORY_ID):
            guild = fixture()
            category = guild.get_channel(cid)
            self.assertFalse(category.permissions_for(guild.get_member(USER)).connect)
            for target, kind in ((GUILD_ID, 0), (ROLE, 0), (USER, 1), (OTHER, 1), (999, 0), (999, 1)):
                category._fill_overwrites(dict(permission_overwrites=[grant(target, kind, CONNECT)]))
                self.assertFalse(designated(guild, guild.get_member(USER)))
                self.assertFalse(can_open(guild, guild.get_member(USER), HUB))
            guild._remove_channel(category)
            self.assertFalse(designated(guild, guild.get_member(USER)))

    def test_hub_must_only_allow_matching_role_and_bot(self):
        guild = fixture()
        member = guild.get_member(USER)
        hub = guild.get_channel(HUB)
        for entries in (
            [], acl(GAME_ROLES[SECOND]), acl()[1:],
            [*acl(), grant(999, 0, CONNECT)], [*acl(), grant(999, 1, CONNECT)],
            [*acl(), grant(USER, 1, CONNECT)], [*acl(), grant(OTHER, 1, CONNECT)],
            [*acl(), grant(GAME_ROLES[SECOND], 0, CONNECT)],
            [*acl()[:-1], grant(GUILD_ID, 0, VIEW | CONNECT)],
            [*acl(), grant(USER, 1, 0, CONNECT)], [*acl(), grant(USER, 1, 0, VIEW)],
            [acl()[0], acl()[2]],
        ):
            hub._fill_overwrites(dict(permission_overwrites=entries))
            self.assertFalse(can_open(guild, member, HUB), entries)
        hub._fill_overwrites(dict(permission_overwrites=[grant(BOT, 1, BOT_ALLOW), grant(ROLE, 0, CONNECT)]))
        self.assertFalse(can_open(guild, member, HUB))  # no explicit everyone deny
        hub._fill_overwrites(dict(permission_overwrites=acl()))
        self.assertTrue(can_open(guild, member, HUB))
        hub.category_id = ACTIVE_CATEGORY_ID
        self.assertFalse(can_open(guild, member, HUB))

    def test_revoke_role_remove_member_or_grant_privileges(self):
        guild = fixture()
        member = guild.get_member(USER)
        member._roles.remove(ROLE)
        self.assertFalse(can_open(guild, member, HUB))
        self.assertFalse(room(guild, acl()).permissions_for(member).connect)
        self.assertTrue(can_open(guild, guild.get_member(OTHER), HUB))
        guild._remove_member(member)
        self.assertFalse(designated(guild, member))
        for name in ("manage_roles", "administrator", "move_members", "connect"):
            guild = fixture()
            guild.default_role._permissions |= discord.Permissions(**{name: True}).value
            self.assertFalse(designated(guild, guild.get_member(USER)))
            self.assertFalse(can_open(guild, guild.get_member(USER), HUB))

    def test_unknown_deleted_foreign_managed_or_privileged_role(self):
        def rejected(guild, hub=HUB):
            self.assertIsNone(room_overwrites(guild, hub))
            self.assertFalse(can_open(guild, guild.get_member(USER), hub))
            self.assertFalse(secure_room(room(guild, acl()), hub))

        guild = fixture()
        for unknown in (None, 999, str(HUB)):
            rejected(guild, unknown)
        self.assertFalse(can_open(guild, fixture().get_member(USER), HUB))
        guild._remove_role(ROLE)
        rejected(guild)
        guild = fixture()
        guild.get_role(ROLE).guild = fixture()
        rejected(guild)
        guild = fixture()
        guild.get_role(ROLE).managed = True
        rejected(guild)
        for name in ("administrator", "manage_guild", "manage_channels", "manage_roles", "move_members", "connect"):
            guild = fixture()
            guild.get_role(ROLE)._permissions = discord.Permissions(**{name: True}).value
            rejected(guild)
        guild = fixture()
        guild.owner_id = BOT
        rejected(guild)
        guild = fixture()
        guild.id = 999
        rejected(guild)

    def test_room_requires_current_qa_voice_channel_and_exact_acl(self):
        guild = fixture()
        first = room(guild, acl())
        self.assertFalse(secure_room(first, SECOND))
        self.assertFalse(secure_room(room(guild, acl(), parent=HUB_CATEGORY_ID), HUB))
        self.assertFalse(secure_room(first, HUB))  # stale channel with same ID
        self.assertFalse(secure_room(room(guild, acl(), cid=min(SAMPLE_IDS)), HUB))
        self.assertFalse(secure_room(guild.get_channel(ACTIVE_CATEGORY_ID), HUB))
        for entries in (
            [], acl()[1:], acl()[:-1], acl(GAME_ROLES[SECOND]),
            [grant(ROLE, 1, CONNECT), *acl()[1:]],
            [grant(ROLE, 0, CONNECT | VIEW), *acl()[1:]],
            [grant(ROLE, 0, CONNECT | (1 << 60)), *acl()[1:]],
            [*acl()[:-1], grant(GUILD_ID, 0, VIEW)],
            [acl()[0], grant(BOT, 1, CONNECT), acl()[2]],
            [acl()[0], grant(BOT, 1, BOT_ALLOW | discord.Permissions(manage_roles=True).value), acl()[2]],
            [*acl(), grant(USER, 1, CONNECT)], [*acl(), grant(OTHER, 1, CONNECT)],
            [*acl(), grant(777, 0, CONNECT)], [*acl(), grant(778, 1, CONNECT)],
            [*acl(), grant(ROLE, 0, CONNECT)],
            [grant(ROLE, False, CONNECT), *acl()[1:]],
        ):
            with self.subTest(entries=entries):
                self.assertFalse(secure_room(room(guild, entries), HUB))
