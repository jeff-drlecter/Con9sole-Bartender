"""Offline real-entry regressions; no Discord send, account lookup or real IDs."""
import asyncio
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from features import game_ids as db
from features.game_id_ui import Exchange, ManageButton, Ticket, presence_changed
from quick_bar_fakes import interaction, member


class StoreTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, 'STATS_DB', Path(folder) / 'fixture.sqlite3'))
        for uid in (10, 11, 12):
            db.save(1, uid, 'ea', f'Synthetic_{uid}')
            db.save(1, uid, 'psn', f'Synthetic_{uid}')

    def call(self, actor=10, partner=11, provider='ea', **kwargs):
        return db.exchange(1, 'session', actor, partner, provider, **kwargs)

    def agree(self, actor=10, **kwargs):
        state = self.call(actor, 11 if actor == 10 else 10, **kwargs)
        return self.call(actor, 11 if actor == 10 else 10, consent=True, expected=state['revisions'], **kwargs)

    def test_visibility_is_per_revision_per_join_and_not_teammate_consent(self):
        self.agree(10)
        self.agree(11)
        self.assertFalse(db.visible_ids(1, 10, 'join'))
        revision = db.own(1, 10)['ea'][1]
        self.assertTrue(db.set_visibility(1, 10, 'join', 'ea', revision, None, True))
        self.assertEqual(db.visible_ids(1, 10, 'join'), [('EA ID', 'Synthetic_10', None)])
        for key in [(2, 10, 'join'), (1, 11, 'join'), (1, 10, 'new'), (1, 10, None)]:
            self.assertEqual(db.visible_ids(*key), [])
        self.assertEqual(self.call()['state'], 'shared')
        db.save(1, 10, 'ea', 'Synthetic_10')
        self.assertFalse(db.set_visibility(1, 10, 'join', 'ea', revision, None, True))
        self.assertFalse(db.visible_ids(1, 10, 'join'))

    def test_visibility_primary_promotion_and_delete_reset_only_one_platform(self):
        db.save(1, 10, 'steam', '7', checked=True)
        for key in ['psn', 'steam']:
            self.assertTrue(db.set_visibility(1, 10, 'join', key, db.own(1, 10)[key][1], None, True))
        db.confirm_steam(1, 10, '99', db.steam_version(1, 10), 'add')
        self.assertEqual([value for _, value, _ in db.visible_ids(1, 10, 'join')], ['Synthetic_10', '7'])
        token = db.alternates(1, 10)[0][0]
        self.assertTrue(db.manage_alternate(1, 10, token, True, db.own(1, 10)['steam'][1]))
        self.assertEqual(db.visible_ids(1, 10, 'join'), [('PSN Online ID', 'Synthetic_10', None)])
        db.save(1, 10, 'psn', '')
        db.save(1, 10, 'psn', 'Synthetic_10')
        self.assertFalse(db.visible_ids(1, 10, 'join'))

    def test_private_steam_confirmation_can_promote_but_add_still_deduplicates(self):
        db.save(1, 10, 'steam', '7')
        version = db.steam_version(1, 10)
        self.assertEqual(db.confirm_steam(1, 10, '99', version, 'add'), 'added')
        version = db.steam_version(1, 10)
        self.assertEqual(db.confirm_steam(1, 10, '99', version, 'add'), 'same')
        self.assertEqual(db.own(1, 10)['steam'][0], '7')
        self.assertEqual(db.confirm_steam(1, 10, '99', version, 'replace'), 'saved')
        code, revision = db.own(1, 10)['steam']
        self.assertEqual(code, '99')
        self.assertTrue(db.own_steam_link(1, 10, revision))
        self.assertEqual(db.alternates(1, 10), [])
        self.assertEqual(db.confirm_steam(1, 10, '99', version, 'replace'), 'stale')

    def test_private_text_fields_validate_and_do_not_enable_public_collection(self):
        from features import game_tag
        for key, value in [('xbox', 'Test Pilot#4212'), ('hunter', 'AzB028rH'), ('wwm', '0012345678'),
                           ('delta', '00123456'), ('tfd', '玩家#3214'), ('nba', 'Test Player'),
                           ('rockstar', 'Synthetic_user')]:
            with self.subTest(provider=key):
                db.save(1, 10, key, value)
                self.assertEqual(db.own(1, 10)[key][0], value)
                self.assertIsNone(game_tag.parse(f'{key}:{value}'))
                for invalid in ['<@1234>', 'https://invalid.example', 'a@b.c', 'name\nsecond', 'a\u202eb']:
                    with self.assertRaises(ValueError):
                        db.validate(key, invalid)
                db.save(1, 10, key, '')
                self.assertNotIn(key, db.own(1, 10))
        for key, value in [('wwm', 'abc'), ('delta', '-123'), ('hunter', '#ABC'), ('hd2', '1234-5678')]:
            with self.assertRaises(ValueError):
                db.save(1, 10, key, value)

    def test_validation_distinguishes_providers_and_preserves_full_riot(self):
        for provider, value in [('psn', 'Player_One'), ('ea', 'Player-One'), ('steam', '0012345678'), ('riot', '玩家 Name#TW')]:
            db.save(1, 10, provider, value)
            self.assertEqual(db.own(1, 10)[provider][0], value)
        for provider, value in [('psn', '@everyone'), ('ea', 'bad id'), ('steam', 'https://steam.com/a'), ('riot', 'Name'), ('riot', 'Name#')]:
            with self.assertRaises(ValueError):
                db.save(1, 10, provider, value)
        self.assertEqual(db.own(2, 10), {})
        self.assertEqual(db.validate('riot', 'Legacy#JP'), 'Legacy#JP')
        self.assertEqual(db.validate('ea', 'Legacy.Name'), 'Legacy.Name')
        for value in ('a#x#y', 'a#', '#TW', 'name#T W', 'a\u202e#TW', 'a#@everyone'):
            with self.assertRaises(ValueError): db.validate('riot', value)

    def test_reciprocal_only_scoped_to_pair_provider_session_and_guild(self):
        self.assertNotIn('partner', self.call())
        first = self.agree()
        self.assertEqual(first['state'], 'waiting')
        self.assertNotIn('partner', first)
        self.assertNotIn('partner', self.call(11, 10))
        self.assertEqual(self.agree(11)['partner'], 'Synthetic_10')
        self.assertEqual(self.call()['partner'], 'Synthetic_11')
        for args in [(1, 'other', 10, 11, 'ea'), (1, 'session', 10, 12, 'ea'),
                     (1, 'session', 10, 11, 'psn'), (2, 'session', 10, 11, 'ea')]:
            self.assertNotIn('partner', db.exchange(*args))
        with self.assertRaises(ValueError): self.call(10, 10)

    def test_legacy_padded_code_and_steam64_can_gain_link_without_rewriting(self):
        for uid, stored in [(10, '000000000000001'), (11, '76561197960265729')]:
            with db.connect_sqlite(db.STATS_DB) as conn:
                conn.execute("INSERT INTO member_game_ids VALUES (1, ?, 'steam', ?, ?)", (uid, stored, str(uid)))
            with patch.object(db, 'time', N(time=lambda: 10)):
                self.assertTrue(db.queue_post(uid, 1, 2, uid, 10, False))
            with patch.object(db, 'time', N(time=lambda: 320)):
                self.assertEqual(db.finish_post(uid, 1, 2, uid, ('steam', '1'), checked=True), 'same')
            self.assertEqual(db.own(1, uid)['steam'], ('1', str(uid)))
            self.assertTrue(db.own_steam_link(1, uid, str(uid)).endswith('/76561197960265729'))

    def test_only_shared_verified_steam_partner_gets_link_and_delete_erases_proof(self):
        db.save(1, 10, 'steam', '123')
        db.save(1, 11, 'steam', '76561197960265729', checked=True)
        rev = db.own(1, 11)['steam'][1]
        self.assertIsNone(db.own_steam_link(1, 10, rev))
        self.assertNotIn('partner_link', self.agree(provider='steam'))
        self.assertNotIn('partner_link', self.agree(11, provider='steam'))
        result = self.call(provider='steam')
        self.assertEqual((result['partner'], result['partner_link']), ('1','https://steamcommunity.com/profiles/76561197960265729'))
        db.save(1, 11, 'steam', '')
        self.assertIsNone(db.own_steam_link(1, 11, rev))
        db.save(1, 11, 'steam', '1')
        self.assertNotIn('partner_link', self.call(provider='steam'))
        self.assertIsNone(db.own_steam_link(1, 11, db.own(1, 11)['steam'][1]))

    def test_edit_delete_same_value_save_and_withdraw_revoke_both(self):
        for mutate in [lambda: db.save(1, 10, 'ea', 'Synthetic_10'),
                       lambda: db.save(1, 11, 'ea', 'Changed_11'),
                       lambda: db.revoke(1, 10), lambda: self.call(withdraw=True)]:
            self.agree(); self.agree(11)
            mutate()
            self.assertNotIn('partner', self.call())
        self.agree(); self.agree(11)
        old = self.call()['revisions']
        db.save(1, 11, 'ea', '')
        self.assertEqual(self.call()['state'], 'missing')
        db.save(1, 11, 'ea', 'Changed_11')
        self.assertEqual(self.call(consent=True, expected=old)['state'], 'changed')
        self.assertNotIn('partner', self.call())

    def test_expiry_and_concurrent_duplicate_confirm_do_not_extend_consent(self):
        stamp = time.time()
        first = self.call(now=stamp)
        def click(_):
            return self.call(consent=True, expected=first['revisions'], now=stamp)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertTrue(all(r['state'] == 'waiting' for r in pool.map(click, range(8))))
        self.agree(11, now=stamp+800)
        self.assertEqual(self.call(now=stamp+899)['state'], 'shared')
        self.assertEqual(self.call(now=stamp+900)['state'], 'ready')


class UITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, 'STATS_DB', Path(folder)/'fixture.sqlite3'))
        self.enterContext(patch('config.GUILD_ID', 1))
        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id, self.guild.unavailable = 1, False
        self.guild._roles = {}
        self.guild.fetch_roles = AsyncMock(return_value=[])
        self.voice = MagicMock(spec=discord.VoiceChannel)
        self.voice.id, self.voice.guild = 20, self.guild
        self.voice.category = None
        self.voice.category_id = None
        self.dest = MagicMock(spec=discord.TextChannel)
        self.dest.id, self.dest.guild = 100, self.guild
        self.users = {uid: member(uid, guild=self.guild) for uid in (10, 11, 12)}
        for uid, user in self.users.items():
            user.voice = N(channel=self.voice)
            user.display_name = f'Player {uid}'
            db.save(1, uid, 'ea', f'Synthetic_{uid}')
        self.voice.members = list(self.users.values())
        self.guild.get_member.side_effect = self.users.get
        self.guild.get_channel_or_thread.side_effect = lambda cid: {20:self.voice,100:self.dest}.get(cid)
        self.guild.fetch_member = AsyncMock(side_effect=self.users.get)
        self.guild.fetch_channel = AsyncMock(side_effect=lambda cid: {20:self.voice,100:self.dest}[cid])
        permissions = discord.Permissions(view_channel=True, read_message_history=True, connect=True)
        self.voice.permissions_for.return_value = permissions
        self.dest.permissions_for.return_value = permissions
        self.message = N(id=500, author=N(id=99), components=[N(children=[N(custom_id='squad-game-ids:session')])])
        self.dest.fetch_message = AsyncMock(return_value=self.message)
        self.session = dict(id='session', destination=100, message=500, profile='fc')
        self.bot = MagicMock()
        self.bot.user.id = 99
        self.bot.is_ready.return_value = True
        self.bot.get_channel.return_value = self.voice
        self.cog = N(bot=self.bot, state={'sessions': {'20': self.session}}, lock=asyncio.Lock())

    def click(self, uid=10):
        i = interaction(self.users[uid], guild=self.guild, channel=self.dest)
        i.client = self.bot
        i.message = self.message
        return i

    async def open(self, uid=10):
        from cogs.squad_cards import CardView
        view = CardView(self.cog, '20', self.session)
        self.addCleanup(view.stop)
        i = self.click(uid)
        await next(b for b in view.children if b.custom_id == 'squad-game-ids:session').callback(i)
        self.assertTrue(i.response.defer.call_args.kwargs['ephemeral'])
        return i, i.edit_original_response.call_args.kwargs.get('view')

    def assert_private(self, i):
        i.channel.send.assert_not_called()
        i.followup.send.assert_not_called()
        self.assertEqual(i.edit_original_response.call_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        for user in self.users.values():
            user.send.assert_not_called()

    async def select(self, view, row, value, uid=10):
        select = next(c for c in view.children if isinstance(c, discord.ui.Select) and c.row == row)
        select._values = [value]
        click = self.click(uid)
        await select.callback(click)
        return click

    async def action(self, view, label, uid=10):
        click = self.click(uid)
        await next(b for b in view.children if getattr(b, 'label', None) == label).callback(click)
        return click

    async def visibility_menu(self):
        from datetime import datetime, timezone
        from features.game_id_ui import open_ids
        self.users[10].joined_at = datetime(2021, 1, 1, tzinfo=timezone.utc)
        i = self.click()
        await open_ids(i)
        view = i.edit_original_response.await_args.kwargs['view']
        self.addCleanup(view.stop)
        self.assert_private(i)
        return view

    def private_click(self, uid=10):
        i = self.click(uid)
        i.type = discord.InteractionType.component
        i.message = N(id=500, flags=discord.MessageFlags(ephemeral=True))
        return i

    async def visibility_prompt(self, view):
        picker = next(c for c in view.children if c.row == 2)
        picker._values = ['ea']
        i = self.private_click()
        await picker.callback(i)
        self.assert_private(i)
        payload = i.edit_original_response.await_args.kwargs
        self.assertIn('Synthetic_10', payload['content'])
        self.addCleanup(payload['view'].stop)
        return payload['view'].children[0]

    async def test_private_visibility_confirm_revoke_and_stale_replay(self):
        manage = await self.visibility_menu()
        joined = db.membership_key(self.users[10])
        publish = await self.visibility_prompt(manage)
        self.assertEqual(publish.label, '確認公開')
        self.assertFalse(db.visible_ids(1, 10, joined))
        i = self.private_click()
        await publish.callback(i)
        self.assert_private(i)
        self.assertIn('公開 · EA ID', i.edit_original_response.await_args.kwargs['content'])
        self.assertTrue(db.visible_ids(1, 10, joined))
        hide = await self.visibility_prompt(manage)
        self.assertEqual(hide.label, '確認收起')
        await hide.callback(self.private_click())
        await publish.callback(self.private_click())
        self.assertFalse(db.visible_ids(1, 10, joined))

    async def test_visibility_cancel_closes_confirmation_even_during_overlapping_clicks(self):
        manage = await self.visibility_menu()
        publish = await self.visibility_prompt(manage)
        controls = publish.view
        cancel = controls.children[1]
        first = self.private_click()
        repeated = self.private_click()
        await asyncio.gather(cancel.callback(first), publish.callback(repeated))
        self.assertTrue(controls.is_finished())
        self.assertIn('已取消', first.edit_original_response.await_args.kwargs['content'])
        self.assertTrue(repeated.response.send_message.await_args.kwargs['ephemeral'])
        await publish.callback(self.private_click())
        self.assertFalse(db.visible_ids(1, 10, db.membership_key(self.users[10])))

    async def test_visibility_requires_owner_private_source_access_and_current_account(self):
        manage = await self.visibility_menu()
        publish = await self.visibility_prompt(manage)
        wrong = self.private_click()
        wrong.message.id = 999
        for click in [self.private_click(11), self.click(), wrong]:
            await publish.callback(click)
            self.assertTrue(click.response.send_message.await_args.kwargs['ephemeral'])
            click.edit_original_response.assert_not_awaited()
        with patch.object(self.guild, 'fetch_roles', side_effect=OSError):
            await publish.callback(self.private_click())
        self.assertEqual(db.visibility(1, 10, db.membership_key(self.users[10])), {})
        publish = await self.visibility_prompt(manage)
        db.save(1, 10, 'ea', 'NewName')
        await publish.callback(self.private_click())
        self.assertFalse(db.visible_ids(1, 10, db.membership_key(self.users[10])))

    async def test_recruitment_entry_reciprocal_private_exchange_and_first_party_reopen(self):
        i, first = await self.open()
        self.assertIsInstance(first, Exchange)
        self.addCleanup(first.stop)
        self.assertEqual(first.provider, 'ea')
        await self.select(first, 0, '11')
        i = await self.action(first, '同意與這位隊友互加')
        self.assertNotIn('Synthetic_11', i.edit_original_response.call_args.kwargs['content'])
        _, second = await self.open(11)
        self.addCleanup(second.stop)
        await self.select(second, 0, '10', 11)
        i = await self.action(second, '同意與這位隊友互加', 11)
        self.assertIn('隊友 ID：Synthetic', i.edit_original_response.call_args.kwargs['content'])
        self.assert_private(i)
        _, reopened = await self.open()
        self.addCleanup(reopened.stop)
        i = await self.select(reopened, 0, '11')
        self.assertIn('Synthetic\\_11', i.edit_original_response.call_args.kwargs['content'])
        self.assert_private(i)
        i = await self.action(reopened, '撤回本次同意')
        self.assertNotIn('Synthetic\\_11', i.edit_original_response.call_args.kwargs['content'])

    async def test_pending_steam_save_cannot_restore_deleted_or_replace_newer_entry(self):
        from features.game_id_ui import open_ids

        async def form(value):
            i = self.click()
            await open_ids(i)
            manage = i.edit_original_response.call_args.kwargs['view']
            self.addCleanup(manage.stop)
            picker = manage.children[0]
            picker._values = ['steam']
            choose = self.click()
            await picker.callback(choose)
            modal = choose.response.send_modal.call_args.args[0]
            modal.value._value = value
            return modal

        for original, newer in [('', ''), ('42', ''), ('42', '77')]:
            db.save(1, 10, 'steam', original)
            pending = await form('https://steamcommunity.com/id/Synthetic/')
            newest = await form(newer)
            async def during_lookup(provider, value):
                if value == '77':
                    return None
                await newest.on_submit(self.click())
                self.assertEqual(db.own(1, 10).get('steam', ('',))[0], newer)
                return 'https://steamcommunity.com/profiles/76561197960265729'

            older = self.click()
            with patch('features.game_tag.profile_link', side_effect=during_lookup):
                await pending.on_submit(older)
            self.assertEqual(db.own(1, 10).get('steam', ('',))[0], newer)
            self.assertIn('未儲存', older.edit_original_response.call_args.kwargs['content'])
            self.assert_private(older)

    async def test_own_member_card_manage_save_delete_and_other_view_has_no_button(self):
        from features.drink_views import MemberCardView
        own = MemberCardView(owner_id=10)
        other = MemberCardView()
        self.addCleanup(own.stop); self.addCleanup(other.stop)
        self.assertFalse(any(isinstance(b, ManageButton) for b in other.children))
        entry = next(b for b in own.children if isinstance(b, ManageButton))
        denied = self.click(11)
        await entry.callback(denied)
        self.assertTrue(denied.response.send_message.call_args.kwargs['ephemeral'])
        i = self.click()
        await entry.callback(i)
        manage = i.edit_original_response.call_args.kwargs['view']
        self.addCleanup(manage.stop)
        self.assertIn('Synthetic\\_10', i.edit_original_response.call_args.kwargs['content'])
        self.assertNotIn('Synthetic\\_11', i.edit_original_response.call_args.kwargs['content'])
        lookup = self.enterContext(patch('features.game_tag.profile_link', return_value='https://steamcommunity.com/profiles/76561198083722517'))
        for value in ('DoNotLookUpThisLogin', '123456789', ''):
            picker = manage.children[0]; picker._values = ['steam']
            choose = self.click()
            await picker.callback(choose)
            modal = choose.response.send_modal.call_args.args[0]
            modal.value._value = 'https://steamcommunity.com/id/TestUser/' if value.isdigit() else value
            save = self.click()
            await modal.on_submit(save)
            if value.isalpha():
                lookup.assert_not_awaited()
                self.assertNotIn('steam', db.own(1, 10))
                continue
            self.assertEqual(db.own(1, 10).get('steam', ('',))[0], value)
            self.assert_private(save)
            self.assertEqual('steamcommunity.com/profiles/' in save.edit_original_response.call_args.kwargs['content'], bool(value))
        lookup.assert_awaited_once_with('steam', 'id/TestUser')
        self.assertNotIn('steam', db.own(1, 11))

    async def test_each_current_authority_failure_denies_before_reading_handles(self):
        mutations = [lambda i: setattr(i, 'guild_id', 2),
                     lambda i: setattr(i, 'channel_id', 101),
                     lambda i: setattr(i, 'user', self.users[12]),
                     lambda i: self.session.update(ended=1),
                     lambda i: self.session.update(message=999),
                     lambda i: setattr(self.message.author, 'id', 88),
                     lambda i: setattr(self.message, 'components', []),
                     lambda i: setattr(self.users[11], 'voice', None),
                     lambda i: setattr(self.users[11], 'bot', True),
                     lambda i: setattr(self.voice.permissions_for.return_value, 'connect', False),
                     lambda i: setattr(self.dest.permissions_for.return_value, 'read_message_history', False),
                     lambda i: setattr(self.bot.is_ready, 'return_value', False),
                     lambda i: setattr(self.guild, 'unavailable', True)]
        for mutate in mutations:
            with self.subTest(mutation=mutate.__code__.co_firstlineno):
                # Reset the isolated synthetic gateway/permission state each case.
                self.session.pop('ended', None); self.session['message'] = 500
                self.message.author.id = 99
                self.message.components = [N(children=[N(custom_id='squad-game-ids:session')])]
                self.users[11].voice=N(channel=self.voice); self.users[11].bot=False
                self.voice.permissions_for.return_value.connect=True
                self.dest.permissions_for.return_value.read_message_history=True
                self.bot.is_ready.return_value=True; self.guild.unavailable=False
                _, view = await self.open()
                self.addCleanup(view.stop)
                view.partner = 11
                i = self.click()
                mutate(i)
                with patch.object(db, 'exchange', wraps=db.exchange) as read:
                    await view.render(i)
                read.assert_not_called()
                self.assertIsNone(i.response.send_message.call_args.kwargs['view'])
                self.assertTrue(i.response.send_message.call_args.kwargs['ephemeral'])

    async def test_edit_between_preview_and_confirm_leaves_reconsent_required(self):
        _, view = await self.open()
        self.addCleanup(view.stop)
        await self.select(view, 0, '11')
        db.save(1, 11, 'ea', 'Changed_11')
        i = await self.action(view, '同意與這位隊友互加')
        self.assertIn('ID 已更改', i.edit_original_response.call_args.kwargs['content'])
        self.assertNotIn('Changed', i.edit_original_response.call_args.kwargs['content'])

    async def test_leave_rejoin_new_session_restart_disconnect_and_expiry_invalidate(self):
        _, view = await self.open()
        self.addCleanup(view.stop)
        await self.select(view, 0, '11')
        await self.action(view, '同意與這位隊友互加')
        presence_changed(self.cog, 1, 11)
        i = await self.action(view, '重新查看')
        self.assertIsNone(i.edit_original_response.call_args.kwargs['view'])
        _, reopened = await self.open()
        self.addCleanup(reopened.stop)
        await self.select(reopened, 0, '11')
        self.assertEqual(db.exchange(1, reopened.ticket.scope(11), 10, 11, 'ea')['state'], 'ready')
        for change in ('session', 'boot', 'expiry'):
            _, v = await self.open()
            self.addCleanup(v.stop)
            if change == 'session':
                self.cog.state['sessions']['20'] = dict(self.session)
            elif change == 'boot':
                self.cog._game_id_boot = 'new-runtime'
            else:
                v.expires = 0
            click = self.click(); await v.render(click)
            self.assertIsNone(click.response.send_message.call_args.kwargs['view'])
            self.cog.state['sessions']['20'] = self.session

    async def test_id_edit_during_authorization_does_not_render_stale_shared_value(self):
        _, first = await self.open(); self.addCleanup(first.stop)
        await self.select(first, 0, '11')
        await self.action(first, '同意與這位隊友互加')
        _, second = await self.open(11); self.addCleanup(second.stop)
        await self.select(second, 0, '10', 11)
        await self.action(second, '同意與這位隊友互加', 11)
        from features.game_id_ui import run_stats
        calls = 0
        async def race(function, *args, **kwargs):
            nonlocal calls
            result = await run_stats(function, *args, **kwargs)
            if function is db.exchange:
                calls += 1
                if calls == 1:
                    db.save(1, 11, 'ea', '')
            return result
        with patch('features.game_id_ui.run_stats', side_effect=race):
            i = await self.action(first, '重新查看')
        self.assertNotIn('Synthetic', i.edit_original_response.call_args.kwargs['content'])
        self.assertIn('尚未準備好', i.edit_original_response.call_args.kwargs['content'])

    async def test_blank_modal_responds_without_rest_and_submit_reauthorizes_after_defer(self):
        from features.game_id_ui import Manage
        from core.private_source import Source
        view = Manage(Source(10, 1, 100)); self.addCleanup(view.stop)
        picker = view.children[0]; picker._values = ['ea']
        i = self.click()
        with patch.object(db, 'own', side_effect=AssertionError('no ID prefill')):
            await picker.callback(i)
        modal = i.response.send_modal.call_args.args[0]
        self.assertIsNone(modal.value.default)
        for fetch in (self.guild.fetch_roles, self.guild.fetch_member, self.guild.fetch_channel, self.dest.fetch_message):
            fetch.assert_not_awaited()
        modal.value._value = 'Attempted'
        submitted = self.click()
        async def denied_roles():
            self.assertTrue(submitted.response.is_done())
            raise OSError('unavailable')
        with patch.object(self.guild, 'fetch_roles', side_effect=denied_roles):
            await modal.on_submit(submitted)
        self.assertEqual(db.own(1, 10)['ea'][0], 'Synthetic_10')
        self.assertIsNone(submitted.edit_original_response.call_args.kwargs['view'])
        for mutation in ('owner', 'channel', 'guild', 'expiry'):
            click = self.click()
            if mutation == 'owner': click.user = self.users[11]
            elif mutation == 'channel': click.channel_id = 101
            elif mutation == 'guild': click.guild = N(id=2)
            else: view.expires = 0
            await picker.callback(click)
            click.response.send_modal.assert_not_awaited()

    async def test_pair_selection_confirm_refresh_use_exactly_one_six_fetch_snapshot(self):
        _, view = await self.open(); self.addCleanup(view.stop)
        fetches = (self.guild.fetch_roles, self.guild.fetch_member,
                   self.guild.fetch_channel, self.dest.fetch_message)
        for action in ('select', 'confirm', 'refresh'):
            for fetch in fetches: fetch.reset_mock()
            if action == 'select': i = await self.select(view, 0, '11')
            else: i = await self.action(view, '同意與這位隊友互加' if action == 'confirm' else '重新查看')
            self.assertIsNotNone(i.edit_original_response.call_args.kwargs['view'])
            self.assertEqual([fetch.await_count for fetch in fetches], [1, 2, 2, 1])
            self.assertEqual({c.args[0] for c in self.guild.fetch_member.await_args_list}, {10, 11})
            self.assert_private(i)

    async def test_permission_snapshot_is_fresh_per_click_and_never_overwrites_gateway(self):
        _, view = await self.open(); self.addCleanup(view.stop)
        await self.select(view, 0, '11')
        old_roles = self.guild._roles
        fresh_voice = MagicMock(spec=discord.VoiceChannel)
        fresh_voice.id, fresh_voice.guild = 20, self.guild
        fresh_voice.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True, connect=False)
        self.guild.fetch_channel.side_effect = lambda cid: self.dest if cid == 100 else fresh_voice
        i = await self.action(view, '同意與這位隊友互加')
        self.assertIsNone(i.edit_original_response.call_args.kwargs['view'])
        self.assertIs(self.guild._roles, old_roles)
        self.assertIs(fresh_voice.guild, self.guild)
        self.assertEqual(db.exchange(1, view.ticket.scope(11), 10, 11, 'ea')['state'], 'ready')

    async def test_departure_permission_loss_and_source_change_during_snapshot_are_denied(self):
        for change in ('leave', 'permission', 'source'):
            _, view = await self.open(); self.addCleanup(view.stop)
            await self.select(view, 0, '11')
            async def fetch_message(mid):
                if change == 'leave': presence_changed(self.cog, 1, 11)
                elif change == 'permission': self.dest.permissions_for.return_value.view_channel = False
                else: self.session['message'] = 999
                return self.message
            with patch.object(self.dest, 'fetch_message', side_effect=fetch_message), patch.object(db, 'exchange', wraps=db.exchange) as exchange:
                i = await self.action(view, '同意與這位隊友互加')
            exchange.assert_not_called()
            self.assertIsNone(i.edit_original_response.call_args.kwargs['view'])
            self.dest.permissions_for.return_value.view_channel = True
            self.session['message'] = 500

    async def test_real_discord_permissions_use_fetched_roles_without_mutating_cache(self):
        client = discord.Client(intents=discord.Intents.none())
        state = client._connection
        allowed = discord.Permissions(view_channel=True, read_message_history=True, connect=True).value
        guild = discord.Guild(state=state, data={'id':'1','name':'fixture','owner_id':'999',
            'roles':[{'id':'1','name':'@everyone','permissions':'0'},
                     {'id':'77','name':'Member','permissions':str(allowed)}]})
        destination = discord.TextChannel(state=state, guild=guild, data={
            'id':'100','name':'source','type':0,'position':0,'permission_overwrites':[]})
        voice = discord.VoiceChannel(state=state, guild=guild, data={
            'id':'20','name':'voice','type':2,'position':0,'bitrate':64000,'user_limit':0,'permission_overwrites':[]})
        users = {uid: discord.Member(state=state, guild=guild, data={
            'user':{'id':str(uid),'username':'fixture','discriminator':'0','avatar':None},
            'roles':['77'],'joined_at':None,'flags':0}) for uid in (10, 11)}
        guild._members.update(users)
        guild._channels.update({100:destination,20:voice})
        guild._voice_states.update({uid:N(channel=voice) for uid in users})
        self.bot.get_channel.return_value = voice
        i = interaction(users[10], guild=guild, channel=destination)
        i.client, i.message = self.bot, self.message
        ticket = Ticket.create(self.cog, '20', self.session, i)
        self.assertTrue(voice.permissions_for(users[11]).connect)
        revoked = discord.Role(guild=guild, state=state, data={'id':'77','name':'Member','permissions':'0'})
        with patch.object(discord.Guild, 'fetch_roles', AsyncMock(return_value=[guild.default_role, revoked])), \
                patch.object(discord.Guild, 'fetch_member', AsyncMock(side_effect=users.get)), \
                patch.object(discord.Guild, 'fetch_channel', AsyncMock(side_effect=lambda cid:guild.get_channel(cid))), \
                patch.object(discord.TextChannel, 'fetch_message', AsyncMock(return_value=self.message)):
            from core.private_source import SourceUnavailable
            with self.assertRaises(SourceUnavailable):
                await ticket.resolve(i, 11)
        self.assertTrue(voice.permissions_for(users[11]).connect)
        self.assertTrue(destination.permissions_for(users[10]).view_channel)

    async def test_private_thread_requires_fresh_parent_and_each_membership(self):
        parent = self.dest
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.parent_id, thread.guild = 100, 101, self.guild
        parent.id = 101
        thread.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
        thread.fetch_message = AsyncMock(return_value=self.message)
        thread.is_private.return_value = True
        thread.fetch_member = AsyncMock(side_effect=lambda uid: N(id=uid))
        self.dest = thread
        self.guild.fetch_channel.side_effect = lambda cid: {20:self.voice,100:thread,101:parent}[cid]
        _, view = await self.open(); self.addCleanup(view.stop)
        thread.fetch_member.reset_mock()
        i = await self.select(view, 0, '11')
        self.assertIsNotNone(i.edit_original_response.call_args.kwargs['view'])
        self.assertEqual({c.args[0] for c in thread.fetch_member.await_args_list}, {10, 11})
        thread.fetch_member.side_effect = discord.NotFound(N(status=404, reason='gone'), {'message':'gone'})
        i = await self.action(view, '同意與這位隊友互加')
        self.assertIsNone(i.edit_original_response.call_args.kwargs['view'])
        self.assertEqual(db.exchange(1, view.ticket.scope(11), 10, 11, 'ea')['state'], 'ready')

    async def test_gateway_disconnect_listener_invalidates_existing_ticket(self):
        from cogs.squad_cards import SquadCards
        _, view = await self.open(); self.addCleanup(view.stop)
        self.cog.save = MagicMock()
        with patch('cogs.squad_cards.voice_invites.observe_connection'):
            await SquadCards.on_disconnect(self.cog)
        i = self.click(); await view.render(i)
        self.assertIsNone(i.response.send_message.call_args.kwargs['view'])

    async def test_recommendations_follow_actual_category_not_old_session_and_never_consent(self):
        from core.squad_modes import PLAN_MODES
        expected = {
            '聯盟戰棋 TFT': ('riot', 'riot'), 'EA SPORTS FC': ('ea', 'ea'),
            'NBA 2K': (None, 'psn'), 'NBA 2K27': (None, 'psn'), 'GTA': (None, 'psn'),
            'Monster Hunter': ('hunter', 'hunter'), 'Delta Force': ('delta', 'delta'),
            'Helldivers 2': ('hd2', 'hd2'), 'The First Descendant': ('tfd', 'tfd'),
            'Where Winds Meet': ('wwm', 'wwm'), 'Apex Legends': ('ea', 'ea'),
            'Battlefield 6': ('ea', 'ea')}
        self.assertEqual(set(PLAN_MODES), set(expected))
        for category, (default, first) in expected.items():
            with self.subTest(category=category), patch.object(db, 'exchange', wraps=db.exchange) as exchange:
                self.voice.category = N(name='🎮｜' + category)
                i, view = await self.open()
                self.addCleanup(view.stop)
                self.assertEqual(view.provider, default)
                picker = next(item for item in view.children if item.row == 1)
                self.assertEqual(picker.options[0].value, first)
                self.assertLessEqual(len(picker.options), 25)
                self.assertEqual(len(set(o.value for o in picker.options)), len(picker.options))
                self.assertTrue(set(db.PROVIDERS) <= {o.value for o in picker.options})
                self.assertNotIn('Synthetic', i.edit_original_response.call_args.kwargs['content'])
                exchange.assert_not_called()
                self.assert_private(i)
        self.voice.category = None
        self.session.update(profile='other', game='GTA V')
        _, legacy = await self.open()
        self.addCleanup(legacy.stop)
        self.assertEqual(legacy.recommendation.keys[0], 'rockstar')

    async def quick(self, view, label, value, uid=10):
        modal = (await self.action(view, label, uid)).response.send_modal.call_args.args[0]
        self.assertTrue(modal.value.required)
        self.assertIsNone(modal.value.default)
        modal.value._value = value
        click = self.click(uid)
        await modal.on_submit(click)
        self.assertTrue(click.response.defer.call_args.kwargs['ephemeral'])
        self.assert_private(click)
        result = click.edit_original_response.call_args.kwargs
        if result['view']:
            self.addCleanup(result['view'].stop)
        return result

    async def test_distinguish_same_names_and_prepare_before_selecting_partner(self):
        self.voice.category = N(name='魔物獵人')
        for uid, member in self.users.items():
            member.display_name = 'Player'
            member.name = f'user{uid}'
        initial, view = await self.open()
        self.addCleanup(view.stop)
        self.assertIn('未設定 · Hunter ID', initial.edit_original_response.call_args.kwargs['content'])
        picker = next(item for item in view.children if item.row == 0)
        self.assertEqual({o.label for o in picker.options}, {'Player（user11）', 'Player（user12）'})
        result = await self.quick(view, '設定 Hunter ID', 'AxC1234')
        self.assertIn('已設定 · Hunter ID', result['content'])
        self.assertIsNone(result['view'].partner)
        click = await self.select(result['view'], 0, '11')
        self.assertIn('Player（user11）', click.edit_original_response.call_args.kwargs['content'])
        self.assert_private(click)

    async def test_hunter_quick_setup_then_reciprocal_exchange(self):
        self.voice.category = N(name='⚔️｜Monster Hunter')
        db.save(1, 11, 'hunter', 'Secret11')
        _, first = await self.open()
        self.addCleanup(first.stop)
        await self.select(first, 0, '11')
        done = await self.quick(first, '設定 Hunter ID', 'Player10')
        self.assertEqual(db.own(1, 10)['hunter'][0], 'Player10')
        self.assertIn('尚未同意', done['content'])
        self.assertNotIn('Secret11', done['content'])
        self.assertEqual((done['view'].partner, done['view'].provider), (11, 'hunter'))
        self.assertEqual(db.exchange(1, first.ticket.scope(11), 10, 11, 'hunter')['state'], 'ready')
        waiting = await self.action(done['view'], '同意與這位隊友互加')
        self.assertNotIn('Secret11', waiting.edit_original_response.call_args.kwargs['content'])
        _, second = await self.open(11)
        self.addCleanup(second.stop)
        await self.select(second, 0, '10', 11)
        shared = await self.action(second, '同意與這位隊友互加', 11)
        self.assertIn('Player10', shared.edit_original_response.call_args.kwargs['content'])
        self.assert_private(shared)
        await self.action(second, '撤回本次同意', 11)
        refreshed = await self.action(done['view'], '重新查看')
        self.assertNotIn('Secret11', refreshed.edit_original_response.call_args.kwargs['content'])

    async def test_quick_setup_cannot_overwrite_or_follow_changed_target(self):
        self.voice.category = N(name='Delta Force')
        _, view = await self.open()
        self.addCleanup(view.stop)
        await self.select(view, 0, '11')
        for change in ('empty', 'partner', 'provider', 'left', 'another_tab'):
            await self.select(view, 1, 'delta')
            await self.select(view, 0, '11')
            btn = await self.action(view, '設定 Delta Force UID')
            modal = btn.response.send_modal.call_args.args[0]
            modal.value._value = '' if change == 'empty' else '1234'
            if change == 'partner':
                await self.select(view, 0, '12')
            if change == 'provider':
                await self.select(view, 1, 'ea')
            if change == 'left':
                self.users[11].voice = None
            if change == 'another_tab':
                db.save(1, 10, 'delta', '0099')
            i = self.click()
            await modal.on_submit(i)
            self.users[11].voice = N(channel=self.voice)
            self.assertIsNone(i.edit_original_response.call_args.kwargs['view'])
            self.assertEqual(db.own(1, 10).get('delta', ('',))[0], '0099' if change == 'another_tab' else '')

    async def test_steam_name_recovery_quick_setup_never_consents(self):
        db.save(1, 10, 'steam', '7')
        version = db.steam_version(1, 10)
        self.assertEqual(db.confirm_steam(1, 10, '1', version, 'add'), 'added')
        db.save(1, 10, 'steam', '')
        self.assertEqual(len(db.alternates(1, 10)), 1)
        _, view = await self.open()
        self.addCleanup(view.stop)
        await self.select(view, 0, '11')
        await self.select(view, 1, 'steam')
        with patch('features.game_tag.profile_link') as lookup:
            result = await self.quick(view, '設定 Steam 好友代碼', 'Test Player')
            lookup.assert_not_awaited()
            self.assertNotIn('steam', db.own(1, 10))
            paste = self.click()
            await result['view'].paste.callback(paste)
            modal = paste.response.send_modal.call_args.args[0]
            self.addCleanup(modal.stop)
            modal.value._value = 'https://steamcommunity.com/id/Example/'
            lookup.return_value = 'https://steamcommunity.com/profiles/76561197960265729'
            preview = self.click()
            await modal.on_submit(preview)
            self.assert_private(preview)
            self.assertNotIn('steam', db.own(1, 10))
            confirm = preview.edit_original_response.call_args.kwargs['view']
            self.addCleanup(confirm.stop)
            done = self.click()
            await confirm.save.callback(done)
            self.assert_private(done)
            outcome = done.edit_original_response.call_args.kwargs
            self.addCleanup(outcome['view'].stop)
            self.assertEqual(outcome['view'].partner, 11)
            self.assertIn('尚未同意分享', outcome['content'])
            self.assertEqual(db.own(1, 10)['steam'][0], '1')
            with db.connect_sqlite(db.STATS_DB) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM game_id_consents WHERE ac OR bc').fetchone()[0], 0)

    async def test_steam_setup_rechecks_both_players_after_query(self):
        _, view = await self.open()
        self.addCleanup(view.stop)
        await self.select(view, 1, 'steam')
        await self.select(view, 0, '11')
        async def remove_member(*args):
            self.users[11].voice = None
            return 'https://steamcommunity.com/profiles/76561197960265729'
        with patch('features.game_tag.profile_link', side_effect=remove_member):
            result = await self.quick(view, '設定 Steam 好友代碼', 'https://steamcommunity.com/id/Synthetic/')
        self.assertIsNone(result['view'])
        self.assertNotIn('steam', db.own(1, 10))

    async def test_hd2_code_is_in_memory_scoped_to_pair_and_revocable(self):
        self.voice.category = N(name='Helldivers 2')
        views = []
        for actor, other, code in [(10, 11, '1234-5678'), (11, 10, '9876-5432')]:
            _, view = await self.open(actor)
            self.addCleanup(view.stop)
            await self.select(view, 0, str(other), actor)
            result = await self.quick(view, '填寫本局好友碼', code, actor)
            self.assertIn('尚未同意', result['content'])
            self.assertNotIn('hd2', db.own(1, actor))
            views.append(result['view'])
        first, second = views
        await self.action(first, '重新查看')
        self.assertFalse(any('私訊' in (getattr(b, 'label', '') or '') for b in first.children))
        i = await self.action(first, '同意與這位隊友互加')
        self.assertNotIn('9876', i.edit_original_response.call_args.kwargs['content'])
        i = await self.action(second, '同意與這位隊友互加', 11)
        self.assertIn('1234', i.edit_original_response.call_args.kwargs['content'])
        self.assert_private(i)
        i = await self.select(first, 0, '12')
        self.assertNotIn('9876', i.edit_original_response.call_args.kwargs['content'])
        await self.action(second, '撤回本次同意', 11)
        self.assertFalse(self.cog._session_friend_codes)
        i = await self.select(first, 0, '11')
        self.assertNotIn('9876', i.edit_original_response.call_args.kwargs['content'])

    async def test_old_hd2_clear_and_withdraw_buttons_cannot_delete_next_round(self):
        self.voice.category = N(name='Helldivers 2')
        async def fill(uid, partner, code):
            _, view = await self.open(uid)
            self.addCleanup(view.stop)
            await self.select(view, 0, str(partner), uid)
            return (await self.quick(view, '填寫本局好友碼', code, uid))['view']

        old = await fill(10, 11, '11112222')
        other = await fill(11, 10, '33334444')
        _, ready = await self.open()
        self.addCleanup(ready.stop)
        await self.select(ready, 0, '11')
        await self.action(ready, '同意與這位隊友互加')
        await self.action(other, '撤回本次同意', 11)
        current = await fill(11, 10, '55556666')
        for stale in (old, ready):
            denied = await self.action(stale, '撤回本次同意')
            self.assertIn('本次操作未執行', denied.edit_original_response.call_args.kwargs['content'])
            self.assertNotIn('5555', denied.edit_original_response.call_args.kwargs['content'])
            refreshed = await self.action(current, '重新查看', 11)
            self.assertIn('55556666', refreshed.edit_original_response.call_args.kwargs['content'])
        await self.action(current, '撤回本次同意', 11)
        self.assertFalse(self.cog._session_friend_codes)

    async def test_hd2_expires_and_leaving_invalidates_scope(self):
        self.voice.category = N(name='Helldivers 2')
        _, view = await self.open()
        self.addCleanup(view.stop)
        await self.select(view, 0, '11')
        await self.quick(view, '填寫本局好友碼', '12345678')
        pair = self.cog._session_friend_codes[view.ticket.scope(11)]
        pair.deadline = 0
        await self.action(view, '重新查看')
        self.assertFalse(self.cog._session_friend_codes)
        await self.quick(view, '填寫本局好友碼', '12345678')
        presence_changed(self.cog, 1, 11)
        _, later = await self.open()
        self.addCleanup(later.stop)
        i = await self.select(later, 0, '11')
        self.assertNotIn('12345678', i.edit_original_response.call_args.kwargs['content'])

    async def test_provider_suggestions_and_private_riot_exact_value(self):
        for profile, expected in [('tft', 'riot'), ('fc', 'ea'), ('other', None)]:
            self.session['profile'] = profile
            _, view = await self.open(); self.addCleanup(view.stop)
            self.assertEqual(view.provider, expected)
        db.save(1, 10, 'riot', '玩家唔做#TW')
        entry = ManageButton(10)
        i = self.click(); await entry.callback(i)
        self.addCleanup(i.edit_original_response.call_args.kwargs['view'].stop)
        self.assertIn('玩家唔做#TW', i.edit_original_response.call_args.kwargs['content'])
        self.assert_private(i)

    async def test_forged_selected_target_and_cross_owner_modal_are_rejected(self):
        _, view = await self.open()
        self.addCleanup(view.stop)
        i = await self.select(view, 0, '123')
        self.assertIsNone(i.edit_original_response.call_args.kwargs['view'])
        from features.game_id_ui import Manage, EditID
        from core.private_source import Source
        manage = Manage(Source(10, 1, 100)); self.addCleanup(manage.stop)
        modal = EditID(manage, 'ea'); modal.value._value = 'Injected'
        i = self.click(11); await modal.on_submit(i)
        self.assertEqual(db.own(1, 10)['ea'][0], 'Synthetic_10')
        self.assertEqual(db.own(1, 11)['ea'][0], 'Synthetic_11')

    async def test_quick_riot_id_modal_and_missing_id_resume_without_consent(self):
        from cogs.squad_cards import CardView
        self.session['profile'] = 'tft'
        card = CardView(self.cog, '20', self.session)
        self.addCleanup(card.stop)
        self.message.components = [discord.components.ActionRow(row) for row in card.to_components()]
        opened = await self.action(card, '我的 Riot ID')
        modal = opened.response.send_modal.call_args.args[0]
        modal.value._value = 'Player#TW'
        await modal.on_submit(self.click())
        self.assertTrue(db.has_provider(1, 10, 'riot'))
        db.save(1, 10, 'riot', '')
        db.save(1, 11, 'riot', 'Other#TW')
        _, view = await self.open()
        await self.select(view, 0, '11')
        setup = await self.action(view, '設定 Riot ID（Name#tag）')
        modal = setup.response.send_modal.call_args.args[0]
        modal.value._value = 'Player#TW'
        i = self.click()
        await modal.on_submit(i)
        rendered = i.edit_original_response.call_args.kwargs
        resumed = rendered['view']
        self.assertEqual((resumed.partner, resumed.provider), (11, 'riot'))
        self.assertNotIn('Other#TW', rendered['content'])
        self.assertEqual(db.exchange(1, resumed.ticket.scope(11), 10, 11, 'riot')['state'], 'ready')
        self.assert_private(i)

    async def test_game_shortcuts_match_category(self):
        from features.game_id_ui import preferred_providers
        for category, choices in [('EA SPORTS FC', ('ea', 'psn', 'xbox')), ('聯盟戰棋 TFT', ('riot',)),
                                  ('Monster Hunter', ('psn', 'steam')), ('GTA', ('psn', 'steam')),
                                  ('Apex Legends', ('ea',))]:
            self.voice.category = N(name=category)
            self.assertEqual(preferred_providers(self.voice, self.session), choices)

    async def invite(self):
        _, view = await self.open()
        await self.select(view, 0, '11')
        i = await self.action(view, '同意並私訊邀請')
        self.assertNotIn('Synthetic', self.users[11].send.call_args.args[0])
        self.assertNotIn('Synthetic\\_11', i.edit_original_response.call_args.kwargs['content'])
        self.users[12].send.assert_not_called()
        self.dest.send.assert_not_called()
        dm = self.users[11].send.call_args.kwargs
        self.assertEqual(dm['allowed_mentions'].to_dict(), {'parse': []})
        return view, dm['view']

    async def dm_action(self, invitation, uid=11, *, skip=False):
        i = self.click(uid)
        i.guild, i.guild_id = None, None
        i.client.get_guild.return_value = self.guild
        await (invitation.skip if skip else invitation.accept).callback(i)
        self.assertTrue(i.response.defer.call_args.kwargs['ephemeral'])
        return i.edit_original_response.call_args.kwargs['content']

    async def test_invite_dm_target_only_reciprocal_and_no_duplicate(self):
        view, invitation = await self.invite()
        await self.action(view, '同意並私訊邀請')
        self.users[11].send.assert_awaited_once()
        self.assertNotIn('Synthetic', await self.dm_action(invitation, 12))
        self.assertIn('Synthetic\\_10', await self.dm_action(invitation))
        i = await self.action(view, '重新查看')
        self.assertIn('Synthetic\\_11', i.edit_original_response.call_args.kwargs['content'])

    async def test_invite_withdraw_reinvite_old_button_denied(self):
        view, invitation = await self.invite()
        await self.action(view, '撤回本次同意')
        await self.action(view, '同意與這位隊友互加')
        self.assertNotIn('Synthetic', await self.dm_action(invitation))
        self.assertEqual(db.exchange(1, view.ticket.scope(11), 10, 11, 'ea')['state'], 'waiting')

    async def test_invite_leave_rejoin_rejects(self):
        _, invitation = await self.invite()
        presence_changed(self.cog, 1, 11)
        self.assertNotIn('Synthetic', await self.dm_action(invitation))

    async def test_invite_decline_never_shares(self):
        view, invitation = await self.invite()
        self.assertIn('略過', await self.dm_action(invitation, skip=True))
        self.assertNotIn('Synthetic', await self.dm_action(invitation))
        self.assertEqual(db.exchange(1, view.ticket.scope(11), 10, 11, 'ea')['state'], 'waiting')

    async def test_invite_failure_does_not_retry_or_post_publicly(self):
        self.users[11].send.side_effect = TimeoutError()
        view, _ = await self.invite()
        await self.action(view, '同意並私訊邀請')
        self.users[11].send.assert_awaited_once()
        self.dest.send.assert_not_called()

    async def test_invite_cooldown_atomic_cross_game_and_recipient_cap(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: db.reserve_invite(1, 10, 11), range(6)))
        self.assertEqual(sum(results), 1)
        self.assertTrue(db.reserve_invite(1, 12, 11))
        self.assertTrue(db.reserve_invite(1, 13, 11))
        self.assertFalse(db.reserve_invite(1, 14, 11))
        with patch.object(db.time, 'time', return_value=time.time() + db.TTL + 2):
            self.assertTrue(db.reserve_invite(1, 10, 11))

    async def test_missing_partner_gets_setup_link_only_without_grant(self):
        db.save(1, 11, 'ea', '')
        _, view = await self.open()
        await self.select(view, 0, '11')
        await self.action(view, '私訊邀請對方設定 ID')
        invitation = self.users[11].send.call_args
        self.assertNotIn('Synthetic', invitation.args[0])
        self.assertEqual([b.url for b in invitation.kwargs['view'].children],
                         ['https://discord.com/channels/1/100/500'])
        db.save(1, 11, 'ea', 'Other')
        status = db.exchange(1, view.ticket.scope(11), 10, 11, 'ea')
        self.assertEqual(status['state'], 'ready')
        self.assertNotIn('partner', status)
        self.dest.send.assert_not_called()

    async def test_distinguish_same_display_name_before_consent_and_in_invitation(self):
        for uid, member in self.users.items():
            member.display_name = 'Player'
            member.name = f'user{uid}'
        _, view = await self.open()
        picker = next(item for item in view.children if item.row == 0)
        self.assertEqual({o.label for o in picker.options}, {'Player（user11）', 'Player（user12）'})
        click = await self.select(view, 0, '11')
        self.assertIn('Player（user11）', click.edit_original_response.await_args.kwargs['content'])
        await self.action(view, '同意並私訊邀請')
        self.assertIn('Player（user10）', self.users[11].send.await_args.args[0])

    async def test_card_shortcut_rechecks_source_and_never_overwrites(self):
        from cogs.squad_cards import CardView
        self.session['profile'] = 'tft'
        card = CardView(self.cog, '20', self.session)
        self.addCleanup(card.stop)
        self.message.components = [discord.components.ActionRow(row) for row in card.to_components()]

        async def submit():
            opened = await self.action(card, '我的 Riot ID')
            modal = opened.response.send_modal.call_args.args[0]
            modal.value._value = 'Player#TW'
            i = self.click()
            await modal.on_submit(i)
            self.assert_private(i)

        with patch.object(self.message, 'components', []):
            await submit()
            self.assertNotIn('riot', db.own(1, 10))
        db.save(1, 10, 'riot', 'Changed#TW')
        await submit()
        self.assertEqual(db.own(1, 10)['riot'][0], 'Changed#TW')

    async def test_invite_sender_cap_and_direction(self):
        for uid in range(11, 16):
            self.assertTrue(db.reserve_invite(1, 10, uid))
        self.assertFalse(db.reserve_invite(1, 10, 16))
        self.assertTrue(db.reserve_invite(1, 11, 10))

    async def test_invite_stale_selection_and_lost_authority(self):
        _, view = await self.open()
        await self.select(view, 0, '11')
        stale = next(b for b in view.children if getattr(b, 'label', None) == '同意並私訊邀請')
        await self.select(view, 0, '12')
        i = self.click()
        await stale.callback(i)
        self.assert_private(i)
        _, invitation = await self.invite()
        with patch.object(self.message, 'components', []):
            self.assertNotIn('Synthetic', await self.dm_action(invitation))
        db.save(1, 10, 'ea', 'Changed')
        self.assertNotIn('Changed', await self.dm_action(invitation))
        self.assertEqual(db.exchange(1, view.ticket.scope(11), 10, 11, 'ea')['state'], 'ready')
