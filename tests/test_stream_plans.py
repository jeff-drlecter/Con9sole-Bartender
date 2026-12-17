import copy
import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, patch

import discord
import config
from features import stream_plans as ui


class StreamPlans(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cid, self.game = ui.DESTINATIONS['teamfight tactics']
        self.rows = [dict(id='a', guild=config.GUILD_ID, channel=self.cid, game=self.game,
                          status='open', message=71, start=1234, mode='雙人搭檔',
                          owner=8, party=1, capacity=2, members=[])]
        book = N(clock=lambda: 1000, all=lambda: copy.deepcopy(self.rows),
                 get=lambda key: next((r for r in self.rows if r['id'] == key), None))
        self.cog = N(book=book)
        self.i = N(guild_id=config.GUILD_ID, guild=N(id=config.GUILD_ID), user=N(id=3),
                   client=N(get_cog=lambda k: self.cog, is_ready=lambda: True),
                   followup=N(send=AsyncMock()))
        self.channel = N(id=self.cid, permissions_for=lambda member: N(send_messages=True))
        self.source = self.enterContext(patch.object(ui.plans, 'source', new_callable=AsyncMock))
        self.access = self.enterContext(patch.object(ui.plans, 'fresh_source', new_callable=AsyncMock))
        self.access.return_value = (N(id=3, pending=False), self.channel)
        self.route = self.enterContext(patch.object(ui, 'configured_game', return_value=self.game))

    async def show(self, title='Teamfight Tactics'):
        self.i.followup.send.reset_mock()
        await ui.show_game_plans(self.i, title)
        self.i.followup.send.assert_awaited_once()
        sent = self.i.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'] and sent.kwargs['suppress_embeds'])
        self.assertEqual(sent.kwargs['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
        return sent.args[0]

    async def test_exact_title_and_no_disclosure_on_unknown(self):
        self.assertEqual(ui.DESTINATIONS[ui.normalized('EA SPORTS FC™ 27')][1], 'EA SPORTS FC')
        for title in ('League of Legends', 'TFT chat', 'Just Chatting', 'EA SPORTS FC 27 giveaway'):
            self.assertNotIn('discord.com', await self.show(title))
        self.source.assert_not_awaited()
        self.access.assert_not_awaited()

    async def test_scoped_visible_available_no_edits(self):
        for n, change in enumerate((dict(game='GTA'), dict(channel=99), dict(test=True),
                                    dict(capacity=1), dict(status='cancelled'), dict(guild=77))):
            self.rows.append(dict(self.rows[0], id=str(n), **change))
        self.rows.append(dict(self.rows[0], status='live', id='b', message=82, mode='一般對戰'))
        before = copy.deepcopy(self.rows)
        text = await self.show()
        self.assertLess(text.index('/82)'), text.index('/71)'))
        self.assertIn('雙人搭檔', text)
        self.assertEqual(self.source.await_count, 2)
        self.assertEqual(self.rows, before)

    async def test_revoked_route_deleted_changed_or_error(self):
        self.source.side_effect = ui.plans.AccessError('card_deleted')
        self.assertNotIn('/71', await self.show())
        self.source.side_effect = None
        self.route.return_value = ''
        self.assertNotIn(str(self.cid), await self.show())
        self.route.return_value = self.game
        self.access.side_effect = TimeoutError()
        self.assertNotIn(str(self.cid), await self.show())
        self.access.side_effect = None
        self.channel.permissions_for = lambda m: N(send_messages=False)
        self.assertNotIn(str(self.cid), await self.show())
        self.channel.permissions_for = lambda m: N(send_messages=True)
        self.source.side_effect = lambda *args: self.rows[0].update(message=73)
        self.assertNotIn('discord.com', await self.show())
