import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import config
from core.private_source import Source, SourceUnavailable
from features.stream_follows import StreamButtons
from cogs.stream_alerts import STREAM_SANDBOX_CHANNEL, StreamDemoSession


class StreamDemoTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_repeat_and_offline_use_two_original_cards_without_pings(self):
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = STREAM_SANDBOX_CHANNEL
        channel.guild = SimpleNamespace(id=config.GUILD_ID, get_role=lambda _: SimpleNamespace(mention='ROLE'))
        channel.send = AsyncMock(side_effect=[SimpleNamespace(id=101), SimpleNamespace(id=102)])
        messages = {mid: SimpleNamespace(edit=AsyncMock()) for mid in (101, 102)}
        channel.fetch_message = AsyncMock(side_effect=lambda mid: messages[mid])
        bot = SimpleNamespace(get_channel=lambda channel_id: channel if channel_id == channel.id else None)
        demo = StreamDemoSession(bot, channel, 42)
        self.assertEqual(await demo.check(), ['live', 'live'])
        self.assertEqual(await demo.check(), ['unchanged', 'unchanged'])
        self.assertEqual(channel.send.await_count, 2)
        self.assertIn('**直播通知沙盤示範 (Beta)**', demo.summary())
        for group, call in zip(('成員', '友台'), channel.send.await_args_list, strict=True):
            self.assertEqual(call.kwargs['content'], '')
            self.assertEqual(call.kwargs['allowed_mentions'].to_dict()['parse'], [])
            self.assertTrue(call.kwargs['silent'])
            self.assertEqual(call.kwargs['embed'].title, f'【沙盤模擬・{group}】開台通知示範 (Beta)')
            self.assertFalse(call.kwargs['embed'].image.url)
            view = call.kwargs['view']
            self.assertEqual([x.label for x in view.children], ['訂閱開台私訊', '取消訂閱', '我的測試訂閱', '觀看直播'])
            self.assertTrue(all(item.custom_id.startswith('stream:demo:') for item in view.children[:-1]))
            self.assertIn('想自薦開台', call.kwargs['embed'].footer.text)
        self.assertEqual(await demo.check(close=True), ['offline', 'offline'])
        self.assertEqual(await demo.check(), ['unchanged', 'unchanged'])
        self.assertEqual(channel.send.await_count, 2)
        self.assertEqual(demo.sent_ids, [101, 102])
        for group, message in zip(('成員', '友台'), messages.values(), strict=True):
            message.edit.assert_awaited_once()
            self.assertEqual(message.edit.await_args.kwargs['embed'].title, f'【沙盤模擬・{group}】開台通知示範 (Beta) · 已收台')
            self.assertEqual(message.edit.await_args.kwargs['embed'].footer.text.splitlines()[0],
                             '💡 想自薦開台？/menu → 社群資訊 → 直播中心 → 申請加入')
            self.assertEqual([b.label for b in message.edit.await_args.kwargs['view'].children], ['前往頻道'])
        self.assertIn('直播卡 2 張', demo.summary())

    async def test_demo_rejects_real_notification_channels(self):
        with self.assertRaises(ValueError):
            StreamDemoSession(None, SimpleNamespace(id=1299646760582381680, guild=SimpleNamespace(id=config.GUILD_ID)), 42)

    async def test_demo_stores_are_independent(self):
        channel = SimpleNamespace(id=STREAM_SANDBOX_CHANNEL, guild=SimpleNamespace(id=config.GUILD_ID))
        one, two = StreamDemoSession(None, channel, 1), StreamDemoSession(None, channel, 2)
        one.store.state['entries']['jeff_con9sole']['enabled'] = False
        self.assertTrue(two.store.state['entries']['jeff_con9sole']['enabled'])
        self.assertFalse(one.store.state['member_ping'])
        self.assertNotEqual(one.streams['jeff_con9sole']['id'], two.streams['jeff_con9sole']['id'])


class DemoFollowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild = SimpleNamespace(id=config.GUILD_ID)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.guild = self.guild
        self.channel.id = STREAM_SANDBOX_CHANNEL
        self.bot = SimpleNamespace(user=SimpleNamespace(id=900), get_channel=lambda _: self.channel)
        self.cards = {}
        self.views = {}

        async def post(**kwargs):
            mid = len(self.cards) + 101
            self.views[mid] = kwargs['view']
            self.cards[mid] = SimpleNamespace(id=mid, embeds=[kwargs['embed']], author=self.bot.user, edit=AsyncMock())
            return self.cards[mid]

        self.channel.send = AsyncMock(side_effect=post)
        self.channel.fetch_message = AsyncMock(side_effect=self.cards.__getitem__)
        self.demo = StreamDemoSession(self.bot, self.channel, 42)
        await self.demo.check()
        self.resolve = self.enterContext(patch.object(Source, 'resolve', new_callable=AsyncMock))
        self.real_change = self.enterContext(patch('features.stream_follows.change', new_callable=AsyncMock))
        self.deliver = self.enterContext(patch('features.stream_follows.deliver', new_callable=AsyncMock))

    async def click(self, mid, button, *, uid=1, source=None, channel=STREAM_SANDBOX_CHANNEL, joined=100):
        user = SimpleNamespace(id=uid, bot=False, joined_at=joined, send=AsyncMock())
        msg = self.cards[source or mid]
        i = SimpleNamespace(user=user, guild_id=self.guild.id, guild=self.guild, channel_id=channel,
                            client=self.bot, message=msg, response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
                            followup=SimpleNamespace(send=AsyncMock()))
        self.resolve.return_value = (user, self.channel, msg)
        await getattr(self.views[mid], button).callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        i.followup.send.assert_awaited_once()
        sent = i.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertEqual(sent.kwargs['allowed_mentions'].to_dict()['parse'], [])
        self.real_change.assert_not_awaited()
        self.deliver.assert_not_awaited()
        user.send.assert_not_awaited()
        return sent.args[0]

    async def test_real_button_pair_and_isolated_state(self):
        original = StreamButtons()
        for name in ('subscribe', 'cancel'):
            official, sandbox = getattr(original, name), getattr(self.views[101], name)
            self.assertEqual((official.label, official.style), (sandbox.label, sandbox.style))
            self.assertNotEqual(official.custom_id, sandbox.custom_id)
        self.assertEqual(original.subscribe.custom_id, 'stream:follow:on')
        self.assertEqual(original.cancel.custom_id, 'stream:follow:off')
        self.assertNotIn('訂閱開台私訊', [b.label for b in StreamButtons(timeout=180).children])
        self.assertIn('已訂閱', await self.click(101, 'subscribe'))
        self.assertIn('已經訂閱', await self.click(101, 'subscribe'))
        self.assertIn('尚未訂閱', await self.click(101, 'status', uid=2))
        self.assertIn('尚未訂閱', await self.click(102, 'status'))
        self.assertIn('已訂閱', await self.click(102, 'subscribe'))
        await self.demo.check()
        self.assertIn('已訂閱', await self.click(101, 'status'))
        self.assertIn('已取消訂閱', await self.click(101, 'cancel'))
        self.assertIn('尚未訂閱', await self.click(101, 'cancel'))
        self.assertIn('已訂閱', await self.click(102, 'status'))
        self.assertIn('尚未訂閱', await self.click(102, 'status', joined=200))
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertNotIn('jeff_con9sole', self.demo.summary())
        await self.demo.check(close=True)
        self.assertFalse(any(self.demo.subscriptions.values()))
        self.assertIn('無法核對', await self.click(102, 'subscribe'))

    async def test_wrong_card_channel_permissions_and_expiry(self):
        self.assertIn('無法核對', await self.click(101, 'subscribe', source=102))
        self.assertIn('無法核對', await self.click(101, 'subscribe', channel=1))
        other = StreamDemoSession(self.bot, self.channel, 43)
        await other.check()
        self.assertIn('無法核對', await self.click(101, 'subscribe', source=103))
        self.resolve.assert_not_awaited()
        self.resolve.side_effect = SourceUnavailable()
        self.assertIn('無法核對', await self.click(101, 'subscribe'))
        self.resolve.side_effect = None
        self.assertIn('已訂閱', await self.click(101, 'subscribe'))
        self.assertIn('尚未訂閱', await self.click(103, 'status'))
        self.demo.expires = 0
        self.assertIn('無法核對', await self.click(101, 'subscribe'))
        await self.views[101].on_timeout()
        self.assertFalse(any(self.demo.subscriptions.values()))

    async def test_close_while_refreshing_access(self):
        async def close(i):
            await self.demo.check(close=True)
            return i.user, self.channel, i.message
        self.resolve.side_effect = close
        self.assertIn('無法核對', await self.click(101, 'subscribe'))
        self.assertFalse(any(self.demo.subscriptions.values()))
