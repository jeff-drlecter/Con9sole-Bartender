import unittest
from unittest.mock import patch

from core.squad_modes import PLAN_MODES
from features import community_game as games


class CommunityGameTest(unittest.TestCase):
    def test_exact_aliases_in_either_direction(self):
        pairs = [
            ("　ＦＣ２７ ", "EA  Sports FC"), ("燕雲十六聲", "WWM"),
            ("Where Winds Meet", "燕雲"), ("聯盟戰棋 TFT", "tft"),
            ("Monster Hunter Wilds", "魔物獵人"), ("2K27", "NBA 2K"),
            ("GTA Online", "GTA"), ("GTA VI", "GTA6"),
        ]
        for left, right in pairs:
            with self.subTest(left=left):
                self.assertTrue(games.same_game(left, right))
                self.assertTrue(games.same_game(right, left))
        for label in PLAN_MODES:
            self.assertTrue(games.same_game(label, label), label)

    def test_no_fuzzy_match_or_unknown_bucket(self):
        for value in (None, [], 123, "", "   ", "other", "FC / WWM", "新遊戲", "FC" + " " * 100):
            self.assertFalse(games.same_game(value, value))
            self.assertFalse(games.same_game(value, "FC"))
        for left, right in (("FC", "TFT"), ("FC 27", "FC 28"), ("GTA VI", "GTA Online"),
                            ("MH", "WWM"), ("FC 27", "FC 27 公會"), ("FC", "FC\u200b")):
            self.assertFalse(games.same_game(left, right))

    def test_ambiguous_alias_stays_unavailable(self):
        with patch.dict(games.TITLES, {"Monster Hunter": ("FC", "ＦＣ")}):
            self.assertIsNone(games._families()["fc"])
