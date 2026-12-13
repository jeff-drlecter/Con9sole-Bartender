import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import config
from features import recognition as store
from features.member_keepsake import shareable_card
from quick_bar_fakes import interaction

GUILD = config.GUILD_ID
GUIDE = min(config.GAME_GUIDE_FORUM_IDS)


class RecognitionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "STATS_DB", root / "stats.db"))

    def test_concurrent_repeat_unlike_and_restart(self):
        pair = GUILD, 100, 200
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(lambda _: store.set_player_like(*pair, True), range(15))), 1)
        self.assertTrue(store.player_liked(*pair))
        store.initialize.__wrapped__()  # schema boot again on the same file
        self.assertEqual(store.counts(GUILD, 200), (1, 0))
        self.assertTrue(store.set_player_like(*pair, False))
        self.assertFalse(store.set_player_like(*pair, False))
        self.assertFalse(store.player_liked(*pair))
        self.assertTrue(store.set_player_like(*pair, True))
        store.set_player_like(GUILD, 200, 100, True)
        self.assertEqual(store.counts(GUILD, 100), (1, 0))
        self.assertEqual(store.counts(GUILD, 200), (1, 0))

    def test_invalid_scope_and_self(self):
        for pair in ((GUILD, 1, 1), (GUILD + 1, 1, 2), (GUILD, 0, 1)):
            with self.assertRaises(ValueError):
                store.set_player_like(*pair, True)
        for forum, actor in ((GUIDE, 2), (config.TEMPLATE_FORUM_ID, 1)):
            with self.assertRaises(ValueError):
                store.add_work_like(GUILD, forum, 5, actor, 2)
        self.assertEqual(store.counts(GUILD, 2), (0, 0))

    def test_each_starter_independent_of_player_and_other_works(self):
        store.set_player_like(GUILD, 1, 2, True)
        for forum, thread in ((GUIDE, 4), (config.PLAYTEST_FORUM_ID, 5)):
            self.assertTrue(store.add_work_like(GUILD, forum, thread, 1, 2))
            self.assertFalse(store.add_work_like(GUILD, forum, thread, 1, 2))
        store.add_work_like(GUILD, GUIDE, 4, 3, 2)
        self.assertEqual(store.counts(GUILD, 2), (1, 3))
        self.assertTrue(store.remove_work_like(GUILD, 4, 3))
        self.assertFalse(store.remove_work_like(GUILD, 4, 3))
        store.add_work_like(GUILD, GUIDE, 4, 3, 2)
        self.assertTrue(store.clear_work_likes(GUILD, 4))
        self.assertFalse(store.clear_work_likes(GUILD, 4))
        self.assertEqual(store.counts(GUILD, 2), (1, 1))

    async def test_share_and_lookup_show_totals_only_and_degrade_on_failure(self):
        member = SimpleNamespace(id=2, display_name="Player")
        store.set_player_like(GUILD, 123456, 2, True)
        store.add_work_like(GUILD, config.PLAYTEST_FORUM_ID, 555555, 123456, 2)
        for showcase in (False, True):
            card, _ = await shareable_card(None, GUILD, member, interaction(), showcase=showcase)
            field, = [f for f in card.fields if f.name == "社群認同"]
            self.assertIn("玩家讚好 **1** 人", field.value)
            self.assertIn("作品獲讚 **1** 次", field.value)
            for private in ("123456", "555555", "XP", "俱樂部幣", str(config.PLAYTEST_FORUM_ID)):
                self.assertNotIn(private, str(card.to_dict()))
        with patch.object(store, "counts", side_effect=sqlite3.OperationalError), self.assertLogs("features.member_keepsake"):
            card, _ = await shareable_card(None, GUILD, member, interaction())
        self.assertNotIn("社群認同", str(card.to_dict()))
