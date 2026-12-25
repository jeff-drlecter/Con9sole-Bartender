"""Synthetic Discord component clicks only. No login or network."""
import unittest

from discord.http import handle_message_parameters

from features.qa_layout import CHAT_HUBS, GUILD_ID
from features.qa_relay_ui import parse, view

BOT, USER, ROOM = 101, 102, 103
CHAT, OTHER = list(CHAT_HUBS)[:2]


def click(action="take"):
    key = CHAT if action == "open" else ROOM
    user = USER if action in ("open", "confirm") else 0
    rendered = view(action, key, user)
    with handle_message_parameters(view=rendered) as params:
        components = params.payload["components"]
    return dict(
        id="901", type=3, guild_id=str(GUILD_ID), application_id=str(BOT),
        channel=dict(type=0, id=str(CHAT)), member=dict(user=dict(id=str(USER))),
        data=dict(component_type=2, custom_id=components[0]["components"][0]["custom_id"]),
        message=dict(id="902", channel_id=str(CHAT), author=dict(id=str(BOT), bot=True),
                     flags=64 if user else 0, components=components))


class RelayTests(unittest.TestCase):
    def test_sdk_components_and_wire_round_trip(self):
        for action, label in (("open", "開 Call"), ("take", "接棒開 Call"),
                              ("confirm", "確認接棒開房"), ("follow", "查看下一場"),
                              ("join", "查看入房連結")):
            with self.subTest(action=action):
                payload = click(action)
                [row] = payload["message"]["components"]
                [button] = row["components"]
                self.assertEqual(button["label"], label)
                self.assertLessEqual(len(button["custom_id"]), 100)
                self.assertNotIn("url", button)
                self.assertEqual(parse(payload, BOT), (action, CHAT if action == "open" else ROOM))
        self.assertTrue(view("join", ROOM).is_finished())

    def test_invalid_render_arguments(self):
        for args in [("other", ROOM), ("open", CHAT), ("open", ROOM, USER), ("take", ROOM, USER),
                     ("join", 0), ("join", -1), ("join", True), ("join", 2**64), ("confirm", ROOM)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                view(*args)

    def test_reject_untrusted_source(self):
        for path, value in [
            ("type", 2), ("guild_id", "1"), ("application_id", "1"), ("id", False),
            ("channel_id", OTHER), ("channel.type", False), ("channel.type", 2),
            ("channel.guild_id", "1"), ("member.user.bot", True), ("member.user.id", "0"),
            ("message.id", None), ("message.channel_id", OTHER), ("message.guild_id", "1"),
            ("message.application_id", "1"), ("message.author.id", "1"), ("message.author.bot", False),
            ("message.webhook_id", "1"), ("message.flags", 64), ("message.flags", -1),
            ("message.components", []), ("data.component_type", 3), ("data.custom_id", "legacy"),
        ]:
            with self.subTest(path=path, value=value):
                event = click()
                obj = event
                *parents, field = path.split(".")
                for parent in parents:
                    obj = obj[parent]
                obj[field] = value
                self.assertIsNone(parse(event, BOT))
        for invalid in [None, {}, [], dict(click(), data=None), dict(click(), message=[])]:
            self.assertIsNone(parse(invalid, BOT))

    def test_private_button_owner_and_channel_binding(self):
        for action in ("open", "confirm"):
            event = click(action)
            event["message"].update(webhook_id=str(BOT), flags=64 | 4096,
                                    interaction_metadata=dict(user=dict(id=str(USER))))
            self.assertIsNotNone(parse(event, BOT))
            event["member"]["user"]["id"] = "555"
            self.assertIsNone(parse(event, BOT))
            event = click(action)
            event["message"]["flags"] = 0
            self.assertIsNone(parse(event, BOT))
        for cid in (OTHER, 123):
            event = click("open")
            event["channel"]["id"] = event["message"]["channel_id"] = str(cid)
            self.assertIsNone(parse(event, BOT))

    def test_noncanonical_and_stale_buttons(self):
        for raw in ("prod:relay:join:103:0", "qa:relay:join:103:102", "qa:relay:take:0:0",
                    "qa:relay:take:0103:0", "qa:relay:take:１２３:0", "qa:relay:join:1:0:extra",
                    "qa:relay:take:18446744073709551616:0", "qa:relay:notify:103:0", None):
            with self.subTest(raw=raw):
                event = click()
                event["data"]["custom_id"] = raw
                event["message"]["components"][0]["components"][0]["custom_id"] = raw
                self.assertIsNone(parse(event, BOT))
        stale = click()
        stale["message"] = click("follow")["message"]
        self.assertIsNone(parse(stale, BOT))


class AsyncRelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_view_is_finished_and_still_renders(self):
        rendered = view("open", CHAT, USER)
        self.assertTrue(rendered.is_finished())
        self.assertFalse(rendered.is_dispatching())
        self.assertFalse(await rendered.wait())
        self.assertEqual(parse(click("open"), BOT), ("open", CHAT))
