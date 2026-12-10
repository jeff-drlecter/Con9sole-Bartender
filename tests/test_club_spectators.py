"""Real private entry callbacks and synthetic Discord transport; no public sends."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from core.card_navigation import MAIN_MENU_ID
from core.sqlite_storage import connect_sqlite
from features.club_blackjack import BlackjackStore
from features.club_blackjack_ui import open_blackjack
from features.club_games_ui import open_games
from features.club_spectators import SpectatorStore, origin_channel, publish_blackjack, publish_dice
from features.daily_checkin import CheckinStore, InsufficientCoins


class SpectatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.multiple(config, GUILD_ID=1, VERIFIED_ROLE_ID=42, DAILY_CHECKIN_CHANNEL_ID=99))
        self.wallet = CheckinStore(Path(directory) / 'coins.sqlite3')
        self.blackjack = BlackjackStore(self.wallet)
        self.receipts = SpectatorStore(self.wallet.path)
        self.guild = NS(id=1, me=NS(id=55))
        self.member = MagicMock(spec=discord.Member)
        self.member.id = 7
        self.member.guild = self.guild
        self.member.display_name = 'Alice @everyone <@123>\nBob'
        self.member.bot = self.member.pending = False
        self.member.roles = [NS(id=42, name='Verified', managed=False, permissions=discord.Permissions.none())]
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild = 99, self.guild
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
        self.message = NS(id=888, edit=AsyncMock())
        self.channel.send = AsyncMock(return_value=self.message)
        self.channel.get_partial_message.return_value = self.message
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.wallet.claim(1, 7, 1, datetime.now(timezone.utc))

    def inter(self, ident=20, *, public=True):
        channel = self.channel if public else MagicMock(spec=discord.TextChannel)
        if not public:
            channel.id, channel.guild = 100, self.guild
            channel.name = '每日簽到-俱樂部娛樂'
        return NS(id=ident, guild_id=1, guild=self.guild, channel=channel, channel_id=channel.id,
                  user=self.member, permissions=discord.Permissions(view_channel=True, use_application_commands=True),
                  response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock()),
                  edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()))

    async def start_blackjack(self, *, public=True, ident=20):
        inter = self.inter(ident, public=public)
        await open_blackjack(inter, self.blackjack, self.wallet)
        lobby = inter.edit_original_response.call_args.kwargs
        self.assertEqual('靜音公開旁觀卡' in lobby['content'], public)
        click = self.inter(ident+1, public=public)
        await lobby['view'].enter.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        modal.amount._value = '3'
        submitted = self.inter(ident+2, public=public)
        with patch('features.club_blackjack._new_deck', return_value=['5♠','10♥','6♠','7♦','9♣','2♠']):
            await modal.on_submit(submitted)
        return submitted.edit_original_response.call_args.kwargs['view']

    async def dice_view(self, *, public=True):
        inter = self.inter(public=public)
        await open_games(inter, self.wallet)
        lobby = inter.edit_original_response.call_args.kwargs
        self.assertEqual('靜音公開旁觀卡' in lobby['content'], public)
        click = self.inter(21, public=public)
        await lobby['view'].enter.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        modal.amount._value = '3'
        submitted = self.inter(22, public=public)
        await modal.on_submit(submitted)
        preview = submitted.edit_original_response.call_args.kwargs
        self.assertEqual('靜音公開旁觀卡' in preview['content'], public)
        return preview['view']

    def public_content(self):
        return self.channel.send.call_args.args[0]

    def assert_silent_read_only(self):
        kwargs = self.channel.send.call_args.kwargs
        self.assertTrue(kwargs['silent'])
        self.assertEqual(kwargs['nonce'],20)
        self.assertEqual(kwargs['allowed_mentions'].to_dict()['parse'], [])
        self.assertEqual([b.custom_id for b in kwargs['view'].children], [MAIN_MENU_ID])
        self.assertTrue(kwargs['view'].is_finished())
        self.assertNotIn('餘額', self.public_content())
        self.assertNotIn('@everyone', self.public_content())
        self.assertNotIn('<@123>', self.public_content())

    async def test_free_example_is_private_and_never_creates_a_round_or_spectator_receipt(self):
        inter = self.inter()
        await open_blackjack(inter, self.blackjack, self.wallet)
        lobby = inter.edit_original_response.call_args.kwargs["view"]
        click = self.inter(21)
        click.app_permissions = discord.Permissions(attach_files=True)
        await lobby.example.callback(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = click.edit_original_response.call_args.kwargs
        self.assertIn("不會開局或扣幣", result["content"])
        self.assertEqual(len(result["attachments"]), 1)
        demo = result["view"]
        for move, label in (("hit", "15 點"), ("stand", "莊家勝出"), ("again", "暗牌")):
            step = self.inter(25)
            await getattr(demo, move).callback(step)
            panel = step.edit_original_response.await_args.kwargs
            self.assertIn(label, panel["content"])
            demo = panel["view"]
        self.assertIsNone(self.blackjack.active(1, 7))
        self.assertIsNone(self.receipts.get(1, 7, "blackjack", 20))
        self.assertEqual(self.wallet.balance(1, 7), 10)
        self.channel.send.assert_not_awaited()
        other = self.inter(22)
        other.user = NS(id=111)
        await lobby.example.callback(other)
        other.edit_original_response.assert_not_awaited()
        other.response.send_message.assert_awaited_once()

    async def test_spectator_replaces_art_on_same_card_and_clears_it_after_permission_loss(self):
        from features.club_table import render_table

        perms = self.channel.permissions_for.return_value
        perms.attach_files = True
        view = await self.start_blackjack()
        self.assert_silent_read_only()
        original = self.channel.send.call_args.kwargs["file"]
        self.assertEqual(original.fp.getvalue(), render_table(("10♥",), ("5♠", "6♠"), True, 10, 11))
        hit = self.inter(23)
        await view.hit.callback(hit)
        updated, = self.message.edit.call_args.kwargs["attachments"]
        self.assertEqual(updated.fp.getvalue(), render_table(("10♥",), ("5♠", "6♠", "9♣"), True, 10, 20))
        perms.attach_files = False
        await hit.edit_original_response.call_args.kwargs["view"].stand.callback(self.inter(24))
        result = self.message.edit.call_args.kwargs
        self.assertEqual(result["attachments"], [])
        self.assertIn("7♦", result["content"])
        self.assertNotIn("餘額", result["content"])
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.message.edit.await_count, 2)

    async def test_explicit_upload_rejection_falls_back_once_without_a_second_charge(self):
        self.channel.permissions_for.return_value.attach_files = True
        rejected = discord.Forbidden(NS(status=403, reason="Forbidden"), {"code": 50013, "message": "fixture"})
        self.channel.send.side_effect = [rejected, self.message]
        await self.start_blackjack()
        first, retry = self.channel.send.await_args_list
        self.assertIn("file", first.kwargs)
        self.assertNotIn("file", retry.kwargs)
        self.assertEqual(first.args, retry.args)
        self.assert_silent_read_only()
        self.assertEqual(self.wallet.balance(1, 7), 7)
        await publish_blackjack(self.inter(23), self.blackjack, 20)
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_blackjack_public_origin_resume_elsewhere_updates_original_only(self):
        view = await self.start_blackjack()
        self.channel.send.assert_awaited_once()
        self.assert_silent_read_only()
        self.assertIn('注碼：3', self.public_content())
        self.assertIn('進行中', self.public_content())
        self.assertNotIn('7♦', self.public_content())
        self.assertIn('暗牌', self.public_content())
        hit = self.inter(23, public=False)
        await view.hit.callback(hit)
        self.assertIn('20 點', self.message.edit.call_args.kwargs['content'])
        self.assertNotIn('7♦', self.message.edit.call_args.kwargs['content'])
        self.blackjack = BlackjackStore(self.wallet.path)  # Restart while hand is open.
        resume = self.inter(25, public=False)
        await open_blackjack(resume, self.blackjack, self.wallet)
        resumed = resume.edit_original_response.call_args.kwargs['view']
        await resumed.stand.callback(self.inter(26, public=False))
        result = self.message.edit.call_args.kwargs
        self.assertIn('7♦', result['content'])
        self.assertIn('玩家勝出', result['content'])
        self.assertNotIn('餘額', result['content'])
        self.assertEqual([b.custom_id for b in result['view'].children], [MAIN_MENU_ID])
        self.assertEqual(result['allowed_mentions'].to_dict()['parse'], [])
        self.assertEqual(self.wallet.balance(1, 7), 13)
        self.assertEqual(self.receipts.get(1,7,'blackjack',20)['origin'],99)
        self.assertTrue(all(call.args == (99,) for call in self.guild.fetch_channel.await_args_list))
        self.channel.send.assert_awaited_once()

    async def test_private_origin_and_opening_alias_never_become_public(self):
        await self.start_blackjack(public=False)
        alias = self.blackjack.begin(1,7,50,3,origin_channel=99)
        self.assertEqual(alias.round_id,20)
        self.blackjack = BlackjackStore(self.wallet.path)
        resume = self.inter(51)
        await open_blackjack(resume, self.blackjack, self.wallet)
        view = resume.edit_original_response.call_args.kwargs['view']
        await view.stand.callback(self.inter(52))
        self.channel.send.assert_not_awaited()
        self.guild.fetch_channel.assert_not_awaited()
        self.assertEqual(self.receipts.get(1,7,'blackjack',20)['origin'],0)

    async def test_dice_private_and_public_rounds_have_one_silent_result(self):
        view = await self.dice_view()
        click = self.inter(23)
        click.app_permissions = discord.Permissions(attach_files=True)
        self.channel.permissions_for.return_value.attach_files = True
        with patch('features.daily_checkin.secrets.randbelow', return_value=3):
            await view.triple.callback(click)
        private_file, = click.edit_original_response.await_args.kwargs["attachments"]
        public_file = self.channel.send.await_args.kwargs["file"]
        self.assertEqual(public_file.description, "骰子點數（從左至右）：4、4、4")
        self.assertEqual(private_file.fp.read(), public_file.fp.read())
        self.assertIn('4 + 4 + 4', self.public_content())
        self.assertIn('+72', self.public_content())
        self.assert_silent_read_only()
        balance = self.wallet.balance(1,7)
        await view.big.callback(self.inter(24, public=False))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.wallet.balance(1,7),balance)
        self.assertEqual(self.receipts.get(1,7,'dice',20)['origin'],99)
        # A separately started private round does not acquire a public destination.
        self.channel.send.reset_mock()
        result = self.wallet.play_dice(1,7,90,'small',1)
        await publish_dice(self.inter(91),self.wallet,90,result)
        self.channel.send.assert_not_awaited()

    async def test_old_round_without_scope_is_not_backfilled_and_failed_wager_has_no_scope(self):
        result = self.wallet.play_dice(1,7,70,'small',1)
        with connect_sqlite(self.wallet.path) as db:
            db.execute('DELETE FROM club_game_spectators WHERE round_id=70')
        self.wallet.play_dice(1,7,70,'big',1,origin_channel=99)
        await publish_dice(self.inter(),self.wallet,70,result)
        self.assertIsNone(self.receipts.get(1,7,'dice',70))
        with self.assertRaises(InsufficientCoins):
            self.wallet.play_dice(1,7,71,'big',100,origin_channel=99)
        self.assertIsNone(self.receipts.get(1,7,'dice',71))
        self.channel.send.assert_not_awaited()

    async def test_unknown_create_and_restored_receipt_never_retry_or_recharge(self):
        self.channel.permissions_for.return_value.attach_files = True
        self.channel.send.side_effect = TimeoutError('synthetic lost response')
        view = await self.start_blackjack()
        self.channel.send.assert_awaited_once()
        receipt = SpectatorStore(self.wallet.path).get(1,7,'blackjack',20)
        self.assertEqual(receipt['state'],'sending')
        # Restore an actual SQLite snapshot containing the uncertain send claim.
        import sqlite3
        restored = self.wallet.path.with_name('restored.sqlite3')
        with sqlite3.connect(self.wallet.path) as source, sqlite3.connect(restored) as target:
            source.backup(target)
        self.blackjack = BlackjackStore(restored)
        await publish_blackjack(self.inter(30,public=False),self.blackjack,20)
        await view.hit.callback(self.inter(31))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.wallet.balance(1,7),7)

    async def test_concurrent_revision_updates_are_serialized_and_stale_callbacks_do_not_regress(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(*args,**kwargs):
            entered.set()
            await release.wait()
            return self.message
        self.channel.send.side_effect = send
        opening = asyncio.create_task(self.start_blackjack())
        await entered.wait()
        hand = self.blackjack.act(1,7,20,0,'hit')
        self.assertEqual(hand.revision,1)
        update = asyncio.create_task(publish_blackjack(self.inter(31),self.blackjack,20))
        release.set()
        old_view,_ = await asyncio.gather(opening,update)
        self.assertIn('20 點',self.message.edit.call_args.kwargs['content'])
        await old_view.stand.callback(self.inter(32))
        self.assertEqual(self.blackjack.get(1,7,20).revision,1)
        self.assertEqual(self.message.edit.await_count,1)
        self.channel.send.assert_awaited_once()

    async def test_uncertain_edit_recovers_same_message_from_latest_committed_hand(self):
        view = await self.start_blackjack()
        self.message.edit.side_effect = TimeoutError('synthetic lost edit')
        hit = self.inter(23)
        await view.hit.callback(hit)
        current = hit.edit_original_response.call_args.kwargs['view']
        self.message.edit.side_effect = None
        self.blackjack = BlackjackStore(self.wallet.path)
        await current.stand.callback(self.inter(24,public=False))
        self.assertEqual(self.wallet.balance(1,7),13)
        self.assertEqual(self.message.edit.await_count,2)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.receipts.get(1,7,'blackjack',20)['state'],'sent')
        self.assertIn('玩家勝出',self.message.edit.call_args.kwargs['content'])
        # Replay an older private control after terminal settlement: no stale edit.
        await view.hit.callback(self.inter(25))
        self.assertEqual(self.message.edit.await_count,2)

    async def test_exact_channel_guild_visibility_and_non_thread_only(self):
        self.assertEqual(origin_channel(self.inter()),99)
        self.assertEqual(origin_channel(self.inter(public=False)),0)
        other = self.inter()
        other.guild_id = 2
        self.assertEqual(origin_channel(other),0)
        thread = self.inter()
        thread.channel = MagicMock(spec=discord.Thread)
        thread.channel.id = 99
        self.assertEqual(origin_channel(thread),0)
        self.channel.permissions_for.return_value.view_channel = False
        self.assertEqual(origin_channel(self.inter()),0)
        # A route that no longer permits Bot sends fails closed without creating a claim.
        self.channel.permissions_for.return_value.view_channel = True
        self.channel.permissions_for.return_value.send_messages = False
        await self.start_blackjack()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.receipts.get(1,7,'blackjack',20)['state'],'ready')

    async def test_private_reply_loss_does_not_undo_or_repeat_public_settlement(self):
        view = await self.dice_view()
        inter = self.inter(23)
        inter.edit_original_response.side_effect = TimeoutError('synthetic private reply loss')
        with patch('features.daily_checkin.secrets.randbelow',return_value=3), self.assertRaises(TimeoutError):
            await view.triple.callback(inter)
        self.assertEqual(self.wallet.balance(1,7),82)
        self.channel.send.assert_awaited_once()
        await view.small.callback(self.inter(24))
        self.assertEqual(self.wallet.balance(1,7),82)
        self.channel.send.assert_awaited_once()

    async def test_public_dice_send_failure_does_not_change_settlement_or_retry(self):
        view = await self.dice_view()
        self.channel.send.side_effect = TimeoutError('synthetic lost dice response')
        with patch('features.daily_checkin.secrets.randbelow', return_value=3):
            await view.triple.callback(self.inter(23))
        self.assertEqual(self.wallet.balance(1,7),82)
        await view.small.callback(self.inter(24))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.wallet.balance(1,7),82)

    async def test_origin_is_committed_atomically_with_each_new_round(self):
        for game in ('dice','blackjack'):
            with self.subTest(game=game), patch.object(SpectatorStore,'pin',side_effect=OSError('synthetic disk error')):
                with self.assertRaises(OSError):
                    if game == 'dice':
                        self.wallet.play_dice(1,7,80,'big',1,origin_channel=99)
                    else:
                        self.blackjack.begin(1,7,80,1,origin_channel=99)
            self.assertEqual(self.wallet.balance(1,7),10)
            self.assertIsNone(self.receipts.get(1,7,game,80))
        self.assertIsNone(self.blackjack.active(1,7))

    async def test_private_preview_cannot_be_promoted_by_submit_in_public(self):
        inter = self.inter(30,public=False)
        await open_blackjack(inter,self.blackjack,self.wallet)
        lobby = inter.edit_original_response.call_args.kwargs['view']
        click = self.inter(31)
        await lobby.enter.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        modal.amount._value='1'
        await modal.on_submit(self.inter(32))
        self.assertEqual(self.receipts.get(1,7,'blackjack',30)['origin'],0)
        self.channel.send.assert_not_awaited()

    async def test_terminal_naturals_report_correct_player_outcome(self):
        from features.club_blackjack_ui import BlackjackStake
        cases = [(['A♠','9♥','K♠','7♦'], '玩家勝出', '+1'),
                 (['5♠','A♥','6♠','K♦'], '玩家落敗', '-1'),
                 (['A♠','A♥','K♠','K♦'], '和局', '+0')]
        for index,(cards,outcome,delta) in enumerate(cases):
            with self.subTest(outcome=outcome):
                modal = BlackjackStake(self.blackjack,7,100+index,99)
                modal.amount._value='1'
                with patch('features.club_blackjack._new_deck',return_value=cards):
                    await modal.on_submit(self.inter(200+index))
                self.assertIn(outcome,self.public_content())
                self.assertIn(delta,self.public_content())
                self.assertNotIn('暗牌',self.public_content())
                self.assertNotIn('餘額',self.public_content())

    async def test_known_message_deleted_never_posts_a_replacement(self):
        view = await self.start_blackjack()
        self.message.edit.side_effect = discord.NotFound(NS(status=404,reason='deleted'),'gone')
        await view.hit.callback(self.inter(23))
        await publish_blackjack(self.inter(24),self.blackjack,20)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.message.edit.await_count,2)
        self.assertEqual(self.receipts.get(1,7,'blackjack',20)['message'],888)
