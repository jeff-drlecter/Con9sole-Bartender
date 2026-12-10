from email.utils import formatdate
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import unittest

from core import fc_news as fc
from core.automatic_receipts import AutomaticReceipts
from core.automatic_updates import DESTINATIONS, excerpt, ea_notices, steam_notices, identities
from core.fc27_publication import NEWS, HUB, Release
from features.automatic_updates import fetch
import test_automatic_updates as common

NOW = common.NOW
SEASON = "EA SPORTS FC™ 27 Season 3: Winter"
NOTES = "EA SPORTS FC™ 27 | The Grounds Developer Notes - December"


def rss(title=SEASON, date=NOW):
    return f"""<rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>
    <link>{fc.BOARD}bg-p/ea-sports-fc-game-info-hub-en</link>
    <item><title>{title}</title><link>{fc.BOARD}News/ba-p/1234</link>
    <dc:creator>EA_Editor</dc:creator><pubDate>{formatdate(date, usegmt=True)}</pubDate>
    <description>Season begins. More events.&lt;/p&gt;&lt;h1&gt;THE GROUNDS&lt;/h1&gt;The level cap is now 70.</description>
    </item></channel></rss>""".encode()


def steam(title):
    return steam_notices(fc.GAME, json.dumps(common.payload(fc.GAME, title)))


def http(body):
    async def stream():
        yield body
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value
    response.status = 200
    response.content = SimpleNamespace(iter_chunked=lambda size: stream())
    return session


class Feed(unittest.TestCase):
    def test_only_official_fc_editorial_updates(self):
        item, = ea_notices(rss())
        self.assertIn("Season begins.", item.excerpt)
        self.assertIn("fc27:hub:1234", item.keys)
        self.assertEqual(list(ea_notices(rss().replace(b"EA_Editor", b"member"))), [])
        self.assertEqual(list(ea_notices(rss().replace(b"/ba-p/", b"/td-p/"))), [])
        for bad in (b"<html>", rss().replace(b"forums.ea.com", b"forums.ea.com.bad"), b"<!DOCTYPE x>" + rss()):
            with self.assertRaises(ValueError):
                list(ea_notices(bad))
        for title in ("FC 27 Season 3: Store Offer", "Save 60% this season", "FC 27 Gameplay Developer Q&A", "EA SPORTS FC 26 Season 3: Winter"):
            self.assertFalse(steam(title))
        self.assertFalse(steam_notices("Apex Legends", json.dumps(common.payload("Apex Legends", NOTES))))

    def test_keep_conditions_and_do_not_claim_season_for_promotions(self):
        summary = excerpt("[p]PC only. Only while offline.[/p][p]The level cap is now 70.[/p]")
        self.assertIn("PC only", summary)
        self.assertIn("Only while offline", summary)
        self.assertNotIn("fc27:season:3", identities(fc.GAME, "Season 3: Store Offer"))
        self.assertNotIn("fc27:season:3", identities(fc.GAME, "FC 27 Season 3: Store Offer",
                                                     NEWS + "fc-27-season-3-store-offer"))
        self.assertNotIn("fc27:season:3", identities(fc.GAME, "", NEWS + "fc-27-season-3-store-offer"))
        body = "[p]PC only. Only while offline.[/p][h2]The Grounds[/h2][p]Level cap 70.[/p]"
        raw = common.payload(fc.GAME, SEASON)
        raw["appnews"]["newsitems"][0]["contents"] = body
        self.assertIn("PC only", steam_notices(fc.GAME, json.dumps(raw))[0].excerpt)

    def test_numbered_patch_matches_board_title_slug_follow_and_review(self):
        title = "EA SPORTS FC™ 27 | Title Update notes v1.3.1"
        slug = "EA-SPORTS-FC-27-Title-Update-notes-v1-3-1/ba-p/13924407"
        link = HUB + "ea-sports-fc%E2%84%A2-27--title-update-notes-v1-3-1/13924407"
        raw = rss(title).replace(b"News/ba-p/1234", slug.encode())
        item, = ea_notices(raw)
        self.assertIn("1.3.1", item.keys)
        self.assertIn("fc27:hub:13924407", item.keys)
        self.assertIn("1.3.1", identities(fc.GAME, "", link))
        self.assertIn("1.3.1", steam(title)[0].keys)
        self.assertEqual(Release.from_input("1.3.1", link, "Audio updated.", "Audio updated.").key, "1.3.1")
        self.assertIn("[Switch 2]", excerpt("<p>Patch available.</p><li>Audio updated.</li>"
                                           "<li>Stability improved.</li><li>[Switch 2] Local fix.</li>", ea_patch=True))
        for old, new in ((b"1.3.1", b"1.3.2"), (b"EA_Editor", b"member"), (b"/ba-p/", b"/td-p/"),
                         (b"Title Update notes v", b"Title Update Preview v")):
            self.assertEqual(list(ea_notices(raw.replace(old, new))), [])

    def test_editorial_identities(self):
        for title, slug, expected in [(SEASON, "fc-27-season-3-winter", "fc27:season:3"),
                                      (NOTES, "fc27-december-the-grounds-developer-notes", "fc27:notes:the-grounds:december")]:
            self.assertIn(expected, steam(title)[0].keys)
            self.assertIn(expected, identities(fc.GAME, "", NEWS + slug))
            self.assertIn(expected, next(ea_notices(rss(title))).keys)
        keys = identities(fc.GAME, "FC 27 Season 4: Spring", NEWS + "fc-27-season-3-winter")
        self.assertIn("fc27:season:4", keys)
        self.assertNotIn("fc27:season:3", keys)
        self.assertNotEqual(fc.topic(NOTES), fc.topic(NOTES.replace("The Grounds", "FUT")))
        self.assertNotEqual(fc.topic(NOTES), fc.topic(NOTES.replace("December", "November")))


class Poll(unittest.IsolatedAsyncioTestCase):
    setUp = common.AutomaticFlow.setUp
    original = common.AutomaticFlow.original
    send = common.AutomaticFlow.send

    async def test_upgrade_cutoff_persists_without_suppressing_existing_patches(self):
        self.assertEqual(await fetch(http(rss(date=NOW-1)), fc.RSS, self.store), [])
        old = common.payload(fc.GAME, SEASON)
        old["appnews"]["newsitems"][0]["date"] = NOW - 1
        self.assertEqual(await fetch(http(json.dumps(old).encode()), fc.GAME, self.store), [])
        reopened = AutomaticReceipts(self.path, NOW + 100)
        self.assertEqual(len(await fetch(http(rss()), fc.RSS, reopened)), 1)

    async def test_numbered_patch_replay_keeps_one_silent_delivery(self):
        self.channel.id = DESTINATIONS[fc.GAME]
        title = "EA SPORTS FC™ 27 | Title Update notes v1.3.1"
        raw = rss(title).replace(b"News/ba-p/1234", b"EA-SPORTS-FC-27-Title-Update-notes-v1-3-1/ba-p/13924407")
        item, = await fetch(http(raw), fc.RSS, self.store)
        public_link = HUB + "ea-sports-fc%E2%84%A2-27--title-update-notes-v1-3-1/13924407"
        _, ticket = self.store.translation(item.url, "Audio update.", NOW)
        self.store.cache_result(ticket, "評述音效更新。")
        self.assertEqual(self.store.translation(public_link, "Audio update.", NOW), ("評述音效更新。", None))
        self.store.observe(item, now=NOW)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.assertTrue(self.channel.send.call_args.kwargs["silent"])
        self.assertIn(item.url, self.channel.send.call_args.args[0])
        self.assertEqual(await fetch(http(raw), fc.RSS, self.store), [])
        self.store.observe(steam(title)[0], now=NOW)
        await self.cog.on_message(self.original(title))
        self.assertIsNone(AutomaticReceipts(self.path, NOW+700).next(NOW+9000))

    async def test_poll_and_late_follow_send_once(self):
        self.channel.id = DESTINATIONS[fc.GAME]
        self.cog.session = http(rss())
        with patch("cogs.gta_translation.DESTINATIONS", {}), patch("cogs.gta_translation.time.time", return_value=NOW):
            await self.cog.poll_publishers.coro(self.cog)
        self.store.observe(steam(SEASON)[0], now=NOW)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.assertTrue(self.channel.send.call_args.kwargs["silent"])
        self.assertFalse(self.channel.send.call_args.kwargs["allowed_mentions"].everyone)
        self.assertEqual(await fetch(http(rss()), fc.RSS, self.store), [])
        await self.cog.on_message(self.original("Season 3: Winter is Here!"))
        self.assertIsNone(AutomaticReceipts(self.path, NOW+700).next(NOW+9000))

    async def test_follow_first_merges_developer_notes(self):
        self.channel.id = DESTINATIONS[fc.GAME]
        msg = self.original("Our December Developer Notes for The Grounds are live")
        self.messages.append(msg)
        await self.cog.on_message(msg)
        self.store.observe(steam(NOTES)[0], now=NOW)
        self.store.observe(next(ea_notices(rss(NOTES))), now=NOW)
        job = self.store.next(NOW+9000)
        self.assertEqual(job[2], msg.id)
        self.assertEqual(job[1].body, msg.content)
        self.assertIsNone(self.store.next(NOW+9001))
