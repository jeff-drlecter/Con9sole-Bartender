import unittest
from unittest.mock import patch

import config
from scripts import forum_hearts as hearts


class ForumHearts(unittest.TestCase):
    def setUp(self):
        self.writes = []
        self.channels = {
            str(cid): dict(id=str(cid), guild_id=hearts.GUILD, type=15, name="Other",
                           default_reaction_emoji=hearts.HEART)
            for cid in config.GAME_GUIDE_FORUM_IDS | {config.PLAYTEST_FORUM_ID, config.TEMPLATE_FORUM_ID}
        }
        for cid, (name, reaction) in hearts.BEFORE.items():
            self.channels[str(cid)].update(name=name, default_reaction_emoji=reaction)
        self.channels[str(config.TEMPLATE_FORUM_ID)]["default_reaction_emoji"] = None
        self.enterContext(patch.object(hearts.time, "sleep"))

    def call(self, method, path, body=None):
        if path == f"guilds/{hearts.GUILD}/channels":
            self.assertEqual(method, "GET")
            return list(self.channels.values())
        self.assertTrue(path.startswith("channels/"))
        cid = path.split("/")[1]
        if method != "GET":
            self.assertEqual(method, "PATCH")
            self.assertEqual(body, {"default_reaction_emoji": {"emoji_id": None, "emoji_name": "❤️"}})
            self.writes.append(int(cid))
            self.channels[cid].update(body)
        return self.channels[cid]

    def test_only_drift_and_replay(self):
        changes = hearts.plan(self)
        self.assertFalse(self.writes)
        self.assertEqual(len(changes), 4)
        self.assertEqual(hearts.apply(self, hearts.digest(changes)), 4)
        self.assertCountEqual(self.writes, hearts.BEFORE)
        self.assertEqual(hearts.apply(self, hearts.digest([])), 0)
        self.assertEqual(len(self.writes), 4)

    def test_fail_closed_on_wrong_approval_or_inventory(self):
        approval = hearts.digest(hearts.plan(self))
        with self.assertRaises(ValueError):
            hearts.apply(self, "stale")
        for key, value in (("type", 0), ("name", "reused"), ("guild_id", "1"),
                           ("default_reaction_emoji", {"emoji_name": "⭐"})):
            with patch.dict(self.channels[str(min(hearts.BEFORE))], {key: value}), self.assertRaises(ValueError):
                hearts.apply(self, approval)
        self.assertFalse(self.writes)
