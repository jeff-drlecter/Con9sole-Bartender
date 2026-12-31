"""Phase one uses only the bundled module, including in the cold-start child."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from unittest.mock import MagicMock, patch

if __name__ == "__main__":
    from resident_gateway_trial import budget, offline
    sys.addaudithook(offline)
    sandbox = tempfile.TemporaryDirectory()
    os.environ.clear()
    os.environ.update(DRINK_DATA_DIR=sandbox.name, PYTHON_DOTENV_DISABLED="1")

from features import menu_search as search
from features.menu_search import BundledRank as Rank, SearchMatch, _rank_matches
from quick_bar_fakes import interaction


class ImageRankTests(unittest.TestCase):
    def test_fixed_modes_match_reviewed_scores_for_every_pair(self):
        from rank_lab.handoff import A, B, ROOT, verified
        domain = [SearchMatch(score, " → ".join(["x"] * (d + 1)), None)
                  for score in (1, 2, 3) for d in range(8)]
        for mode, receipt in ((Rank.ORIGINAL, A), (Rank.SHALLOW_FIRST, B)):
            weights = verified(receipt, (ROOT / Path(receipt.path).name).read_bytes())
            for i, j in product(range(24), repeat=2):
                # The actual menu always supplies a descending, score-sorted shortlist.
                pair = sorted((i, j), key=lambda k: -domain[k].score)
                expected = sorted(pair, key=lambda k: -weights[k])
                self.assertEqual(_rank_matches([domain[k] for k in pair], mode),
                                 [domain[k] for k in expected])

    def test_invalid_inputs_keep_original(self):
        pair = [SearchMatch(2, "x → y", None), SearchMatch(2, "x", None)]
        for version in (None, "B", b"B", 1, {"active": "B"}, object()):
            self.assertIs(_rank_matches(pair, version), pair)
        for batch in (pair * 3, pair + [SearchMatch(0, "x", None)],
                      pair + [SearchMatch(2, " → " * 8, None)]):
            self.assertIs(_rank_matches(batch, Rank.SHALLOW_FIRST), batch)

    def test_cold_process_ignores_stale_selection(self):
        # Simulate prior in-memory B and a restored marker. No tests on the child's path.
        with tempfile.TemporaryDirectory() as folder, patch.object(search, "_IMAGE_RANK", Rank.SHALLOW_FIRST):
            Path(folder, "rank.json").write_text('{"active":"B"}')
            code = """
import sys
sys.path.insert(0, sys.argv[1])
from features import menu_search as m
items = m._matches('我的', 'neutral')
if (m._IMAGE_RANK is not m.BundledRank.ORIGINAL or
        m._rank_matches(items, m._IMAGE_RANK) is not items or
        m._rank_matches(items, m.BundledRank.SHALLOW_FIRST) == items):
    raise SystemExit('unexpected initial rank')
"""
            subprocess.run([sys.executable, "-I", "-B", "-c", code,
                            str(Path(search.__file__).resolve().parents[1])],
                           env={"DRINK_DATA_DIR": folder, "PYTHON_DOTENV_DISABLED": "1",
                                "RESIDENT_RANK": "B"}, cwd=folder, check=True, timeout=15)


class ImageRankEntryTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_search_keeps_private_buttons_and_falls_back(self):
        from cogs.menu import Menu
        from features.menu_views import QuickBarView
        with patch("cogs.menu.init_stats_db"):
            cog = Menu(MagicMock())
        button = next(b for b in QuickBarView(cog).children if b.item.id == "menu_search")

        async def submit():
            event = interaction()
            await button.callback(event)
            event.response.send_modal.assert_awaited_once()
            modal = event.response.send_modal.await_args.args[0]
            modal.query._value = "我的"
            result = interaction()
            await modal.on_submit(result)
            result.response.send_message.assert_awaited_once()
            result.followup.send.assert_not_awaited()
            sent = result.response.send_message.await_args
            self.assertTrue(sent.kwargs["ephemeral"])
            self.assertFalse(sent.kwargs["allowed_mentions"].to_dict()["parse"])
            return sent.args[0].splitlines(), sorted(b.custom_id for b in sent.kwargs["view"].children)

        original, buttons = await submit()
        self.assertEqual(len(original), 5)
        self.assertIn("排行榜", original[2])
        with patch.object(search, "_IMAGE_RANK", Rank.SHALLOW_FIRST):
            self.assertEqual(await submit(), ([original[i] for i in (0, 1, 3, 4, 2)], buttons))
        with patch.object(search, "_IMAGE_RANK", "B"):
            self.assertEqual(await submit(), (original, buttons))
        self.assertEqual(await submit(), (original, buttons))


if __name__ == "__main__":
    with sandbox:
        if sys.argv[1:] == ["--limited"]:
            budget("bundled-start")
        result = unittest.main(argv=[sys.argv[0]], exit=False)
        if not result.result.wasSuccessful() or result.result.testsRun < 4:
            raise SystemExit(1)
        if sys.argv[1:] == ["--limited"]:
            budget("bundled-end")
