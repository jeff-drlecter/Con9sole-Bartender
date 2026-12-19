import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import discord

import config
from features.streamer_role import MANUAL, STREAMER_ROLE_ID, grant_streamer_role


class Guild:
    id = config.GUILD_ID
    owner_id = 5

    def get_role(self, rid):
        return self._roles.get(rid)

    @property
    def default_role(self):
        return self.get_role(self.id)


class StreamerRole(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        guild = self.guild = Guild()
        guild._roles = {}  # An empty gateway cache must not replace the fresh snapshot.
        self.add = AsyncMock()
        state = N(http=N(add_role=self.add), store_user=lambda data: N(**data))

        def role(rid, name, position, **perms):
            return discord.Role(guild=guild, state=state, data=dict(
                id=rid, name=name, position=position, permissions=discord.Permissions(**perms).value))

        self.streamer = role(1377227369709961226, "主播", 2, view_channel=True,
                             speak=True, stream=True, connect=True)
        self.manager = role(10, "bot", 3, manage_roles=True)
        self.roles = [role(guild.id, "@everyone", 0), self.streamer, self.manager]
        guild.fetch_roles = AsyncMock(return_value=self.roles)

        def member(uid, bot, roles):
            return discord.Member(guild=guild, state=state, data=dict(
                user=dict(id=uid, bot=bot), flags=0, roles=roles))

        self.target = member(1, False, [])
        self.me = member(99, True, [10])
        guild.fetch_member = AsyncMock(side_effect=lambda uid: {1: self.target, 99: self.me}[uid])

    async def grant(self):
        return await grant_streamer_role(self.guild, 1, 99)

    async def test_only_atomic_single_role_endpoint(self):
        self.assertIn("已加入", await self.grant())
        self.add.assert_awaited_once_with(config.GUILD_ID, 1, 1377227369709961226, reason="Twitch 直播主自薦已獲批准")
        self.assertEqual(self.guild._roles, {})

    async def test_already_assigned_and_unknown_outcome(self):
        self.target._roles.append(STREAMER_ROLE_ID)
        self.assertIn("已有", await self.grant())
        self.add.assert_not_awaited()
        self.target._roles.pop()
        self.add.side_effect = TimeoutError()
        self.assertEqual(await self.grant(), MANUAL)
        self.add.assert_awaited_once()

    async def test_wrong_role_or_permission_drift(self):
        self.roles.remove(self.streamer)
        self.assertEqual(await self.grant(), MANUAL)
        self.roles.append(self.streamer)
        for key, value in (("name", "主播2"), ("managed", True), ("id", 42),
                           ("guild", N(id=2)), ("_permissions", 0),
                           ("_permissions", self.streamer.permissions.value | discord.Permissions(manage_roles=True).value)):
            with self.subTest(key=key, value=value):
                old = getattr(self.streamer, key)
                setattr(self.streamer, key, value)
                self.assertEqual(await self.grant(), MANUAL)
                setattr(self.streamer, key, old)
        self.add.assert_not_awaited()

    async def test_insufficient_permission_or_hierarchy(self):
        self.target._roles.append(404)
        self.assertEqual(await self.grant(), MANUAL)
        self.target._roles.pop()
        self.target._roles.append(self.manager.id)
        self.assertEqual(await self.grant(), MANUAL)
        self.target._roles.pop()
        self.manager.position = 1
        self.assertEqual(await self.grant(), MANUAL)
        self.manager.position = 3
        self.manager._permissions = 0
        self.assertEqual(await self.grant(), MANUAL)
        self.add.assert_not_awaited()

    async def test_absent_bot_or_wrong_identity(self):
        self.target._user.bot = True
        self.assertEqual(await self.grant(), MANUAL)
        self.target._user.bot = False
        self.target.guild = N(id=2)
        self.assertEqual(await self.grant(), MANUAL)
        self.guild.fetch_member.side_effect = discord.NotFound(N(status=404, reason="missing"), "missing")
        self.assertEqual(await self.grant(), MANUAL)
        self.guild.fetch_member.reset_mock()
        self.guild.id = 2
        self.assertEqual(await self.grant(), MANUAL)
        self.guild.fetch_member.assert_not_awaited()
        self.add.assert_not_awaited()
