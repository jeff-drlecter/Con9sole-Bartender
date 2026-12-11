from dataclasses import replace
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core.automatic_receipts import AutomaticReceipts
from core.automatic_updates import TFT, identities, tft_notices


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
