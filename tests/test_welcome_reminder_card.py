"""Synthetic Discord REST responses, real Welcome components and click handlers."""
import asyncio
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.invites import Invites
from cogs.member_entry import MemberEntry, MemberEntryView
from cogs.welcome_log import welcome_message
from features import welcome_verification as verification
from features.welcome_reminder_card import prepare_reminder
from tests.test_welcome_verification import (
    BOT, BOT_ROLE, GAME, GUILD, HELPER, JOINED, NEW, OTHER, STAFF, VERIFIED, WELCOME, member, role,
)


ORIGINAL = discord.utils.time_snowflake(JOINED + timedelta(seconds=1))
REMINDER = discord.utils.time_snowflake(JOINED + timedelta(minutes=2))


class ReminderCardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(verification, 'STATS_DB', Path(tmp) / 'members.db'))
        self.roles = [
            role(GUILD, '@everyone', 0, view_channel=True, read_message_history=True),
            role(GAME, 'game', 1), role(HELPER, 'Helpers', 4), role(VERIFIED, 'Verified', 2),
            role(BOT_ROLE, 'Bot', 8, manage_roles=True, send_messages=True),
        ]
        self.guild = dict(id=str(GUILD), owner_id='999', name='Guild', roles=self.roles,
                          features=['MEMBER_VERIFICATION_GATE_ENABLED'])
        self.channel = dict(id=str(WELCOME), guild_id=str(GUILD), type=0, name='welcome',
                            position=0, permission_overwrites=[])
        self.members = {BOT: member(BOT, [BOT_ROLE], bot=True), NEW: member(NEW, [GAME]),
                        OTHER: member(OTHER), STAFF: member(STAFF, [HELPER])}
        self.full = MemberEntryView(welcome=True)
        content = welcome_message(N(mention=f'<@{NEW}>', guild=N(name='Guild')), '<#7>', '')
        self.cards = {ORIGINAL: dict(id=str(ORIGINAL), type=0, author=self.members[BOT]['user'],
                                     content=content, components=self.full.to_components())}
        self.client = discord.Client(intents=discord.Intents.none())
        self.http = self.client.http
        self.http.get_guild = AsyncMock(return_value=self.guild)
        self.http.get_roles = AsyncMock(return_value=self.roles)
        self.http.get_channel = AsyncMock(return_value=self.channel)
        self.http.get_all_guild_channels = AsyncMock(return_value=[self.channel])
        self.http.get_member = AsyncMock(side_effect=lambda gid, uid: deepcopy(self.members[uid]))
        self.http.get_message = AsyncMock(side_effect=lambda cid, mid: deepcopy(self.cards[mid]))
        self.http.add_role = AsyncMock(side_effect=lambda gid, uid, rid, **kw:
                                       self.members[uid]['roles'].append(str(rid)))
        self.http.send_message = AsyncMock()
        self.http.create_invite = AsyncMock()
        for item in self.roles:
            item['managed'] = False
        self.bot = N(user=N(id=BOT), _connection=self.client._connection,
                     fetch_guild=self.client.fetch_guild, add_view=self.client.add_view,
                     tree=N(add_command=Mock()), get_cog=lambda key: self.cogs[key])
        self.cogs = {'MemberEntry': MemberEntry(self.bot), 'Invites': Invites(self.bot)}

    async def prepare(self):
        result = await prepare_reminder(self.bot, NEW, JOINED, ORIGINAL)
        if result:
            _, content, view = result
            self.cards[REMINDER] = dict(self.cards[ORIGINAL], id=str(REMINDER), content=content,
                                        components=view.to_components())
        return result

    async def click(self, button, source=REMINDER, uid=NEW):
        guild = await self.client.fetch_guild(GUILD)
        i = N(guild_id=GUILD, guild=guild, user=await guild.fetch_member(uid), client=self.bot,
              channel_id=WELCOME, channel=await guild.fetch_channel(WELCOME), message=N(id=source),
              response=N(is_done=lambda: False, defer=AsyncMock()), followup=N(send=AsyncMock()),
              edit_original_response=AsyncMock())
        await button.callback(i)
        self.assertTrue(i.response.defer.await_args.kwargs['ephemeral'])
        return i

    async def test_neutral_variants_link_original_and_reuse_only_three_controls(self):
        for pending, steps in (
            (True, '① 請先閱讀 Discord 入群守則，勾選同意後提交。\n② 回到這裡，按下方綠色的「我是人類」完成驗證。'),
            (False, '按下方綠色的「我是人類」就能完成驗證。\n按鈕沒有反應？請等 10 秒再試，或按「聯絡 Helper」查看求助方式。'),
        ):
            self.members[NEW]['pending'] = pending
            channel, content, view = await self.prepare()
            self.assertEqual((channel.guild.id, channel.id), (GUILD, WELCOME))
            self.assertEqual(content, f'🎉 歡迎 <@{NEW}> 加入 **Guild**！\n{steps}\n'
                             f'-# [打開歡迎卡](https://discord.com/channels/{GUILD}/{WELCOME}/{ORIGINAL})')
            self.assertTrue(view.is_persistent())
            self.assertEqual(len(view.to_components()), 1)
            self.assertEqual([b.label for b in view.children], ['我是人類', '邀請朋友', '聯絡 Helper'])
            self.assertEqual([b.custom_id for b in view.children],
                             [verification.VERIFY_BUTTON, 'entry:invite:v2', 'entry:help:v2'])
            self.assertEqual(view.children[0].style, discord.ButtonStyle.success)
            self.assertEqual(str(view.children[1].emoji), '🤝')
            self.assertEqual(self.http.get_message.await_args.args, (WELCOME, ORIGINAL))
            self.assertEqual(self.http.get_member.await_args.args, (GUILD, NEW))
        self.http.add_role.assert_not_awaited()
        self.http.create_invite.assert_not_awaited()
        self.http.send_message.assert_not_awaited()
        self.http.get_all_guild_channels.assert_not_awaited()

    async def test_pending_then_original_and_reminder_share_one_private_self_grant_after_restart(self):
        self.members[NEW]['pending'] = True
        _, _, view = await self.prepare()
        verify = view.children[0]
        pending = await self.click(verify)
        self.assertEqual(pending.edit_original_response.await_args.kwargs['content'], verification.RULES)
        self.http.add_role.assert_not_awaited()
        self.members[NEW]['pending'] = False
        original = next(b for b in self.full.children if b.custom_id == verify.custom_id)
        await asyncio.gather(self.click(original, ORIGINAL), self.click(verify))
        self.http.add_role.assert_awaited_once()
        self.assertEqual(self.http.add_role.await_args.args, (GUILD, NEW, VERIFIED))

        # The new cog registers the usual full view only. Old three-button cards still resolve.
        restarted = self.cogs['MemberEntry'] = MemberEntry(self.bot)
        await restarted.cog_load()
        registered = {item.custom_id: item for v in self.client.persistent_views for item in v.children}
        self.assertTrue(all(b.custom_id in registered for b in view.children))
        self.members[NEW]['roles'].remove(str(VERIFIED))
        repeat = await self.click(registered[verify.custom_id])
        self.assertEqual(repeat.edit_original_response.await_args.kwargs['content'], verification.REVIEW)
        self.http.add_role.assert_awaited_once()
        await self.click(registered[verify.custom_id], uid=OTHER)
        self.assertEqual(self.http.add_role.await_args.args, (GUILD, OTHER, VERIFIED))
        self.assertNotIn(str(VERIFIED), self.members[NEW]['roles'])

    async def test_permissions_revoked_after_preparing_card_block_self_grant(self):
        _, _, view = await self.prepare()
        deny = str(discord.Permissions(read_message_history=True).value)
        self.channel['permission_overwrites'] = [dict(id=str(NEW), type=1, allow='0', deny=deny)]
        i = await self.click(view.children[0])
        self.assertEqual(i.edit_original_response.await_args.kwargs['content'], verification.UNAVAILABLE)
        self.http.add_role.assert_not_awaited()

    async def test_existing_private_invite_help_and_staff_preview(self):
        _, _, view = await self.prepare()
        _, invite, help_button = view.children
        self.cogs['Invites'].store = N(link=Mock(return_value='fixture'))
        with patch.object(discord.Guild, 'invites', AsyncMock(return_value=[N(code='fixture')])):
            i = await self.click(invite)
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        self.assertIn('https://discord.gg/fixture', i.followup.send.await_args.args[0])
        self.http.create_invite.assert_not_awaited()
        i = await self.click(help_button)
        response = i.followup.send.await_args.kwargs
        self.assertTrue(response['ephemeral'])
        self.assertIn('Helper', response['content'])
        self.assertEqual(response['allowed_mentions'].to_dict(), {'parse': []})
        i.user = await i.guild.fetch_member(STAFF)
        check = self.cogs['MemberEntry'].verification.staff_candidate
        self.assertEqual((await check(i, REMINDER)).id, NEW)
        self.http.add_role.assert_not_awaited()
        self.http.send_message.assert_not_awaited()

    async def test_wrong_or_missing_original_and_old_membership(self):
        await self.prepare()
        self.assertIsNone(await prepare_reminder(self.bot, NEW, JOINED, REMINDER))
        source = self.cards[ORIGINAL]
        disabled = deepcopy(source['components'])
        disabled[0]['components'][0]['disabled'] = True
        for change in (dict(id='9'), dict(type=19), dict(webhook_id='11'),
                       dict(author=self.members[OTHER]['user']), dict(content='🎉 歡迎 <@55> 加入 **Guild**！'),
                       dict(components=disabled), dict(components=[]), dict(components=self.cards[REMINDER]['components'])):
            with self.subTest(field=list(change)), patch.dict(source, change):
                self.assertIsNone(await self.prepare())
        for delta in (-1, 2):
            rejoined = JOINED + timedelta(seconds=delta)
            with patch.dict(self.members[NEW], joined_at=rejoined.isoformat()):
                self.assertIsNone(await self.prepare())
                if delta > 0:
                    self.assertIsNone(await prepare_reminder(self.bot, NEW, rejoined, ORIGINAL))
        self.http.get_message.side_effect = discord.NotFound(N(status=404, reason='gone'), {})
        self.assertIsNone(await self.prepare())

    async def test_unknown_screening_protected_or_departed_member(self):
        actor = self.members[NEW]
        for field in ('pending', 'flags', 'joined_at', 'roles'):
            with self.subTest(missing=field), patch.dict(actor):
                del actor[field]
                self.assertIsNone(await self.prepare())
        future = (discord.utils.utcnow() + timedelta(hours=1)).isoformat()
        for change in (dict(pending=0), dict(pending=None), dict(flags=4), dict(flags=None), dict(flags=-8), dict(roles=''),
                       dict(roles=[str(VERIFIED)]), dict(roles=[str(HELPER)]), dict(roles=['9999']),
                       dict(roles=[str(BOT_ROLE)]), dict(communication_disabled_until=future),
                       dict(user=dict(actor['user'], bot=True)), dict(user=self.members[OTHER]['user'])):
            with self.subTest(change=change), patch.dict(actor, change):
                self.assertIsNone(await self.prepare())
        del self.members[NEW]
        self.assertIsNone(await self.prepare())

    async def test_incomplete_permission_data_never_uses_sdk_defaults(self):
        for key in ('position', 'permissions', 'managed', 'name'):
            with self.subTest(missing=key), patch.dict(self.roles[3]):
                del self.roles[3][key]
                self.assertIsNone(await self.prepare())
        overwrite = dict(id=str(NEW), type=1, allow='0', deny='0')
        for key in overwrite:
            partial = {k: v for k, v in overwrite.items() if k != key}
            with self.subTest(missing=key), patch.dict(self.channel, permission_overwrites=[partial]):
                self.assertIsNone(await self.prepare())
        with patch.dict(self.channel, permission_overwrites=[overwrite, overwrite]):
            self.assertIsNone(await self.prepare())
        with patch.dict(self.guild, roles=[*self.roles, self.roles[0]]):
            self.assertIsNone(await self.prepare())
        self.http.get_message.assert_not_awaited()

    async def test_fresh_guild_role_resolution_and_lost_permissions(self):
        for payload, change in (
            (self.guild, dict(owner_id=str(NEW))), (self.guild, dict(id='9')),
            (self.guild, dict(features=[])), (self.guild, dict(unavailable=True)),
            (self.guild, dict(roles=self.roles[1:])), (self.channel, dict(guild_id='9')),
            (self.channel, dict(id='9')), (self.channel, dict(type=5)),
            (self.members[BOT], dict(roles=[str(BOT_ROLE), '9999'])),
            (self.roles[1], dict(permissions=str(discord.Permissions(manage_messages=True).value))),
        ):
            with self.subTest(change=change), patch.dict(payload, change):
                self.assertIsNone(await self.prepare())
        for uid in (BOT, NEW):
            for key in ('view_channel', 'read_message_history', 'send_messages'):
                deny = str(discord.Permissions(**{key: True}).value)
                self.channel['permission_overwrites'] = [dict(id=str(uid), type=1, allow='0', deny=deny)]
                with self.subTest(uid=uid, permission=key):
                    result = await self.prepare()
                    if uid == NEW and key == 'send_messages':
                        self.assertIsNotNone(result)
                    else:
                        self.assertIsNone(result)
