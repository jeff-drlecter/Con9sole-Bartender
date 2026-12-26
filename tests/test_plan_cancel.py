"""Offline public card -> private roster -> confirmation, with real plan persistence."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, MagicMock
from weakref import WeakSet, WeakValueDictionary

import discord
import config
from cogs.squad_plans import PlanView, SquadPlans, card
from features.squad_plans import PlanBook


def button(view, label):
    return next(b for b in view.children if b.label == label)


def member(uid, *, admin=False, verified=True):
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.pending = uid, False, False
    m.roles = [N(id=config.VERIFIED_ROLE_ID, name='Verified')] if verified else []
    m.guild_permissions = discord.Permissions(manage_guild=admin)
    return m


class CancelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'plans.json'
        self.now = 1800000000
        self.book = PlanBook(self.path, clock=lambda: self.now)
        self.host = member(42)
        self.guild = N(id=config.GUILD_ID, fetch_member=AsyncMock(return_value=self.host),
                       fetch_roles=AsyncMock(return_value=self.host.roles), get_member=lambda uid: None)
        self.chat = MagicMock(spec=discord.TextChannel)
        self.chat.guild, self.chat.id = self.guild, 200
        self.chat.permissions_for.return_value = discord.Permissions(
            view_channel=True, read_message_history=True, send_messages=True)
        self.guild.fetch_channel = AsyncMock(return_value=self.chat)
        bot = N(user=N(id=9), get_cog=lambda name: None)
        self.public = N(id=222, author=bot.user, channel=self.chat, guild=self.guild,
                        flags=discord.MessageFlags(ephemeral=False))
        self.chat.fetch_message = AsyncMock(return_value=self.public)
        self.cog = N(bot=bot, lock=asyncio.Lock(), book=self.book, room_panels=WeakSet(),
                     cancel_prompts=WeakValueDictionary(), refresh=AsyncMock(return_value=True))
        self.data = dict(game='TFT', mode='雙人', party=1, start=self.now+3600, capacity=4)
        plan = self.book.create(guild=self.guild.id, owner=42, channel=200, assembly_host=True, **self.data)
        self.key = plan['id']
        self.book.publish(self.key, 222)

    def plan(self):
        return self.book.get(self.key)

    def click(self, actor=None, mid=444):
        msg = self.public if mid == 222 else N(id=mid, flags=discord.MessageFlags(ephemeral=True))
        return N(user=actor or self.host, type=discord.InteractionType.component,
                 guild=self.guild, guild_id=self.guild.id, channel=self.chat, channel_id=200,
                 message=msg, data={}, edit_original_response=AsyncMock(),
                 response=N(defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock(),
                            is_done=lambda: False),
                 followup=N(send=AsyncMock(return_value=N(id=444))))

    async def roster(self, actor=None):
        view = PlanView(self.cog, self.plan())
        manage = next(x for x in view.children if x.custom_id == f'plan:{self.key}:manage')
        interaction = self.click(actor, 222)
        await manage.callback(interaction)
        reply = interaction.response.send_message.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        return reply.kwargs['view']

    async def prompt(self, actor=None, mid=444, panel=None):
        panel = panel or await self.roster(actor)
        action = self.click(actor, 333)
        action.followup.send.return_value = N(id=mid)
        self.assertTrue(await panel.interaction_check(action))
        before = self.plan()
        await panel.cancel.callback(action)
        self.assertEqual(self.plan(), before)
        action.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        reply = action.followup.send.await_args
        self.assertTrue(reply.kwargs['ephemeral'])
        self.assertEqual(reply.kwargs['allowed_mentions'].to_dict()['parse'], [])
        for needle in ('TFT', f"<t:{before['start']}:F>", '整場'):
            self.assertIn(needle, reply.args[0])
        view = reply.kwargs['view']
        self.assertEqual({b.label for b in view.children}, {'確認取消約局', '保留約局'})
        return view

    async def test_original_ids_exit_and_management_copy(self):
        plan = self.plan()
        for status, voice, label in [('open', None, '名單／修改／取消'), ('due', None, '名單／修改／取消'),
                                     ('gathering', 77, '名單／房控'), ('live', 77, '名單／房控'),
                                     ('cancelled', None, '查看名單')]:
            p = dict(plan, status=status, voice=voice)
            view = PlanView(self.cog, p)
            self.assertEqual(button(view, label).custom_id, f'plan:{self.key}:manage')
            self.assertEqual(button(view, '退出').custom_id, f'plan:{self.key}:leave')
            footer = card(p).footer.text
            if status in ('open', 'due'):
                for word in (label, '發起人', '管理員', '退出', '提醒'):
                    self.assertIn(word, footer)
                self.assertIn(label, card({k:v for k,v in p.items() if k != 'assembly'}).footer.text)
            else:
                self.assertNotIn('名單／修改／取消', footer)

    async def test_owner_double_confirm_only_once_and_durable(self):
        view = await self.prompt()
        confirm = button(view, '確認取消約局')
        await asyncio.gather(confirm.callback(self.click()), confirm.callback(self.click()))
        self.assertEqual(PlanBook(self.path, clock=lambda: self.now).get(self.key)['status'], 'cancelled')
        self.cog.refresh.assert_awaited_once()
        self.chat.fetch_message.assert_awaited_once_with(222)
        self.chat.send.assert_not_called()

    async def test_member_cannot_cancel_or_use_host_confirmation(self):
        guest = member(43)
        self.book.act(self.key, guest.id, 'join_only')
        panel = await self.roster(guest)
        self.assertTrue(panel.cancel.disabled)
        await panel.cancel.callback(self.click(guest, 333))
        view = await self.prompt()
        for interaction in (self.click(guest), self.click(mid=222), self.click(mid=777)):
            await button(view, '確認取消約局').callback(interaction)
        self.assertEqual(self.plan()['status'], 'open')
        self.cog.refresh.assert_not_awaited()
        self.chat.fetch_message.assert_not_awaited()

    async def test_admin_confirm_and_revocation(self):
        admin = member(43, admin=True, verified=False)
        self.guild.fetch_member.return_value = member(43)
        await button(await self.prompt(admin), '確認取消約局').callback(self.click(admin))
        self.assertEqual(self.plan()['status'], 'open')
        self.guild.fetch_member.return_value = admin
        await button(await self.prompt(admin), '確認取消約局').callback(self.click(admin))
        self.assertEqual(self.plan()['status'], 'cancelled')
        self.cog.refresh.assert_awaited_once()

    async def test_keep_timeout_and_repeated_click_are_inert(self):
        view = await self.prompt()
        await button(view, '保留約局').callback(self.click())
        await button(view, '確認取消約局').callback(self.click())
        view = await self.prompt()
        view.stop()
        await button(view, '確認取消約局').callback(self.click())
        self.assertEqual(self.plan()['status'], 'open')
        self.cog.refresh.assert_not_awaited()

    async def test_stale_revision_reschedule_and_voice_start(self):
        for change in ('join', 'edit', 'voice', 'attempt'):
            with self.subTest(change=change):
                self.setUp()
                view = await self.prompt()
                if change == 'join':
                    self.book.act(self.key, 50, 'join_only')
                elif change == 'edit':
                    self.book.act(self.key, 42, 'edit', changes=dict(self.data, start=self.now+7200))
                elif change == 'voice':
                    self.book.link_voice(self.key, 42, 300)
                    self.book.sync_session(self.key, 300, 'live')
                else:
                    self.book.begin_voice_attempt(self.key, 42)
                before = self.plan()
                await button(view, '確認取消約局').callback(self.click())
                self.assertEqual(self.plan(), before)
                self.cog.refresh.assert_not_awaited()

    async def test_card_replaced_or_author_changed_or_access_lost(self):
        for reason in ('replaced', 'author', 'permissions', 'unavailable', 'revoked'):
            with self.subTest(reason=reason):
                self.setUp()
                view = await self.prompt()
                if reason == 'replaced':
                    self.book.state['plans'][self.key]['message'] = 123
                elif reason == 'author':
                    self.public.author = N(id=999)
                elif reason == 'permissions':
                    self.chat.permissions_for.return_value.send_messages = False
                elif reason == 'unavailable':
                    self.chat.fetch_message.side_effect = OSError('offline')
                else:
                    self.guild.fetch_member.return_value = member(42, verified=False)
                await button(view, '確認取消約局').callback(self.click())
                self.assertEqual(self.plan()['status'], 'open')
                self.cog.refresh.assert_not_awaited()

    async def test_keep_expiry_or_revision_during_fetch_blocks_commit(self):
        for change in ('keep', 'timeout', 'join', 'live'):
            with self.subTest(change=change):
                self.setUp()
                if change == 'live':
                    self.book.link_voice(self.key, 42, 300)
                view = await self.prompt()

                async def during_fetch():
                    if change == 'keep':
                        await button(view, '保留約局').callback(self.click())
                    elif change == 'timeout':
                        view.expires = asyncio.get_running_loop().time() - 1
                    elif change == 'join':
                        self.book.act(self.key, 50, 'join_only')
                    else:
                        self.book.sync_session(self.key, 300, 'session')
                    return self.host.roles

                self.guild.fetch_roles.side_effect = during_fetch
                await button(view, '確認取消約局').callback(self.click())
                self.guild.fetch_roles.assert_awaited_once()
                self.assertNotEqual(self.plan()['status'], 'cancelled')
                self.cog.refresh.assert_not_awaited()

    async def test_room_controls_stay_bound_and_live_has_no_cancel(self):
        self.book.link_voice(self.key, 42, 300)
        view = await self.prompt()
        self.book.release_voice(self.key)
        self.book.link_voice(self.key, 42, 301)
        await button(view, '確認取消約局').callback(self.click())
        self.assertEqual(self.plan()['status'], 'gathering')
        self.book.sync_session(self.key, 301, 'session')
        live = await self.roster()
        self.assertNotIn(live.cancel, live.children)
        self.cog.refresh.assert_not_awaited()

    async def test_latest_prompt_supersedes_older_even_after_keep(self):
        panel = await self.roster()
        first = await self.prompt(panel=panel)
        second = await self.prompt(mid=445, panel=panel)
        await button(second, '保留約局').callback(self.click(mid=445))
        await button(first, '確認取消約局').callback(self.click())
        self.assertEqual(self.plan()['status'], 'open')
        self.chat.fetch_message.assert_not_awaited()
        self.cog.refresh.assert_not_awaited()

    async def test_keep_after_another_actor_cancelled_does_not_report_success(self):
        owner_view = await self.prompt()
        admin = member(43, admin=True)
        self.guild.fetch_member.return_value = admin
        admin_view = await self.prompt(admin, mid=445)
        await button(admin_view, '確認取消約局').callback(self.click(admin, 445))
        tap = self.click()
        await button(owner_view, '保留約局').callback(tap)
        self.assertEqual(self.plan()['status'], 'cancelled')
        self.assertIn('請查看原卡', tap.response.edit_message.await_args.kwargs['content'])
        self.cog.refresh.assert_awaited_once()

    async def test_private_preference(self):
        self.host.roles.append(N(id=57, name='語境偏好｜香港', managed=False, permissions=discord.Permissions.none()))
        panel = await self.roster()
        tap = self.click(mid=333)
        await panel.cancel.callback(tap)
        reply = tap.followup.send.await_args
        self.assertIn('冇確認', reply.args[0])
        keep = self.click()
        await button(reply.kwargs['view'], '保留約局').callback(keep)
        self.assertIn('保留咗', keep.response.edit_message.await_args.kwargs['content'])

    async def test_old_confirmation_cannot_cancel_twice_or_reopen_keeper(self):
        first, second = await self.prompt(), await self.prompt(mid=445)
        self.cog.refresh.return_value = False
        tap = self.click(mid=445)
        await button(second, '確認取消約局').callback(tap)
        self.assertIn('原卡暫時未能更新', tap.edit_original_response.await_args.kwargs['content'])
        await button(first, '確認取消約局').callback(self.click())
        self.assertEqual(self.plan()['status'], 'cancelled')
        self.cog.refresh.assert_awaited_once()

    async def test_public_and_wrong_context_cannot_authorize(self):
        panel = await self.roster()
        forged = self.click(mid=222)
        await panel.cancel.callback(forged)
        self.assertNotIn('view', forged.followup.send.await_args.kwargs)
        view = await self.prompt()
        for attr in ('channel_id', 'guild_id'):
            action = self.click()
            setattr(action, attr, 987)
            await button(view, '確認取消約局').callback(action)
        self.assertEqual(self.plan()['status'], 'open')
        self.cog.refresh.assert_not_awaited()

    async def test_exit_still_only_removes_the_participant(self):
        guest = member(43)
        self.guild.fetch_member.return_value = guest
        self.book.act(self.key, guest.id, 'join_due')
        click = self.click(guest, 222)
        await button(PlanView(self.cog, self.plan()), '退出').callback(click)
        self.assertEqual(self.plan()['status'], 'open')
        self.assertNotIn(guest.id, self.plan()['members'])
        self.assertTrue(click.followup.send.await_args.kwargs['ephemeral'])
        self.assertIn('已退出', click.followup.send.await_args.args[0])

    async def test_real_refresh_only_edits_original_without_mentions(self):
        self.cog.bot.get_channel = lambda cid: self.chat if cid == self.chat.id else None
        self.cog.refresh = lambda plan: SquadPlans.refresh(self.cog, plan)
        self.public.edit = AsyncMock()
        view = await self.prompt()
        self.public.edit.assert_not_awaited()
        interaction = self.click()
        await button(view, '確認取消約局').callback(interaction)
        self.public.edit.assert_awaited_once()
        update = self.public.edit.await_args.kwargs
        self.assertIn('已取消', update['embed'].title)
        self.assertEqual(button(update['view'], '查看名單').custom_id, f'plan:{self.key}:manage')
        self.assertEqual(update['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIsNone(interaction.edit_original_response.await_args.kwargs['view'])
        self.chat.send.assert_not_called()
