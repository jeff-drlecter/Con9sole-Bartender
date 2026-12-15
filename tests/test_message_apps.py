import asyncio
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import config
from cogs.member_entry import MemberEntry
from cogs.cheers import Cheers
from cogs.squad_plans import SquadPlans
from features import message_apps as apps, drink_storage
from features.community_levels import Ledger, threshold
from features.collection_milestones import display_title
from features.member_keepsake import share_preview
from quick_bar_fakes import interaction, member


class MessageApps(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, 'GUILD_ID', 1))
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(drink_storage, 'STATS_DB', temp / 'titles.db'))
        self.enterContext(patch.object(drink_storage, 'DATA_DIR', temp))
        self.enterContext(patch('features.game_ids.STATS_DB', temp / 'ids.db'))
        self.viewer = interaction()
        self.guild, self.channel = self.viewer.guild, self.viewer.channel
        self.target = member(502, guild=self.guild)
        self.target.display_name = 'Player_One'
        self.target.name = 'one'
        self.target.display_avatar = discord.Asset(state=None, url='https://cdn.discordapp.com/embed/avatars/0.png',
                                                   key='0', animated=False)
        self.target.joined_at = datetime(2021, 1, 1, tzinfo=timezone.utc)
        self.msg = N(id=401, channel=self.channel, guild=self.guild, author=self.target,
                     content='do-not-copy', webhook_id=None)
        self.channel.fetch_message = AsyncMock(return_value=self.msg)
        self.guild.fetch_member = AsyncMock(return_value=self.target)
        self.access = self.enterContext(patch.object(apps, 'fresh_access',
                                                   AsyncMock(return_value=(self.viewer.user, self.channel))))
        self.cog = N(ledger=Ledger(temp / 'levels.db'), menu_entry=AsyncMock())
        self.cog.ledger.set_card_style(1, 502, 'coast')
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True,
                                                                        read_message_history=True)
        self.prepare(self.viewer)
        self.viewer.type = discord.InteractionType.application_command
        self.channel.send = AsyncMock()

    def prepare(self, i):
        i.client.get_cog.return_value = self.cog
        i.permissions.read_message_history = True
        i.app_permissions = discord.Permissions(attach_files=True, embed_links=True, send_messages=True, view_channel=True)
        return i

    def click(self, user=None):
        i = self.prepare(interaction(user or self.viewer.user, guild=self.guild, channel=self.channel))
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        return i

    async def test_real_guild_command_dispatch_and_persistent_view_after_reload(self):
        scope = discord.Object(1)
        async with commands.Bot(command_prefix='!', intents=discord.Intents.none()) as bot:
            for _ in range(2):
                cog = MemberEntry(bot)
                await bot.add_cog(cog)
                self.assertIn(cog.card_actions, bot.persistent_views)
                for name in ('查看會員卡', '約一局', '請喝一杯或加油'):
                    self.assertIsNone(bot.tree.get_command(name, type=discord.AppCommandType.message))
                    cmd = bot.tree.get_command(name, guild=scope, type=discord.AppCommandType.message)
                    self.assertIsNotNone(cmd)
                    if name == '查看會員卡':
                        await cmd.callback(self.viewer, self.msg)
                await bot.remove_cog('MemberEntry')
                self.assertTrue(cog.card_actions.is_finished())
                self.assertFalse(bot.tree.get_commands(guild=scope, type=discord.AppCommandType.message))
        self.assertEqual(self.viewer.response.defer.await_count, 2)
        self.channel.send.assert_not_awaited()

    async def test_card_matches_share_and_only_displays_selected_earned_title(self):
        drink_storage.init_drink_events_db()
        with drink_storage.connect_sqlite(drink_storage.STATS_DB) as db:
            db.execute("INSERT INTO drink_collection_titles VALUES ('1',502,'count:50')")
            db.execute("INSERT INTO drink_milestones VALUES ('1',502,'count:50','收藏家',50,NULL,'2026')")
            db.execute("INSERT INTO drink_milestones VALUES ('1',502,'count:1','未選擇',1,NULL,'2026')")
            db.executemany("INSERT INTO drink_collection VALUES (?, ?, ?, '匿名', 'Rare', '2026')",
                           [('1', 502, 'hidden-one'), ('1', 502, 'hidden-two'),
                            ('2', 502, 'foreign'), ('1', 503, 'other')])
        self.assertEqual(display_title(1, 502), '收藏家')
        self.assertIsNone(display_title(1, 503))
        with drink_storage.connect_sqlite(self.cog.ledger.path) as db:
            db.execute('INSERT INTO xp(guild,user,total) VALUES(1,502,?)', (threshold(51),))
        with patch.object(self.cog.ledger, 'profile', side_effect=AssertionError('private profile read')), \
                patch('features.game_ids.own', side_effect=AssertionError('handles read')), \
                patch('features.collection_milestones.collection_snapshot', side_effect=AssertionError('reconciled')):
            await apps.inspect_card(self.viewer, self.msg)
            share = self.click(self.target)
            await share_preview(self.cog, share)
        self.viewer.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        payload = self.viewer.edit_original_response.await_args.kwargs
        data = payload['embed'].to_dict()
        self.assertEqual(data, share.edit_original_response.await_args.kwargs['embed'].to_dict())
        self.assertEqual(data['thumbnail']['url'], self.target.display_avatar.url)
        self.assertEqual(payload['attachments'][0].filename, 'con9sole-coast.jpg')
        self.assertEqual(payload['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual([item.label for item in payload['view'].children], ['我的會員卡', '登記 ID', '開主選單'])
        for expected in ['Lv.51', '收藏家', '加入俱樂部已滿', '已收藏 **2** 款酒', 'Lv.100 · ★2｜俱樂部會員']:
            self.assertIn(expected, str(data))
        for secret in ['do-not-copy', '未選擇', '2021', 'XP', '餘額', '排名', '同步', '<@', 'hidden-', 'Lv.75', '還差', '▰', '▱']:
            self.assertNotIn(secret, str(data))
        self.channel.send.assert_not_awaited()
        self.viewer.message.edit.assert_not_awaited()

    async def test_last_title_missing_collection_and_no_attachment_permission(self):
        with drink_storage.connect_sqlite(self.cog.ledger.path) as db:
            db.execute('INSERT INTO xp(guild,user,total) VALUES(1,502,?)', (threshold(400) + 1234,))
        self.viewer.app_permissions.attach_files = False
        with patch('features.member_keepsake.collection_size', side_effect=OSError('offline')):
            with self.assertLogs('features.member_keepsake', level='WARNING'):
                await apps.inspect_card(self.viewer, self.msg)
        data = self.viewer.edit_original_response.await_args.kwargs
        self.assertEqual(data['attachments'], [])
        text = str(data['embed'].to_dict())
        self.assertIn('Lv.400', text)
        for label in ('下一個稱號', '收藏', 'XP', '俱樂部幣', '排名', '1234', 'attachment://'):
            self.assertNotIn(label, text)

    async def test_lookups_show_only_explicit_public_ids_with_proven_links(self):
        from features import game_ids as db
        from cogs.community_levels import CommunityLevels
        joined = db.membership_key(self.target)
        for key, value in [('riot', 'A_B#TW'), ('steam', '321'), ('psn', 'NotPublic')]:
            db.save(1, 502, key, value, checked=key == 'steam')
            if key != 'psn':
                db.set_visibility(1, 502, joined, key, db.own(1, 502)[key][1], None, True)
        with patch.object(db, 'own', side_effect=AssertionError('private inventory')):
            await apps.inspect_card(self.viewer, self.msg)
            lookup = await CommunityLevels.member_card(self.cog, self.viewer, self.target)
        for payload in (lookup, self.viewer.edit_original_response.await_args.kwargs):
            data = str(payload['embed'].to_dict())
            self.assertIn('`A_B#TW`', data)
            self.assertIn('https://steamcommunity.com/profiles/', data)
            for secret in ('NotPublic', 'XP', '餘額', '<@'):
                self.assertNotIn(secret, data)
        share = self.click(self.target)
        await share_preview(self.cog, share)
        self.assertNotIn('A_B#TW', str(share.edit_original_response.await_args.kwargs['embed'].to_dict()))
        self.channel.send.assert_not_awaited()
        with patch.object(db, 'visible_ids', side_effect=OSError):
            await apps.inspect_card(self.viewer, self.msg)
            self.assertNotIn('加好友', str(self.viewer.edit_original_response.await_args.kwargs['embed'].to_dict()))

    async def test_card_all_platforms_and_unchecked_steam_do_not_guess_urls(self):
        from features import game_ids as db
        values = dict(psn='Player_1', ea='Example', steam='456', riot='Test#TW', xbox='Player',
                      nba='Player', rockstar='Player', hunter='Test', delta='123', tfd='Example', wwm='1')
        self.assertEqual(set(values), set(db.PROVIDERS))
        for key, value in values.items():
            db.save(1, 502, key, value)
            db.set_visibility(1, 502, db.membership_key(self.target), key, db.own(1, 502)[key][1], None, True)
        await apps.inspect_card(self.viewer, self.msg)
        embed = self.viewer.edit_original_response.await_args.kwargs['embed']
        ids = '\n'.join(f.value for f in embed.fields if '加好友' in f.name)
        for label in db.PROVIDERS.values():
            self.assertIn(label, ids)
        self.assertNotIn('https:', ids)
        self.assertTrue(all(len(f.value) <= 1024 for f in embed.fields))
        self.assertLess(len(embed), 6000)

    async def test_public_buttons_open_clicker_only(self):
        controls = apps.CardActions()
        self.addCleanup(controls.stop)
        other = self.click(member(99, guild=self.guild))
        other.message.flags = discord.MessageFlags()
        await controls.mine.callback(other)
        self.cog.menu_entry.assert_awaited_once_with(other)
        with patch('features.game_id_ui.open_ids', new_callable=AsyncMock) as opened:
            await controls.register.callback(other)
            opened.assert_awaited_once_with(other)
            other.permissions.view_channel = False
            await controls.register.callback(other)
            opened.assert_awaited_once()
        other.message.edit.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_author_gone_wrong_channel_webhook_bot_and_view_loss_denied(self):
        for obj, key, value in [(self.msg, 'webhook_id', 5), (self.target, 'bot', True),
                                (self.viewer, 'channel_id', 42), (self.viewer, 'permissions', discord.Permissions(read_message_history=True))]:
            with patch.object(obj, key, value):
                await apps.inspect_card(self.viewer, self.msg)
            self.assertNotIn('embed', self.viewer.edit_original_response.await_args.kwargs)
        self.guild.fetch_member.side_effect = OSError()
        await apps.inspect_card(self.viewer, self.msg)
        self.assertNotIn('embed', self.viewer.edit_original_response.await_args.kwargs)
        self.channel.send.assert_not_awaited()

    async def test_plan_uses_existing_private_entry_without_inviting_anyone(self):
        plans = object.__new__(SquadPlans)
        self.viewer.client.get_cog.return_value = plans
        self.guild.me = None
        with patch('cogs.squad_plans.can_read', return_value=True), patch('features.language_preferences.language', return_value='tw'):
            await apps.plan(self.viewer, self.msg)
        payload = self.viewer.response.send_message.await_args.kwargs
        self.assertTrue(payload['ephemeral'])
        self.assertEqual(payload['allowed_mentions'].to_dict(), {'parse': []})
        self.assertNotIn('do-not-copy', str(payload['embed'].to_dict()))
        payload['view'].stop()
        self.channel.send.assert_not_awaited()

    async def confirmation(self):
        await apps.social(self.viewer, self.msg)
        self.viewer.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        prompt = self.viewer.edit_original_response.await_args.kwargs
        self.assertIn('公開', prompt['content'])
        self.assertIn('提及對方', prompt['content'])
        self.assertIn('one', prompt['content'])
        self.channel.send.assert_not_awaited()
        self.cog.do_cheers = AsyncMock()
        self.cog.do_drink = AsyncMock()
        return prompt['view']

    async def test_owner_only_confirmation_single_use_and_recipient(self):
        view = await self.confirmation()
        wrong = self.click(member(123, guild=self.guild))
        await view.cheer.callback(wrong)
        self.cog.do_cheers.assert_not_awaited()
        click = self.click()
        await asyncio.gather(view.cheer.callback(click), view.drink.callback(self.click()))
        self.cog.do_cheers.assert_awaited_once_with(click, to=self.target)
        self.cog.do_drink.assert_not_awaited()
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(self.channel.fetch_message.await_count, 2)

    async def test_confirmed_cheer_runs_existing_delivery_once_after_defer(self):
        view = await self.confirmation()
        click = self.click()
        cog = Cheers(click.client)
        cog._record_usage = AsyncMock()
        cog._complete_daily_bar = AsyncMock()
        click.client.get_cog.return_value = cog
        self.guild.get_member.return_value = self.target
        with (
            patch("cogs.cheers.get_cheers_retry_after", return_value=0),
            patch("cogs.cheers.touch_cheers_cooldown"),
            patch("cogs.cheers.add_member_hint", new_callable=AsyncMock),
            patch("cogs.cheers.credit_success", new=AsyncMock(return_value=None)) as credit,
        ):
            await view.cheer.callback(click)
            await view.cheer.callback(self.click())
        credit.assert_awaited_once()
        click.response.defer.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        data = self.channel.send.await_args.kwargs
        self.assertEqual(data['content'], '<@502>')
        self.assertEqual(data['allowed_mentions'].users, [self.target])
        self.assertFalse(data['allowed_mentions'].roles)
        self.assertFalse(data['allowed_mentions'].everyone)
        data['view'].stop()

    async def test_deleted_message_cancels_gift(self):
        view = await self.confirmation()
        self.channel.fetch_message.side_effect = OSError()
        await view.drink.callback(self.click())
        self.cog.do_drink.assert_not_awaited()

    async def test_recipient_lost_visibility_after_prompt(self):
        view = await self.confirmation()
        self.channel.permissions_for.side_effect = lambda m: discord.Permissions(
            view_channel=m.id != self.target.id, send_messages=True)
        await view.cheer.callback(self.click())
        self.cog.do_cheers.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_recipient_left_private_thread_after_prompt(self):
        view = await self.confirmation()
        thread = MagicMock(spec=discord.Thread)
        thread.guild = self.guild
        thread.is_private.return_value = True
        thread.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages_in_threads=True)
        thread.fetch_message = AsyncMock(return_value=self.msg)
        thread.fetch_member = AsyncMock(side_effect=discord.NotFound(N(status=404, reason='gone'), 'gone'))
        self.access.return_value = self.viewer.user, thread
        await view.drink.callback(self.click())
        thread.fetch_member.assert_awaited_once_with(self.target.id)
        self.cog.do_drink.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_read_only_recipient_can_still_receive(self):
        view = await self.confirmation()
        self.channel.permissions_for.side_effect = lambda m: discord.Permissions(
            view_channel=True, send_messages=m.id != self.target.id)
        click = self.click()
        await view.cheer.callback(click)
        self.cog.do_cheers.assert_awaited_once_with(click, to=self.target)

    async def test_revoked_send_cancels_cheer(self):
        view = await self.confirmation()
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        await view.cheer.callback(self.click())
        self.cog.do_cheers.assert_not_awaited()
