"""Synthetic Discord snapshots only. No gateway, HTTP or credentials."""

import unittest
from copy import deepcopy

from features.qa_layout import (
    CHAT_CATEGORY_ID, CHAT_HUBS, GAME_ROLES, GUILD_ID, HUB_CATEGORY_ID, SAMPLE_IDS,
)
from scripts.qa_game_access import access_changes

GUILD = str(GUILD_ID)
CHAT, OTHER_CHAT = list(CHAT_HUBS)[:2]
HUB, OTHER_HUB = CHAT_HUBS[CHAT], CHAT_HUBS[OTHER_CHAT]
ORIGINAL, OTHER = str(GAME_ROLES[HUB]), str(GAME_ROLES[OTHER_HUB])
SERIES, NEW, EXTRA = "4001", "4002", "4003"
VIEW, CONNECT, SEND = 1 << 10, 1 << 20, 1 << 11
CALL = VIEW | CONNECT


def overwrite(role, allow=0, deny=0, kind=0):
    return {"id": role, "type": kind, "allow": str(allow), "deny": str(deny)}


def channel(key, kind=0, parent=CHAT_CATEGORY_ID, *entries):
    return {"id": str(key), "type": kind, "guild_id": GUILD, "parent_id": str(parent),
            "permission_overwrites": list(entries)}


class GameAccessTests(unittest.TestCase):
    def setUp(self):
        self.channels = [
            channel(CHAT, 0, CHAT_CATEGORY_ID, overwrite(ORIGINAL, VIEW | SEND)),
            channel(HUB, 2, HUB_CATEGORY_ID, overwrite(GUILD, VIEW, SEND),
                    overwrite(ORIGINAL, SEND, CALL), overwrite("6001", CALL, kind=1)),
            channel("1001", 5), channel("1002", 15), channel("1003"),
        ]
        self.roles = [{"id": key, "managed": False, "permissions": "0"}
                      for key in (GUILD, ORIGINAL, SERIES, NEW, EXTRA, OTHER)]
        self.options = [{"id": "2001", "role_ids": [EXTRA, ORIGINAL], "channel_ids": ["1002"]},
                        {"id": "2002", "role_ids": []}, {"id": "2003", "role_ids": [OTHER]}]
        self.onboarding = {"guild_id": GUILD, "prompts": [{"options": self.options}]}
        self.versions = [{"role": ORIGINAL, "hub": str(HUB), "guide": "1002", "option": "2001"},
                         {"role": NEW, "guide": "1003", "option": "2002"}]
        self.game = {"chat": str(CHAT), "role": SERIES, "updates": "1001", "versions": self.versions}
        self.args = [GUILD_ID, self.channels, self.roles, self.onboarding, [self.game]]

    def test_series_versions_and_noop_after_applying(self):
        snapshot = deepcopy(self.args)
        changes = access_changes(*self.args)
        self.assertEqual(self.args, snapshot)
        self.assertEqual(changes[-2:], [
            {"kind": "option", "option": "2001", "before": [EXTRA, ORIGINAL],
             "after": [EXTRA, ORIGINAL, SERIES]},
            {"kind": "option", "option": "2002", "before": [], "after": [SERIES, NEW]},
        ])
        by_channel = {item["id"]: item["permission_overwrites"] for item in self.channels}
        grants = {str(CHAT): SERIES, "1001": SERIES, "1002": ORIGINAL, "1003": NEW, str(HUB): ORIGINAL}
        self.assertEqual(len(changes), 13)
        for change in changes:
            if change["kind"] == "option":
                option = next(item for item in self.options if item["id"] == change["option"])
                option["role_ids"] = change["after"]
                continue
            entries = by_channel[change["channel"]]
            target = change["role"]
            previous = next((row for row in entries if row["id"] == target), None)
            if previous:
                self.assertEqual(change["before"], {k: previous[k] for k in ("allow", "deny")})
                previous.update(change["after"])
            else:
                self.assertIsNone(change["before"])
                entries.append({"id": target, "type": 0, **change["after"]})
        for key, entries in by_channel.items():
            mask = CALL if key == str(HUB) else VIEW
            self.assertEqual([row["id"] for row in entries if not row["type"] and int(row["allow"]) & mask],
                             [grants[key]])
            self.assertIn(overwrite(GUILD, 0, mask | (SEND if key == str(HUB) else 0)), entries)
        self.assertIn(overwrite(ORIGINAL, SEND), by_channel[str(CHAT)])
        self.assertIn(overwrite(ORIGINAL, CALL | SEND), by_channel[str(HUB)])
        self.assertIn(overwrite("6001", CALL, kind=1), by_channel[str(HUB)])
        self.assertEqual(access_changes(*self.args), [])

    def test_each_fixed_call_belongs_to_its_original_game(self):
        channels = []
        roles = [self.roles[0]]
        games = []
        expected = {}
        for chat, hub in CHAT_HUBS.items():
            role = str(GAME_ROLES[hub])
            channels.extend([channel(chat), channel(hub, 2, HUB_CATEGORY_ID)])
            roles.append({"id": role, "managed": False, "permissions": "0"})
            games.append({"chat": str(chat), "role": role, "versions": [{"role": role, "hub": str(hub)}]})
            expected[str(chat)] = (role, str(VIEW))
            expected[str(hub)] = (role, str(CALL))
        changes = access_changes(GUILD_ID, channels, roles, None, games)
        self.assertEqual(len(changes), 4 * len(CHAT_HUBS))
        self.assertEqual({c["channel"]: (c["role"], c["after"]["allow"])
                          for c in changes if c["role"] != GUILD}, expected)

    def test_one_role_no_implicit_channels_or_onboarding(self):
        game = {"chat": str(CHAT), "role": ORIGINAL, "versions": [{"role": ORIGINAL}]}
        self.assertEqual(access_changes(GUILD_ID, self.channels[:1], self.roles, None, [game]), [
            {"kind": "permission", "channel": str(CHAT), "role": GUILD, "before": None,
             "after": {"allow": "0", "deny": str(VIEW)}},
        ])
        game["versions"][0]["option"] = "2002"
        self.args[-1] = [game]
        self.assertEqual(access_changes(*self.args)[-1]["after"], [ORIGINAL])

    def test_fail_closed(self):
        cases = [
            ((0,), GUILD_ID + 1), ((1, 0, "guild_id"), "99"), ((1, 1, "type"), 0),
            ((1, 0, "parent_id"), str(HUB_CATEGORY_ID)), ((1, 1, "parent_id"), "999"),
            ((1, 0, "permission_overwrites"), None), ((1, 0, "type"), False),
            ((1, 1, "permission_overwrites", 0, "allow"), "01"),
            ((1, 1, "permission_overwrites", 0, "allow"), "16"),
            ((1, 1, "permission_overwrites", 0, "type"), 2),
            ((1, 1, "permission_overwrites", 0, "deny"), str(VIEW)),
            ((1, 1, "permission_overwrites", 1, "allow"), "16"),
            ((1, 1, "permission_overwrites", 2, "id"), SERIES),
            ((2, 1, "managed"), True), ((2, 1, "permissions"), "8"),
            ((2, 3, "permissions"), str(CONNECT)), ((2, 3, "permissions"), str(1 << 62)),
            ((3,), None), ((3, "guild_id"), "99"), ((3, "prompts", 0, "options", 0, "role_ids"), [OTHER]),
            ((3, "prompts", 0, "options", 1, "id"), "2001"),
            ((4, 0, "chat"), str(OTHER_CHAT)), ((4, 0, "chat"), str(CHAT) + "0"),
            ((4, 0, "role"), ORIGINAL), ((4, 0, "role"), GUILD), ((4, 0, "role"), OTHER),
            ((4, 0, "updates"), str(CHAT)), ((4, 0, "versions"), []),
            ((4, 0, "versions", 0, "role"), EXTRA), ((4, 0, "versions", 0, "hub"), str(OTHER_HUB)),
            ((4, 0, "versions", 1, "role"), ORIGINAL), ((4, 0, "versions", 1, "guide"), "1002"),
            ((4, 0, "versions", 1, "option"), "2001"), ((4, 0, "versions", 1, "option"), "2004"),
        ]
        for path, value in cases:
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                args = deepcopy(self.args)
                obj = args
                for key in path[:-1]:
                    obj = obj[key]
                obj[path[-1]] = value
                access_changes(*args)

    def test_other_role_conflicts_and_duplicates(self):
        for extra in (overwrite(EXTRA, CONNECT), overwrite(OTHER, VIEW), overwrite("9999"),
                      overwrite(ORIGINAL), overwrite(GUILD)):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                channels = deepcopy(self.channels)
                channels[1]["permission_overwrites"].append(extra)
                access_changes(GUILD_ID, channels, self.roles, self.onboarding, [self.game])
        self.channels[1]["permission_overwrites"].append(overwrite(EXTRA, SEND, CONNECT))
        self.assertFalse(any(row.get("role") == EXTRA for row in access_changes(*self.args)))

    def test_reserved_channel_and_cross_game_collision(self):
        self.channels.append(channel(OTHER_CHAT))
        self.args[-1].append({"chat": str(OTHER_CHAT), "role": SERIES, "versions": [{"role": OTHER}]})
        with self.assertRaises(ValueError):
            access_changes(*self.args)
        self.args[-1][-1]["role"] = OTHER
        self.assertTrue(access_changes(*self.args))
        sample = str(next(iter(SAMPLE_IDS)))
        self.channels.append(channel(sample))
        self.game["updates"] = sample
        with self.assertRaises(ValueError):
            access_changes(*self.args)
