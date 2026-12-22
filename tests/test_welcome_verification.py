"""Synthetic REST payloads exercise discord.py's actual member/role resolution."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest.mock import AsyncMock, patch

import discord
from PIL import Image

import config
from cogs.member_entry import MemberEntry, MemberEntryView
from cogs.welcome_log import WelcomeLog, welcome_message
from features import card_art, welcome_verification as v
from features.role_audit_reason import RoleAuditReason, parse_role_audit_reason


GUILD = config.GUILD_ID
WELCOME = config.WELCOME_CHANNEL_ID
VERIFIED = config.VERIFIED_ROLE_ID
HELPER = config.HELPER_ROLE_IDS[0]
BOT, NEW, STAFF, GREETED, OTHER = 11, 22, 33, 44, 55
BOT_ROLE, GAME, HIGH = 1001, 1002, 1003
JOINED = datetime.now(timezone.utc) - timedelta(minutes=5)


def role(rid, name, position, **permissions):
    return dict(id=str(rid), name=name, position=position,
                permissions=str(discord.Permissions(**permissions).value))


def member(uid, roles=(), *, bot=False):
    return dict(user=dict(id=str(uid), username='test', discriminator='0', avatar=None, bot=bot),
                roles=list(map(str, roles)), pending=False, flags=0, joined_at=JOINED.isoformat())


class VerifyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.patch(v, 'STATS_DB', Path(tmp.name) / 'members.sqlite3')
        self.client = discord.Client(intents=discord.Intents.none())
        self.state = self.client._connection
        self.members = {BOT: member(BOT, [BOT_ROLE], bot=True), NEW: member(NEW, [GAME]),
                        STAFF: member(STAFF, [HELPER]), GREETED: member(GREETED), OTHER: member(OTHER)}
        self.roles = [role(GUILD, '@everyone', 0, view_channel=True, read_message_history=True),
                      role(VERIFIED, '會員', 5, bypass_slowmode=True, send_tts_messages=True), role(HELPER, 'helpers', 3),
                      role(GAME, 'Game', 1), role(HIGH, 'Rank', 6),
                      role(BOT_ROLE, 'Bot', 10, manage_roles=True)]
        self.guild_data = dict(id=str(GUILD), owner_id='99', name='Guild', roles=self.roles,
                               features=['MEMBER_VERIFICATION_GATE_ENABLED'])
        self.source_data = dict(id=str(WELCOME), guild_id=str(GUILD), type=0, name='welcome',
                                position=0, permission_overwrites=[])
        self.get_guild = AsyncMock(side_effect=lambda *a, **kw: discord.Guild(state=self.state, data=self.guild_data))
        self.patch(self.state.http, 'get_channel', AsyncMock(side_effect=lambda *_: deepcopy(self.source_data)))
        self.patch(self.state.http, 'get_member', AsyncMock(side_effect=lambda gid, uid: deepcopy(self.members[uid])))
        self.channel_list = AsyncMock(side_effect=lambda *_: [deepcopy(self.source_data)])
        self.patch(self.state.http, 'get_all_guild_channels', self.channel_list)
        self.add = AsyncMock(side_effect=lambda gid, uid, rid, **kw: self.members[uid]['roles'].append(str(rid)))
        self.remove = AsyncMock(side_effect=lambda gid, uid, rid, **kw: self.members[uid]['roles'].remove(str(rid)))
        self.patch(self.state.http, 'add_role', self.add)
        self.patch(self.state.http, 'remove_role', self.remove)
        self.old_button = discord.Button(dict(type=2, style=3, label='我是活人', custom_id='entry:verify:v1'))
        self.message = N(id=1234, author=N(id=BOT), webhook_id=None, created_at=JOINED - timedelta(days=1),
                         content=f'🎉 歡迎 <@{GREETED}> 加入 **Guild**！',
                         components=[N(children=[self.old_button])])
        self.patch(discord.TextChannel, 'fetch_message', AsyncMock(return_value=self.message))
        self.bot = N(user=N(id=BOT, mention=f'<@{BOT}>'), fetch_guild=self.get_guild)
        self.cog = MemberEntry(self.bot)
        self.bot.get_cog = lambda _: self.cog

    def patch(self, obj, name, value):
        mock = patch.object(obj, name, value)
        self.addCleanup(mock.stop)
        return mock.start()

    def click(self, uid=NEW):
        return N(guild_id=GUILD, guild=N(id=GUILD), channel_id=WELCOME, message=N(id=self.message.id),
                 user=N(id=uid, bot=False), client=self.bot, response=N(defer=AsyncMock()),
                 edit_original_response=AsyncMock())

    async def verify(self, interaction=None):
        i = interaction or self.click()
        view = MemberEntryView(welcome=True)
        await view.children[-1].callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        response = i.edit_original_response.await_args.kwargs
        self.assertEqual(response['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
        return response['content']

    async def revoke(self, actor=STAFF):
        i = self.click(actor)
        await self.cog.revoke_verification.callback(self.cog, i, N(id=NEW))
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return i.edit_original_response.await_args.kwargs['content']

    async def test_welcome_only_and_copy_before_press(self):
        view = MemberEntryView(welcome=True)
        self.assertEqual([item.label for item in view.children],
                         ['', '', '開啟主選單', '聯絡 Helper', '今晚玩什麼？', '認識助手', '邀請朋友', '我是人類'])
        invite, verify = view.children[-2:]
        self.assertEqual((invite.row, verify.row), (1, 1))
        self.assertEqual((invite.style, verify.style), (discord.ButtonStyle.primary, discord.ButtonStyle.success))
        self.assertNotIn(invite.custom_id, [b.custom_id for b in MemberEntryView().children])
        self.assertEqual(view.children[-1].custom_id, self.old_button.custom_id)
        self.assertTrue(view.is_persistent())
        self.assertNotIn(v.VERIFY_BUTTON, [item.custom_id for item in MemberEntryView().children])
        copy = welcome_message(N(mention='<@22>', guild=N(name='x')), '<#7>', '')
        greeting, first_step, team, help_line = copy.splitlines()
        self.assertEqual(greeting, '🎉 歡迎 <@22> 加入 **x**！')
        self.assertLessEqual(len(copy) - len(greeting), 100)
        self.assertRegex(first_step, r'<#7>.*「我是人類」.*解鎖完整功能')
        self.assertEqual(copy.count('我是人類'), 1)
        self.assertRegex(team, r'找隊友.*「認識助手」')
        self.assertRegex(help_line, r'^-# .*10 秒後再試.*「聯絡 Helper」')
        guild = await self.get_guild(GUILD)
        ch = await guild.fetch_channel(WELCOME)
        self.patch(discord.Guild, 'get_channel', lambda _, rid: ch if rid == WELCOME else None)
        send = self.patch(discord.TextChannel, 'send', AsyncMock())
        joined = await guild.fetch_member(NEW)
        joined.pending = True
        await WelcomeLog(self.bot).on_member_join(joined)
        self.assertEqual(send.await_args.args[0], welcome_message(joined, f'<#{config.RULES_CHANNEL_ID}>', ''))
        self.assertEqual(send.await_args.args[0].count('「認識助手」'), 1)
        self.assertIn('entry:intro:v2', [b.custom_id for b in send.await_args.kwargs['view'].children])
        self.assertIn(v.VERIFY_BUTTON, [b.custom_id for b in send.await_args.kwargs['view'].children])
        self.assertEqual(send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        joined.pending = False
        await WelcomeLog(self.bot).on_member_join(joined)
        self.assertIn(v.VERIFY_BUTTON, [b.custom_id for b in send.await_args.kwargs['view'].children])

    async def welcome_sender(self):
        self.guild_data['channels'] = [self.source_data]
        guild = await self.get_guild(GUILD)
        bot = await guild.fetch_member(BOT)
        self.patch(discord.Guild, 'me', property(lambda _: bot))
        permissions = discord.Permissions(attach_files=True, embed_links=True)
        self.patch(discord.TextChannel, 'permissions_for', lambda _, actor: permissions)
        send = self.patch(discord.TextChannel, 'send', AsyncMock())
        return await guild.fetch_member(NEW), permissions, send

    async def test_welcome_banner_preserves_verification_source_and_controls(self):
        joined, permissions, send = await self.welcome_sender()
        welcome = WelcomeLog(self.bot)
        await welcome.on_member_join(joined)
        send.assert_awaited_once()
        card = send.await_args
        self.assertTrue(card.args[0].startswith(f'🎉 歡迎 <@{NEW}> 加入 **Guild**！'))
        self.assertEqual(card.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        picture = card.kwargs['file']
        self.assertEqual(card.kwargs['embed'].image.url, 'attachment://con9sole-welcome.jpg')
        self.assertEqual(picture.filename, 'con9sole-welcome.jpg')
        for item in ('香港', '台北', '天星小輪'):
            self.assertIn(item, picture.description)
        with Image.open(picture.fp) as image:
            self.assertEqual(image.width, 8 * image.height)
            image.load()
        for flag in ('attach_files', 'embed_links'):
            with self.subTest(missing=flag):
                setattr(permissions, flag, False)
                send.reset_mock()
                await welcome.on_member_join(joined)
                send.assert_awaited_once()
                self.assertEqual(send.await_args.args, card.args)
                self.assertEqual(set(send.await_args.kwargs), {'allowed_mentions', 'view'})
                self.assertEqual(send.await_args.kwargs['view'].to_components(), card.kwargs['view'].to_components())
                setattr(permissions, flag, True)

        send.reset_mock()
        with tempfile.TemporaryDirectory() as tmp, patch.object(card_art, 'BANNER_DIR', Path(tmp)):
            card_art._banner_bytes.cache_clear()
            Path(tmp, 'welcome.jpg').write_bytes(b'bad-jpeg')
            with self.assertLogs('features.card_art'):
                await welcome.on_member_join(joined)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args, card.args)
        self.assertEqual(set(send.await_args.kwargs), {'allowed_mentions', 'view'})

    async def test_welcome_retries_only_rejected_upload_without_media(self):
        joined, _, send = await self.welcome_sender()
        welcome = WelcomeLog(self.bot)
        denied = discord.HTTPException(N(status=403, reason='Forbidden'), {'code': 50013})
        send.side_effect = [denied, None]
        await welcome.on_member_join(joined)
        first, retry = send.await_args_list
        self.assertIn('file', first.kwargs)
        self.assertEqual(retry.args, first.args)
        self.assertEqual(retry.kwargs, dict(view=first.kwargs['view'], allowed_mentions=first.kwargs['allowed_mentions']))
        self.assertEqual(retry.kwargs['allowed_mentions'].to_dict(), {'parse': []})

        for error in (TimeoutError(), discord.HTTPException(N(status=502, reason='Bad Gateway'), {})):
            send.reset_mock()
            send.side_effect = error
            with self.assertLogs('con9sole-bartender.welcome', level='ERROR'):
                await welcome.on_member_join(joined)
            send.assert_awaited_once()

    async def test_private_next_steps_on_new_and_repeat_verification_only(self):
        for phrase in ('已完成', '已經有'):
            i = self.click()
            result = await self.verify(i)
            self.assertIn(phrase, result)
            self.assertIn('<id:customize>', result)
            self.assertIn('首 72 小時', result)
            self.assertIn('首局指南 (Beta)', result)
            self.assertIn('只報名', result)
            self.assertIn('先揪人，時間再夾', result)
            self.assertIn('不會登記、報名或通知', result)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertLessEqual(len(view.first_game.label), 80)
            self.assertEqual(view.first_game.style, discord.ButtonStyle.primary)
            self.assertEqual([b.label for b in view.children], ['找隊友', '今晚有空', '首局指南 (Beta)', '主選單'])
            self.assertFalse(view.is_persistent())
        self.add.assert_awaited_once()
        self.members[NEW]['pending'] = True
        i = self.click()
        self.assertEqual(await self.verify(i), v.RULES)
        self.assertIsNone(i.edit_original_response.await_args.kwargs.get('view'))
        self.members[NEW]['pending'] = False
        staff = self.click(STAFF)
        await self.cog.verification.respond(staff, target_id=NEW)
        self.remove.assert_awaited_once()
        self.assertIsNone(staff.edit_original_response.await_args.kwargs.get('view'))

    async def test_first_72_hours_use_fresh_clicker_join_not_card_age_or_verification_time(self):
        self.message.created_at = JOINED - timedelta(days=7)
        i = self.click()
        i.user.joined_at = self.message.created_at
        self.assertIn('首 72 小時', await self.verify(i))
        for fresh in (JOINED - timedelta(days=4), JOINED + timedelta(days=1)):
            self.members[NEW]['joined_at'] = fresh.isoformat()
            i = self.click()
            i.user.joined_at = JOINED
            body = await self.verify(i)
            self.assertNotIn('首 72 小時', body)
            self.assertIn('今晚有空', body)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertEqual(view.play.style, discord.ButtonStyle.primary)
            self.assertIn(view.first_game, view.children)
        self.add.assert_awaited_once()

    async def test_private_routes_use_clicker_locale_and_check_origin(self):
        from features.language_preferences import ROLE_NAMES
        for choices, expected in [(('hk',), '搵隊友'), (('tw',), '找隊友'), (('tw', 'hk'), '找隊友')]:
            i = self.click()
            i.user.roles = [N(name=ROLE_NAMES[code], managed=False, permissions=discord.Permissions.none())
                            for code in choices]
            body = await self.verify(i)
            self.assertIn('撳「首局指南 (Beta)」' if choices == ('hk',) else '按「首局指南 (Beta)」', body)
            self.assertIn('揀遊戲，先睇現有招募' if choices == ('hk',) else '選擇遊戲，先查看現有招募', body)
            view = i.edit_original_response.await_args.kwargs['view']
            self.assertEqual(view.children[0].label, expected)
        i.channel = N(permissions_for=lambda user: discord.Permissions(view_channel=True, read_message_history=True))
        i.response.send_message = AsyncMock()
        plans, menu = N(menu_entry=AsyncMock(), tonight_entry=AsyncMock()), N(open_main_menu=AsyncMock())
        i.client = N(get_cog={'SquadPlans': plans, 'Menu': menu}.get)
        for attr, value in [('channel_id', WELCOME+1), ('guild_id', GUILD+1), ('user', N(id=OTHER, bot=False))]:
            with patch.object(i, attr, value):
                self.assertFalse(await view.interaction_check(i))
                self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
        with patch.object(i.channel, 'permissions_for', return_value=discord.Permissions(view_channel=True)):
            self.assertFalse(await view.interaction_check(i))
        with patch.object(i.client, 'get_cog', return_value=None):
            await view.children[0].callback(i)
            self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
            self.assertIn('暫時無法使用', i.response.send_message.await_args.args[0])
        plans.menu_entry.assert_not_awaited()
        self.assertTrue(await view.interaction_check(i))
        for b in view.children:
            await b.callback(i)
        plans.menu_entry.assert_awaited_once_with(i)
        plans.tonight_entry.assert_awaited_once_with(i)
        menu.open_main_menu.assert_awaited_once_with(i)
        self.add.assert_awaited_once()

    async def test_verified_welcome_to_first_game_rechecks_role_without_enrolling(self):
        from features.squad_plans import PlanBook

        welcome = self.click()
        await self.verify(welcome)
        steps = welcome.edit_original_response.await_args.kwargs['view']
        guild = await self.get_guild()
        self.patch(self.state.http, 'get_roles', AsyncMock(side_effect=lambda *_: deepcopy(self.roles)))
        book = PlanBook(v.STATS_DB.parent / 'plans.json')
        self.bot.get_cog = {'SquadPlans': N(book=book, bot=self.bot)}.get
        i = self.click()
        i.type = discord.InteractionType.component
        i.message.flags = discord.MessageFlags(ephemeral=True)
        i.guild = guild
        i.channel = await guild.fetch_channel(WELCOME)
        i.user = await guild.fetch_member(NEW)
        self.assertTrue(await steps.interaction_check(i))
        await steps.first_game.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = i.edit_original_response.await_args.kwargs
        self.assertTrue(result['view'].beginner)
        self.assertIn('確認前不會發布', result['embed'].description)
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.members[NEW]['roles'].remove(str(VERIFIED))
        i.edit_original_response.reset_mock()
        await steps.first_game.callback(i)
        self.assertIsNone(i.edit_original_response.await_args.kwargs['view'])
        self.assertFalse(book.all())
        self.add.assert_awaited_once()

    async def test_verified_welcome_to_tonight_and_revoked_game_without_signup(self):
        from cogs.squad_plans import SquadPlans
        from features.squad_plans import PlanBook

        welcome = self.click()
        await self.verify(welcome)
        steps = welcome.edit_original_response.await_args.kwargs['view']
        guild = await self.get_guild()
        channel = 888
        view_bit = str(discord.Permissions(view_channel=True).value)
        data = dict(self.source_data, id=str(channel), name='fc-吹水組隊',
                    permission_overwrites=[
                        dict(id=str(GUILD), type=0, allow='0', deny=view_bit),
                        dict(id=str(GAME), type=0, allow=view_bit, deny='0')])
        self.state.http.get_channel.side_effect = lambda _: deepcopy(data)
        self.patch(discord.TextChannel, 'fetch_message', AsyncMock(return_value=N(id=999, author=self.bot.user)))
        self.patch(self.state.http, 'get_roles', AsyncMock(side_effect=lambda *_: deepcopy(self.roles)))
        book = PlanBook(v.STATS_DB.parent / 'plans.json', clock=lambda: 10000)
        plan = book.create(guild=GUILD, channel=channel, owner=OTHER, game='EA SPORTS FC',
                           mode='Clubs', start=11000, party=1, capacity=4, play_style='beginner')
        book.publish(plan['id'], 999)
        before = book.path.read_bytes()
        plans = N(book=book, bot=self.bot)
        plans.tonight_entry = SquadPlans.tonight_entry.__get__(plans)
        self.bot.get_cog = {'SquadPlans': plans}.get

        def click():
            i = self.click()
            i.guild = guild
            i.channel = discord.TextChannel(state=self.state, guild=guild, data=self.source_data)
            i.user = discord.Member(data=deepcopy(self.members[NEW]), guild=guild, state=self.state)
            i.response.is_done = lambda: bool(i.response.defer.await_count)
            i.response.send_message = AsyncMock()
            return i

        i = click()
        self.assertTrue(await steps.interaction_check(i))
        await steps.tonight.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        panel = i.edit_original_response.await_args.kwargs
        self.assertIn('EA SPORTS FC', panel['embed'].fields[0].name)
        self.assertIn(f'/channels/{GUILD}/{channel}/999', panel['embed'].fields[0].value)
        self.assertIn('新手友善', panel['embed'].fields[0].value)
        self.assertEqual(panel['allowed_mentions'].to_dict(), {'parse': []})
        self.members[NEW]['roles'].remove(str(GAME))
        refresh = next(b for b in panel['view'].children if b.label == '刷新')
        # The interaction cache still has the role. The source must fetch it again.
        i.response.defer.reset_mock()
        i.edit_original_response.reset_mock()
        await refresh.callback(i)
        refreshed = i.edit_original_response.await_args.kwargs['embed']
        self.assertFalse(refreshed.fields)
        self.assertNotIn('999', str(refreshed.to_dict()))
        self.assertEqual(book.path.read_bytes(), before)
        self.add.assert_awaited_once()

    async def test_unavailable_is_neutral_by_default_and_localized_for_hk(self):
        from features.language_preferences import ROLE_NAMES
        self.guild_data['features'] = []
        i = self.click()
        self.assertIn('請找 Helper', await self.verify(i))
        i = self.click()
        i.user.roles = [N(name=ROLE_NAMES['hk'], managed=False, permissions=discord.Permissions.none())]
        self.assertIn('請搵 Helper', await self.verify(i))
        self.assertIsNone(i.edit_original_response.await_args.kwargs.get('view'))
        self.add.assert_not_awaited()

    async def test_shared_game_chooser_links_only_readers_with_an_eligible_role(self):
        forum_id, opt_in = 1279353169671098408, 1574308758182699109
        forum = dict(self.source_data, id=str(forum_id), type=15, name='遊戲開發與試玩', nsfw=True)
        game_dev = 1574304000587857930
        self.roles.extend([role(opt_in, '試玩遊戲', 1), role(game_dev, 'Game Dev', 1),
                           role(2001, 'Game Dev', 1), role(2002, 'off-topic', 1)])
        self.members[NEW]['roles'].append(str(opt_in))
        self.guild_data['channels'] = [self.source_data, forum]
        guild = await self.get_guild(GUILD)
        self.patch(self.state.http, 'get_roles', AsyncMock(side_effect=lambda _: deepcopy(self.roles)))
        fetch_channel = self.patch(self.state.http, 'get_channel', AsyncMock(
            side_effect=lambda cid: deepcopy(self.source_data if cid == WELCOME else forum)))
        welcome = guild.get_channel(WELCOME)
        send = self.patch(discord.TextChannel, 'send', AsyncMock())
        await WelcomeLog(self.bot).on_member_join(await guild.fetch_member(NEW))
        shared_view = send.await_args.kwargs['view']
        self.assertFalse(any(button.url for button in shared_view.children))
        self.assertIn(v.VERIFY_BUTTON, [b.custom_id for b in shared_view.children])
        chooser = next(b for b in MemberEntryView(previous=True).children if b.custom_id == 'entry:games:v2')

        async def click_chooser(clicker):
            i = self.click()
            i.guild, i.channel, i.user = guild, welcome, clicker
            i.response.is_done = lambda: False
            i.followup = N(send=AsyncMock())
            await chooser.callback(i)
            result = i.followup.send.await_args.kwargs
            self.assertTrue(result['ephemeral'])
            self.assertIn('<id:customize>', result['content'])
            return [b for b in result['view'].children if b.url]

        self.members[OTHER]['roles'] = [str(HELPER), '2001', '2002']
        self.assertEqual(await click_chooser(await guild.fetch_member(OTHER)), [])
        for eligible in (opt_in, game_dev):
            self.members[NEW]['roles'] = [str(eligible)]
            reader = await guild.fetch_member(NEW)
            from cogs.menu import Menu
            i = self.click()
            i.guild, i.channel, i.user = guild, welcome, reader
            i.response.is_done = lambda: i.response.defer.await_count > 0
            i.followup = N(send=AsyncMock())
            await Menu.open_customize_menu(N(), i)
            reply = i.followup.send.await_args.kwargs
            self.assertTrue(reply['ephemeral'])
            self.assertEqual([b.url for b in reply['view'].children if b.url],
                             [f'https://discord.com/channels/{GUILD}/{forum_id}'])
            links = await click_chooser(reader)
            self.assertEqual([(str(b.emoji), b.label, b.url) for b in links], [
                ('🧪', '遊戲開發與試玩', f'https://discord.com/channels/{GUILD}/{forum_id}')])
            self.members[NEW]['roles'].clear()
            fetch_channel.reset_mock()
            self.assertEqual(await click_chooser(reader), [])  # interaction snapshot still holds the role
            self.assertEqual([call.args[0] for call in fetch_channel.await_args_list], [WELCOME])
        self.members[NEW]['roles'] = [str(game_dev)]
        for permission in ('view_channel', 'read_message_history'):
            forum['permission_overwrites'] = [dict(id=str(NEW), type=1, allow='0',
                                                   deny=str(discord.Permissions(**{permission: True}).value))]
            self.assertEqual(await click_chooser(reader), [])
        forum['permission_overwrites'] = []
        forum['nsfw'] = False
        self.assertEqual(await click_chooser(reader), [])
        forum['nsfw'] = True
        forum['type'] = 0
        self.assertEqual(await click_chooser(reader), [])
        self.add.assert_not_awaited()
        self.remove.assert_not_awaited()

    async def test_multiple_members_can_verify_themselves_on_someone_elses_older_card(self):
        for uid in (NEW, OTHER):
            self.assertIn('已完成', await self.verify(self.click(uid)))
            self.assertEqual(self.add.await_args.args, (GUILD, uid, VERIFIED))
            self.assertEqual(parse_role_audit_reason(self.add.await_args.kwargs['reason']),
                             RoleAuditReason(uid, 'self', 'verification_grant'))
        self.assertEqual(self.add.await_count, 2)
        self.assertEqual(self.members[GREETED]['roles'], [])

    async def test_concurrent_click_restart_removal_and_staff_recovery(self):
        outcomes = await asyncio.gather(self.verify(), self.verify())
        self.assertTrue(any('已完成' in outcome for outcome in outcomes))
        self.add.assert_awaited_once()
        self.assertEqual(self.add.await_args.args, (GUILD, NEW, VERIFIED))
        self.assertEqual(self.members[NEW]['roles'], [str(GAME), str(VERIFIED)])
        self.members[NEW]['roles'].remove(str(VERIFIED))  # Native removal while bot offline
        self.cog = MemberEntry(self.bot)
        self.assertEqual(await self.verify(), v.REVIEW)
        self.members[NEW]['roles'].append(str(VERIFIED))  # Native staff restoration
        self.assertIn('已經有', await self.verify())
        self.assertEqual(self.add.await_count, 1)

    async def test_helper_with_lower_role_can_only_revoke_verified(self):
        self.members[NEW]['roles'].append(str(VERIFIED))
        self.assertIn('已撤回', await self.revoke())
        self.assertEqual(self.remove.await_args.args, (GUILD, NEW, VERIFIED))
        self.assertEqual(parse_role_audit_reason(self.remove.await_args.kwargs['reason']),
                         RoleAuditReason(STAFF, 'helper', 'verification_revoke'))
        self.assertEqual(self.members[NEW]['roles'], [str(GAME)])
        self.assertEqual(await self.verify(), v.REVIEW)

    async def test_manage_guild_helper_revokes_as_admin(self):
        self.roles.append(role(800, 'Manage guild', 7, manage_guild=True))
        self.members[STAFF]['roles'].append('800')
        self.members[NEW]['roles'].append(str(VERIFIED))
        self.assertIn('已撤回', await self.revoke())
        self.assertEqual(parse_role_audit_reason(self.remove.await_args.kwargs['reason']),
                         RoleAuditReason(STAFF, 'admin', 'verification_revoke'))

    async def test_unauthorized_helper_and_protected_targets(self):
        self.members[NEW]['roles'].append(str(VERIFIED))
        self.members[STAFF]['roles'] = [str(GAME)]
        self.roles[3]['name'] = 'Helpers'  # A name match cannot authorize a Helper.
        self.assertIn('只限', await self.revoke())
        self.roles[3]['name'] = 'Game'
        self.members[STAFF]['roles'] = [str(HELPER)]
        for protected in (HELPER, HIGH):
            self.members[NEW]['roles'].append(str(protected))
            self.assertIn('唔適用', await self.revoke())
            self.members[NEW]['roles'].remove(str(protected))
        self.guild_data['owner_id'] = str(NEW)
        self.assertIn('唔適用', await self.revoke())
        self.remove.assert_not_awaited()

    async def test_rules_must_be_enabled_and_explicitly_passed(self):
        for features in ([], ['COMMUNITY'], None):
            if features is None:
                del self.guild_data['features']
            else:
                self.guild_data['features'] = features
            self.assertIn('入群守則確認', await self.verify())
        self.guild_data['features'] = ['MEMBER_VERIFICATION_GATE_ENABLED']
        for field, value in (('pending', True), ('pending', None), ('pending', 0), ('flags', 4), ('flags', None)):
            original = self.members[NEW].pop(field)
            if value is not None:
                self.members[NEW][field] = value
            self.assertEqual(await self.verify(), v.RULES)
            self.members[NEW][field] = original
        self.add.assert_not_awaited()

    async def test_wrong_source_webhook_and_hidden_channel_are_private_noops(self):
        i = self.click()
        i.channel_id += 1
        await self.verify(i)
        i = self.click()
        i.guild_id += 1
        await self.verify(i)
        self.get_guild.assert_not_awaited()
        for attr, invalid in [('author', N(id=123)), ('webhook_id', BOT), ('components', []),
                              ('components', [N(children=[N(custom_id=v.VERIFY_BUTTON)])]),
                              ('content', '🎉 歡迎大家！')]:
            with patch.object(self.message, attr, invalid):
                self.assertEqual(await self.verify(), v.WELCOME_ONLY)
        with patch.object(self.old_button, 'disabled', True):
            self.assertEqual(await self.verify(), v.WELCOME_ONLY)
        self.source_data['permission_overwrites'] = [
            dict(id=str(NEW), type=1, deny=str(discord.Permissions(view_channel=True).value), allow='0')]
        self.assertEqual(await self.verify(), v.UNAVAILABLE)
        self.add.assert_not_awaited()

    async def test_privilege_drift_channel_overwrite_managed_role_and_wrong_id(self):
        for field, value in (('permissions', str(discord.Permissions(manage_webhooks=True).value)),
                             ('permissions', str(1 << 60)), ('managed', True), ('name', 'Helpers'),
                             ('position', 11)):
            with patch.dict(self.roles[1], {field: value}):
                self.assertEqual(await self.verify(), v.UNAVAILABLE)
        with patch.object(config, 'VERIFIED_ROLE_ID', GAME):
            self.assertEqual(await self.verify(), v.UNAVAILABLE)
        unsafe = deepcopy(self.source_data)
        unsafe.update(id='7', type=20, permission_overwrites=[dict(id=str(VERIFIED), type=0, deny='0',
                      allow=str(discord.Permissions(manage_messages=True).value))])
        self.channel_list.side_effect = lambda *_: [self.source_data, unsafe]
        self.assertEqual(await self.verify(), v.UNAVAILABLE)
        unsafe['permission_overwrites'][0]['allow'] = str(1 << 60)
        self.assertEqual(await self.verify(), v.UNAVAILABLE)
        self.add.assert_not_awaited()

    async def test_unrecognized_channel_type_does_not_block_safe_role(self):
        directory = dict(id='10111', type=20, permission_overwrites=[])
        self.channel_list.side_effect = lambda *_: [self.source_data, directory]
        self.assertIn('已完成', await self.verify())
        self.add.assert_awaited_once()

    async def test_missing_clicker_join_time_blocks_grant_until_member_data_is_complete(self):
        joined_at = self.members[NEW].pop('joined_at')
        self.assertEqual(await self.verify(), v.UNAVAILABLE)
        self.add.assert_not_awaited()
        self.members[NEW]['joined_at'] = joined_at
        self.assertIn('已完成', await self.verify())

    async def test_bot_hierarchy_unknown_member_roles_and_timeout(self):
        with patch.dict(self.roles[-1], permissions='0'):
            self.assertEqual(await self.verify(), v.UNAVAILABLE)
        for rid in (BOT_ROLE, 988):
            with patch.dict(self.members[NEW], roles=[str(rid)]):
                self.assertEqual(await self.verify(), v.UNAVAILABLE)
        until = datetime.now(timezone.utc) + timedelta(days=1)
        with patch.dict(self.members[NEW], communication_disabled_until=until.isoformat()):
            self.assertEqual(await self.verify(), v.UNAVAILABLE)
        self.add.assert_not_awaited()

    async def test_ambiguous_grant_and_store_failure_fail_closed(self):
        with patch.object(v, 'remember', side_effect=sqlite3.OperationalError('locked')):
            self.assertEqual(await self.verify(), v.UNAVAILABLE)
        self.add.assert_not_awaited()
        self.add.side_effect = OSError('response lost')
        self.assertEqual(await self.verify(), v.UNAVAILABLE)
        self.assertEqual(await self.verify(), v.REVIEW)
        self.add.assert_awaited_once()

    async def test_remember_observed_manual_role_change(self):
        guild = await self.get_guild(GUILD)
        before = await guild.fetch_member(NEW)
        self.members[NEW]['roles'].append(str(VERIFIED))
        after = await guild.fetch_member(NEW)
        await self.cog.on_member_update(before, after)
        self.members[NEW]['roles'].remove(str(VERIFIED))
        self.assertEqual(await self.verify(), v.REVIEW)
        self.add.assert_not_awaited()

    async def test_audit_event_remembers_removal_without_cached_member(self):
        event = N(guild=N(id=GUILD), action=discord.AuditLogAction.member_role_update,
                  before=N(roles=[N(id=VERIFIED)]), after=N(), target=N(id=NEW))
        await self.cog.on_audit_log_entry_create(event)
        self.assertEqual(await self.verify(), v.REVIEW)
        self.add.assert_not_awaited()
