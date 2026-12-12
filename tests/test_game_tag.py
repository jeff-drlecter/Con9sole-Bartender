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
                 channel_id=102, message=N(author=self.bot.user, content=self.msg.reply.call_args.kwargs.get('content', '') if self.msg.reply.called else '', reference=N(message_id=303, channel_id=102),
                                          edit=AsyncMock()),
                 response=N(defer=AsyncMock()), edit_original_response=AsyncMock())

    async def expire(self):
        self.now = self.start.timestamp() + 301
        await self.cog.process()

    async def test_steam_url_receipt_duplicate_and_no_private_handles(self):
        self.msg.content = 'https://steamcommunity.com/id/Player_test/'
        url = 'https://steamcommunity.com/profiles/76561197960265729'
        self.link.return_value = url
        await self.cog.on_message(self.msg)
        self.link.assert_not_awaited()
        await self.expire()
        self.link.assert_awaited_once_with('steam', 'id/Player_test')
        code, rev = store.own(*self.keys)['steam']
        self.assertEqual((code, store.own_steam_link(*self.keys, rev)), ('1', url))
        response = self.msg.reply.call_args.kwargs
        self.assertTrue(response['silent'])
        self.assertIn(url, str(response['embed'].to_dict()))
        self.assertNotIn('Player_test', str(response['embed'].to_dict()))
        for post, content in enumerate(('Steam:1', '76561197960265729', url), 400):
            self.msg.id, self.msg.content = post, content
            self.msg.created_at = datetime.fromtimestamp(self.now, tz=timezone.utc)
            await self.cog.on_message(self.msg)
            self.now += 301
            await self.cog.process()
            self.assertNotIn('view', self.msg.reply.call_args.kwargs)
            self.assertEqual(store.own(*self.keys)['steam'], (code, rev))
        self.assertFalse(store.alternates(*self.keys))

    async def test_steam_vanity_reassigned_before_choice_does_not_replace(self):
        self.now -= 1
        store.save(*self.keys, 'steam', '7')
        self.now += 1
        self.msg.content = 'Steam:Test_User'
        self.link.side_effect = ['https://steamcommunity.com/profiles/76561197960265729',
                                 'https://steamcommunity.com/profiles/76561197960265730']
        await self.cog.on_message(self.msg)
        await self.expire()
        self.assertIn('好友代碼：1', self.msg.reply.call_args.kwargs['content'])
        i = self.click()
        await entry.AccountChoice().replace.callback(i)
        i.message.edit.assert_not_awaited()
        self.assertEqual(store.own(*self.keys)['steam'][0], '7')
        self.assertEqual(i.edit_original_response.call_args.kwargs['content'], entry.EXPIRED)

    async def test_steam_link_follows_promotion_without_leaking_to_previous_primary(self):
        self.now -= 1
        store.save(*self.keys, 'steam', '7')
        self.now += 1
        self.msg.content = 'Steam:Test_User'
        self.link.return_value = 'https://steamcommunity.com/profiles/76561197960265729'
        await self.cog.on_message(self.msg)
        await self.expire()
        await entry.AccountChoice().add.callback(self.click())
        for expected in ('1', '7'):
            token = store.alternates(*self.keys)[0][0]
            rev = store.own(*self.keys)['steam'][1]
            self.assertTrue(store.manage_alternate(*self.keys, token, True, rev))
            code, current = store.own(*self.keys)['steam']
            self.assertEqual(code, expected)
            self.assertEqual(bool(store.own_steam_link(*self.keys, current)), expected == '1')
            self.assertIsNone(store.own_steam_link(*self.keys, rev))

    async def recovery(self, text='Steam:Unknown_Alias'):
        self.msg.content = text
        await self.cog.on_message(self.msg)
        self.msg.reply.assert_not_awaited()
        await self.expire()
        await self.cog.process()
        self.msg.reply.assert_awaited_once()
        public = self.msg.reply.call_args.kwargs
        self.assertTrue(public['silent'] and public['suppress_embeds'])
        self.assertFalse(public['mention_author'])
        self.assertEqual(public['allowed_mentions'].to_dict()['parse'], [])
        self.assertTrue(public['view'].is_persistent())
        self.assertNotIn('https:', public['content'])
        # A newly registered view handles an old reply across a restart.
        handler = entry.SteamRecovery()
        self.addCleanup(handler.stop)
        click = self.click()
        await handler.search.callback(click)
        self.assertTrue(click.response.defer.call_args.kwargs['ephemeral'])
        view = click.edit_original_response.call_args.kwargs['view']
        self.addCleanup(view.stop)
        return view

    async def submit_profile(self, view, raw='https://steamcommunity.com/id/Correct/'):
        click = self.click()
        click.response.send_modal = AsyncMock()
        await view.paste.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        self.addCleanup(modal.stop)
        modal.value._value = raw
        submit = self.click()
        await modal.on_submit(submit)
        self.assertTrue(submit.response.defer.call_args.kwargs['ephemeral'])
        submit.message.edit.assert_not_awaited()
        result = submit.edit_original_response.call_args.kwargs
        self.assertEqual(result['allowed_mentions'].to_dict()['parse'], [])
        if result.get('view'):
            self.addCleanup(result['view'].stop)
        return result

    async def test_search_private_confirm_and_replay(self):
        view = await self.recovery()
        self.assertIn('https://steamcommunity.com/search/users/?text=Unknown_Alias',
                      [item.url for item in view.children])
        url = tag.steam.profile_url('42')
        self.link.return_value = url
        result = await self.submit_profile(view)
        self.assertIn(url, result['content'])
        self.assertIn('42', result['content'])
        self.assertFalse(store.own(*self.keys))
        confirm = result['view']
        self.assertNotIn(confirm.add, confirm.children)
        i = self.click()
        await confirm.save.callback(i)
        i.message.edit.assert_not_awaited()
        code, rev = store.own(*self.keys)['steam']
        self.assertEqual((code, store.own_steam_link(*self.keys, rev)), ('42', url))
        await confirm.save.callback(self.click())
        self.assertEqual(store.own(*self.keys)['steam'][1], rev)
        self.msg.reply.assert_awaited_once()

    async def test_display_name_only_search_and_bad_url_retry(self):
        view = await self.recovery('Steam：小明 Test')
        self.link.assert_not_awaited()
        self.assertIn('https://steamcommunity.com/search/users/?text=%E5%B0%8F%E6%98%8E%20Test',
                      [item.url for item in view.children])
        bad = await self.submit_profile(view, 'https://steamcommunity.com.evil.invalid/id/Alice/')
        self.link.assert_not_awaited()
        retry = await self.submit_profile(bad['view'], '76561197960265729')
        self.assertIn('未儲存', retry['content'])
        self.assertFalse(store.own(*self.keys))

    async def test_search_rejects_other_user_expired_and_removed_source(self):
        view = await self.recovery()
        wrong = self.click(92)
        await self.cog.recovery.search.callback(wrong)
        self.assertIsNone(wrong.edit_original_response.call_args.kwargs['view'])
        self.link.return_value = tag.steam.profile_url('88')
        confirm = (await self.submit_profile(view))['view']
        await confirm.save.callback(self.click(92))
        with patch.object(self.channel, 'fetch_message', side_effect=entry.SourceUnavailable()):
            await confirm.save.callback(self.click())
        self.now += 600
        await confirm.save.callback(self.click())
        self.assertFalse(store.own(*self.keys))
        self.assertEqual(self.link.await_count, 2)

    async def test_search_rejects_reassigned_alias_and_concurrent_edit(self):
        view = await self.recovery()
        self.link.return_value = tag.steam.profile_url('12')
        confirm = (await self.submit_profile(view))['view']
        self.link.return_value = tag.steam.profile_url('13')
        await confirm.save.callback(self.click())
        self.assertFalse(store.own(*self.keys))
        self.link.return_value = tag.steam.profile_url('12')
        store.save(*self.keys, 'steam', '999')
        await confirm.save.callback(self.click())
        self.assertEqual(store.own(*self.keys)['steam'][0], '999')
        self.assertFalse(store.alternates(*self.keys))

    async def test_search_existing_can_add_without_overwriting(self):
        self.now -= 1
        store.save(*self.keys, 'steam', '15')
        self.now += 1
        view = await self.recovery()
        self.link.return_value = tag.steam.profile_url('12')
        confirm = (await self.submit_profile(view))['view']
        self.assertEqual(confirm.save.label, '取代主帳號')
        await confirm.add.callback(self.click())
        self.assertEqual(store.own(*self.keys)['steam'][0], '15')
        self.assertEqual([row[2] for row in store.alternates(*self.keys)], ['12'])
        await confirm.save.callback(self.click())
        self.assertEqual(store.own(*self.keys)['steam'][0], '15')
        self.msg.reply.assert_awaited_once()

    async def test_search_source_changed_during_final_lookup(self):
        view = await self.recovery()
        self.link.return_value = tag.steam.profile_url('23')
        confirm = (await self.submit_profile(view))['view']
        async def change(*_):
            self.msg.content = 'PSN:NewID'
            return tag.steam.profile_url('23')
        self.link.side_effect = change
        await confirm.save.callback(self.click())
        self.assertFalse(store.own(*self.keys))

    async def test_steam_unknown_vanity_never_becomes_handle(self):
        self.msg.content = 'Steam:Unknown_Alias'
        await self.cog.on_message(self.msg)
        await self.expire()
        self.assertFalse(store.own(*self.keys))
        self.assertIn('未儲存', self.msg.reply.call_args.kwargs['content'])
        self.assertTrue(self.msg.reply.call_args.kwargs['silent'])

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
        self.msg.content = 'Steam:Demo Player'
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
                     'steam:0', 'steam:76561197960265728', 'riot:name', 'https://example.org', 'EA:bad tag']:
            self.assertIsNone(tag.parse(text), text)
        self.assertEqual(tag.parse('PSN：Player_0'), ('psn', 'Player_0'))
        self.assertEqual(tag.parse('steam:000123'), ('steam', '000123'))
        self.assertEqual(tag.parse('Riot ID:Player One#TW'), ('riot', 'Player One#TW'))

    def test_steam_qualified_identifiers_only(self):
        for item in ['Steam:1', 'Steam ID:76561197960265729', 'SteamID64:76561197960265729',
                     '76561197960265729', '<https://steamcommunity.com/profiles/76561197960265729/>']:
            self.assertEqual(tag.parse(item), ('steam', '1'))
        for item in ['Steam:Test_Name', 'https://steamcommunity.com/id/Test_Name/?l=tchinese']:
            self.assertEqual(tag.parse(item), ('steam', 'id/Test_Name'))
        self.assertEqual(tag.parse('https://steamcommunity.com/id/123/'), ('steam', 'id/123'))
        for item in ['Steam:4294967296', 'Steam:76561202255233024', 'Steam:0', '1', 'Test_Name',
                     'https://steamcommunity.com@host.invalid/id/abc', 'https://steamcommunity.com.invalid/id/abc',
                     'https://steamcommunity.com/id/a/b', 'https://steamcommunity.com/id/%2e%2e',
                     'Steam:https://steamcommunity.com/id/test?token=abc', 'Steam:foo@bar.test',
                     'https://steamcommunity.com/id/foo#bar', 'Steam:abc\nPSN:fake']:
            self.assertIsNone(tag.parse(item), item)

    async def test_steam_exact_vanity_and_fixed_host(self):
        with patch.object(tag.aiohttp, 'ClientSession') as session:
            get = session.return_value.__aenter__.return_value.get = MagicMock()
            resp = get.return_value.__aenter__.return_value
            resp.status = 200
            resp.content = MagicMock()
            account = b'<steamID64>76561197960265729</steamID64>'
            alias = b'<customURL><![CDATA[Example_Name]]></customURL>'
            async def lookup(data):
                resp.content.iter_chunked.return_value.__aiter__.return_value = [data]
                return await tag.resolve(tag.parse('Steam:Example_Name'))
            xml = b'<profile>' + account + alias + b'</profile>'
            self.assertEqual(await lookup(xml), (('steam','1'), 'https://steamcommunity.com/profiles/76561197960265729'))
            get.assert_called_once_with('https://steamcommunity.com/id/Example_Name/?xml=1', allow_redirects=False)
            for bad in [xml.replace(alias, b''), xml.replace(b'Example', b'Other'), xml.replace(account, account*2),
                        xml[:-1], b'<!DOCTYPE profile>' + xml, b'<html>' + xml + b'</html>', b'x' * 262145]:
                with self.assertRaises(ValueError):
                    await lookup(bad)
            resp.content.iter_chunked.return_value.__aiter__.return_value = [xml]
            with self.assertRaises(ValueError):
                await tag.resolve(('steam', '2'))
            resp.status = 429
            with self.assertRaises(ValueError):
                await lookup(xml)
            resp.status = 503
            self.assertEqual(await tag.resolve(('steam','2')), (('steam','2'), None))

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
            self.assertTrue(await check(b'<profile><steamID64>76561197960265729</steamID64></profile>', 'steam', '1'))
            self.assertFalse(get.call_args.kwargs['allow_redirects'])
            self.assertIsNone(await check(b'x' * 262145))
            response.status = 302
            self.assertIsNone(await check(title + b'Online ID Game_01'))
            get.side_effect = asyncio.TimeoutError()
            self.assertIsNone(await check(title))
