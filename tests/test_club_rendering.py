import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import sys
import unittest
from unittest.mock import patch

import discord

from features import card_art, club_table
from tests.image_checks import check_jpeg, check_png


class BundledArt(unittest.TestCase):
    def test_all_reviewed_banners(self):
        sizes = dict.fromkeys(("harbour", "arena", "jade", "lounge"), (1200, 300))
        sizes.update(dict.fromkeys(("classic", "arcade", "coast"), (960, 240)))
        sizes.update(welcome=(856, 107), assistant=(768, 256))
        self.assertEqual(sizes.keys(), card_art.BANNER_DESCRIPTIONS.keys())
        for style, size in sizes.items():
            with self.subTest(style=style):
                embed = discord.Embed()
                self.assertIsNone(card_art.banner_file(embed, style, discord.Permissions.none()))
                self.assertFalse(embed.image.url)
                file = card_art.banner_file(embed, style, discord.Permissions.all())
                self.assertEqual(file.fp.getvalue(), (card_art.BANNER_DIR / (style + ".jpg")).read_bytes())
                check_jpeg(self, file.fp.getvalue(), *size)

    def test_unexpected_asset_keeps_text(self):
        welcome = (card_art.BANNER_DIR / "welcome.jpg").read_bytes()
        other = (card_art.BANNER_DIR / "lounge.jpg").read_bytes()
        self.addCleanup(card_art._banner_bytes.cache_clear)
        with TemporaryDirectory() as directory, patch.object(card_art, "BANNER_DIR", Path(directory)):
            for payload in (None, welcome[:-2], welcome[:2000]+b"X"+welcome[2001:], other):
                if payload is not None:
                    Path(directory, "welcome.jpg").write_bytes(payload)
                card_art._banner_bytes.cache_clear()
                embed = discord.Embed(description="keep me")
                with self.assertLogs("features.card_art", level="ERROR"):
                    self.assertIsNone(card_art.banner_file(embed, "welcome", discord.Permissions.all()))
                self.assertFalse(embed.image.url)
                self.assertEqual(embed.description, "keep me")


class TablePictures(unittest.IsolatedAsyncioTestCase):
    def test_faces_back_and_reveal(self):
        def picture(card, hidden=True):
            return club_table.render_table((card,), ("A♠", "6♦"), hidden, 10, 17)

        faces = {sha256(picture(rank+suit)).digest()
                 for rank in (*"A23456789JQK", "10") for suit in "♥♦♠♣"}
        self.assertEqual(len(faces), 52)
        self.assertNotEqual(picture("10♥"), picture("10♥", False))
        self.assertEqual(picture("10♥"), picture("10♥"))
        with patch.object(club_table, "_table_png") as render:
            with self.assertRaises(ValueError):
                picture("bad♥")
            render.assert_not_called()

    async def test_table_worker_has_only_visible_art_and_failure_is_text_only(self):
        perms = discord.Permissions.all()
        with patch.object(club_table.subprocess, "run", side_effect=subprocess.TimeoutExpired("draw", 2)) as run:
            with self.assertLogs("features.club_table", level="WARNING"):
                self.assertIsNone(await club_table.illustrated_file(perms, ("2♥",), ("8♦", "6♦"), True, 2, 14))
            run.assert_called_once()
            args, options = run.call_args
            self.assertEqual(args[0], [sys.executable, "-IB", "-c", club_table._TABLE_WORKER])
            self.assertEqual(options["env"], {})
            self.assertFalse(options.get("shell"))
            self.assertEqual(options["timeout"], 2)
            self.assertTrue(options["check"])
            self.assertTrue(options["input"].startswith(b"<svg "))
            self.assertNotIn(b"<image", options["input"])
            self.assertNotIn(b"href", options["input"])
        with patch.object(club_table.subprocess, "run") as run:
            run.return_value.stdout = b"not a PNG"
            with self.assertRaises(ValueError):
                club_table.render_table(("2♥",), ("8♦", "6♦"), True, 2, 14)

    async def test_two_real_workers_match_reference(self):
        args = (("2♥",), ("8♦", "6♦"), True, 2, 14)
        perms = discord.Permissions.all()
        with patch.object(club_table, "_table_png", side_effect=lambda svg: club_table.resvg_py.svg_to_bytes(
                svg_string=svg, skip_system_fonts=True)):
            reference = club_table.render_table(*args)
        files = await asyncio.gather(*(club_table.illustrated_file(perms, *args) for _ in range(2)))
        for file in files:
            self.assertEqual(file.fp.getvalue(), reference)
            file.close()

    def test_largest_table_stays_within_worker_input_limit(self):
        cards = ("10♥",) * 12
        with patch.object(club_table, "_table_png", side_effect=lambda svg: svg.encode("ascii")):
            self.assertLessEqual(len(club_table.render_table(cards, cards, False, 99, 99)), 65536)

    def test_dice_cache_checks_values_and_preserves_order(self):
        club_table._dice_png.cache_clear()
        self.addCleanup(club_table._dice_png.cache_clear)
        first = club_table.render_dice((1, 2))
        self.assertIs(first, club_table.render_dice([1, 2]))
        for invalid in ((True, 2), (1.0, 2)):
            with self.assertRaises(ValueError):
                club_table.render_dice(invalid)
        self.assertNotEqual(first, club_table.render_dice((2, 1)))
        self.assertLessEqual(club_table._dice_png.cache_info().maxsize, 48)

    async def test_dice_delivery_and_denial(self):
        club_table._dice_png.cache_clear()
        self.addCleanup(club_table._dice_png.cache_clear)
        perms = discord.Permissions.all()
        for rolls in ((3, 3), (6, 1), (1, 6), (2, 4, 5)):
            file = await club_table.dice_file(perms, rolls)
            self.assertEqual(file.filename, "con9sole-dice.png")
            self.assertIn("、".join(map(str, rolls)), file.description)
            check_png(self, file.fp.getvalue(), 720, 220)
        with patch.object(club_table.resvg_py, "svg_to_bytes", side_effect=ValueError) as render:
            self.assertIsNone(await club_table.dice_file(discord.Permissions.none(), (1, 2)))
            render.assert_not_called()
            with self.assertLogs("features.club_table", level="WARNING"):
                self.assertIsNone(await club_table.dice_file(perms, (1, 2)))
            render.assert_called_once()
        for bad in ((True, 2), (0, 6), (1,), (1, 2, 7)):
            with self.assertRaises(ValueError):
                club_table.render_dice(bad)

    async def test_immediately_completed_jobs_return_capacity_before_next_click(self):
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        done.set_result(b"fixture")
        with patch.object(loop, "run_in_executor", return_value=done):
            for _ in range(4):
                file = await club_table.dice_file(discord.Permissions.all(), (3, 5))
                self.assertIsNotNone(file)
                file.close()
