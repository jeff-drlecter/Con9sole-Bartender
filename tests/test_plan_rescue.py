"""Exercise the public roster button and the private host controls offline."""
import asyncio
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.squad_plans import PlanView
from features.plan_rescue import rescue_reason
from features.squad_plans import HK, PlanBook, deadline, tonight_end


class PlanRescueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = int(datetime(2026, 11, 10, 19, tzinfo=HK).timestamp())
        self.book = PlanBook(folder / 'plans.json', clock=lambda: self.now)
        self.cog = N(book=self.book, bot=N(user=N(id=99)), lock=asyncio.Lock(), refresh=AsyncMock())
        self.guild = N(id=config.GUILD_ID)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.guild, self.channel.id, self.channel.category = self.guild, 20, None
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.fetch_message.return_value = N(author=self.cog.bot.user)
        self.key = self.book.create(guild=config.GUILD_ID, channel=20, owner=1, game='FC', mode='PC',
                                    party=1, capacity=3, start=self.now + 3600)['id']
        self.book.publish(self.key, 88)

    def click(self, uid=1, *, private=False, admin=False, hk=False):
        user = MagicMock(spec=discord.Member)
        user.id, user.bot = uid, False
        user.roles = [N(id=config.VERIFIED_ROLE_ID, name='Verified', managed=True)]
        if hk:
            user.roles.append(N(id=7, name='語境偏好｜香港', managed=False, permissions=discord.Permissions.none()))
        user.guild_permissions = discord.Permissions(manage_guild=admin)
        return N(guild=self.guild, guild_id=self.guild.id, user=user, channel=self.channel, channel_id=20,
                 type=discord.InteractionType.component,
                 message=N(id=89 if private else 88, flags=discord.MessageFlags(ephemeral=private)),
                 response=N(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock(), is_done=lambda: False),
                 followup=N(send=AsyncMock()), edit_original_response=AsyncMock())

    async def manage(self, **kwargs):
        i = self.click(**kwargs)
        card = PlanView(self.cog, self.book.get(self.key))
        button = next(b for b in card.children if b.custom_id == f'plan:{self.key}:manage')
        await button.callback(i)
        i.response.send_message.assert_awaited_once()
        result = i.response.send_message.await_args
        self.assertTrue(result.kwargs['ephemeral'])
        self.assertEqual(result.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        i.followup.send.assert_not_awaited()
        self.channel.send.assert_not_called()
        i.user.send.assert_not_called()
        return result.args[0], result.kwargs['view']

    async def test_no_interest_needs_creation_time_and_no_prior_signups(self):
        plan = self.book.get(self.key)
        self.now += 899
        self.assertIsNone(rescue_reason(plan, 1, self.now))
        self.now += 1
        self.assertEqual(rescue_reason(plan, 1, self.now), 'no_signups')
        self.assertEqual(rescue_reason(dict(plan, capacity=None), 1, self.now), 'no_signups')
        for created in (None, True, '1', 0, -1, float('nan'), float('inf'), self.now + 1):
            self.assertIsNone(rescue_reason(dict(plan, created_at=created), 1, self.now))
        del plan['created_at']
        self.assertIsNone(rescue_reason(dict(plan, status='due', start=self.now - 901), 1, self.now))
        self.book.act(self.key, 2, 'join')
        self.book.act(self.key, 2, 'leave')
        self.assertIsNone(rescue_reason(self.book.get(self.key), 1, self.now))

    async def test_excludes_unavailable_closed_full_and_unconfirmed(self):
        plan = dict(self.book.get(self.key), capacity=2)
        self.assertEqual(rescue_reason(plan, 1, self.now), 'one_left')
        self.assertIsNone(rescue_reason(plan, 2, self.now))
        self.assertIsNone(rescue_reason(plan, 1, deadline(plan) + 1))
        for status in ('posting', 'gathering', 'live', 'ended', 'history', 'expired', 'cancelled'):
            self.assertIsNone(rescue_reason(dict(plan, status=status), 1, self.now))
        for changes in (dict(availability='denied'), dict(message=None), dict(members=[2]),
                        dict(analytics_test=True), dict(voice=20), dict(voice_attempt=self.now),
                        dict(assembly=dict(opened=True)), dict(members=[2], unconfirmed=[2])):
            self.assertIsNone(rescue_reason(dict(plan, **changes), 1, self.now))
        self.assertEqual(rescue_reason(dict(plan, instant=True, status='due', start=self.now), 1, self.now),
                         'one_left')

    async def test_private_single_hint_on_demand_only_for_writable_host_after_restart(self):
        self.assertNotIn('15 分鐘', (await self.manage())[0])
        self.now += 900
        saved = self.book.path.read_bytes()
        self.cog.book = PlanBook(self.book.path, clock=lambda: self.now)
        for hk in (True, False):
            text, view = await self.manage(hk=hk)
            self.assertEqual(text.count('**救場建議 (Beta)**'), 1)
            self.assertEqual(text.count('15 分鐘'), 1)
            self.assertIn('未有人' if hk else '尚無人', text)
            self.assertFalse(view.edit.disabled)
            self.assertIn(view.edit.label, text)
        for admin in (True, False):
            text, view = await self.manage(uid=4, admin=admin)
            self.assertNotIn('(Beta)', text)
            self.assertNotIn('15 分鐘', text)
            self.assertNotIn('同遊戲配對', [b.label for b in view.children])
        self.channel.permissions_for.return_value.send_messages = False
        self.assertNotIn('15 分鐘', (await self.manage())[0])
        self.assertEqual(self.book.path.read_bytes(), saved)

    async def test_existing_matching_opens_without_invitation_or_registration(self):
        self.book.act(self.key, 2, 'late')
        saved = self.book.path.read_bytes()
        text, view = await self.manage()
        self.assertIn('**救場建議 (Beta)**', text)
        self.assertIn('只差 1 人', text)
        button = next(b for b in view.children if b.label == '同遊戲配對')
        i = self.click(private=True)
        with patch('core.private_source.Source.resolve', return_value=(i.user, self.channel, None)), \
                patch('features.tonight_matching_ui.run_stats', new=AsyncMock(
                    return_value=dict(enabled=False, conflict=False, more=False))) as fetch:
            await button.callback(i)
        fetch.assert_awaited_once()
        self.assertIsNone(fetch.await_args.kwargs['change'])
        self.assertIn('選擇遊戲後再確認', i.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.book.path.read_bytes(), saved)
        self.channel.send.assert_not_called()

    async def test_stale_public_other_actor_and_full_card_cannot_open_actions(self):
        self.now += 900
        _, view = await self.manage()
        match = next(b for b in view.children if b.label == '同遊戲配對')
        with patch('features.tonight_matching_ui.open_matching', new=AsyncMock()) as open_matching:
            for i in (self.click(), self.click(4, private=True, admin=True), self.click(private=True)):
                if i.user.id == 1 and i.message.flags.ephemeral:
                    self.book.act(self.key, 2, 'join')
                    self.book.act(self.key, 3, 'join')
                await match.callback(i)
                await view.edit.callback(i)
                i.response.send_modal.assert_not_awaited()
            open_matching.assert_not_awaited()

    async def test_replaced_card_or_crossing_four_am_invalidates_open_controls(self):
        self.now = tonight_end(self.now) - 60
        plan = self.book.create(guild=config.GUILD_ID, channel=20, owner=1, game='FC', mode='PC',
                                party=1, capacity=2, start=self.now, instant=True)
        self.key = plan['id']
        self.book.publish(self.key, 88)
        _, view = await self.manage()
        match = next(b for b in view.children if b.label == '同遊戲配對')
        with patch('features.tonight_matching_ui.open_matching', new=AsyncMock()) as open_matching:
            self.book.publish(self.key, 90)
            await match.callback(self.click(private=True))
            self.book.publish(self.key, 88)
            self.now += 60
            text, fresh = await self.manage()
            self.assertNotIn('只差 1 人', text)
            self.assertNotIn('同遊戲配對', [b.label for b in fresh.children])
            await match.callback(self.click(private=True))
            open_matching.assert_not_awaited()

    async def test_future_plan_offers_edit_only_and_rechecks_source_before_write(self):
        p = self.book.get(self.key)
        changes = {k:p[k] for k in ('game', 'mode', 'party', 'capacity')}
        self.book.act(self.key, 1, 'edit', changes=dict(changes, start=tonight_end(self.now)))
        self.now += 900
        text, view = await self.manage()
        self.assertNotIn('同遊戲配對', text)
        self.assertNotIn('同遊戲配對', [b.label for b in view.children])
        click = self.click(private=True)
        await view.edit.callback(click)
        form = click.response.send_modal.await_args.args[0]
        form._refresh(N(), [dict(type=18, component=dict(type=4, custom_id=form.mode.custom_id, value='PC / GK'))], {})
        i = self.click(private=True)
        with patch('features.plan_services.fresh_source', return_value=(i.user, self.channel)):
            self.channel.fetch_message.return_value = N(author=N(id=20))
            await form.on_submit(i)
            self.cog.refresh.assert_not_awaited()
            self.assertEqual(self.book.get(self.key)['mode'], 'PC')
            self.channel.fetch_message.return_value = N(author=self.cog.bot.user)
            await form.on_submit(self.click(private=True))
        self.cog.refresh.assert_awaited_once()
        self.assertEqual(self.book.get(self.key)['mode'], 'PC / GK')
        self.channel.send.assert_not_called()

    async def test_signup_during_permissions_check_cannot_be_overwritten(self):
        self.now += 900
        _, view = await self.manage()
        i = self.click(private=True)
        await view.edit.callback(i)
        form = i.response.send_modal.await_args.args[0]

        async def join_during_check(*args):
            self.book.act(self.key, 2, 'join')
            return i.user, self.channel

        with patch('features.plan_services.fresh_source', side_effect=join_during_check):
            await form.on_submit(i)
        self.cog.refresh.assert_not_awaited()
        self.assertEqual(self.book.get(self.key)['members'], [2])
        self.assertIn('重新開啟名單', i.followup.send.await_args.args[0])
