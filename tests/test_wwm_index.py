"""Offline WWM index, native Follow and publisher loop against persisted receipts."""
from datetime import datetime
import json
import unittest
from unittest.mock import MagicMock, patch

import discord

from cogs import gta_translation as pilot
from core import automatic_updates as feeds
from core.automatic_receipts import AutomaticReceipts
from core.gta_translation import HONG_KONG
from core.sqlite_storage import connect_sqlite
from features import automatic_updates as publisher
import test_automatic_updates as fixtures


ROOT = feeds.HMT_URL + "official/"
PATCH = ROOT + "BlossomsinBloomPatchNotes.html"
OVERVIEW = ROOT + "Jiangnan1225.html"
PATCH_TITLE = "12月25日2.5版本調整與修復公告"
OVERVIEW_TITLE = "「陌上花正好」12月25日2.5.2版本內容一覽"
APPEARANCE = "12月25日2.5版本全新外觀一覽"
DAY = datetime(2026, 12, 25, tzinfo=HONG_KONG).timestamp()
NOW = DAY + 86400
CHANNEL = feeds.DESTINATIONS[feeds.HMT]


def row(url, title, day="12.25"):
    return (f'<a href="{url}" title="{title}"><p class="news_text">2026年12月10日累積修復。</p>'
            f'<p class="date_day">{day}</p><p class="date_year">2026</p></a>')


def index(*rows):
    return ('<ul class="news_list">' + ''.join(rows) + '</ul>').encode()


ARCHIVE = index(row(PATCH, PATCH_TITLE), row(OVERVIEW, OVERVIEW_TITLE))


class IndexTests(unittest.TestCase):
    def test_verified_index_only_and_old_formats_unchanged(self):
        old = [ROOT + "1218update.html", ROOT + "1206patchnotes.html"]
        html = index(row(PATCH, PATCH_TITLE), row(OVERVIEW, OVERVIEW_TITLE),
                     row(ROOT + "1225appearance.html", APPEARANCE),
                     row(ROOT + "UnknownPatchNotes.html", PATCH_TITLE),
                     row(PATCH.replace("/official/", "/event/"), PATCH_TITLE),
                     row(PATCH.replace(".com/", ".com.invalid/"), PATCH_TITLE),
                     row(PATCH, APPEARANCE), row(OVERVIEW, PATCH_TITLE),
                     row(PATCH, PATCH_TITLE, "12.24"), row(OVERVIEW, OVERVIEW_TITLE, "12.32"),
                     row(old[0], "版本內容一覽", "12.18"), row(old[1], "更新公告", "12.06"))
        items = feeds.hmt_notices(html + row(PATCH, PATCH_TITLE).encode())
        self.assertEqual([x.url for x in items], [PATCH, OVERVIEW, *old])
        for item in items[:2]:
            self.assertEqual(item.keys, (item.url,))
            self.assertEqual(item.published, DAY)
        self.assertIn("wwmhmt:2026-12-10", items[2].keys)


class PublisherTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.AutomaticFlow.setUp
    original = fixtures.AutomaticFlow.original

    def rows(self, query):
        with connect_sqlite(self.path) as db:
            return db.execute(query).fetchall()

    def restart(self):
        self.store = self.cog.automatic = AutomaticReceipts(self.path, NOW + 4000)

    async def scan(self, raw, now):
        self.channel.id = CHANNEL
        session = MagicMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = 200
        response.content = MagicMock()
        response.content.iter_chunked.return_value.__aiter__.return_value = [raw]
        fetch = publisher.fetch

        async def read(_, name, store):
            return await fetch(session, name, store) if name == feeds.HMT else []

        with patch.object(publisher, "fetch", side_effect=read), patch.object(pilot.time, "time", return_value=now):
            await self.cog.poll_publishers.coro(self.cog)
        session.get.assert_called_once()
        self.assertEqual(session.get.call_args.args, (feeds.HMT_URL,))

    async def publish(self, now):
        with patch.object(pilot.time, "time", return_value=now):
            await self.cog.publish_notices.coro(self.cog)

    async def follow(self, url, now, sequence=0):
        self.channel.id = CHANNEL
        msg = self.original("Patch notes\nThis update fixes several issues for all players.\n" + url)
        msg.created_at = datetime.fromtimestamp(now, HONG_KONG)
        msg.id = msg.reference.message_id = discord.utils.time_snowflake(msg.created_at) + sequence
        self.messages.append(msg)
        with patch.object(pilot.time, "time", return_value=now):
            await self.cog.on_message(msg)
        return msg

    async def test_preexisting_cutoff_no_alias_never_queues_archive(self):
        legacy = fixtures.notice()
        self.store.observe(legacy, now=fixtures.NOW)
        key, _, parent, _ = self.store.next(fixtures.NOW + 601)
        self.assertTrue(self.store.claim_send(key, parent))
        self.store.finish(key, "sent", from_stage="posting", message=77)
        sent = self.rows("SELECT * FROM auto_news WHERE stage='sent'")
        owners = self.rows("SELECT * FROM fc27_delivery_owner")
        self.assertTrue(sent)
        self.restart()
        self.assertLess(self.store.started, DAY)
        cutoff = self.store.started
        for url in (PATCH, OVERVIEW):
            self.assertFalse(self.store.seen(CHANNEL, url))
        for step in range(3):
            if step == 2:
                self.restart()
            now = NOW + 5000 * step
            await self.scan(ARCHIVE, now)
            records = self.rows("SELECT packet,stage FROM auto_news WHERE stage!='sent'")
            self.assertCountEqual([(json.loads(p)["url"], stage) for p, stage in records],
                                  [(PATCH, "baseline"), (OVERVIEW, "baseline")])
            self.assertTrue(all(self.store.seen(CHANNEL, url) for url in (PATCH, OVERVIEW)))
            await self.publish(now + 700)
            self.assertEqual(sent, self.rows("SELECT * FROM auto_news WHERE stage='sent'"))
            self.assertEqual(owners, self.rows("SELECT * FROM fc27_delivery_owner"))
            self.assertEqual(self.store.started, cutoff)
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_delayed_follow_before_and_after_archive(self):
        await self.follow(PATCH + "?utm_source=discord#notes", NOW)
        self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("baseline",)])
        await self.scan(ARCHIVE, NOW)
        await self.follow(OVERVIEW, NOW, 1)
        self.restart()
        await self.publish(NOW + 5000)
        self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("baseline",)] * 2)
        self.assertEqual(self.rows("SELECT * FROM posts"), [])
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_unrelated_same_day_legacy_update_still_delivers(self):
        url = ROOT + "1225update.html"
        await self.scan(index(row(PATCH, PATCH_TITLE), row(url, PATCH_TITLE)), NOW)
        await self.publish(NOW + 601)
        self.channel.send.assert_awaited_once()
        self.assertIn(url, self.channel.send.await_args.args[0])
        self.assertEqual(self.rows("SELECT count(*) FROM auto_news WHERE stage='baseline'"), [(1,)])

    async def test_archived_roundup_keeps_own_receipt_without_joining_articles(self):
        for follow_first in (False, True):
            with self.subTest(follow_first=follow_first):
                self.setUp()
                if not follow_first:
                    await self.scan(ARCHIVE, NOW)
                msg = await self.follow(PATCH + "\n" + OVERVIEW + "?ref=discord", NOW)
                await self.scan(ARCHIVE, NOW)
                self.restart()
                await self.publish(NOW + 5000)
                self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("baseline",)] * 3)
                self.assertEqual(self.rows("SELECT count(DISTINCT news) FROM auto_alias"), [(3,)])
                self.assertTrue(self.store.seen(CHANNEL, "follow:" + str(msg.id)))
                self.cog.translate_reviewed.assert_not_awaited()
                self.channel.send.assert_not_awaited()

    async def test_pending_follow_from_before_slug_support_is_checked_before_translation(self):
        for links in (PATCH, OVERVIEW, PATCH + "\n" + OVERVIEW + "?ref=discord"):
            with self.subTest(links=links):
                self.setUp()
                # An older worker stored only the Follow ID, without a website alias.
                with patch.dict(feeds.HMT_ARTICLES, clear=True):
                    msg = await self.follow(links, NOW)
                self.assertEqual(self.rows("SELECT alias FROM auto_alias"), [("follow:" + str(msg.id),)])
                self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("pending",)])
                self.restart()
                await self.scan(ARCHIVE, NOW + 60)
                await self.publish(NOW + 601)
                self.restart()
                await self.scan(ARCHIVE, NOW + 5000)
                await self.publish(NOW + 6000)
                self.cog.translate_reviewed.assert_not_awaited()
                self.channel.send.assert_not_awaited()
                self.assertCountEqual(self.rows("SELECT stage FROM auto_news"),
                                      [("baseline",), ("baseline",), ("held",)])
                self.assertEqual(self.rows("SELECT count(*) FROM posts"), [(0,)])

    async def test_mixed_follow_is_not_classified_as_an_archive(self):
        for other in (ROOT + "1226update.html", ROOT + "News.html"):
            with self.subTest(other=other):
                self.setUp()
                msg = await self.follow(PATCH + "\n" + other, NOW)
                item = publisher.from_follow(msg, NOW)
                self.assertEqual(item.keys, ("follow:" + str(msg.id),))
                self.assertEqual(item.follow_kind, "english")
                self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("pending",)])
                self.restart()
                await self.publish(NOW + 601)
                self.channel.send.assert_awaited_once()

    async def test_two_future_articles_same_day_and_headline_deliver_once_each(self):
        urls = (ROOT + "NewPatchNotes.html", ROOT + "NextOverview.html")
        title = "12月26日2.6版本調整與修復公告"
        raw = index(*(row(url, title, "12.26") for url in urls))
        with patch.dict(feeds.HMT_ARTICLES, {url: ("2026-12-26", title) for url in urls}):
            await self.scan(raw, NOW)
            await self.publish(NOW + 601)
            self.assertEqual(self.channel.send.await_count, 2)
            for url, call in zip(urls, self.channel.send.await_args_list):
                self.assertIn(url, call.args[0])
                self.assertTrue(call.kwargs["silent"])
                self.assertEqual(call.kwargs["allowed_mentions"].to_dict()["parse"], [])
            await self.follow(urls[0], NOW + 700)
            self.restart()
            await self.scan(raw, NOW + 5000)
            await self.publish(NOW + 6000)
            self.assertEqual(self.channel.send.await_count, 2)
            self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("sent",)] * 2)
            self.cog.translate_reviewed.assert_not_awaited()

    async def test_future_follow_first_then_index_before_or_after_send(self):
        url, title = ROOT + "NewPatchNotes.html", "12月26日2.6版本調整與修復公告"
        with patch.dict(feeds.HMT_ARTICLES, {url: ("2026-12-26", title)}):
            for sent_first in (False, True):
                with self.subTest(sent_first=sent_first):
                    self.setUp()
                    msg = await self.follow(url, NOW)
                    if sent_first:
                        await self.publish(NOW + 601)
                        self.channel.send.assert_awaited_once()
                    await self.scan(index(row(url, title, "12.26")), NOW + 700)
                    self.restart()
                    await self.publish(NOW + 5000)
                    self.channel.send.assert_awaited_once()
                    self.assertEqual(self.channel.send.await_args.kwargs["reference"].message_id, msg.id)
                    self.cog.translate_reviewed.assert_awaited_once()
                    self.assertEqual(self.rows("SELECT stage FROM auto_news"), [("sent",)])
                    self.assertTrue(self.store.seen(CHANNEL, url))
