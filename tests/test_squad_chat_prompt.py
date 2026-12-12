"""Synthetic Gateway -> public buttons -> existing private form/preview, no network."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import config
import discord
from cogs.squad_plans import PlanForm, SquadPlans
from features.plan_delivery_ui import Draft
from features.plan_services import AccessError
from features.squad_chat_prompt import Prompts, configured_game, intent
from features.squad_plans import HK, PlanBook, tonight_end


class Intent(unittest.TestCase):
    def test_questions_only(self):
        for text in ('今晚有冇', '今晚有冇人踢', '今晚有冇位？', '今晚仲有冇位？', '今晚有無人踢？', '今晚有人玩嗎',
                     '今晚有冇人一齊玩？', '現在有人組隊嗎？', '而家有冇人打機', '今晚 有冇 人踢？'):
            with self.subTest(text=text):
                self.assertTrue(intent(text))
        for text in ('今晚有冇更新', '今晚有冇人睇波', '今晚有冇人打完', '今晚唔玩',
                     '噚日有人問今晚有冇', '有人話今晚有人玩嗎', '> 今晚有冇人踢',
                     '「今晚有冇」', '今晚有冇人踢，我唔玩', '今晚有冇\n更新',
                     '今晚有冇人返工', '今晚有冇人踢波', '今晚有冇人玩？唔玩',
                     'https://example.test/今晚有冇', '`今晚有冇`', '<@9> 今晚有冇', '/約局', '',
                     '今晚有冇錢', '差0個', '差1個月', '今晚仲有冇位睇波', '今晚有無人踢完', '欠0人', '欠100人', '欠-1人', '欠2.5人', '欠2人但唔玩', '缺2人睇戲', '昨天欠2人', '佢話欠2人', '今晚有人玩', '今晚有人玩完', '明晚有冇人踢', '今晚有冇人睇直播'):
            with self.subTest(text=text):
                self.assertFalse(intent(text))


    def test_intent_action_mapping(self):
        for text, kind, missing in (('今晚有冇','ask',None), ('今晚有冇位','join',None),
                ('我想加入','join',None), ('今晚我想跟局','join',None), ('欠2人','recruit',2),
                ('今晚尚欠3人！','recruit',3), ('差1個','recruit',1), ('缺 2 人','recruit',2), ('缺99人','recruit',99)):
            with self.subTest(text=text):
                request = intent(text)
                self.assertEqual((request.kind, request.missing), (kind, missing))

class ChatFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        from features.squad_phrase_rules import PhraseRules
        self.rules = PhraseRules(Path(tmp.name) / 'rules.sqlite3')
        load_rules = patch('features.squad_chat_prompt.get_rules', return_value=self.rules)
        load_rules.start()
        self.addCleanup(load_rules.stop)
        self.now = 10000.0
        self.book = PlanBook(Path(tmp.name) / 'plans.json', clock=lambda: self.now)
        self.guild = N(id=config.GUILD_ID, me=N(id=9))
        self.user = N(id=2, roles=[], bot=False)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild = 30, self.guild
        self.channel.category_id, self.channel.category = 50, N(name='EA SPORTS FC')
        self.channel.name = 'fc-吹水組隊💬'
        self.channel.permissions_for.return_value = N(view_channel=True, read_message_history=True, send_messages=True)
        self.guild.get_channel = lambda channel_id: self.channel if channel_id == self.channel.id else None
        self.guild.get_member = lambda uid: self.user if uid == self.user.id else N(id=uid, roles=[], bot=False)
        self.routes = {'50': 30}
        self.cog = N(book=self.book, bot=N(user=N(id=9), get_cog=lambda name:
            N(state={'settings': {'routes': self.routes}}) if name == 'SquadCards' else None),
            chat_prompts=Prompts(clock=lambda: self.now))
        for target in ('cogs.squad_plans.can_read', 'cogs.squad_plans.allowed'):
            p = patch(target, return_value=True)
            p.start()
            self.addCleanup(p.stop)
        p = patch('features.squad_chat_prompt.fresh_source', new=AsyncMock(return_value=(self.user, self.channel)))
        self.fresh = p.start()
        self.addCleanup(p.stop)
        p = patch('features.plan_services.source', new=AsyncMock())
        self.source = p.start()
        self.addCleanup(p.stop)

    def message(self, **changes):
        fields = dict(id=100, guild=self.guild, author=self.user, channel=self.channel,
            type=discord.MessageType.default, created_at=datetime.fromtimestamp(self.now, timezone.utc),
            content='今晚有冇人踢', reference=None, edited_at=None, mentions=[], role_mentions=[],
            mention_everyone=False, webhook_id=None, reply=AsyncMock())
        fields.update(changes)
        return N(**fields)

    def interaction(self, **changes):
        fields = dict(user=self.user, guild=self.guild, guild_id=self.guild.id,
            channel=self.channel, channel_id=30, response=N(send_message=AsyncMock(), send_modal=AsyncMock(),
            defer=AsyncMock(), is_done=lambda: False), edit_original_response=AsyncMock())
        fields.update(changes)
        return N(**fields)

    async def prompt(self):
        m = self.message()
        await SquadPlans.on_message(self.cog, m)
        m.reply.assert_awaited_once()
        return m, m.reply.await_args.kwargs['view']

    def plan(self, *, game='EA SPORTS FC', channel=30, status='open', capacity=3, start=None, owner=None):
        p = self.book.create(guild=self.guild.id, channel=channel, owner=owner or 20+len(self.book.all()), game=game,
            mode='PS5 / Clubs', start=start or self.now+100, party=1, capacity=capacity)
        self.book.publish(p['id'], 900+len(self.book.all()))
        self.book.state['plans'][p['id']]['status'] = status
        return p['id']

    async def test_listener_to_form_to_private_preview_no_public_plan(self):
        m, view = await self.prompt()
        sent = m.reply.await_args.kwargs
        self.assertTrue(sent['silent'])
        self.assertFalse(sent['mention_author'])
        self.assertEqual(sent['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIn('想約一局找隊友嗎？', m.reply.await_args.args[0])
        self.assertEqual([b.label for b in view.children], ['是，幫我約一局', '查看今晚約局', '先揪人，時間再夾'])
        click = self.interaction()
        with patch('cogs.squad_plans.open_creation', side_effect=AssertionError('must open form directly')):
            await view.draft.callback(click)
        modal = click.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, PlanForm)
        self.assertEqual(modal.game.default, 'EA SPORTS FC')
        self.assertFalse(modal.confirmed)
        self.assertIsNone(modal.start.default)  # No invented start time from "tonight".
        when = '2130'
        class FixedDate(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026,12,14,20,0,tzinfo=HK)
        modal.start._value, modal.mode._value = when, 'PS5 / Clubs'
        modal.game._value, modal.party._value, modal.missing._value = 'EA SPORTS FC', '1', '2'
        submit = self.interaction()
        with patch('features.plan_services.fresh_source', new=AsyncMock(return_value=(self.user,self.channel))), \
             patch('features.squad_plans.datetime', FixedDate):
            await modal.on_submit(submit)
        submit.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = submit.edit_original_response.await_args.kwargs
        self.assertIsInstance(result['view'], Draft)
        self.assertEqual(result['view'].data['mode'], 'PS5 / Clubs')
        self.assertEqual(result['view'].data['start'], int(datetime(2026,12,14,21,30,tzinfo=HK).timestamp()))
        self.assertIn('確認發起', [b.label for b in result['view'].children if hasattr(b, 'label')])
        self.assertEqual(self.book.all(), [])
        m.reply.assert_awaited_once()

    async def test_saved_alias_applies_to_next_message_and_disable_survives_restart(self):
        def restart():
            from features.squad_phrase_rules import PhraseRules
            self.cog.chat_prompts = Prompts(clock=lambda: self.now)
            return PhraseRules(self.rules.path)

        rule = self.rules.save(30, '爭隻腳', 'recruit', 1)
        message = self.message(content='爭隻腳？')
        await SquadPlans.on_message(self.cog, message)
        self.assertIn('尚欠 1 人', message.reply.await_args.args[0])
        click = self.interaction()
        await message.reply.await_args.kwargs['view'].draft.callback(click)
        self.assertEqual(click.response.send_modal.await_args.args[0].missing.default, '1')

        self.rules.save(30, '爭隻腳', 'recruit', 1, enabled=False, expected=rule.revision)
        with patch('features.squad_chat_prompt.get_rules', return_value=restart()):
            message = self.message(content='爭隻腳')
            await SquadPlans.on_message(self.cog, message)
            message.reply.assert_not_awaited()

        self.rules.save(0, '今晚?', 'interest', enabled=False)
        message = self.message(content='今晚？')
        await SquadPlans.on_message(self.cog, message)
        message.reply.assert_not_awaited()

    async def test_undecided_time_offers_gathering_without_creating_a_plan(self):
        message = self.message(content='今晚？')
        await SquadPlans.on_message(self.cog, message)
        view = message.reply.await_args.kwargs['view']
        self.assertTrue(message.reply.await_args.kwargs['silent'])
        self.assertEqual(view.children[0].label, '查看今晚約局與意向卡')
        self.assertEqual(view.draft.label, '已有時間，開約局')
        with patch('features.squad_interest_card.open_interest', new_callable=AsyncMock) as open_card:
            wrong = self.interaction(user=N(id=99))
            await view.gather.callback(wrong)
            open_card.assert_not_awaited()
            click = self.interaction()
            await view.gather.callback(click)
            open_card.assert_awaited_once_with(self.cog, click, self.channel, prompt_id=message.id, expires=view.expires)
            self.now += 600
            await view.gather.callback(self.interaction())
            self.assertEqual(open_card.await_count, 1)
        self.assertEqual(self.book.all(), [])

    async def test_custom_interest_phrase_through_listener_to_single_public_card(self):
        from features.squad_interest_card import InterestView
        self.rules.save(self.channel.id, '今晚開團嗎', 'interest')
        self.cog.lock = asyncio.Lock()
        self.guild.fetch_member = AsyncMock(return_value=N(id=self.cog.bot.user.id))
        self.channel.permissions_for.return_value.embed_links = True
        self.channel.send = AsyncMock(return_value=N(id=901))
        message = self.message(content='今晚開團嗎？')
        await SquadPlans.on_message(self.cog, message)
        prompt = message.reply.await_args.kwargs['view']
        with patch('features.squad_interest_card.fresh_source', self.fresh):
            await prompt.gather.callback(self.interaction())
            await prompt.gather.callback(self.interaction())
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.await_args.kwargs
        self.assertTrue(sent['silent'])
        self.assertIsInstance(sent['view'], InterestView)
        row = self.book.interest(sent['view'].key)
        self.assertEqual((row['message'], row['prompt'], row['members']), (901, message.id, []))
        self.assertEqual(self.book.all(), [])

    async def test_join_prioritizes_browse_and_recruit_prefills_only_missing(self):
        for text, first, missing in (('今晚有冇位','查看今晚約局',None),
                                   ('我想加入','查看今晚約局',None),
                                   ('今晚欠3人','是，幫我約一局','3')):
            with self.subTest(text=text):
                self.cog.chat_prompts = Prompts(clock=lambda:self.now)
                message = self.message(content=text)
                await SquadPlans.on_message(self.cog,message)
                view = message.reply.await_args.kwargs['view']
                self.assertEqual(view.children[0].label,first)
                click = self.interaction()
                await view.draft.callback(click)
                modal = click.response.send_modal.await_args.args[0]
                self.assertEqual(modal.missing.default, missing or '')
                self.assertEqual(modal.game.default,'EA SPORTS FC')
                self.assertEqual(modal.mode.default,'')
                self.assertIsNone(modal.start.default)
                self.assertEqual(modal.party.default,'1')
                self.assertEqual(self.book.all(),[])

    async def test_private_test_destination_reaches_listener_and_stays_narrow(self):
        channel = self.channel
        channel.name, channel.category = '體驗交流💬', N(name='🧪｜功能測試區')
        self.guild.default_role = N(id=self.guild.id)
        private = N(view_channel=False)
        normal = channel.permissions_for.return_value
        channel.permissions_for.side_effect = lambda member: private if member is self.guild.default_role else normal
        with patch.object(config, 'SQUAD_TEST_CHANNEL_ID', channel.id):
            self.assertEqual(configured_game(self.cog, channel), '測試遊戲')
            msg = self.message(content='今晚？')
            await SquadPlans.on_message(self.cog, msg)
            self.assertTrue(msg.reply.await_args.kwargs['silent'])
            for message, missing in ((msg, None), (self.message(content='缺2人'), '2')):
                if missing:
                    self.cog.chat_prompts = Prompts(clock=lambda: self.now)
                    await SquadPlans.on_message(self.cog, message)
                click = self.interaction()
                await message.reply.await_args.kwargs['view'].draft.callback(click)
                form = click.response.send_modal.await_args.args[0]
                self.assertEqual(form.game.default, '測試遊戲')
                self.assertEqual(form.missing.default, missing or '')
            private.view_channel = True
            self.assertFalse(configured_game(self.cog, channel))
            private.view_channel = False
            channel.category = N(name='公海')
            self.assertFalse(configured_game(self.cog, channel))
            channel.category = N(name='🧪｜功能測試區')
            self.routes.clear()
            self.assertFalse(configured_game(self.cog, channel))
        self.routes['50'] = channel.id
        self.assertFalse(configured_game(self.cog, channel))

    async def test_only_configured_game_destinations(self):
        self.assertEqual(configured_game(self.cog,self.channel), 'EA SPORTS FC')
        for attr, value in (('name','公海吹水'), ('id',31), ('category_id',config.TEMPLATE_CATEGORY_ID),
                            ('category',N(name='unknown'))):
            previous = getattr(self.channel, attr)
            setattr(self.channel, attr, value)
            m = self.message()
            await SquadPlans.on_message(self.cog,m)
            m.reply.assert_not_awaited()
            setattr(self.channel, attr, previous)
        self.routes.clear()
        m = self.message()
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_not_awaited()

    async def test_message_negatives_never_reply(self):
        for changes in (dict(guild=None), dict(guild=N(id=42)), dict(author=N(id=3,bot=True)),
                dict(reference=N(message_id=99)), dict(edited_at=datetime.now(timezone.utc)),
                dict(mentions=[N(id=9)]), dict(role_mentions=[N(id=1)]), dict(mention_everyone=True),
                dict(webhook_id=9), dict(message_snapshots=[N()]), dict(type=discord.MessageType.reply),
                dict(created_at=datetime.fromtimestamp(self.now-1,timezone.utc)),
                dict(created_at=datetime.fromtimestamp(self.now+60,timezone.utc)),
                dict(content='今晚有冇更新')):
            with self.subTest(changes=changes):
                m=self.message(**changes)
                await SquadPlans.on_message(self.cog,m)
                m.reply.assert_not_awaited()
        self.now += 121
        m=self.message(created_at=datetime.fromtimestamp(10000,timezone.utc))
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_not_awaited()
        with patch('cogs.squad_plans.can_read',return_value=False):
            m=self.message()
            await SquadPlans.on_message(self.cog,m)
            m.reply.assert_not_awaited()

    async def test_slow_rule_lookup_rechecks_route_access_and_message_age(self):
        msg = self.message(content='今晚？')
        def change_route(*args):
            self.routes.clear()
            return intent('今晚？')
        def remove_member(*args):
            self.guild.get_member = lambda uid: None
            return intent('今晚？')
        def delay(*args):
            self.now += 121
            return intent('今晚？')
        for change in (change_route, delay, remove_member):
            with self.subTest(change=change.__name__):
                self.routes['50'] = self.channel.id
                self.now = msg.created_at.timestamp()
                with patch.object(self.cog.chat_prompts, 'resolve', side_effect=change):
                    await SquadPlans.on_message(self.cog, msg)
                msg.reply.assert_not_awaited()
                self.assertFalse(self.cog.chat_prompts.channels)

    async def test_concurrent_channel_and_user_cooldown(self):
        a,b=self.message(),self.message(author=N(id=3,bot=False))
        await asyncio.gather(SquadPlans.on_message(self.cog,a),SquadPlans.on_message(self.cog,b))
        self.assertEqual(a.reply.await_count+b.reply.await_count,1)
        first, second = (a.author, b.author) if a.reply.await_count else (b.author, a.author)
        self.now += 600
        m=self.message(author=first)
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_not_awaited()  # Same user still in 30 minute cooldown.
        m=self.message(author=second)
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_awaited_once()
        self.now += 1200
        m=self.message(author=first)
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_awaited_once()

    async def test_user_cooldown_spans_channels_and_missing_bot_access_is_silent(self):
        await self.prompt()
        self.channel.id = 31
        self.routes['50'] = 31
        message = self.message()
        await SquadPlans.on_message(self.cog,message)
        message.reply.assert_not_awaited()
        self.channel.permissions_for.return_value.send_messages = False
        message = self.message(author=N(id=3,bot=False))
        await SquadPlans.on_message(self.cog,message)
        message.reply.assert_not_awaited()
        self.channel.permissions_for.return_value.send_messages = True
        message = self.message(author=N(id=3,bot=False),channel=MagicMock(spec=discord.Thread))
        await SquadPlans.on_message(self.cog,message)
        message.reply.assert_not_awaited()

    async def test_uncertain_send_not_retried_and_restart_does_not_replay(self):
        m=self.message(reply=AsyncMock(side_effect=OSError('synthetic transport failure')))
        await SquadPlans.on_message(self.cog,m)
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_awaited_once()
        self.now += 1
        self.cog.chat_prompts=Prompts(clock=lambda:self.now)
        await SquadPlans.on_message(self.cog,m)
        m.reply.assert_awaited_once()

    async def test_button_permission_and_identity_rechecked(self):
        _,view=await self.prompt()
        for click in (self.interaction(user=N(id=3,roles=[])),self.interaction(guild_id=42),
                      self.interaction(channel_id=31)):
            await view.draft.callback(click)
            click.response.send_modal.assert_not_awaited()
            self.assertTrue(click.response.send_message.await_args.kwargs['ephemeral'])
        self.fresh.assert_not_awaited()
        self.fresh.side_effect=AccessError('denied')
        click=self.interaction()
        await view.draft.callback(click)
        click.response.send_modal.assert_not_awaited()
        self.fresh.side_effect=None
        self.routes.clear()
        click=self.interaction()
        await view.draft.callback(click)
        click.response.send_modal.assert_not_awaited()

    async def test_slow_checks_and_revoked_access_fail_closed(self):
        _, view = await self.prompt()
        self.fresh.side_effect = TimeoutError()
        click = self.interaction()
        await view.draft.callback(click)
        click.response.send_modal.assert_not_awaited()
        self.assertTrue(click.response.send_message.await_args.kwargs['ephemeral'])
        self.fresh.side_effect = None
        with patch('cogs.squad_plans.allowed', return_value=False):
            click = self.interaction()
            await view.draft.callback(click)
            click.response.send_modal.assert_not_awaited()
        # Permission or lifetime can change while the original card is checked.
        self.plan()
        async def revoke(*args):
            self.routes.clear()
        self.source.side_effect = revoke
        click = self.interaction()
        await view.browse.callback(click)
        self.assertIsNone(click.edit_original_response.await_args.kwargs['embed'])

    async def test_expiry_during_fresh_lookup_does_not_open_modal(self):
        _, view = await self.prompt()
        async def expire(*args):
            self.now += 600
            return self.user, self.channel
        self.fresh.side_effect = expire
        click = self.interaction()
        await view.draft.callback(click)
        click.response.send_modal.assert_not_awaited()
        self.assertEqual(self.book.all(), [])

    async def test_ten_minute_boundary_and_no_follow_up(self):
        message,view=await self.prompt()
        self.assertEqual(view.timeout,600)
        self.now += 599
        click=self.interaction()
        await view.draft.callback(click)
        click.response.send_modal.assert_awaited_once()
        self.now += 1
        for button in (view.draft,view.browse):
            click=self.interaction()
            await button.callback(click)
            click.response.send_modal.assert_not_awaited()
        await view.on_timeout()
        message.reply.assert_awaited_once()
        self.assertEqual(self.book.all(),[])

    async def test_browse_only_joinable_same_channel_before_next_four_am(self):
        self.plan(game='有位')
        self.plan(game='其他頻道',channel=31)
        self.plan(game='進行中',status='live')
        full=self.plan(game='已滿',capacity=2)
        self.book.act(full,3,'join')
        self.plan(game='自己的局',owner=2)
        self.plan(game='截止後',start=tonight_end(self.now))
        _,view=await self.prompt()
        click=self.interaction()
        await view.browse.callback(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result=click.edit_original_response.await_args.kwargs
        self.assertEqual([f.name for f in result['embed'].fields],['有位'])
        self.assertIn('尚有 2 個名額',result['embed'].fields[0].value)
        self.assertEqual(self.source.await_count,5)  # No fetch of another channel.
        self.assertEqual(result['view'].expires,view.expires)
        self.assertTrue(all(2 not in p['members'] for p in self.book.all()))
        self.now += 600
        click=self.interaction()
        await result['view'].draft.callback(click)
        click.response.send_modal.assert_not_awaited()

    async def test_last_seat_taken_during_permissions_lookup_is_not_offered(self):
        key = self.plan(capacity=2)
        _,view = await self.prompt()
        calls = 0
        async def access(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.book.act(key, 3, 'join')
            return self.user, self.channel
        self.fresh.side_effect = access
        click = self.interaction()
        await view.browse.callback(click)
        self.assertFalse(click.edit_original_response.await_args.kwargs['embed'].fields)

    async def test_empty_and_unavailable_are_distinct(self):
        _,view=await self.prompt()
        click=self.interaction()
        await view.browse.callback(click)
        result=click.edit_original_response.await_args.kwargs
        self.assertIn('私人約局草稿', result['embed'].description)
        choices = result['view']
        self.assertCountEqual(choices.children, [choices.draft, choices.browse, choices.gather])
        self.plan()
        self.source.side_effect=AccessError('temporary_failure')
        click=self.interaction()
        await view.browse.callback(click)
        result=click.edit_original_response.await_args.kwargs
        self.assertIn('無法核對',result['content'])
        self.assertIsNone(result['embed'])
        self.assertEqual(len(self.book.all()),1)

    def interest(self, *, game='EA SPORTS FC', channel=30, owner=20, message=800):
        row, _ = self.book.begin_interest(guild=self.guild.id, channel=channel,
            owner=owner, prompt=100 + len(self.book.interests()), game=game)
        self.book.publish_interest(row['id'], message)
        return row['id']

    async def tonight_prompt(self):
        message = self.message(content='今晚？')
        await SquadPlans.on_message(self.cog, message)
        return message.reply.await_args.kwargs['view']

    def prepare_gather(self):
        self.cog.lock = asyncio.Lock()
        self.guild.fetch_member = AsyncMock(return_value=N(id=self.cog.bot.user.id))
        self.channel.permissions_for.return_value.embed_links = True
        self.channel.send = AsyncMock(return_value=N(id=901))

    async def test_tonight_private_discovery_exact_game_originals_and_no_enrollment(self):
        import copy
        plan = self.plan()
        interest = self.interest()
        self.plan(game='Apex Legends')
        self.interest(game='Apex Legends', message=801)
        self.interest(channel=31, message=802)
        before = copy.deepcopy(self.book.state)
        view = await self.tonight_prompt()
        click = self.interaction()
        await view.browse.callback(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        result = click.edit_original_response.await_args.kwargs
        self.assertEqual(len(result['embed'].fields), 2)
        rendered = str(result['embed'].to_dict())
        self.assertIn(f"/{self.book.get(plan)['message']})", rendered)
        self.assertIn(f"/{self.book.interest(interest)['message']})", rendered)
        self.assertNotIn('Apex', rendered)
        self.assertIn('未新增興趣或報名', rendered)
        self.assertNotIn(result['view'].gather, result['view'].children)
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(self.book.state, before)

    async def test_second_asker_gather_returns_original_without_new_card_or_interest(self):
        self.prepare_gather()
        view = await self.tonight_prompt()
        with patch('features.squad_interest_card.fresh_source', self.fresh):
            await view.gather.callback(self.interaction())
        original = self.book.interests()[0]
        self.now += 600
        self.user = N(id=3, roles=[], bot=False)
        self.fresh.return_value = self.user, self.channel
        second = await self.tonight_prompt()
        click = self.interaction()
        with patch('features.squad_interest_card.fresh_source', self.fresh):
            await second.gather.callback(click)
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.book.interests()), 1)
        self.assertEqual(self.book.interest(original['id'])['members'], [])
        self.assertEqual(self.book.all(), [])
        result = click.edit_original_response.await_args.kwargs
        self.assertIn(f"/{original['message']})", str(result['embed'].to_dict()))
        self.assertIn('未建立新卡', result['content'])
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})

    async def test_tonight_invalid_sources_block_browse_and_creation(self):
        self.prepare_gather()
        self.interest()
        view = await self.tonight_prompt()
        for reason in ('denied', 'card_deleted', 'source_mismatch', 'temporary_failure'):
            with self.subTest(reason=reason):
                self.source.side_effect = AccessError(reason)
                click = self.interaction()
                await view.browse.callback(click)
                self.assertIsNone(click.edit_original_response.await_args.kwargs['embed'])
                self.assertIsNone(click.edit_original_response.await_args.kwargs['view'])
                with patch('features.squad_interest_card.fresh_source', self.fresh):
                    await view.gather.callback(self.interaction())
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.book.interests()[0]['members'], [])

    async def test_tonight_plan_original_is_checked_before_creating_interest(self):
        self.prepare_gather()
        key = self.plan(status='gathering')
        view = await self.tonight_prompt()
        click = self.interaction()
        with patch('features.squad_interest_card.fresh_source', self.fresh):
            await view.gather.callback(click)
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.book.interests(), [])
        self.assertIn(f"/{self.book.get(key)['message']})",
            str(click.edit_original_response.await_args.kwargs['embed'].to_dict()))
        self.source.side_effect = AccessError('card_deleted')
        with patch('features.squad_interest_card.fresh_source', self.fresh):
            await view.gather.callback(self.interaction())
        self.channel.send.assert_not_awaited()

    async def test_tonight_final_recheck_rejects_replacement_source_and_full_plan(self):
        key = self.interest()
        plan = self.plan(capacity=2)
        view = await self.tonight_prompt()
        calls = 0
        async def fresh(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.book.state['interests'][key]['message'] = 999
            return self.user, self.channel
        self.fresh.side_effect = fresh
        click = self.interaction()
        await view.browse.callback(click)
        self.assertIsNone(click.edit_original_response.await_args.kwargs['embed'])
        calls = 0
        async def fill(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.book.act(plan, 4, 'join')
            return self.user, self.channel
        self.fresh.side_effect = fill
        click = self.interaction()
        await view.browse.callback(click)
        self.assertEqual(len(click.edit_original_response.await_args.kwargs['embed'].fields), 1)

    async def test_tonight_midnight_stays_same_evening_four_am_excludes_old(self):
        self.now = datetime(2026, 12, 15, 23, 59, tzinfo=HK).timestamp()
        self.cog.chat_prompts = Prompts(clock=lambda: self.now)
        key = self.interest()
        self.now += 120
        view = await self.tonight_prompt()
        click = self.interaction()
        await view.browse.callback(click)
        self.assertIn(f"/{self.book.interest(key)['message']})",
            str(click.edit_original_response.await_args.kwargs['embed'].to_dict()))
        self.now = tonight_end(self.now)
        self.cog.chat_prompts = Prompts(clock=lambda: self.now)
        view = await self.tonight_prompt()
        click = self.interaction()
        await view.browse.callback(click)
        result = click.edit_original_response.await_args.kwargs
        self.assertFalse(result['embed'].fields)
        self.assertIn(result['view'].gather, result['view'].children)

    async def test_tonight_card_appearing_during_last_permission_check_blocks_empty_result(self):
        view = await self.tonight_prompt()
        calls = 0
        async def appeared(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.interest()
            return self.user, self.channel
        self.fresh.side_effect = appeared
        click = self.interaction()
        await view.browse.callback(click)
        self.assertIsNone(click.edit_original_response.await_args.kwargs['view'])
        self.assertIsNone(click.edit_original_response.await_args.kwargs['embed'])

    async def test_tonight_ignores_other_evening_closed_full_and_live_cards(self):
        self.now = datetime(2026, 12, 15, 20, tzinfo=HK).timestamp()
        self.cog.chat_prompts = Prompts(clock=lambda: self.now)
        key = self.interest()
        self.book.state['interests'][key]['status'] = 'expired'
        full = self.plan(capacity=2)
        self.book.act(full, 3, 'join')
        self.plan(status='live')
        self.plan(status='cancelled')
        self.plan(start=tonight_end(self.now))
        view = await self.tonight_prompt()
        click = self.interaction()
        await view.browse.callback(click)
        self.assertFalse(click.edit_original_response.await_args.kwargs['embed'].fields)

    async def test_tonight_private_locale_uses_roles_with_neutral_conflict_fallback(self):
        hk = N(name='語境偏好｜香港', managed=False, permissions=N(value=0))
        tw = N(name='語境偏好｜台灣', managed=False, permissions=N(value=0))
        self.interest()
        view = await self.tonight_prompt()
        for roles, text in (([], '找到'), ([tw], '找到'), ([hk, tw], '找到'), ([hk], '搵到')):
            with self.subTest(roles=[r.name for r in roles]):
                self.user.roles = roles
                click = self.interaction()
                await view.browse.callback(click)
                self.assertIn(text, click.edit_original_response.await_args.kwargs['embed'].description)


if __name__ == '__main__':
    unittest.main()
