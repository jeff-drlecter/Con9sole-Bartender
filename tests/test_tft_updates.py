from dataclasses import replace
from datetime import datetime, timezone
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import test_automatic_updates as fixtures
from cogs import gta_translation as pilot
from core.automatic_receipts import AutomaticReceipts
from core.automatic_updates import DESTINATIONS, TFT, TFT_EN_INDEX, identities, tft_notices
from features.automatic_updates import describe, tft_english_links
from test_automatic_updates import NOW


class RiotUpdates(unittest.TestCase):
    def test_riot_index_links_share_a_receipt_and_pre_activation_is_baseline(self):
        path = "/zh-tw/news/game-updates/teamfight-tactics-patch-19-1"
        article = {"tags": [{"machineName": "patch_notes"}], "title": "《聯盟戰棋》19.1 版本更新",
                   "action": {"payload": {"url": path}}, "description": {"body": "調整英雄。"},
                   "publishedAt": "2026-12-01T19:00:00Z"}
        rows = [article, dict(article, tags=[]), dict(article, title="19.2 版本更新"),
                dict(article, action={"payload": {"url": "https://example.org" + path}})]
        data = {"props": {"pageProps": {"page": {"blades": [{"items": rows}]}}}}
        page = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + '</script>'
        item, = tft_notices(page.encode())
        self.assertEqual(item.excerpt, "調整英雄。")
        self.assertEqual(item.keys, identities(TFT, "Teamfight Tactics Patch 19.1 Notes",
                                               item.url.replace("/zh-tw/", "/en-us/") + "-notes"))
        with TemporaryDirectory() as folder:
            db = Path(folder) / "news.db"
            store = AutomaticReceipts(db, item.published + 1)
            store.observe(item, now=item.published + 2)
            self.assertIsNone(store.next(item.published + 10000))
            self.assertEqual(AutomaticReceipts(db, item.published + 5000).tft_started, item.published + 1)

        with TemporaryDirectory() as folder:
            store = AutomaticReceipts(Path(folder) / "news.db", item.published - 1)
            english = replace(item, url=item.url.replace("/zh-tw/", "/en-us/"))
            for source in (english, item, english):
                store.observe(source, now=item.published)
            self.assertEqual(store.next(item.published + 1000)[1].url, item.url)

    def test_changed_index_fails_visibly(self):
        with self.assertRaises(ValueError):
            tft_notices(b"<html></html>")
        with self.assertRaises(ValueError):
            tft_notices(b'<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{"page":{"blades":[null]}}}}</script>')


def article(locale):
    path = f"/{locale}/news/game-updates/teamfight-tactics-patch-19-2"
    english = locale == "en-us"
    row = dict(tags=[dict(machineName="patch_notes")],
               title="Teamfight Tactics Patch 19.2 Notes" if english else "《聯盟戰棋》19.2 版本更新",
               action=dict(payload=dict(url=path + ("-notes/" if english else ""))),
               description=dict(body="English update." if english else "調整英雄。"),
               publishedAt=datetime.fromtimestamp(NOW, timezone.utc).isoformat())
    payload = dict(props=dict(pageProps=dict(page=dict(blades=[dict(items=[row])]))))
    page = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(payload) + '</script>'
    item, = tft_notices(page.encode(), locale)
    return item


class RiotDelivery(unittest.IsolatedAsyncioTestCase):
    original = fixtures.AutomaticFlow.original
    send = fixtures.AutomaticFlow.send

    def setUp(self):
        fixtures.AutomaticFlow.setUp(self)
        self.channel.id = DESTINATIONS[TFT]
        self.en, self.zh = article("en-us"), article("zh-tw")

    async def poll(self, english):
        async def read(session, name, store):
            if name == TFT_EN_INDEX:
                if isinstance(english, Exception):
                    raise english
                return english
            return [self.zh] if name == TFT else []

        with patch.object(pilot.automatic_updates, "fetch", side_effect=read) as fetch, \
                patch.object(pilot.time, "time", return_value=NOW):
            await self.cog.poll_publishers.coro(self.cog)
            await self.send()
        self.assertEqual([call.args[1] for call in fetch.await_args_list],
                         [TFT_EN_INDEX, *DESTINATIONS, pilot.fc_news.RSS])
        self.cog.translate_reviewed.assert_not_awaited()

    def check_post(self, *, linked=True, parent=None):
        self.channel.send.assert_awaited_once()
        call = self.channel.send.await_args
        body = call.args[0]
        self.assertIn("調整英雄。", body)
        suffix = f"官方來源：<{self.zh.url}>"
        if linked:
            suffix += f"\n英文原文：<{self.en.url}>"
        self.assertTrue(body.endswith(suffix))
        self.assertEqual(body.count("https://"), 2 if linked else 1)
        self.assertLessEqual(len(body.encode("utf-16-le")), 4000)
        self.assertTrue(call.kwargs["silent"] and call.kwargs["suppress_embeds"])
        self.assertFalse(call.kwargs["mention_author"])
        self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertEqual(getattr(call.kwargs["reference"], "message_id", None), parent)

    async def test_two_index_urls_one_send_even_after_restart(self):
        await self.poll([self.en, self.en])
        self.check_post()
        self.cog.automatic = AutomaticReceipts(self.path, NOW + 3600)
        await self.poll([self.en])
        self.check_post()

    def existing_recap(self):
        recap = self.original(
            f"**{TFT}｜Con9sole 繁中整理**\n{self.zh.title}\n{self.zh.excerpt}\n"
            f"官方來源：<{self.zh.url}>\n英文原文：<{self.en.url}>"
        )
        recap.webhook_id = None
        recap.reference = None
        recap.id = 123
        return recap

    async def test_existing_two_link_recap_blocks_another_send_without_receipt(self):
        self.messages.append(self.existing_recap())
        self.zh = replace(self.zh, url=self.zh.url + "/")
        await self.poll([self.en])
        self.channel.send.assert_not_awaited()

    async def test_two_link_recap_stops_linkless_follow_before_index_recheck(self):
        msg = self.original(self.en.title + "\nThese are the latest gameplay changes.")
        self.messages.extend([self.existing_recap(), msg])
        with patch.object(pilot.time, "time", return_value=NOW):
            await self.cog.on_message(msg)
        with patch.object(pilot.automatic_updates, "fetch", return_value=[]) as fetch:
            await self.send()
        fetch.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    def test_only_matching_local_recap_can_use_both_links_as_one_article(self):
        recap = self.existing_recap()
        self.assertEqual(describe(recap, TFT)[2:], (set(self.zh.keys), self.zh.url))
        for content in (
            recap.content.replace(self.en.url, self.en.url.replace("19-2", "19-3")),
            recap.content.replace(self.en.url, "https://example.invalid/patch"),
            recap.content.replace("Con9sole 繁中整理", "其他來源"),
            recap.content + "\n<https://example.invalid/other>",
        ):
            self.assertEqual(describe(self.original(content), TFT)[2:], (set(), ""))
            other = self.existing_recap()
            other.content = content
            self.assertEqual(describe(other, TFT)[2:], (set(), ""))
        self.assertEqual(describe(self.original(recap.content), TFT)[2:], (set(), ""))

    async def test_silent_reply_to_original(self):
        msg = self.original(self.en.title + "\nThese are the latest gameplay changes.")
        self.messages.append(msg)
        with patch.object(pilot.time, "time", return_value=NOW):
            await self.cog.on_message(msg)
        await self.poll([self.en])
        self.check_post(parent=msg.id)

    async def test_no_english_then_late_index_does_not_repost(self):
        await self.poll([])
        await self.poll([self.en])
        self.check_post(linked=False)

    async def test_no_stale_link_after_index_failure(self):
        self.cog.tft_english_links = tft_english_links([self.en], NOW)
        with self.assertLogs(pilot.log, level="WARNING"):
            await self.poll(TimeoutError())
        self.check_post(linked=False)

    async def test_wrong_version_only(self):
        other = replace(self.en, keys=("tft:19.1",), published=NOW-100,
                        title=self.en.title.replace("19.2", "19.1"), url=self.en.url.replace("19-2", "19-1"))
        await self.poll([other])
        self.check_post(linked=False)

    async def test_optional_link_cannot_displace_chinese_or_overflow_utf16(self):
        self.zh = replace(self.zh, title=self.zh.title + "🎮" * 890)
        await self.poll([self.en])
        self.check_post(linked=False)
        self.assertIn(self.zh.title, self.channel.send.await_args.args[0])

    def test_reject_unverified_unpublished_and_conflicting_english_urls(self):
        for rows in ([self.zh], [replace(self.en, published=NOW + 1)],
                     [replace(self.en, url=self.en.url.replace("https://", "https://fake.invalid/"))],
                     [replace(self.en, title="Teamfight Tactics Patch 19.3 Notes")],
                     [self.en, replace(self.en, url=self.en.url.replace("-notes/", "/"))]):
            with self.subTest(rows=rows):
                self.assertEqual(tft_english_links(rows, NOW), {})
