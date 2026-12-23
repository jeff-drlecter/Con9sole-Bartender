import asyncio
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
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
        with patch.object(club_table.resvg_py, "svg_to_bytes") as render:
            with self.assertRaises(ValueError):
                picture("bad♥")
            render.assert_not_called()

    async def test_dice_delivery_and_denial(self):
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
