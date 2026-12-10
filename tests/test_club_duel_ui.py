"""Synthetic member, channel and store tests through the private duel entry."""
from dataclasses import dataclass, replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import config
from core.card_navigation import MAIN_MENU_ID
from features import club_duel_ui as ui

NOW = 2000000000


@dataclass(frozen=True)
class Duel:
    guild: int
    challenger: int
    opponent: int
    round_id: int
    stake: int
    origin: int
    status: str = 'pending'
    challenger_roll: int | None = None
    opponent_roll: int | None = None
    expires_at: float = NOW + 120


class Store:
    def __init__(self):
        self.rows, self.claims, self.invite_claims = {}, set(), set()
        self.responses = []
        self.invites = []

    def invite(self, guild, challenger, opponent, round_id, stake, origin, now):
        self.invites.append(round_id)
        self.rows.setdefault(round_id, Duel(guild, challenger, opponent, round_id, stake, origin))
        return self.rows[round_id]

    def get(self, guild, round_id):
        row = self.rows.get(round_id)
        return row if row and row.guild == guild else None

    def incoming(self, guild, actor, now):
        return [r for r in self.rows.values() if r.guild == guild and r.opponent == actor and r.status == 'pending' and r.expires_at > now]

    def recent(self, guild, actor, now):
        return [r for r in self.rows.values() if r.guild == guild and actor in (r.challenger, r.opponent)][-3:]

    def respond(self, guild, actor, round_id, accept, now):
        row = self.get(guild, round_id)
        if not row or row.opponent != actor:
            raise ValueError()
        self.responses.append((round_id, accept))
        if row.status == 'pending':
            status = 'expired' if now >= row.expires_at else 'settled' if accept else 'declined'
            row = replace(row, status=status, challenger_roll=6 if status == 'settled' else None,
                          opponent_roll=2 if status == 'settled' else None)
            self.rows[round_id] = row
        return row

    def claim_invite_once(self, guild, round_id):
        if round_id in self.invite_claims or self.rows[round_id].status != 'pending':
            return False
        self.invite_claims.add(round_id)
        return True

    def claim_once(self, guild, round_id):
        if round_id in self.claims or self.rows[round_id].status != 'settled':
            return False
        self.claims.add(round_id)
        return True


class DuelUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.multiple(config, GUILD_ID=1, VERIFIED_ROLE_ID=20, DAILY_CHECKIN_CHANNEL_ID=10))
        self.enterContext(patch('features.club_duel_ui.time.time', return_value=NOW))
        self.store = Store()
        self.enterContext(patch('features.club_duel_ui.create_store', return_value=self.store))
        self.guild = NS(id=1, me=NS(id=99))
        self.members = {}
        for uid in (7, 8, 9):
            member = MagicMock(spec=discord.Member)
            member.id, member.guild, member.display_name = uid, self.guild, f'Player {uid}'
            member.bot = member.pending = False
            member.roles = [NS(id=20)]
            self.members[uid] = member
        self.guild.fetch_roles = AsyncMock(return_value=[NS(id=20)])
        self.guild.fetch_member = AsyncMock(side_effect=lambda uid: self.members[uid])
        self.channels = {cid: self.channel(cid) for cid in (10, 11, 12)}
        self.guild.fetch_channel = AsyncMock(side_effect=lambda cid: self.channels[cid])
        self.menu = NS(open_main_menu=AsyncMock())

    def channel(self, cid, thread=False):
        channel = MagicMock(spec=discord.Thread if thread else discord.TextChannel)
        channel.id, channel.guild = cid, self.guild
        channel.permissions_for.return_value = discord.Permissions(view_channel=True, use_application_commands=True, send_messages=True)
        channel.send = AsyncMock(return_value=NS(id=999))
        if thread:
            channel.parent_id = 12
            channel.is_private.return_value = True
            channel.fetch_member = AsyncMock(side_effect=lambda uid: NS(id=uid))
        return channel

    def inter(self, user=7, channel=11, id=100):
        return NS(user=self.members[user], guild_id=1, guild=self.guild, channel_id=channel, channel=self.channels[channel], id=id,
                  permissions=discord.Permissions(view_channel=True, use_application_commands=True),
                  response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock()),
                  edit_original_response=AsyncMock(), client=NS(get_cog=lambda key: self.menu))

    async def entry(self, user=7, channel=11):
        inter = self.inter(user, channel)
        await ui.open_duels(inter, object())
        inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return inter.edit_original_response.call_args.kwargs

    async def invite(self, channel=11, amount='5'):
        panel = await self.entry(channel=channel)
        select = next(c for c in panel['view'].children if isinstance(c, discord.ui.UserSelect))
        select._values = [self.members[8]]
        click = self.inter(channel=channel, id=123)
        await select.callback(click)
        modal = click.response.send_modal.call_args.args[0]
        modal.amount._value = amount
        submit = self.inter(channel=channel, id=124)
        await modal.on_submit(submit)
        return submit

    async def round(self, user=8, channel=11):
        entry = await self.entry(user=user, channel=channel)
        click = self.inter(user, channel)
        await entry['view'].inbox.callback(click)
        select = next(c for c in click.edit_original_response.call_args.kwargs['view'].children if isinstance(c, discord.ui.Select))
        select._values = ['123']
        opened = self.inter(user, channel)
        await select.callback(opened)
        return opened.edit_original_response.call_args.kwargs

    async def test_private_entry_inbox_confirm_result_again_and_home(self):
        invited = await self.invite()
        self.assertIn('等候對方確認', invited.edit_original_response.call_args.kwargs['content'])
        self.assertIn('尚未扣幣', invited.edit_original_response.call_args.kwargs['content'])
        self.assertEqual(self.store.responses, [])
        self.channels[10].send.assert_not_awaited()
        self.channels[11].send.assert_not_awaited()
        panel = await self.round()
        click = self.inter(8)
        await panel['view'].accept.callback(click)
        content = click.edit_original_response.call_args.kwargs['content']
        self.assertIn('Player 7 贏得 5 幣', content)
        self.assertIn('Player 8 扣除 5 幣', content)
        self.assertNotIn('餘額', content)
        again = self.inter(8, id=150)
        await click.edit_original_response.call_args.kwargs['view'].again.callback(again)
        self.assertIsInstance(again.edit_original_response.call_args.kwargs['view'], ui.Entry)
        self.assertEqual(len(self.store.rows), 1)
        home = self.inter(8)
        await again.edit_original_response.call_args.kwargs['view'].home.callback(home)
        self.menu.open_main_menu.assert_awaited_once_with(home)

    async def test_public_invite_and_result_once_across_inbox_and_public_buttons(self):
        self.members[7].display_name = '@everyone <@8> **Name**'
        await self.invite(channel=10)
        channel = self.channels[10]
        public = channel.send.call_args
        self.assertFalse(public.kwargs['silent'])
        self.assertEqual(public.kwargs['allowed_mentions'].to_dict(), {'users': [8], 'parse': []})
        self.assertEqual(public.kwargs['nonce'], '123i')
        self.assertNotIn("file", public.kwargs)
        perms = channel.permissions_for.return_value
        perms.attach_files = True
        self.assertEqual(public.args[0].count('<@8>'), 1)
        self.assertNotIn('@', public.args[0].replace('<@8>', ''))
        await self.invite(channel=10)
        channel.send.assert_awaited_once()
        inbox = await self.round(channel=11)
        self.assertIn('提及受邀玩家', inbox['content'])
        await inbox['view'].accept.callback(self.inter(8, 11))
        await public.kwargs['view'].accept.callback(self.inter(8, 10))
        await ui.show_round(self.inter(7, 11), self.store, 123)
        self.assertEqual(channel.send.await_count, 2)
        illustrated = channel.send.call_args.kwargs["file"]
        self.assertEqual(illustrated.filename, "con9sole-dice.png")
        self.assertIn("骰子點數", illustrated.description)
        self.assertEqual(channel.send.call_args.kwargs['nonce'], '123r')
        self.assertTrue(channel.send.call_args.kwargs['silent'])
        self.assertEqual(channel.send.call_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertNotIn('@', channel.send.call_args.args[0])
        self.assertEqual([b.custom_id for b in channel.send.call_args.kwargs['view'].children], [MAIN_MENU_ID])
        self.channels[11].send.assert_not_awaited()
        await self.invite(channel=10)
        self.assertEqual(channel.send.await_count, 2)

    async def test_wrong_member_self_bot_other_guild_and_revoked_membership_fail_closed(self):
        await self.invite()
        view = (await self.round())['view']
        wrong = self.inter(9)
        await view.accept.callback(wrong)
        self.assertEqual(self.store.responses, [])
        for change, value in (('bot', True), ('pending', True), ('roles', [])):
            with self.subTest(change=change), patch.object(self.members[7], change, value):
                await view.accept.callback(self.inter(8))
        cross = self.inter(8)
        cross.guild_id = 2
        await view.decline.callback(cross)
        self.assertEqual(self.store.responses, [])
        entry = await self.entry()
        select = next(c for c in entry['view'].children if isinstance(c, discord.ui.UserSelect))
        select._values = [self.members[7]]
        click = self.inter()
        await select.callback(click)
        click.response.send_modal.assert_not_awaited()

    async def test_fresh_origin_permissions_hide_inbox_and_prevent_accept_or_decline(self):
        await self.invite(channel=10)
        view = (await self.round())['view']
        self.channels[10].permissions_for.side_effect = lambda member: discord.Permissions(view_channel=member.id != 7, use_application_commands=True)
        for action in (view.accept, view.decline):
            click = self.inter(8)
            await action.callback(click)
            self.assertEqual(click.edit_original_response.call_args.kwargs['content'], ui.DENIED)
        entry = await self.entry(user=8)
        click = self.inter(8)
        await entry['view'].inbox.callback(click)
        self.assertIn('沒有可查看', click.edit_original_response.call_args.kwargs['content'])
        self.assertEqual(self.store.responses, [])
        self.assertEqual(self.channels[10].send.await_count, 1)

    async def test_stale_role_definition_cannot_authorise_wallet_settlement(self):
        await self.invite()
        reply = (await self.round())['view']
        inter = self.inter(8)
        state = discord.Client(intents=discord.Intents.none())._connection
        allowed = discord.Permissions(view_channel=True, use_application_commands=True)
        guild = discord.Guild(state=state, data={
            'id': '1', 'name': 'fixture', 'owner_id': '99',
            'roles': [{'id': '1', 'name': '@everyone', 'permissions': '0'},
                      {'id': '20', 'name': 'Verified', 'permissions': str(allowed.value)}]})
        channel = discord.TextChannel(state=state, guild=guild, data={
            'id': '11', 'name': 'origin', 'type': 0, 'position': 0, 'permission_overwrites': []})
        def member(uid):
            return discord.Member(state=state, guild=guild, data={
                'user': {'id': str(uid), 'username': 'player', 'discriminator': '0', 'avatar': None},
                'roles': ['20'], 'joined_at': None, 'flags': 0})
        revoked = discord.Role(state=state, guild=guild, data={'id': '20', 'name': 'Verified', 'permissions': '0'})
        inter.guild, inter.user = guild, member(8)
        self.assertTrue(channel.permissions_for(inter.user).use_application_commands)
        with patch.object(discord.Guild, 'fetch_member', AsyncMock(side_effect=member)), \
             patch.object(discord.Guild, 'fetch_roles', AsyncMock(return_value=[guild.default_role, revoked])), \
             patch.object(discord.Guild, 'fetch_channel', AsyncMock(return_value=channel)):
            await reply.accept.callback(inter)
        self.assertEqual(inter.edit_original_response.call_args.kwargs['content'], ui.DENIED)
        self.assertEqual(self.store.responses, [])
        self.assertTrue(channel.permissions_for(inter.user).use_application_commands)

    async def test_revoked_thread_parent_access_blocks_accept_even_with_membership(self):
        self.channels[11] = self.channel(11, thread=True)
        await self.invite()
        reply = (await self.round())['view']
        self.channels[12].permissions_for.return_value = discord.Permissions(view_channel=True)
        inter = self.inter(8)
        await reply.accept.callback(inter)
        self.assertEqual(inter.edit_original_response.call_args.kwargs['content'], ui.DENIED)
        self.assertEqual(self.store.responses, [])
        self.guild.fetch_channel.assert_any_await(12)

    async def test_private_thread_requires_fresh_membership_for_both(self):
        self.channels[11] = self.channel(11, thread=True)
        await self.invite()
        view = (await self.round())['view']
        self.channels[11].fetch_member.side_effect = discord.NotFound(NS(status=404, reason='Not Found'), 'not member')
        await view.accept.callback(self.inter(8))
        self.assertEqual(self.store.responses, [])
        hidden = await self.entry()
        self.assertEqual(hidden['content'], ui.DENIED)

    async def test_expired_and_declined_do_not_settle_and_have_new_game(self):
        await self.invite()
        view = (await self.round())['view']
        with patch('features.club_duel_ui.time.time', return_value=NOW+120):
            click = self.inter(8)
            await view.accept.callback(click)
        self.assertEqual(self.store.rows[123].status, 'expired')
        self.assertIn('沒有扣幣', click.edit_original_response.call_args.kwargs['content'])
        self.assertIsInstance(click.edit_original_response.call_args.kwargs['view'], ui.Finished)
        self.store.rows[123] = replace(self.store.rows[123], status='pending')
        await view.decline.callback(self.inter(8))
        self.assertEqual(self.store.rows[123].status, 'declined')

    async def test_invalid_amounts_no_invite_and_private_origin_never_becomes_public(self):
        for amount in ('0', '-1', '1.1', '５', '1e3', '9999999999999999999'):
            await self.invite(amount=amount)
        self.assertEqual(self.store.rows, {})
        await self.invite()
        view = (await self.round(channel=10))['view']
        await view.accept.callback(self.inter(8, 10))
        self.channels[10].send.assert_not_awaited()

    async def test_unknown_public_send_is_not_retried_and_private_reply_failure_does_not_block_result(self):
        self.channels[10].send.side_effect = TimeoutError('unknown invitation delivery')
        await self.invite(channel=10)
        await self.invite(channel=10)
        self.assertEqual(self.channels[10].send.await_count, 1)
        self.channels[10].send.side_effect = None
        view = (await self.round())['view']
        click = self.inter(8)
        click.edit_original_response.side_effect = RuntimeError('private transport failed')
        with self.assertRaises(RuntimeError):
            await view.accept.callback(click)
        self.assertEqual(self.channels[10].send.await_count, 2)
        await view.accept.callback(self.inter(8))
        self.assertEqual(self.channels[10].send.await_count, 2)

    async def test_recent_outgoing_result_and_tie_have_no_balance(self):
        await self.invite()
        self.store.rows[123] = replace(self.store.rows[123], status='settled', challenger_roll=3, opponent_roll=3)
        entry = await self.entry()
        click = self.inter()
        await entry['view'].recent.callback(click)
        select = next(c for c in click.edit_original_response.call_args.kwargs['view'].children if isinstance(c, discord.ui.Select))
        select._values = ['123']
        opened = self.inter()
        await select.callback(opened)
        self.assertIn('和局', opened.edit_original_response.call_args.kwargs['content'])
        self.assertNotIn('餘額', opened.edit_original_response.call_args.kwargs['content'])

    async def test_target_current_role_thread_access_and_command_permission_are_required(self):
        self.channels[11] = self.channel(11, thread=True)
        await self.invite()
        view = (await self.round())['view']
        for changed in ('role', 'thread', 'commands'):
            with self.subTest(changed=changed):
                if changed == 'role':
                    self.members[8].roles = []
                elif changed == 'thread':
                    self.members[8].roles = [NS(id=20)]
                    self.channels[11].fetch_member.side_effect = lambda uid: NS(id=7)
                else:
                    self.channels[11].fetch_member.side_effect = lambda uid: NS(id=uid)
                    self.channels[11].permissions_for.return_value = discord.Permissions(view_channel=True)
                await view.accept.callback(self.inter(8))
                self.assertEqual(self.store.responses, [])

    async def test_result_send_unknown_is_claimed_once_even_after_new_view(self):
        await self.invite(channel=10)
        view = (await self.round())['view']
        self.channels[10].send.side_effect = TimeoutError('unknown result')
        await view.accept.callback(self.inter(8))
        self.assertEqual(self.store.rows[123].status, 'settled')
        await ui.Reply(self.store, 8, 123).accept.callback(self.inter(8))
        await ui.show_round(self.inter(7), self.store, 123)
        self.assertEqual(self.channels[10].send.await_count, 2)

    async def test_storage_rejection_and_foreign_round_never_publish(self):
        await self.invite()
        view = (await self.round())['view']
        for error in (ui.InsufficientCoins(), ui.CoinBalanceOverflow(), ValueError()):
            with patch.object(self.store, 'respond', side_effect=error):
                click = self.inter(8)
                await view.accept.callback(click)
                self.assertIn('未能結算', click.edit_original_response.call_args.kwargs['content'])
        self.store.rows[123] = replace(self.store.rows[123], guild=2)
        await view.accept.callback(self.inter(8))
        self.assertEqual(self.store.responses, [])
        self.channels[10].send.assert_not_awaited()

    async def test_failed_optional_public_permissions_keeps_private_invitation(self):
        self.channels[10].permissions_for.side_effect = lambda member: discord.Permissions(
            view_channel=True, use_application_commands=True, send_messages=member.id != 99)
        await self.invite(channel=10)
        self.assertEqual(self.store.rows[123].status, 'pending')
        self.channels[10].send.assert_not_awaited()
        self.assertEqual(self.store.invite_claims, set())
