"""Offline native-Follow intake, shared queue, history checks and real sender."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace as NS

import discord
from cogs import gta_translation as pilot
from core.automatic_receipts import AutomaticReceipts
from core.automatic_updates import DESTINATIONS, HMT, Notice, identities
from core.gta_translation import OFFICIAL_UPDATE_CHANNELS, TranslationQueue, source_text, translation_input
from core.sqlite_storage import connect_sqlite
from features.automatic_updates import deliver, from_follow
import test_automatic_updates as fixtures
from test_automatic_updates import NOW, notice


class EnglishFollowTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.AutomaticFlow.setUp
    original = fixtures.AutomaticFlow.original
    send = fixtures.AutomaticFlow.send
    poll = fixtures.AutomaticFlow.poll

    def relay(self, body, *, game=HMT, sequence=0, upstream=None):
        self.channel.id = DESTINATIONS[game]
        msg = self.original(body)
        msg.id += sequence
        msg.reference.message_id = upstream or msg.id
        msg.jump_url = f'https://discord.com/channels/{msg.guild.id}/{msg.channel.id}/{msg.id}'
        return msg

    async def intake(self,msg):
        self.messages.append(msg)
        with patch('cogs.gta_translation.time.time', return_value=NOW):
            await self.cog.on_message(msg)

    def rows(self, table, fields='*'):
        with connect_sqlite(self.path) as db:
            return db.execute(f'SELECT {fields} FROM {table}').fetchall()

    async def test_all_configured_channels_translate_new_english_promos_once_without_patch_url(self):
        for sequence,game in enumerate(OFFICIAL_UPDATE_CHANNELS.values(),1):
            with self.subTest(game=game):
                self.messages.clear()
                self.channel.send.reset_mock()
                self.cog.translate_reviewed.reset_mock()
                body = 'Vote for our game in the Steam Awards!\nYour support means everything.\nThank you for joining us.'
                msg=self.relay(body,game=game,sequence=sequence)
                await self.intake(msg)
                await self.send()
                self.cog.translate_reviewed.assert_awaited_once_with(body,channel_id=msg.channel.id)
                self.channel.send.assert_awaited_once()
                options=self.channel.send.call_args.kwargs
                self.assertEqual(options['reference'].message_id,msg.id)
                self.assertEqual(options['nonce'],msg.id)
                self.assertTrue(options['reference'].fail_if_not_exists)
                self.assertTrue(options['silent'])
                self.assertEqual(options['allowed_mentions'].to_dict(),{'parse':[]})
                await self.intake(msg)
                await self.send()
                self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.rows('posts')),len(OFFICIAL_UPDATE_CHANNELS))
        self.assertTrue(all(stage=='sent' and body=='' for stage,body in self.rows('posts','stage,body')))

    async def test_tft_relay_checks_for_official_chinese_before_translation(self):
        game = "聯盟戰棋 TFT"
        msg = self.relay("Teamfight Tactics Patch 19.1 Notes\nThese are the latest gameplay changes.",game=game)
        await self.intake(msg)
        url = "https://teamfighttactics.leagueoflegends.com/zh-tw/news/game-updates/teamfight-tactics-patch-19-1"
        official = Notice(msg.channel.id, ("tft:19.1",), "《聯盟戰棋》19.1 版本更新", "調整英雄。", url, NOW)
        self.cog.session = None
        with patch("features.automatic_updates.fetch", new=AsyncMock(return_value=[official])):
            await self.send()
            self.cog.automatic.observe(replace(official, url=url.replace("zh-tw", "en-us")), now=NOW)
            await self.send()
        self.cog.translate_reviewed.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        args = self.channel.send.call_args
        self.assertIn("調整英雄。", args.args[0])
        self.assertTrue(args.kwargs["silent"])
        self.assertEqual(args.kwargs["reference"].message_id, msg.id)

    async def test_wwm_english_fixes_without_url_translate_every_paragraph(self):
        body='Latest fixes\nFixed visibility near the gate.\nOnly on PC, damage changed by 2.5 percent.\nExceptions remain unchanged.'
        msg=self.relay(body)
        await self.intake(msg)
        await self.send()
        self.assertEqual(self.cog.translate_reviewed.call_args.args[0],body)
        self.assertIn('繁體中文｜自動翻譯',self.channel.send.call_args.args[0])

    async def test_full_long_body_uses_shared_budget_and_single_utf8_attachment(self):
        body='New official gameplay changes\n'+('Only while aiming, accuracy improves by 2.5 percent.\n'*140)+'Final exception stays unchanged.\nhttps://example.invalid/official-details'
        msg=self.relay(body)
        embed=discord.Embed(title='Platform exceptions',description='Only PC players receive this fix.',
                            url='https://example.invalid/platform-notes')
        embed.add_field(name='Console',value='Console timing remains unchanged.')
        msg.embeds=[embed]
        translated='完整譯文。'*500+'最後例外保留。 <https://example.invalid/official-details>'
        self.cog.translate_reviewed.return_value=translated
        captured={}
        async def send(*args,**kwargs):
            captured['file']=kwargs['file'].fp.read().decode()
            return NS(id=123)
        self.channel.send.side_effect=send
        await self.intake(msg)
        await self.send()
        self.assertEqual(self.cog.translate_reviewed.call_args.args[0],source_text(msg))
        self.assertIn('Console timing remains unchanged.',source_text(msg))
        self.assertIn('<https://example.invalid/platform-notes>',self.cog.translate_reviewed.call_args.args[0])
        self.assertIn(translated,captured['file'])
        self.assertIn(msg.jump_url,captured['file'])
        expected=len(translation_input(source_text(msg),msg.channel.id)[0])
        self.assertEqual(self.rows('usage','characters'),[(expected,)])
        self.assertGreater(expected,6000)
        self.assertEqual(self.rows('fc27_source_usage'),[])
        await self.intake(msg)
        await self.send()
        self.channel.send.assert_awaited_once()

    async def test_already_chinese_or_media_skip_but_source_link_can_join_later_website(self):
        for sequence,body in enumerate(('燕雲十六聲更新內容已經修復所有已知問題。 Where Winds Meet', 'https://example.invalid/video'),1):
            await self.intake(self.relay(body,sequence=sequence))
        await self.send()
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()
        # A URL-only native notice records linkage, not ownership of a translation.
        item=notice()
        url='https://store.steampowered.com/news/app/1172470/view/987654321'
        self.messages.clear()
        msg=self.relay(url,game='Apex Legends',sequence=4)
        await self.intake(msg)
        self.assertIn(('linked',),self.rows('auto_news','stage'))
        self.store.observe(replace(item,url=url,keys=tuple(set(item.keys)|{'steam:1172470:987654321'})),now=NOW)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.call_args.kwargs['reference'].message_id,msg.id)
        self.assertIn('Con9sole 繁中整理',self.channel.send.call_args.args[0])

    async def test_website_pending_then_follow_preserves_full_body_and_canonical_source(self):
        await self.poll()
        body=notice().title+'\nEvery paragraph must survive.\nThe final condition applies only to PC.'
        msg=self.relay(body,game='Apex Legends')
        await self.intake(msg)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(body,channel_id=msg.channel.id)
        self.assertIn(notice().url,self.channel.send.call_args.args[0])
        self.assertEqual(self.channel.send.call_args.kwargs['reference'].message_id,msg.id)

    async def test_finalized_follow_then_website_and_restart_never_send_second_post(self):
        msg=self.relay(notice().title+'\nAll changes and final exceptions are included.',game='Apex Legends')
        await self.intake(msg)
        await self.send()
        self.cog.automatic=AutomaticReceipts(self.path,NOW+5000)
        await self.poll()
        await self.send()
        self.channel.send.assert_awaited_once()
        self.cog.translate_reviewed.assert_awaited_once()
        self.assertEqual(len(self.rows('auto_news')),1)

    async def test_hmt_combined_live_representative_promos_do_not_block_new_website(self):
        titles=('Jiangnan Expansion Official Reveal Trailer | Where Winds Meet: Beyond',
                'Where All Winds Meet | A Year of Player Stories',
                'LA, are you ready to party with us? 🎉','Beyond Showcase 2027')
        self.messages=[self.relay('<@&123456789012345678>\n# ' + title + ('\nWatch the reveal trailer for our upcoming update.' if i == 0 else ''),sequence=i+10)
                       for i,title in enumerate(titles)]
        item=Notice(self.channel.id,('https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html',),
                    '港澳台版本更新公告','本次修復登入問題，維護期間可以正常遊玩。',
                    'https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html',NOW)
        self.store.observe(item,now=NOW)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.cog.translate_reviewed.assert_not_awaited()
        self.assertIn(item.excerpt,self.channel.send.call_args.args[0])

    def december_recap(self):
        # Use synthetic Discord snowflakes, including the upstream publication time.
        when = datetime(2026, 12, 18, 4, 12, tzinfo=timezone.utc).timestamp()
        self.enterContext(patch.object(fixtures, "NOW", when))
        self.enterContext(patch(__name__ + ".NOW", when))
        self.channel.id = DESTINATIONS[HMT]
        recap = self.original("**Where Winds Meet｜Con9sole 繁中整理**\n16/12/2026 · 來源發布日期\n"
                              "「陌上花正好」12月18日2.5版本內容一覽\n請遊俠查閱！\n\n"
                              "官方來源：<https://www.wherewindsmeetgame.com/hmt/news/official/1218update.html>")
        recap.created_at = datetime(2026, 12, 16, 13, 21, tzinfo=timezone.utc)
        recap.author = NS(id=fixtures.BOT_ID)
        recap.webhook_id = recap.reference = None
        recap.id = 42
        self.messages.append(recap)
        return recap

    draw = ("Across the wild the dragon flies\nNew Draw Set [Dragon's Vigil] will be available "
            "after the Dec 25 update until Jan 25, 2027 (UTC+8)!")
    console = ("Dear @PlayStation Wanderers,\nThe Jiangnan update will officially launch on December 25. "
               "We will be rolling out a dedicated PlayStation patch in advance.\n"
               "### Update Details\n> **Update Type:** Mandatory\n> Applies To: All PlayStation players\n"
               "> Patch Size: Approximately 2.9 GB")

    async def test_wwm_different_dated_recap_allows_each_follow_once(self):
        self.december_recap()
        for seq, body in enumerate((self.draw, self.console), 1):
            msg = self.relay(body, sequence=seq)
            await self.intake(msg)
            await self.send()
            self.assertEqual(self.channel.send.await_count, seq)
            opts = self.channel.send.call_args.kwargs
            self.assertTrue(opts["silent"])
            self.assertFalse(opts["mention_author"])
            self.assertEqual(opts["allowed_mentions"].to_dict(), {"parse": []})
            self.assertEqual(opts["reference"].message_id, msg.id)
            self.cog.automatic = self.store = AutomaticReceipts(self.path, NOW + 1)
            await self.intake(msg)
            await self.send()
            self.assertEqual(self.channel.send.await_count, seq)
            self.assertEqual(self.cog.translate_reviewed.await_count, seq)

    async def test_wwm_different_date_needs_clear_topic_and_trusted_recap(self):
        for fault in ("same", "conflict", "foreign", "mixed", "expired", "other recap",
                      "reply", "thread", "overlap", "same article", "undated", "end only",
                      "extra date", "missing link", "unknown platform", "invalid date"):
            with self.subTest(fault=fault):
                self.setUp()
                recap = self.december_recap()
                body = self.console
                if fault == "same":
                    body = body.replace("December 25", "December 18")
                elif fault == "conflict":
                    recap.content = recap.content.replace("1218update", "1219update")
                elif fault == "foreign":
                    recap.author.id = 999
                elif fault == "mixed":
                    body += "\nThe December 18 update has more fixes."
                elif fault == "extra date":
                    body += "\nThis includes the December 18 changes."
                elif fault == "missing link":
                    recap.content = recap.content.split("官方來源")[0]
                elif fault == "unknown platform":
                    body = body.replace("PlayStation", "console")
                elif fault == "invalid date":
                    body = body.replace("December 25", "December 32")
                elif fault == "expired":
                    body = body.replace("December 25", "December 12")
                elif fault == "other recap":
                    self.messages.append(NS(**{**vars(recap), "id": 17, "content": "Con9sole 繁中整理\n其他內容"}))
                elif fault == "overlap":
                    recap.content = recap.content.replace("請遊俠查閱", "PlayStation 專屬更新")
                elif fault == "same article":
                    body += "\nhttps://www.wherewindsmeetgame.com/hmt/news/official/1218update.html"
                elif fault == "undated":
                    body = "A dedicated PlayStation patch fixes performance issues."
                elif fault == "end only":
                    body = self.draw.replace("after the Dec 25 update", "after the update")
                msg = self.relay(body, sequence=1)
                if fault == "thread":
                    msg.flags.has_thread = True
                elif fault == "reply":
                    self.messages.append(NS(**{**vars(recap), "id": 19, "type": discord.MessageType.reply,
                                               "reference": NS(message_id=msg.id), "content": "已有翻譯"}))
                await self.intake(msg)
                await self.send()
                self.assertEqual(self.rows("auto_news", "stage"), [("held",)])
                self.channel.send.assert_not_awaited()
                self.cog.translate_reviewed.assert_not_awaited()

    async def test_wwm_later_launch_does_not_disambiguate_a_mixed_announcement(self):
        for body, extra in (
            (self.console.replace("Jiangnan", "Xbox"), ""),
            (self.console.replace("Jiangnan", "PC and mobile"), ""),
            (self.console.replace("Jiangnan", "Steam"), ""),
            (self.console.replace("Jiangnan", "maintenance"), ""),
            (self.draw.replace("Dragon's Vigil", "PlayStation"), ""),
            (self.draw.replace("Dragon's Vigil", "December 18"), ""),
            (self.console, "This patch also includes the changes from 18 December."),
            (self.console, "This also applies to the Dec. 18 patch."),
            (self.console, "Includes the changes from 18th Dec."),
            (self.console, "Includes changes from 12.18."),
            (self.console, "Version 2.5 is also included."),
            (self.console, "Also applies to Xbox players."),
            (self.console, "Also applies to PC players."),
            (self.console, "New Draw Set available now."),
            (self.draw, "Issues with logins have been fixed."),
            (self.draw, "Performance fixed."),
            (self.draw, "Additional downtime planned."),
            (self.draw, "Also available on PlayStation."),
        ):
            with self.subTest(body=body, extra=extra):
                self.setUp()
                self.december_recap()
                await self.intake(self.relay(body + "\n" + extra, sequence=1))
                await self.send()
                self.assertEqual(self.rows("auto_news", "stage"), [("held",)])
                self.channel.send.assert_not_awaited()
                self.cog.translate_reviewed.assert_not_awaited()

    async def test_hmt_same_day_unidentified_fix_does_not_prove_same_regional_update(self):
        msg=self.relay('Important fixes are now live.\nAn issue with login has been resolved.')
        await self.intake(msg)
        await self.send()
        item=Notice(self.channel.id,('https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html',),
                    '港澳台更新公告','修復測試項目。',
                    'https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html',NOW)
        self.store.observe(item,now=NOW)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.assertIn(('held',),self.rows('auto_news','stage'))
        self.assertFalse(any(key.startswith('wwmhmt:') for key in from_follow(msg,NOW).keys))

    async def test_hmt_website_first_holds_unidentified_fix_but_allows_reveal_trailer(self):
        self.channel.id=DESTINATIONS[HMT]
        item=Notice(self.channel.id,('https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html',),
                    '港澳台更新公告','修復測試項目。',
                    'https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html',NOW)
        self.store.observe(item,now=NOW)
        await self.send()
        recap=self.original(self.channel.send.call_args.args[0])
        recap.id=123
        recap.webhook_id=None
        recap.reference=None
        self.messages.append(recap)
        fix=self.relay('Important fixes are now live.\nAn issue with login has been resolved.',sequence=1)
        await self.intake(fix)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.cog.translate_reviewed.assert_not_awaited()
        self.assertIn(('held',),self.rows('auto_news','stage'))
        trailer=self.relay('Jiangnan Expansion Official Reveal Trailer | Where Winds Meet: Beyond\n'
                           'Watch the reveal trailer for our upcoming update.',sequence=2)
        await self.intake(trailer)
        await self.send()
        self.assertEqual(self.channel.send.await_count,2)
        self.cog.translate_reviewed.assert_awaited_once_with(trailer.content,channel_id=self.channel.id)

    async def test_missing_future_non_native_origins_and_old_upstream_are_not_replayed(self):
        message=self.relay('English maintenance fixes now available.')
        for changes in ({'reference':None},{'webhook_id':None},{'flags':discord.MessageFlags()},
                        {'type':discord.MessageType.reply},
                        {'reference':NS(message_id=discord.utils.time_snowflake(datetime.fromtimestamp(NOW+900,timezone.utc)))}):
            msg=NS(**(vars(message)|changes))
            await self.intake(msg)
        old_id=discord.utils.time_snowflake(datetime.fromtimestamp(NOW-900,timezone.utc))
        old=self.relay('Older upstream fixes relayed late.',sequence=50,upstream=old_id)
        await self.intake(old)
        await self.send()
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()
        self.assertEqual(self.rows('auto_news','stage'),[('baseline',)])

    async def test_upgrade_baselines_old_pending_held_and_legacy_jobs_once(self):
        self.store.observe(replace(notice(),keys=('old:pending',)),now=NOW)
        self.store.observe(replace(notice(),keys=('old:held',)),now=NOW)
        self.store.observe(replace(notice(),keys=('old:posting',)),now=NOW)
        queue=TranslationQueue(self.path)
        queue.add(11,12,'Old text to translate')
        queue.add(13,14,'Old translated delivery')
        with connect_sqlite(self.path) as db:
            db.execute("UPDATE auto_news SET stage='held' WHERE id=2")
            db.execute("UPDATE auto_news SET stage='posting' WHERE id=3")
            db.execute("UPDATE posts SET stage='deliver' WHERE message_id=13")
            db.execute('DROP TABLE auto_follow_policy')
        upgraded=AutomaticReceipts(self.path,NOW+100)
        self.assertEqual(upgraded.started,NOW+100)
        self.assertEqual(self.rows('auto_news','stage'),[('baseline',),('baseline',),('posting',)])
        self.assertEqual(self.rows('posts','stage,body'),[('baseline',''),('baseline','')])
        self.assertIsNone(upgraded.next(NOW+9999))
        self.assertEqual(AutomaticReceipts(self.path,NOW+900).started,NOW+100)
        upgraded.observe(replace(notice(),keys=('new:eligible',),published=NOW+101),now=NOW+101)
        self.assertIsNotNone(upgraded.next(NOW+1000))

    async def test_follow_unknown_send_persists_both_claims_and_never_retries(self):
        msg=self.relay('New fixes apply only to PC players.')
        await self.intake(msg)
        self.channel.send.side_effect=TimeoutError('synthetic lost response')
        await self.send()
        self.assertEqual(self.rows('auto_news','stage'),[('posting',)])
        self.assertEqual(self.rows('posts','stage'),[('posting',)])
        self.cog.automatic=AutomaticReceipts(self.path,NOW+9000)
        await self.intake(msg)
        await self.send()
        self.channel.send.assert_awaited_once()

    async def test_shared_monthly_limit_stops_full_follow_before_provider(self):
        await self.intake(self.relay('New English fixes are available now.'))
        with connect_sqlite(self.path) as db:
            db.execute("INSERT INTO usage VALUES ('2026-11',450000)")
        await self.send()
        self.cog.translate_reviewed.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_feed_metadata_arriving_during_full_translation_reuses_cached_body(self):
        msg=self.relay(notice().title+'\nThe final exception is PC only.',game='Apex Legends')
        await self.intake(msg)
        async def translate(*args,**kwargs):
            self.store.observe(notice(),now=NOW+610)
            return '完整譯文，最後例外僅限 PC。'
        self.cog.translate_reviewed.side_effect=translate
        await self.send()
        self.channel.send.assert_not_awaited()
        with patch('features.automatic_updates.time.time',return_value=NOW+5000):
            await deliver(self.cog,self.store.next(NOW+5000))
        self.channel.send.assert_awaited_once()
        self.cog.translate_reviewed.assert_awaited_once()
        self.assertIn(notice().url,self.channel.send.call_args.args[0])
        self.assertEqual(self.channel.send.call_args.kwargs['reference'].message_id,msg.id)

    async def test_history_discovers_follow_without_gateway_callback_and_keeps_full_body(self):
        await self.poll()
        msg=self.relay(notice().title+'\nFirst condition remains.\nLast exception remains.',game='Apex Legends')
        self.messages.append(msg)
        await self.send()
        self.channel.send.assert_not_awaited()
        with patch('features.automatic_updates.time.time',return_value=NOW+5000):
            await deliver(self.cog,self.store.next(NOW+5000))
        self.cog.translate_reviewed.assert_awaited_once_with(msg.content,channel_id=msg.channel.id)
        self.channel.send.assert_awaited_once()

    async def test_repeated_native_delivery_of_same_upstream_gets_only_first_reply(self):
        first=self.relay('New English fixes for PC players.',sequence=1)
        second=self.relay(first.content,sequence=2,upstream=first.reference.message_id)
        await self.intake(first)
        await self.intake(second)
        await self.send()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.call_args.kwargs['reference'].message_id,first.id)

    async def test_markdown_current_article_dedupes_finalized_website_and_follow_both_orders(self):
        canonical='https://store.steampowered.com/news/app/1172470/view/123456789'
        variants=(f'[Read the full notes](<{canonical}>)',
                  f'[Read the full notes]({canonical}/?utm_source=discord#details)',
                  'Read full patch notes here: https://steamcommunity.com/ogg/1172470/announcements/detail/123456789/.',
                  f'[More info](<{canonical}>)', f'[Learn more]({canonical})',
                  f'本次公告詳見 <{canonical}>。',
                  f'The developers have explained these changes at <{canonical}>.')
        for website_first in (True,False):
            for link in variants:
                with self.subTest(website_first=website_first,link=link):
                    self.setUp()
                    item=fixtures.steam_notices('Apex Legends',json.dumps(fixtures.payload(title='New Season Patch Notes')))[0]
                    # Match fetch() after the verified Steam redirect supplies its canonical ID.
                    item=replace(item,url=canonical,keys=tuple(set(item.keys)|set(identities('Apex Legends',item.title,canonical))))
                    msg=self.relay('A new chapter begins\nCurrent changes apply on PC.\n'+link,game='Apex Legends')
                    if website_first:
                        self.store.observe(item,now=NOW)
                        await self.send()
                        await self.intake(msg)
                    else:
                        await self.intake(msg)
                        await self.send()
                        self.store.observe(item,now=NOW)
                    await self.send()
                    self.channel.send.assert_awaited_once()
                    self.cog.translate_reviewed.assert_awaited_once()
                    self.assertEqual(len(self.rows('auto_news')),1)
                    self.assertIn('steam:1172470:123456789',from_follow(msg,NOW).keys)

    async def test_current_markdown_ignores_older_reference_but_conflicting_links_do_not_identify(self):
        current='https://store.steampowered.com/news/app/1172470/view/123456789'
        older=current.replace('123456789','111111111')
        msg=self.relay('New Season Patch Notes\n'
                       f'For comparison see [older notes](<{older}>)\n'
                       f'[Read the full notes](<{current}>)',game='Apex Legends')
        item=from_follow(msg,NOW)
        self.assertIn('steam:1172470:123456789',item.keys)
        self.assertNotIn('steam:1172470:111111111',item.keys)
        for content in (f'New Season Patch Notes\n[Read older notes](<{older}>)',
                        f'New Season Patch Notes\n[Read full notes](<{current}>)\n[View notes](<{older}>)',
                        f'New Season Patch Notes\nRead notes: <{current}> <{older}>'):
            msg.content=content
            self.assertFalse(any(key.startswith('steam:') for key in from_follow(msg,NOW).keys))
        msg.content=f'New Season Patch Notes\n[Read full notes](<{current}>)'
        msg.embeds=[discord.Embed(title='New Season Patch Notes',url=older)]
        self.assertFalse(any(key.startswith('steam:') for key in from_follow(msg,NOW).keys))

    async def test_shared_canonical_with_ambiguous_sources_is_held_both_orders(self):
        url='https://store.steampowered.com/news/app/1172470/view/123456789'
        other=url.replace('123456789','222222222')
        for website_first in (True,False):
            with self.subTest(website_first=website_first):
                self.setUp()
                item=replace(notice(),url=url,keys=('steam:1172470:123456789',))
                msg=self.relay('Explore the new chapter\nCurrent conditions apply on PC.\n'
                               f'[More info](<{url}>) and [Learn more](<{other}>)',game='Apex Legends')
                if website_first:
                    self.store.observe(item,now=NOW)
                    await self.send()
                    recap=self.original(self.channel.send.call_args.args[0])
                    recap.id=123
                    recap.webhook_id=None
                    recap.reference=None
                    self.messages.append(recap)
                    await self.intake(msg)
                else:
                    await self.intake(msg)
                    await self.send()
                    self.store.observe(item,now=NOW)
                await self.send()
                self.channel.send.assert_awaited_once()
                self.assertIn(('held',),self.rows('auto_news','stage'))

    async def test_distinct_follow_origins_with_same_headline_and_day_both_translate(self):
        title='Community event registration is now open'
        for sequence,day in enumerate(('Saturday','Sunday'),1):
            msg=self.relay(title+'\nJoin us on '+day+'.',game='Delta Force',sequence=sequence)
            await self.intake(msg)
            await self.send()
        self.assertEqual(self.channel.send.await_count,2)
        self.assertEqual(self.cog.translate_reviewed.await_count,2)
        self.assertEqual(self.rows('auto_news','stage'),[('sent',),('sent',)])
        self.assertFalse(any(key.startswith('auto:') for key in from_follow(msg,NOW).keys))
        await self.intake(msg)
        await self.send()
        self.assertEqual(self.channel.send.await_count,2)

    async def test_chinese_brand_names_skip_while_real_english_body_translates(self):
        for sequence,body in enumerate(('Delta Force 現已更新。', 'Apex Legends 現已更新。',
                                       'Where Winds Meet現已修復。'),1):
            await self.intake(self.relay(body,game='Delta Force',sequence=sequence))
        await self.send()
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()
        msg=self.relay('Delta Force update now available.\nOnly PC players receive this fix. 中文標題',
                       game='Delta Force',sequence=4)
        await self.intake(msg)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(msg.content,channel_id=self.channel.id)

    async def test_definitive_429_reopens_both_claims_then_sends_once_after_restart(self):
        msg=self.relay('New fixes apply only to PC players.')
        await self.intake(msg)
        self.channel.send.side_effect=discord.HTTPException(NS(status=429,reason='Too Many Requests'), 'rate limited')
        await self.send()
        self.assertEqual(self.rows('auto_news','stage'),[('pending',)])
        self.assertEqual(self.rows('posts','stage,attempt'),[('deliver',1)])
        self.assertIsNone(self.store.next(NOW+611))
        self.cog.automatic=AutomaticReceipts(self.path,NOW+9000)
        self.channel.send.side_effect=None
        with patch('features.automatic_updates.time.time',return_value=NOW+1000):
            await deliver(self.cog,self.store.next(NOW+1000))
        self.assertEqual(self.channel.send.await_count,2)
        self.cog.translate_reviewed.assert_awaited_once()
        self.assertEqual(self.rows('auto_news','stage'),[('sent',)])
        self.assertEqual(self.rows('posts','stage'),[('sent',)])
        await self.intake(msg)
        await self.send()
        self.assertEqual(self.channel.send.await_count,2)

    async def test_repeated_429_is_bounded_and_5xx_never_reopens_claims(self):
        await self.intake(self.relay('New fixes apply only to PC players.'))
        self.channel.send.side_effect=discord.HTTPException(NS(status=429,reason='Too Many Requests'), 'rate limited')
        for stamp in (NOW+610,NOW+1000,NOW+1700):
            with patch('cogs.gta_translation.time.time',return_value=stamp):
                await self.cog.publish_notices.coro(self.cog)
        self.assertEqual(self.channel.send.await_count,3)
        self.assertEqual(self.rows('auto_news','stage'),[('held',)])
        self.assertEqual(self.rows('posts','stage'),[('failed',)])
        await self.intake(self.relay('Another official notification is here.',sequence=2))
        self.channel.send.side_effect=discord.HTTPException(NS(status=503,reason='Unavailable'), 'unknown')
        await self.send()
        self.assertIn(('posting',),self.rows('auto_news','stage'))
        self.assertIn(('posting',),self.rows('posts','stage'))
        self.cog.automatic=AutomaticReceipts(self.path,NOW+9000)
        await self.send()
        self.assertEqual(self.channel.send.await_count,4)

    async def test_link_only_then_english_notice_upgrades_parent_to_full_body(self):
        url='https://store.steampowered.com/news/app/1172470/view/987654321'
        linked=self.relay(url,game='Apex Legends',sequence=1)
        english=self.relay('New gameplay fixes are available.\nAll conditions remain included.\n'+url,
                           game='Apex Legends',sequence=2)
        await self.intake(linked)
        await self.intake(english)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(source_text(english),channel_id=english.channel.id)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.call_args.kwargs['reference'].message_id,english.id)

    async def preview(self, before, after, seconds=5):
        self.messages[:] = [after]
        with patch('cogs.gta_translation.time.time', return_value=NOW + seconds):
            await self.cog.on_message_edit(before, after)

    async def test_wwm_late_link_and_video_previews_reach_original_once(self):
        for i, (text, kind, url) in enumerate((
            ("", "link", "https://www.wherewindsmeetgame.com/hmt/news/official/1203patchnotes.html"),
            ("Watch our new trailer!\n", "video", "https://example.invalid/trailer"),
        ), 1):
            with self.subTest(kind=kind):
                before = self.relay(text + url, sequence=i)
                await self.intake(before)
                embed = discord.Embed(type=kind, title="New adventures await", description="Explore the valley.", url=url)
                after = NS(**(vars(before) | {"embeds": [embed]}))
                await self.preview(before, after)
                await self.preview(before, after)
                with patch('cogs.gta_translation.time.time', return_value=NOW + 300):
                    await self.cog.publish_notices.coro(self.cog)
                self.channel.send.assert_not_awaited()
                await self.send()
                self.cog.translate_reviewed.assert_awaited_once_with(source_text(after), channel_id=DESTINATIONS[HMT])
                self.channel.send.assert_awaited_once()
                options = self.channel.send.call_args.kwargs
                self.assertEqual(options['reference'].message_id, before.id)
                self.assertEqual(options['reference'].channel_id, DESTINATIONS[HMT])
                self.assertTrue(options['silent'] and options['suppress_embeds'])
                self.assertFalse(options['mention_author'])
                self.assertEqual(options['allowed_mentions'].to_dict(), {'parse': []})
                self.cog.automatic = AutomaticReceipts(self.path, NOW + 5000)
                await self.preview(before, after)
                await self.intake(before)
                await self.send()
                self.channel.send.assert_awaited_once()
                self.channel.send.reset_mock()
                self.cog.translate_reviewed.reset_mock()
                self.messages.clear()

    async def test_wwm_preview_does_not_promote_unverified_edits_or_old_links(self):
        url = "https://example.invalid/announcement"
        before = self.relay(url)
        await self.intake(before)
        embed = discord.Embed(type="link", title="Explore the valley", url=url)
        after = NS(**(vars(before) | {"embeds": [embed]}))
        for change in (
            {"id": before.id + 1}, {"reference": NS(message_id=before.id + 1)},
            {"content": "Edited message\n" + url}, {"webhook_id": None}, {"guild": NS(id=1)},
            {"channel": NS(id=DESTINATIONS['GTA'])}, {"edited_at": before.created_at},
            {"flags": NS(is_crossposted=True, has_thread=True)},
            {"embeds": [discord.Embed(type="link", title="Other site", url=url + "2")]},
            {"embeds": [discord.Embed(title="New rich embed", url=url)]},
            {"embeds": [discord.Embed(type="link", title="官方更新公告", url=url)]},
        ):
            await self.preview(before, NS(**(vars(after) | change)))
        await self.preview(before, after, seconds=601)
        self.assertEqual(self.rows('auto_news', 'stage'), [('linked',)])
        await self.send()
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_wwm_preview_preserves_hold_and_does_not_translate_changed_text(self):
        url = "https://example.invalid/announcement"
        before = self.relay("Read our latest changes.\n" + url)
        await self.intake(before)
        embed = discord.Embed(type="link", title="Explore the valley", url=url)
        after = NS(**(vars(before) | {"embeds": [embed]}))
        await self.preview(before, NS(**(vars(after) | {"content": "Rewritten release.\n" + url})))
        await self.send()
        await self.preview(before, after)
        await self.send()
        self.assertEqual(self.rows('auto_news', 'stage'), [('held',)])
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_wwm_preview_respects_other_owner_and_existing_translation_claim(self):
        for i, prefix in enumerate(("", "See the new features.\n"), 1):
            url = f"https://example.invalid/story/{i}"
            before = self.relay(prefix + url, sequence=i)
            await self.intake(before)
            if not prefix:
                with connect_sqlite(self.path) as db:
                    db.execute("UPDATE fc27_delivery_owner SET owner='manual' WHERE version=?",
                               ("follow:" + str(before.reference.message_id),))
            else:
                key, item, parent, _ = self.store.next(NOW + 610)
                self.assertIsNotNone(self.store.follow_job(key, item, parent, NOW + 610))
            original = self.rows('auto_news', 'stage,packet,available')
            embed = discord.Embed(type="link", title="Explore the valley", url=url)
            await self.preview(before, NS(**(vars(before) | {"embeds": [embed]})))
            self.assertEqual(self.rows('auto_news', 'stage,packet,available'), original)
        self.assertIn(('manual',), self.rows('fc27_delivery_owner', 'owner'))
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_wwm_preview_keeps_history_checks_for_reply_and_thread(self):
        for i in (1, 2):
            url = f"https://example.invalid/article/{i}"
            before = self.relay(url, sequence=i)
            await self.intake(before)
            embed = discord.Embed(type="article", title="Explore the valley", url=url)
            after = NS(**(vars(before) | {"embeds": [embed]}))
            await self.preview(before, after)
            if i == 1:
                reply = self.original("繁體中文翻譯已經發佈。")
                reply.id = 123
                reply.webhook_id = None
                reply.type = discord.MessageType.reply
                reply.reference.message_id = before.id
                self.messages.append(reply)
            else:
                after.flags.has_thread = True
            await self.send()
        self.assertEqual(self.rows('auto_news', 'stage'), [('held',), ('held',)])
        self.channel.send.assert_not_awaited()
        self.cog.translate_reviewed.assert_not_awaited()

    async def test_wwm_preview_requires_english_preview_and_eligible_original(self):
        for i, (text, title) in enumerate((
            ("Read the full release announcement.", "官方更新公告"),
            ("Read the full release announcement.", "123456"),
            ("123456", "Explore the valley"),
        ), 1):
            url = f"https://example.invalid/updates/{i}"
            before = self.relay(text + "\n" + url, sequence=i)
            await self.intake(before)
            embed = discord.Embed(type="link", title=title, url=url)
            await self.preview(before, NS(**(vars(before) | {"embeds": [embed]})))
            await self.send()
        self.assertEqual(self.rows('auto_news', 'stage'), [('held',), ('held',), ('linked',)])
        self.cog.translate_reviewed.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_wwm_preview_during_create_waits_for_first_receipt(self):
        url = "https://example.invalid/announcement"
        before = self.relay(url)
        embed = discord.Embed(type="link", title="Explore the valley", url=url)
        after = NS(**(vars(before) | {"embeds": [embed]}))
        started, release = asyncio.Event(), asyncio.Event()
        to_thread = asyncio.to_thread

        async def slow_write(func, *args, **kwargs):
            if func == self.store.observe:
                started.set()
                await release.wait()
            return await to_thread(func, *args, **kwargs)

        with patch('asyncio.to_thread', new=slow_write), patch.object(pilot.time, 'time', return_value=NOW):
            create = asyncio.create_task(self.cog.on_message(before))
            await asyncio.wait_for(started.wait(), timeout=2)
            edit = asyncio.create_task(self.cog.on_message_edit(before, after))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(create, edit)
        self.messages.append(after)
        await self.send()
        self.cog.translate_reviewed.assert_awaited_once_with(source_text(after), channel_id=DESTINATIONS[HMT])
        self.channel.send.assert_awaited_once()
