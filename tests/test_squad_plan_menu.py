"""Exercise menu dispatch and cross-channel posting with real discord.py types."""
import subprocess
import sys
import unittest


class SquadPlanMenuTests(unittest.TestCase):
    def test_menu_destination_and_permission_rechecks(self):
        check = subprocess.run([sys.executable, '-c', r'''
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import config
from cogs.squad_plans import SquadPlans, PlanChannelView, PlanForm, PlanMenu
from features.squad_plans import PlanBook
from features.menu_views import QuickBarView

def channel(ident, name, visible=True):
    c = MagicMock(spec=discord.TextChannel)
    c.id, c.name, c.mention, c.category = ident, name, f'<#{ident}>', None
    perms = discord.Permissions.none()
    for key in ('view_channel', 'send_messages', 'embed_links', 'read_message_history'):
        setattr(perms, key, visible)
    c.permissions_for.return_value = perms
    c.send = AsyncMock(return_value=N(id=99))
    return c

def interaction(source, guild):
    return N(guild=guild, guild_id=config.GUILD_ID, channel=source, channel_id=source.id,
             user=N(id=3), response=N(send_message=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock(), is_done=lambda:False),
             edit_original_response=AsyncMock(),
             followup=N(send=AsyncMock()))

async def main():
    source = channel(1, '新成員')
    target = channel(2, 'fc-吹水組隊')
    hidden = channel(4, 'gta-吹水組隊', False)
    host = N(id=3, bot=False, display_name='姐夫', name='jefframe')
    guild = N(id=config.GUILD_ID, fetch_member=AsyncMock(return_value=host), fetch_roles=AsyncMock(return_value=[]), fetch_channel=AsyncMock(side_effect=lambda ident:{1:source,2:target,4:hidden}[ident]), text_channels=[source, target, hidden], me=N(id=9),
              get_channel=lambda ident: {1:source, 2:target, 4:hidden}.get(ident))
    for ch in (source,target,hidden):ch.guild=guild
    with tempfile.TemporaryDirectory() as directory, \
         patch('cogs.squad_plans.is_verified_member', return_value=True), \
         patch('cogs.squad_plans.is_server_admin', return_value=False):
        cog = N(book=PlanBook(Path(directory)/'plans.json', clock=lambda:1900000000),
                lock=asyncio.Lock(), refresh=AsyncMock())
        i = interaction(source, guild)
        await SquadPlans.menu_entry(cog, i)
        assert isinstance(i.response.send_message.call_args.kwargs['view'], PlanMenu)
        i.response.send_message.reset_mock()
        await SquadPlans.choose_destination(cog, i)
        picker = i.response.send_message.call_args.kwargs['view']
        assert isinstance(picker, PlanChannelView)
        assert [o.value for o in picker.children[0].options] == ['2']
        assert i.response.send_message.call_args.kwargs['ephemeral']

        renamed = channel(1580883346966183936, 'tft-聊天組隊💬')
        renamed.category_id, renamed.category = 1580883344453931161, N(id=1580883344453931161, name='聯盟戰棋 TFT')
        renamed.type = discord.ChannelType.text
        copies = [channel(888, 'copy-聊天組隊💬'), channel(889, 'fc-聊天組隊💬'), channel(892, 'test-聊天組隊💬')]
        for ch, title in zip(copies, ('一般', '封存', '功能測試區')):
            ch.category_id, ch.category = 777, N(name=title)
        by_id = {c.id: c for c in [target, renamed, *copies]}
        for ch in by_id.values():
            ch.guild = guild
        with patch.object(guild, 'text_channels', list(by_id.values())), patch.object(guild, 'get_channel', by_id.get):
            menu = interaction(source, guild)
            await SquadPlans.choose_destination(cog, menu, instant=True)
            select = menu.response.send_message.await_args.kwargs['view'].children[0]
            assert [o.value for o in select.options] == ['2', str(renamed.id)]
            with patch('cogs.squad_plans.open_creation', new_callable=AsyncMock) as create:
                for invalid in copies:
                    select._values = [str(invalid.id)]
                    await select.callback(interaction(source, guild))
                select._values = [str(renamed.id)]
                with patch.object(renamed, 'category_id', 777):
                    await select.callback(interaction(source, guild))
                create.assert_not_awaited()
                with patch.object(renamed, 'name', '搵人開黑🎮'):
                    await select.callback(interaction(source, guild))
                create.assert_awaited_once()
                assert create.await_args.args[2] is renamed

        extra = channel(5, 'gta-吹水組隊')
        extra.guild = guild
        guild.text_channels.append(extra)
        with patch.object(cog.book, 'frequent_channels', return_value=[5]) as frequent:
            elsewhere = interaction(source, guild)
            await SquadPlans.choose_destination(cog, elsewhere)
            frequent.assert_called_once_with(config.GUILD_ID, host.id, {2, 5})
            options = elsewhere.response.send_message.await_args.kwargs['view'].children[0].options
            assert [o.value for o in options] == ['5', '2']
            assert options[0].description and not options[1].description
            assert not any(o.default for o in options)
        # Destination is TFT even when the menu was opened in the welcome channel.
        target.category = N(name='🎮｜聯盟戰棋 TFT')
        picker.children[0]._values = ['2']
        await picker.children[0].callback(i)
        modes = i.response.send_message.call_args.kwargs['view']
        assert i.response.send_message.call_args.kwargs['ephemeral']
        assert modes.children[0].label == '雙人搭檔（Double Up）'
        other = interaction(source, guild)
        other.user = N(id=123)
        await modes.children[0].callback(other)
        other.response.send_modal.assert_not_awaited()
        await modes.children[0].callback(i)
        duo = i.response.send_modal.call_args.args[0]
        assert duo.party.value == duo.missing.value == '1'
        assert duo.game.value == '聯盟戰棋 TFT' and duo.mode.value == modes.children[0].label
        assert '遊戲' not in [field.text for field in duo.children]
        assert not cog.book.all()
        target.send.assert_not_awaited()

        target.category = N(name='EA SPORTS FC')
        direct = interaction(target, guild)
        await SquadPlans.choose_destination(cog, direct)
        fc_modes = direct.response.send_message.call_args.kwargs['view']
        assert 'Clubs 球會' == fc_modes.children[0].label
        assert not any('搭檔' in button.label for button in fc_modes.children)
        await fc_modes.children[0].callback(direct)
        assert isinstance(direct.response.send_modal.call_args.args[0], PlanForm)

        form = direct.response.send_modal.call_args.args[0]
        assert '2130' in form.start.placeholder
        for field, value in ((form.start, '2130'), (form.party, '1')):
            field._value = value
        from datetime import datetime
        from features.squad_plans import HK
        with patch('features.squad_plans.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(cog.book.clock(), HK)
            await form.on_submit(i)
            target.send.assert_not_awaited()
            assert not cog.book.all()
            draft = i.edit_original_response.call_args.kwargs['view']
            assert '有人報名時提醒我' in draft.summary()
            expected = int(datetime(2030, 3, 18, 21, 30, tzinfo=HK).timestamp())
            assert f'<t:{expected}:F>' in draft.summary()
            await draft.publish.callback(i)
        target.send.assert_awaited_once()
        source.send.assert_not_awaited()
        posted = target.send.await_args.kwargs
        assert posted['allowed_mentions'].to_dict() == {'parse': []}
        assert posted['embed'].fields[1].value == '姐夫（jefframe）'
        stored = PlanBook(cog.book.path).all()[0]
        assert stored['channel'] == target.id and stored['owner'] == host.id
        assert stored['game'] == 'EA SPORTS FC' and stored['mode'] == 'Clubs 球會'
        assert stored['start'] == expected
        assert stored['owner_label'] == '姐夫（jefframe）'

        original = N(author=N(id=9), content='', edit=AsyncMock())
        target.fetch_message = AsyncMock(return_value=original)
        cog.bot = N(user=original.author, get_channel=lambda _: target)
        cached = N(name='jefframe', display_name='Jefframe')
        guild.get_member = lambda uid: cached if uid == host.id else None
        async def refreshed_owner(plan):
            assert await SquadPlans.refresh(cog, plan)
            edited = original.edit.await_args.kwargs
            assert edited['allowed_mentions'].to_dict() == {'parse': []}
            return edited['embed'].fields[1].value
        assert await refreshed_owner(stored) == '姐夫（jefframe）'
        legacy = stored.copy()
        del legacy['owner_label']
        assert await refreshed_owner(legacy) == 'Jefframe'
        guild.get_member = lambda _: None
        assert await refreshed_owner(legacy) == '用戶 ID 3'
        disguised = dict(stored, owner_label='**<@123456789012345678>**\n@everyone <#33>')
        text = await refreshed_owner(disguised)
        assert not any(token in text for token in ('<@', '<#', '@everyone', '\n', '**'))
        assert '123456789012345678' in text and 'everyone' in text
        target.send.assert_awaited_once()

        target.send.reset_mock()
        target.category = None
        at = datetime.fromtimestamp(cog.book.clock(), HK).replace(hour=21, minute=30)
        with patch.object(cog.book, 'start_suggestions', return_value=([at], ('FC', 'Clubs'))):
            picker_i = interaction(target, guild)
            await SquadPlans.choose_destination(cog, picker_i)
            kwargs = picker_i.response.send_message.await_args.kwargs
            assert kwargs['ephemeral'] and kwargs['allowed_mentions'].to_dict()['parse'] == []
            times = kwargs['view']
            assert [b.label for b in times.children] == ['18/03 21:30', '我的常用玩法', '自行填寫']
            for button, expected_start, game in zip(times.children, ('2030-03-18 21:30', '', ''), ('FC', 'FC', '')):
                clicked = interaction(target, guild)
                await button.callback(clicked)
                seeded = clicked.response.send_modal.await_args.args[0]
                assert (seeded.start.value or '', seeded.game.value or '') == (expected_start, game)
                assert (seeded.mode.value or '') == ('Clubs' if game else '')
                assert seeded.party.value == '1' and not seeded.missing.value
            outsider = interaction(target, guild)
            outsider.user.id = 99
            await times.children[0].callback(outsider)
            outsider.response.send_modal.assert_not_awaited()
            assert outsider.response.send_message.await_args.kwargs['ephemeral']
            target.permissions_for.return_value.read_message_history = False
            revoked = interaction(target, guild)
            await times.children[0].callback(revoked)
            revoked.response.send_modal.assert_not_awaited()
            target.permissions_for.return_value.read_message_history = True
        target.send.assert_not_awaited()
        # Reopen real saved history in a fixed game category. The older game's
        # more frequent mode must never replace the destination or its presets.
        from core.squad_modes import TFT, DOUBLE_UP
        target.category = N(name=TFT)
        now = cog.book.clock()
        for days in range(5, 0, -1):
            start = expected - days * 86400
            cog.book.clock = lambda: start - 60
            row = cog.book.create(guild=config.GUILD_ID, channel=target.id, owner=host.id,
                                  game='EA SPORTS FC' if days > 2 else TFT,
                                  mode='Clubs 球會' if days > 2 else DOUBLE_UP,
                                  party=4, capacity=7, start=start)
            cog.book.publish(row['id'], 100 + days)
        cog.book = PlanBook(cog.book.path, clock=lambda: now)
        mode_i = interaction(target, guild)
        await SquadPlans.choose_destination(cog, mode_i)
        choices = mode_i.response.send_message.await_args
        assert choices.kwargs['ephemeral'] and 'Clubs' not in choices.args[0]
        modes = choices.kwargs['view']
        assert [b.label for b in modes.children].count(DOUBLE_UP) == 1
        assert modes.children[0].style == discord.ButtonStyle.primary
        time_i = interaction(target, guild)
        await modes.children[0].callback(time_i)
        times = time_i.response.send_message.await_args.kwargs['view']
        assert [b.label for b in times.children] == ['18/03 21:30', '自行填寫']
        for button, value in zip(times.children, ('2030-03-18 21:30', '')):
            clicked = interaction(target, guild)
            await button.callback(clicked)
            duo = clicked.response.send_modal.await_args.args[0]
            assert duo.party.value == duo.missing.value == '1'
            assert duo.game.value == TFT and duo.mode.value == DOUBLE_UP
            assert '遊戲' not in [field.text for field in duo.children]
            assert (duo.start.value or '') == value
            if not value:
                duo.start._value = '2130'
            with patch('features.squad_plans.datetime', wraps=datetime) as clock:
                clock.now.return_value = datetime.fromtimestamp(now, HK)
                await duo.on_submit(clicked)
            preview = clicked.edit_original_response.await_args.kwargs['view']
            assert preview.data['start'] == expected and preview.data['capacity'] == 2
            assert preview.publish.label == '確認發起'
        assert len(cog.book.all()) == 6
        target.send.assert_not_awaited()
        target.category = N(name='EA SPORTS FC')
        stale = interaction(target, guild)
        await times.children[0].callback(stale)
        stale.response.send_modal.assert_not_awaited()
        assert stale.response.send_message.await_args.kwargs['ephemeral']
        with patch.object(cog.book, 'start_suggestions') as suggestions:
            instant = interaction(target, guild)
            await SquadPlans.choose_destination(cog, instant, instant=True)
            suggestions.assert_not_called()
        target.permissions_for.return_value.send_messages = False
        denied = interaction(source, guild)
        await PlanForm(cog, target).on_submit(denied)
        target.send.assert_not_awaited()
        denied.edit_original_response.assert_awaited_once()

        with patch('cogs.squad_plans.is_verified_member', return_value=False):
            denied = interaction(source, guild)
            await SquadPlans.menu_entry(cog, denied)
            denied.response.send_modal.assert_not_awaited()
            assert 'view' not in denied.response.send_message.call_args.kwargs

        menu = MagicMock()
        menu.enforce_menu_button_cooldown = AsyncMock(return_value=False)
        view = QuickBarView(menu)
        item = next(b.item for b in view.children if b.item.id == 'squad_plans')
        assert item.row == 0 and item.cog == 'SquadPlans'
        routed = interaction(source, guild)
        feature = N(menu_entry=AsyncMock())
        routed.client = N(get_cog=lambda name: feature if name == 'SquadPlans' else None)
        await view.handle_item(routed, item)
        feature.menu_entry.assert_awaited_once_with(routed)
        menu.enforce_menu_button_cooldown.assert_not_awaited()
        assert view.is_persistent()
        assert sum(b.row == 0 for b in view.children) == 3
asyncio.run(main())
'''], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
