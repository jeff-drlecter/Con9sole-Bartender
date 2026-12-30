"""Replay the production buttons with synthetic Discord objects only."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from cogs.helper_sandbox import ROOM_ID
from cogs.member_entry import MemberEntryView
from cogs.menu import Menu
from core.newcomer_routes import show_route
from core.private_source import SourceUnavailable
from features import helper_contact as contact
from features.assistant_intro import GuideIntro
from features.menu_search import find_paths
from quick_bar_fakes import interaction


class ContactFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", HELPER_SANDBOX="1"))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(self.tmp) / 'demo.sqlite3'
        self.enterContext(patch.object(contact, 'receipt_path', return_value=self.db))
        i = self.i = interaction()
        i.type = discord.InteractionType.component
        i.guild_id = i.guild.id = config.GUILD_ID
        i.channel_id = i.channel.id
        i.channel.is_nsfw.return_value = False
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.user.guild, i.user.pending = i.guild, False
        i.user.is_timed_out.return_value = False
        i.user.roles = [N(id=config.VERIFIED_ROLE_ID, managed=True)]
        i.client.user.id = 9009
        board = self.board = MagicMock(spec=discord.TextChannel)
        board.type, board.guild, board.id = discord.ChannelType.text, i.guild, ROOM_ID
        board.is_nsfw.return_value = False
        board.overwrites = {}
        board.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=False)
        self.cog = N(enabled=True, channel=board)
        i.client.get_cog.return_value = self.cog
        self.role = MagicMock(spec=discord.Role)
        self.role.id, self.role.managed = config.HELPER_ROLE_IDS[0], False
        self.role.is_default.return_value = False
        self.role.mentionable = True
        self.role.permissions = discord.Permissions.none()
        self.role.mention = f'<@&{self.role.id}>'
        i.guild.get_role.return_value = self.role
        self.bot = N(id=i.client.user.id, bot=True, guild=i.guild)
        i.guild.fetch_member = AsyncMock(return_value=self.bot)
        self.access = discord.Permissions(view_channel=True, read_message_history=True, send_messages=True, embed_links=True)
        board.permissions_for.side_effect = lambda subject: (
            discord.Permissions.none() if subject is i.guild.default_role else self.access)
        board.send = AsyncMock(return_value=N(id=111, channel=board))
        self.authorize = self.enterContext(patch('core.private_source.fresh_access',
            AsyncMock(return_value=(i.user, i.channel))))
        self.board_lookup = self.enterContext(patch.object(contact, 'fresh_channel',
            AsyncMock(return_value=(board, None))))

    async def panel(self):
        await show_route(self.i, 'help')
        reply = self.i.followup.send.await_args.kwargs
        self.assertTrue(reply['ephemeral'])
        self.assertNotIn(str(config.SUPPORT_CHANNEL_ID), reply['content'])
        return reply['view']

    async def form(self, category=0):
        view = await self.panel()
        await view.children[category].callback(self.i)
        form = self.i.response.send_modal.await_args.args[0]
        form.body._value = '測試求助 @everyone <@123> https://example.invalid'
        return form

    async def test_entry_private_and_cancel(self):
        i = self.i
        await Menu(i.client).open_support_menu(i)
        reply = i.edit_original_response.await_args.kwargs
        self.assertEqual(reply['attachments'], [])
        self.assertEqual([b.label for b in reply['view'].children], [*contact.KINDS, '返回'])
        i.message.flags = discord.MessageFlags(ephemeral=False)
        await MemberEntryView(welcome=True).open(i, 'help')
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        i.message.flags = discord.MessageFlags(ephemeral=True)
        for n, kind in enumerate(contact.KINDS):
            form = await self.form(n)
            self.assertIn(kind, form.title)
            form.stop()
        self.board.send.assert_not_awaited()
        i.channel.send.assert_not_called()

    async def test_help_and_search_match_configured_mode(self):
        from features.menu_embeds import build_help_embed
        for code in ('hk', 'neutral', 'tw'):
            with patch('features.language_preferences.language', return_value=code):
                self.assertIn('私下填寫', build_help_embed(self.i.user).description)
                with patch.dict('os.environ', HELPER_SANDBOX='0'):
                    self.assertNotIn('私下填寫', build_help_embed(self.i.user).description)
                    self.assertNotIn('Helper', str(find_paths('舉報', code)))

    async def test_guide_and_legacy_button_discovery(self):
        i = self.i
        for code in ('neutral', 'hk', 'tw'):
            for term in ('舉報', '站務意見箱', '建議'):
                self.assertIn('Helper', find_paths(term, code)[0])
            await GuideIntro(i, code).help.callback(i)
            self.assertIsInstance(i.followup.send.await_args.kwargs['view'], contact.ContactView)
        entry = MemberEntryView(legacy=True)
        await next(b for b in entry.children if b.custom_id == 'entry:help:v1').callback(i)
        self.assertIsInstance(i.followup.send.await_args.kwargs['view'], contact.ContactView)
        self.board.send.assert_not_awaited()

    async def test_revocation_during_form_and_failed_receiver(self):
        form = await self.form(2)
        self.board.overwrites = {discord.Object(id=99): discord.PermissionOverwrite(view_channel=True)}
        await form.on_submit(self.i)
        self.assertEqual(self.i.edit_original_response.await_args.kwargs['content'], contact.DENIED)
        self.board.send.assert_not_awaited()
        self.i.channel.send.assert_not_called()
        self.i.client.get_cog.return_value = None
        with patch.dict('os.environ', HELPER_SANDBOX='1'):
            self.assertIsNone(await self.panel())

    async def test_hijack_or_change_source(self):
        i = self.i
        view = await self.panel()
        i.user.id += 1
        await view.children[0].callback(i)
        i.response.send_modal.assert_not_awaited()
        i.user.id -= 1
        form = await self.form()
        i.channel_id += 1
        await form.on_submit(i)
        i.channel_id -= 1
        i.guild_id += 1
        await form.on_submit(i)
        i.guild_id -= 1
        i.user.id += 1
        await form.on_submit(i)
        self.board.send.assert_not_awaited()

    async def test_expired_bad_input_loss_and_drift(self):
        i = self.i
        form = await self.form()
        for raw in ('', '  ', '\u200b', 'a'*601):
            form.body._value = raw
            await form.on_submit(i)
        form.body._value = '綜合測試'
        i.user.pending = True
        await form.on_submit(i)
        i.user.pending = False
        i.user.is_timed_out.return_value = True
        await form.on_submit(i)
        i.user.is_timed_out.return_value = False
        i.channel.is_nsfw.return_value = True
        await form.on_submit(i)
        i.channel.is_nsfw.return_value = False
        roles = i.user.roles
        i.user.roles = []
        await form.on_submit(i)
        i.user.roles = roles
        self.authorize.side_effect = SourceUnavailable()
        await form.on_submit(i)
        self.authorize.side_effect = None
        form.expires = 0
        await form.on_submit(i)
        self.board.send.assert_not_awaited()

    async def test_submit_one_notice_with_no_user_pings(self):
        form = await self.form(1)
        await asyncio.gather(form.on_submit(self.i), form.on_submit(self.i))
        self.board.send.assert_awaited_once()
        args, kwargs = self.board.send.await_args
        self.assertNotIn('測試求助', args[0])
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'roles': [self.role.id], 'parse': []})
        self.assertEqual(kwargs['embed'].title, '舉報')
        self.assertNotIn('@everyone', kwargs['embed'].description)
        self.assertNotIn('測試求助'.encode(), self.db.read_bytes())
        self.assertNotIn('測試求助', str(self.i.edit_original_response.await_args_list))
        self.i.channel.send.assert_not_called()

    async def test_new_member_and_unconfirmed_delivery(self):
        self.i.user.roles = []
        form = await self.form()
        self.board.send.side_effect = TimeoutError('secret')
        await form.on_submit(self.i)
        self.assertEqual(self.i.edit_original_response.await_args.kwargs['content'], contact.UNKNOWN)
        await form.on_submit(self.i)
        self.board.send.assert_awaited_once()
        self.i.channel.send.assert_not_called()

    async def test_other_grants_and_missing_ping_fail_closed(self):
        other = discord.Object(id=333)
        self.board.overwrites = {other: discord.PermissionOverwrite(view_channel=True)}
        self.assertIsNone(await self.panel())
        self.board.overwrites = {}
        self.role.mentionable = False
        self.assertIsNone(await self.panel())
        self.access.mention_everyone = True
        self.assertIsNotNone(await self.panel())
        self.access.send_messages = False
        self.assertIsNone(await self.panel())
        self.board.send.assert_not_awaited()

    async def test_unsafe_or_changed_destination(self):
        await self.form()
        self.board.id = 11
        with self.assertRaises(SourceUnavailable):
            await contact.checked_mailbox(self.i)
        self.board.id = ROOM_ID
        self.board.is_nsfw.return_value = True
        with self.assertRaises(SourceUnavailable):
            await contact.checked_mailbox(self.i)
        self.board.is_nsfw.return_value = False
        self.role.managed = True
        with self.assertRaises(SourceUnavailable):
            await contact.checked_mailbox(self.i)
        self.role.managed = False
        self.access.read_message_history = False
        with self.assertRaises(SourceUnavailable):
            await contact.checked_mailbox(self.i)
        self.access.read_message_history = True
        self.board.permissions_for.side_effect = None
        self.board.permissions_for.return_value = self.access
        with self.assertRaises(SourceUnavailable):
            await contact.checked_mailbox(self.i)
        self.assertIsNone(await self.panel())
        self.board.send.assert_not_awaited()


class ReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_replay_and_throttle(self):
        from core.contact_receipts import reserve
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / 'synthetic.sqlite3'
            results = await asyncio.gather(*(asyncio.to_thread(reserve, db, 1, 1, 1000) for _ in range(8)))
            self.assertEqual(sum(results), 1)
            self.assertFalse(reserve(db, 2, 1, 1059))
            self.assertFalse(reserve(db, 1, 1, 1060))
            self.assertTrue(reserve(db, 2, 1, 1060))
            for n in range(3, 7):
                self.assertTrue(reserve(db, n, n, 1060))
            self.assertFalse(reserve(db, 7, 7, 1119))
            self.assertTrue(reserve(db, 7, 7, 1120))
