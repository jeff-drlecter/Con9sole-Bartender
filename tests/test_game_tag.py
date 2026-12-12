import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from cogs import game_tag as entry
from features import game_ids as store, game_tag as tag


class Intake(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, 'STATS_DB', Path(folder) / 'private.db'))
        self.start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.clock = self.enterContext(patch.object(store, 'time', N(time=lambda: self.now)))
        self.now = self.start.timestamp()
        self.link = self.enterContext(patch.object(tag, 'profile_link', AsyncMock(return_value=None)))
        self.user = N(id=91, bot=False, display_name='Player', display_avatar=N(url='https://example.org/avatar'))
        self.channel = N(id=102, type=discord.ChannelType.text, name=config.GAME_ID_REGISTRATION_CHANNEL,
                         permissions_for=lambda _: N(send_messages=True))
        self.guild = N(id=config.GUILD_ID, text_channels=[self.channel], me=None)
        self.msg = N(id=303, author=self.user, type=discord.MessageType.default, attachments=[], stickers=[],
                     reference=None, webhook_id=None, channel=self.channel, guild=self.guild, created_at=self.start,
                     edited_at=None, content='PSN:Game_01', reply=AsyncMock())
        self.channel.fetch_message = AsyncMock(return_value=self.msg)
        self.fresh = self.enterContext(patch.object(entry, 'fresh_access', AsyncMock(return_value=(self.user, self.channel))))
        self.bot = N(get_guild=lambda _: self.guild, user=N(id=1), get_cog=lambda _: None)
        self.cog = entry.GameTag(self.bot)
        self.keys = self.guild.id, self.user.id

    def click(self, uid=91):
        return N(client=self.bot, user=N(id=uid, bot=False), guild_id=self.guild.id, guild=self.guild,
                 channel_id=102, message=N(author=self.bot.user, reference=N(message_id=303, channel_id=102),
                                          edit=AsyncMock()),
                 response=N(defer=AsyncMock()), edit_original_response=AsyncMock())

    async def expire(self):
        self.now = self.start.timestamp() + 301
        await self.cog.process()

    async def test_steam_equivalent_codes_primary_and_extra(self):
        self.now -= 2
        store.save(*self.keys, 'steam', '000123')
        self.now += 2
        self.msg.content = 'Steam:123'
        await self.cog.on_message(self.msg)
        await self.expire()
        self.assertNotIn('view', self.msg.reply.call_args.kwargs)
        self.assertEqual(store.own(*self.keys)['steam'][0], '000123')
        for post, code in ((304, '000456'), (305, '456')):
            self.msg.id = post
            self.msg.created_at = datetime.fromtimestamp(self.now, tz=timezone.utc)
            self.msg.content = 'Steam:' + code
            await self.cog.on_message(self.msg)
            self.now += 301
            await self.cog.process()
            if post == 304:
                i = self.click()
                i.message.reference.message_id = post
                await self.msg.reply.call_args.kwargs['view'].add.callback(i)
        self.assertNotIn('view', self.msg.reply.call_args.kwargs)
        self.assertEqual(len(store.alternates(*self.keys)), 1)
        store.save(*self.keys, 'steam', '456')
        self.assertFalse(store.alternates(*self.keys))

    async def test_expire_receipts_when_destination_is_missing(self):
        await self.cog.on_message(self.msg)
        store.save(*self.keys, 'ea', 'Game_01')
        self.guild.text_channels.clear()
        self.now += 901
        await self.cog.process()
        with store.connect_sqlite(store.STATS_DB) as db:
            self.assertFalse(db.execute('SELECT 1 FROM game_id_posts').fetchall())
            self.assertFalse(db.execute('SELECT 1 FROM game_id_barriers').fetchall())
        self.msg.reply.assert_not_awaited()

    async def test_explicit_test_preview_does_not_earn_chat_xp(self):
        from cogs.community_levels import CommunityLevels
        levels = N(cfg={'mode': 'on'}, credit=AsyncMock())
        self.msg.author = MagicMock(spec=discord.Member, bot=False)
        self.channel.id = config.SQUAD_TEST_CHANNEL_ID
        self.msg.content = '試填 PSN:Game_01'
        await CommunityLevels.on_message(levels, self.msg)
        levels.credit.assert_not_awaited()
        self.msg.content = '普通聊天'
        await CommunityLevels.on_message(levels, self.msg)
        levels.credit.assert_awaited_once()

    def enable_style(self):
        self.guild.me = self.bot.user
        self.channel.permissions_for = lambda _: discord.Permissions(send_messages=True, attach_files=True)
        self.bot.get_cog = lambda _: N(ledger=N(public_card=lambda *_: (51, '俱樂部會員', 'coast')))
        self.enterContext(patch('features.member_keepsake.display_title', return_value='收藏家'))
        self.enterContext(patch('features.member_keepsake.collection_size', side_effect=AssertionError('public receipt')))

    async def test_receipt_with_selected_style_and_private_controls(self):
        self.enable_style()
        await self.cog.on_message(self.msg)
        await self.expire()
        card = self.msg.reply.await_args.kwargs
        self.assertEqual(card['files'][0].filename, 'con9sole-coast.jpg')
        self.assertTrue(card['silent'])
        text = str(card['embed'].to_dict())
        for expected in ['Game_01', 'Lv.51', '收藏家', '俱樂部會員']:
            self.assertIn(expected, text)
        for private in ['餘額', 'XP', '排名', '酒吧收藏', '下一個稱號']:
            self.assertNotIn(private, text)
        self.assertEqual([item.label for item in card['view'].children], ['我的會員卡', '登記 ID', '開主選單'])

    async def test_bare_hint_then_edit_before_cutoff_restart_and_no_repeat(self):
        self.msg.content = 'Game_01'
        await self.cog.on_message(self.msg)
        await self.cog.on_message(self.msg)
        self.msg.reply.assert_awaited_once()
        self.assertIn('平台', self.msg.reply.call_args.kwargs['content'])
        self.msg.content = 'PSN：Game_02'
        self.msg.edited_at = self.start + timedelta(seconds=299)
        self.now += 299
        await self.cog.process()
        self.assertEqual(store.own(*self.keys), {})
        self.cog = entry.GameTag(self.bot)
        self.link.return_value = 'https://profile.playstation.com/Game_02'
        await self.expire()
        original = store.own(*self.keys)
        self.assertEqual(original['psn'][0], 'Game_02')
        self.msg.content = 'PSN:Other_01'
        await self.cog.on_message(self.msg)
        await self.cog.process()
        self.assertEqual(original, store.own(*self.keys))
        self.assertEqual(self.msg.reply.await_count, 2)
        for call in self.msg.reply.call_args_list:
            self.assertTrue(call.kwargs['silent'])
            self.assertFalse(call.kwargs['mention_author'])
            self.assertEqual(call.kwargs['allowed_mentions'].to_dict()['parse'], [])
        card = self.msg.reply.call_args.kwargs
        self.assertNotIn('content', card)
        self.assertIn(self.link.return_value, str(card['embed'].fields))

    async def test_sandbox_explicit_preview_only_no_queue_or_member_write(self):
        self.channel.id = config.SQUAD_TEST_CHANNEL_ID
        self.channel.name = '體驗交流'
        await self.cog.on_message(self.msg)
        self.msg.reply.assert_not_awaited()
        self.msg.content = '試填 PSN:Game_01'
        await self.cog.on_message(self.msg)
        response = self.msg.reply.call_args.kwargs
        self.assertIn('未寫入', response['embed'].footer.text)
        self.assertTrue(response['silent'])
        self.msg.content = '試填 Steam:Game_01'
        await self.cog.on_message(self.msg)
        self.assertIn('數字好友代碼', self.msg.reply.call_args.kwargs['content'])
        await self.expire()
        self.assertFalse(store.due_posts(self.guild.id, self.channel.id))
        self.assertFalse(store.own(*self.keys))

    async def test_source_disappears_during_lookup(self):
        await self.cog.on_message(self.msg)
        self.fresh.side_effect = [(self.user, self.channel), entry.SourceUnavailable()]
        await self.expire()
        self.assertFalse(store.own(*self.keys))
        self.msg.reply.assert_not_awaited()

    async def test_cancel_and_expiry_never_replace(self):
        view = await self.prompt()
        await view.cancel.callback(self.click())
        await view.replace.callback(self.click())
        self.assertFalse(store.waiting(303, self.guild.id, 102, 91))
        self.assertEqual(store.own(*self.keys)['psn'][0], 'Previous')

    async def test_expired_choice_denied(self):
        view = await self.prompt()
        self.now += 601
        await view.add.callback(self.click())
        self.assertFalse(store.alternates(*self.keys))

    async def test_unchanged_invalid_input_only_one_hint(self):
        self.msg.content = 'Steam:Demo_Player'
        await self.cog.on_message(self.msg)
        await self.expire()
        self.msg.reply.assert_awaited_once()
        self.assertEqual(store.own(*self.keys), {})
        self.link.assert_not_awaited()

    async def test_deleted_lost_access_and_late_edit_fail_closed(self):
        await self.cog.on_message(self.msg)
        self.msg.edited_at = self.start + timedelta(seconds=302)
        self.now += 305
        await self.cog.process()
        self.msg.reply.assert_not_awaited()
        self.assertEqual(store.own(*self.keys), {})
        self.link.assert_not_awaited()

    async def test_source_unavailable(self):
        await self.cog.on_message(self.msg)
        self.fresh.side_effect = entry.SourceUnavailable()
        await self.expire()
        self.msg.reply.assert_not_awaited()
        self.assertFalse(store.own(*self.keys))

    async def test_duplicate_channel_bot_forward_wrong_guild_and_threads_ignored(self):
        for obj, key, value in [(self.guild, 'text_channels', [self.channel, self.channel]),
                                (self.guild, 'id', 77), (self.msg, 'webhook_id', 1),
                                (self.msg, 'reference', object()), (self.user, 'bot', True),
                                (self.channel, 'type', discord.ChannelType.public_thread),
                                (self.channel, 'name', '其他')]:
            with patch.object(obj, key, value):
                await self.cog.on_message(self.msg)
        await self.expire()
        self.msg.reply.assert_not_awaited()
        self.fresh.assert_not_awaited()

    async def test_text_fallback_no_private_fields_or_consent_reset_on_same_value(self):
        store.save(*self.keys, 'ea', 'NotForSharing')
        self.now += 1
        self.msg.content = 'Riot:遊戲玩家#TW'
        await self.cog.on_message(self.msg)
        await self.expire()
        card = str(self.msg.reply.call_args.kwargs['embed'].to_dict())
        self.assertIn('遊戲玩家#TW', card)
        for hidden in ('餘額', 'NotForSharing', '開啟個人檔案'):
            self.assertNotIn(hidden, card)
        before = store.own(*self.keys)
        self.msg.id += 1
        self.msg.created_at = self.start + timedelta(seconds=301)
        await self.cog.on_message(self.msg)
        self.now += 302
        await self.cog.process()
        self.assertNotIn('embed', self.msg.reply.call_args.kwargs)
        self.assertEqual(store.own(*self.keys), before)

    async def prompt(self):
        self.now -= 10
        store.save(*self.keys, 'psn', 'Previous')
        self.now += 10
        await self.cog.on_message(self.msg)
        await self.expire()
        self.assertEqual(store.own(*self.keys)['psn'][0], 'Previous')
        self.assertNotIn('Previous', str(self.msg.reply.call_args))
        return self.msg.reply.call_args.kwargs['view']

    async def test_author_add_then_promote_and_remove(self):
        view = await self.prompt()
        stranger = self.click(92)
        await view.add.callback(stranger)
        stranger.message.edit.assert_not_awaited()
        self.assertFalse(store.alternates(*self.keys))
        self.enable_style()
        i = self.click()
        await entry.AccountChoice().add.callback(i)
        i.message.edit.assert_awaited_once()
        self.assertEqual(i.message.edit.await_args.kwargs['attachments'][0].filename, 'con9sole-coast.jpg')
        self.assertNotIn('Previous', str(i.message.edit.call_args.kwargs['embed'].to_dict()))
        self.assertEqual(store.own(*self.keys)['psn'][0], 'Previous')
        token, provider, value = store.alternates(*self.keys)[0]
        self.assertEqual(value, 'Game_01')
        await view.replace.callback(self.click())
        self.assertEqual(store.own(*self.keys)['psn'][0], 'Previous')
        self.assertTrue(store.manage_alternate(*self.keys, token, True, store.own(*self.keys)[provider][1]))
        self.assertEqual(store.own(*self.keys)['psn'][0], value)
        token, provider, value = store.alternates(*self.keys)[0]
        self.assertEqual(value, 'Previous')
        self.assertTrue(store.manage_alternate(*self.keys, token, False, store.own(*self.keys)[provider][1]))
        self.assertFalse(store.alternates(*self.keys))

    async def test_replace_revokes_existing_pair(self):
        view = await self.prompt()
        store.save(self.guild.id, 92, 'psn', 'Partner')
        args = self.guild.id, 'room', 91, 92, 'psn'
        rev = store.exchange(*args)['revisions']
        store.exchange(*args, consent=True, expected=rev)
        await view.replace.callback(self.click())
        self.assertEqual(store.exchange(*args)['state'], 'ready')
        self.assertEqual(store.own(*self.keys)['psn'][0], 'Game_01')

    async def test_newer_manual_deletion_beats_waiting_choice(self):
        view = await self.prompt()
        store.save(*self.keys, 'psn', '')
        await view.add.callback(self.click())
        self.assertFalse(store.alternates(*self.keys))
        self.assertFalse(store.own(*self.keys))

    async def test_send_uncertain_does_not_duplicate(self):
        self.msg.reply.side_effect = OSError()
        await self.cog.on_message(self.msg)
        await self.expire()
        before = store.own(*self.keys)
        await self.cog.process()
        self.assertEqual(store.own(*self.keys), before)
        self.msg.reply.assert_awaited_once()


class Formats(unittest.IsolatedAsyncioTestCase):
    def test_strict_single_handle(self):
        for text in ['PSN:', 'Unknown:Hello', 'PSN:Foo/Bar', 'psn:Foo\nsteam:12', 'PSN:@all',
                     'steam:0', 'steam:76561197960265729', 'riot:name', 'https://example.org', 'EA:bad tag']:
            self.assertIsNone(tag.parse(text), text)
        self.assertEqual(tag.parse('PSN：Player_0'), ('psn', 'Player_0'))
        self.assertEqual(tag.parse('steam:000123'), ('steam', '000123'))
        self.assertEqual(tag.parse('Riot ID:Player One#TW'), ('riot', 'Player One#TW'))

    async def test_public_profile_positive_evidence_required(self):
        with patch.object(tag.aiohttp, 'ClientSession') as session:
            get = session.return_value.__aenter__.return_value.get = MagicMock()
            response = get.return_value.__aenter__.return_value
            response.status = 200
            response.content = MagicMock()

            async def check(data, platform='psn', value='Game_01'):
                response.content.iter_chunked.return_value.__aiter__.return_value = [data]
                return await tag.profile_link(platform, value)

            title = b'<title>PlayStation Profile | Game_01</title>'
            self.assertIsNone(await check(title))
            self.assertIsNone(await check(title + b'<script>Online ID Game_01</script>'))
            self.assertTrue(await check(title + b'<p>Online ID</p><b>Game_01</b>'))
            self.assertTrue(await check(b'<steamID64>76561197960265729</steamID64>', 'steam', '1'))
            self.assertFalse(get.call_args.kwargs['allow_redirects'])
            self.assertIsNone(await check(b'x' * 262145))
            response.status = 302
            self.assertIsNone(await check(title + b'Online ID Game_01'))
            get.side_effect = asyncio.TimeoutError()
            self.assertIsNone(await check(title))
