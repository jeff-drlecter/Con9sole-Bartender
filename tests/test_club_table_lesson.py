import asyncio
from hashlib import sha256
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.card_navigation import MAIN_MENU_ID
from features import club_table
from features.club_table_lesson import TableLesson
from quick_bar_fakes import interaction
from tests.image_checks import check_png


class LessonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("features.club_table_lesson.can_play", return_value=True))
        self.player = interaction().user
        self.player.id = 777

    async def step(self, view, action):
        click = interaction(self.player)
        await getattr(view, action).callback(click)
        click.response.defer.assert_awaited_once_with()
        payload = click.edit_original_response.await_args.kwargs
        self.assertIn(MAIN_MENU_ID, {b.custom_id for b in payload["view"].children})
        self.assertFalse(payload["allowed_mentions"].to_dict()["parse"])
        click.channel.send.assert_not_called()
        click.client.get_cog.assert_not_called()
        return payload["view"], payload["content"]

    async def test_lesson_replaces_table_art_on_hit_stand_and_restart(self):
        view = TableLesson(self.player.id)
        render = self.enterContext(patch.object(club_table, "_table_png", wraps=club_table._table_png))
        pictures = []
        for action in ("show", "hit", "stand", "again"):
            click = interaction(self.player)
            click.app_permissions = SimpleNamespace(attach_files=True)
            if action == "show":
                await view.show(click)
            else:
                await getattr(view, action).callback(click)
            click.edit_original_response.assert_awaited_once()
            click.channel.send.assert_not_called()
            payload = click.edit_original_response.await_args.kwargs
            view = payload["view"]
            picture, = payload["attachments"]
            self.addCleanup(picture.close)
            self.assertEqual(picture.filename, "con9sole-21.png")
            self.assertEqual("7♣" in payload["content"], action == "stand")
            self.assertEqual("牌局已結算" in picture.description, action == "stand")
            raw = check_png(self, picture.fp.getvalue(), 880, 400)
            # A score change alone can alter the dealer half. Check the card art
            # actually sent to the PNG worker, including the second card's position.
            render.assert_called_once()
            svg, = render.call_args.args
            render.reset_mock()
            second = '<g transform="translate(533 36)">'
            self.assertEqual(svg.count('fill="url(#back)"'), int(action != "stand"))
            expected = club_table._face("7♣" if action == "stand" else None)
            self.assertIn(second + expected + "</g>", svg)
            self.assertEqual(club_table._face("7♣") in svg, action == "stand")
            # The two hands occupy separate halves of the table.
            split = len(raw) // 2
            pictures.append((sha256(raw[:split]).digest(), sha256(raw[split:]).digest()))

        initial, hit, stand, restarted = pictures
        self.assertEqual(initial[0], hit[0])
        self.assertNotEqual(initial[1], hit[1])
        self.assertNotEqual(hit[0], stand[0])
        self.assertEqual(hit[1], stand[1])
        self.assertEqual(restarted, initial)

    async def test_practice_ace_changes_value_and_reveals_only_on_settlement(self):
        lesson = TableLesson(777)
        after_hit, text = await self.step(lesson, "hit")
        self.assertIn("A♠ 6♦ 8♣（15 點）", text)
        self.assertNotIn("7♣", text)
        # A rapid repeat from the old panel cannot draw an extra card or edit it twice.
        duplicate = interaction(self.player)
        await lesson.hit.callback(duplicate)
        duplicate.edit_original_response.assert_not_awaited()
        done, text = await self.step(after_hit, "hit")
        self.assertIn("21 點", text)
        self.assertIn("玩家勝出", text)
        self.assertIn("10♥ 7♣", text)
        self.assertIn("沒有收支", text)
        self.assertNotIn(done.hit, done.children)
        restarted, text = await self.step(done, "again")
        self.assertIn("A♠ 6♦（17 點）", text)
        self.assertNotIn("7♣", text)
        self.assertIn(restarted.hit, restarted.children)

    async def test_standing_now_and_after_hit_and_unauthorised_click(self):
        for cards, outcome in ((2, "和局"), (3, "莊家勝出")):
            _, text = await self.step(TableLesson(777, cards), "stand")
            self.assertIn(outcome, text)
        lesson = TableLesson(777)
        for user, eligible in ((12, True), (777, False)):
            click = interaction()
            click.user.id = user
            with patch("features.club_table_lesson.can_play", return_value=eligible):
                await lesson.hit.callback(click)
            self.assertTrue(click.response.send_message.await_args.kwargs["ephemeral"])
            click.edit_original_response.assert_not_awaited()
            self.assertFalse(lesson.transitioning)


class TableCapacityTests(unittest.IsolatedAsyncioTestCase):
    async def test_scene_renders_never_hold_other_workers_waiting_and_cancel_keeps_slot(self):
        loop = asyncio.get_running_loop()
        started, release, completed = asyncio.Event(), Event(), asyncio.Event()
        count = 0
        def mark_started():
            nonlocal count
            count += 1
            if count == 2:
                started.set()
        def blocking_draw(*args):
            loop.call_soon_threadsafe(mark_started)
            if not release.wait(5):
                raise RuntimeError("test renderer timed out")
            return b"preview"
        drained = 0
        original_release = club_table._release_slot
        def record_release(job):
            nonlocal drained
            original_release(job)
            drained += 1
            if drained == 2:
                completed.set()

        args = SimpleNamespace(attach_files=True), ("10♥",), ("A♠", "6♦"), True, 10, 17
        with (patch.object(club_table, "_slots", BoundedSemaphore(2)),
              patch.object(club_table, "render_table", side_effect=blocking_draw),
              patch.object(club_table, "_release_slot", side_effect=record_release)):
            jobs = [asyncio.create_task(club_table.illustrated_file(*args)) for _ in range(2)]
            try:
                await asyncio.wait_for(started.wait(), 3)
                jobs[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await jobs[0]
                self.assertIsNone(await asyncio.wait_for(club_table.illustrated_file(*args), 1))
                self.assertEqual(count, 2)
            finally:
                release.set()
                await asyncio.gather(*jobs, return_exceptions=True)
                await asyncio.wait_for(completed.wait(), 3)
            picture = await club_table.illustrated_file(*args)
            self.assertIsNotNone(picture)
            picture.close()
