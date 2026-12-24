"""Synthetic Discord guild using discord.py's real member permission resolver."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import discord

import config
from features import channel_locator as locator


CHAT = 1564314780989268048
FORUM = 1550132905802469387
VIEW = discord.Permissions(view_channel=True).value
GID = config.GUILD_ID


class LocatorTests(unittest.TestCase):
    def setUp(self):
        state = discord.Client(intents=discord.Intents.none())._connection
        self.guild = discord.Guild(state=state, data={
            "id": str(GID), "name": "fixture", "owner_id": "999", "roles": [
                {"id": str(GID), "name": "@everyone", "permissions": str(VIEW)},
                {"id": "77", "name": "game", "permissions": "0"},
            ],
        })
        self.user = self.member()
        self.guild._add_member(self.user)
        self.event = SimpleNamespace(guild=self.guild, guild_id=GID, user=self.user)
        for parent in (1395299532904075386, 1580883344453931161):
            self.guild._add_channel(discord.CategoryChannel(state=state, guild=self.guild, data={
                "id": str(parent), "name": "遊戲區", "type": 4, "position": 0,
            }))
        self.chat = self.add(CHAT, "fc-吹水組隊💬")
        self.add(1424226055446593556, "官方更新-fc📢", 5)
        self.add(FORUM, "fc27-攻略情報庫🗂️", 15)
        self.add(1580883346966183936, "tft-吹水組隊💬")
        self.add(1460576849741611116, "gta-吹水組隊💬")
        self.add(1460576839385743493, "官方更新-gta📢")
        self.add(1520417922873561169, "gta-vi-攻略情報庫🗂️", 15)

    def member(self, roles=()):
        return discord.Member(state=self.guild._state, guild=self.guild, data={
            "user": {"id": "10", "username": "fixture", "discriminator": "0", "avatar": None},
            "roles": list(roles), "joined_at": None, "flags": 0,
        })

    def add(self, cid, name, kind=0, overwrites=()):
        cls = discord.ForumChannel if kind == 15 else discord.TextChannel
        channel = cls(state=self.guild._state, guild=self.guild, data={
            "id": str(cid), "name": name, "type": kind, "position": 0,
            "parent_id": {CHAT: "1395299532904075386", 1580883346966183936: "1580883344453931161"}.get(cid),
            "permission_overwrites": list(overwrites),
        })
        self.guild._add_channel(channel)
        return channel

    def links(self, query="FC27 吹水"):
        return locator.channel_links(self.event, query, "hk")

    def test_explicit_names_and_edition(self):
        for query, ids in (
            ("ＥＡ ＳＰＯＲＴＳ ＦＣ ２７", [CHAT, 1424226055446593556, FORUM]),
            ("GTA VI", [1520417922873561169]),
            ("攻略庫 GTA6", [1520417922873561169]), ("FC 27 官方更新", [1424226055446593556]),
            ("EA FC27 組隊", [CHAT]), ("俠盜獵車手6攻略", [1520417922873561169]),
        ):
            with self.subTest(query=query):
                result = self.links(query)
                self.assertEqual(result.count("https://"), len(ids))
                for cid in ids:
                    self.assertIn(f"](<https://discord.com/channels/{GID}/{cid}>)", result)
                self.assertNotIn("<#", result)

    def test_mixed_names_pin_each_link_to_the_original_channel_and_category(self):
        self.chat.name = "fc-聊天組隊💬"
        for alias in ("吹水組隊", "聊天組隊"):
            self.assertIn(f"[聊天組隊](<https://discord.com/channels/{GID}/{CHAT}>)", self.links("FC27 " + alias))
            self.assertIn("1580883346966183936", self.links(alias + " TFT"))
        self.add(888, self.chat.name)
        for attr, value in (("category_id", 1580883344453931161), ("category_id", None), ("id", 888)):
            with self.subTest(attr=attr), patch.object(self.chat, attr, value):
                self.assertEqual(self.links(), "")
        self.guild._remove_channel(self.chat)
        self.assertEqual(self.links(), "")

    def test_no_gta_online_fallback_even_when_visible(self):
        for text in ("GTA VI 更新", "GTA6 聊天", "GTA VI 吹水", "GTA 6 官方更新"):
            self.assertEqual(self.links(text), "")
        self.guild._remove_channel(self.guild.get_channel(1520417922873561169))
        self.assertEqual(self.links("GTA VI"), "")

    def test_exact_queries_only_and_ambiguous_aliases(self):
        for text in ("FC", "GTA", "FC26", "GTA V", "攻略", "FC27 TFT", "FC27 約一局",
                     "@everyone FC27", "FC27!", "https://GTA6", "FC27 你好", "FC27語音"):
            self.assertEqual(self.links(text), "")
        with patch.dict(locator._GAMES, gta=("FC 27",)):
            self.assertEqual(self.links(), "")
        with patch.dict(locator._USES, news=("吹水",)):
            self.assertEqual(self.links(), "")

    def test_effective_access_requires_both_submit_and_current_member(self):
        deny_all = {"id": str(GID), "type": 0, "deny": str(VIEW), "allow": "0"}
        allow_game = {"id": "77", "type": 0, "deny": "0", "allow": str(VIEW)}
        deny_user = {"id": "10", "type": 1, "deny": str(VIEW), "allow": "0"}
        self.add(CHAT, self.chat.name, overwrites=[deny_all, allow_game])
        self.assertEqual(self.links(), "")
        self.event.user = self.member(["77"])
        self.assertEqual(self.links(), "")
        self.guild._add_member(self.member(["77"]))
        self.assertIn(str(CHAT), self.links())
        self.add(CHAT, self.chat.name, overwrites=[deny_all, allow_game, deny_user])
        self.assertEqual(self.links(), "")
        self.add(CHAT, self.chat.name, overwrites=[deny_all, allow_game])
        self.event.user = self.user
        self.assertEqual(self.links(), "")

    def test_deleted_renamed_same_name_wrong_type_or_thread(self):
        self.add(888, self.chat.name)
        self.guild._remove_channel(self.chat)
        self.assertEqual(self.links(), "")
        self.add(CHAT, "搵人開黑🎮")
        self.assertIn("[搵人開黑🎮]", self.links())
        self.add(CHAT, "staff @everyone")
        self.assertNotIn("@everyone", self.links())
        self.add(CHAT, "chat](https://invalid.example)[x")
        self.assertNotIn("invalid.example", self.links())
        self.assertIn(str(CHAT), self.links())
        self.add(CHAT, self.chat.name, 5)
        self.assertEqual(self.links(), "")
        self.add(CHAT, self.chat.name, 15)
        self.assertEqual(self.links(), "")
        self.add(FORUM, "fc27-攻略情報庫🗂️")
        self.assertEqual(self.links("FC27攻略"), "")
        with patch.object(discord.Guild, "get_channel", return_value=MagicMock(spec=discord.Thread)):
            self.assertEqual(self.links(), "")

    def test_wrong_guild_member_or_unavailable(self):
        self.event.guild_id = 888
        self.assertEqual(self.links(), "")
        self.event.guild_id = GID
        with patch.object(config, "GUILD_ID", 888):
            self.assertEqual(self.links(), "")
        with patch.object(self.chat, "guild", SimpleNamespace(id=888)):
            self.assertEqual(self.links(), "")
        with patch.object(self.guild, "unavailable", True):
            self.assertEqual(self.links(), "")
        self.event.user = self.member(["404"])
        self.assertEqual(self.links(), "")
        self.event.user = self.user
        self.guild._remove_member(self.user)
        self.assertEqual(self.links(), "")

    def test_missing_permissions_or_mappings(self):
        with patch.object(discord.TextChannel, "permissions_for", side_effect=RuntimeError):
            self.assertEqual(self.links(), "")
        with patch.object(discord.TextChannel, "permissions_for", return_value=SimpleNamespace(view_channel=None)):
            self.assertEqual(self.links(), "")
        with patch.object(config, "GAME_GUIDE_FORUM_IDS", frozenset()):
            self.assertEqual(self.links("FC27攻略"), "")
        with patch.dict(locator._NEWS, tft=CHAT):
            self.assertEqual(self.links(), "")
        self.assertIn("1580883346966183936", self.links("TFT 聊天"))
        with patch.dict(locator.GATHER_ROUTES, {888: (99, "tft", "TFT")}):
            self.assertEqual(self.links("TFT 聊天"), "")
        with patch.dict(locator.GATHER_ROUTES, clear=True):
            self.assertEqual(self.links("TFT 聊天"), "")
