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
        for value in ('123456789', ''):
            picker = manage.children[0]; picker._values = ['steam']
            choose = self.click()
            await picker.callback(choose)
            modal = choose.response.send_modal.call_args.args[0]
            modal.value._value = value
            save = self.click()
            await modal.on_submit(save)
            self.assertEqual(db.own(1, 10).get('steam', ('',))[0], value)
            self.assert_private(save)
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
        for category, choices in [('EA SPORTS FC', ('ea', 'psn')), ('聯盟戰棋 TFT', ('riot',)),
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
