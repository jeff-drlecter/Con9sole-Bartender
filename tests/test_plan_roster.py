import unittest
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import config
from cogs.squad_plans import PlanView
from features.plan_roster import RosterPages, roster_page
from features.plan_services import AccessError


class Roster(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = dict(id='abc', guild=config.GUILD_ID, channel=30, message=90, owner=10,
                      status='ended', party=1, members=[11,12,13], late=[12,13], unconfirmed=[13])
        self.avatar = MagicMock()
        self.avatar.with_size.return_value.url = 'https://cdn.discordapp.com/avatars/11/fake.png'
        member = N(name='player', display_name='Test', display_avatar=self.avatar)
        self.guild = N(id=config.GUILD_ID, get_member=lambda uid: member if uid == 11 else None)
        self.cog = N(book=N(get=lambda key: self.p))
        self.i = N(guild=self.guild, guild_id=config.GUILD_ID, channel_id=30, user=N(id=3, roles=[]),
                   message=N(id=90), response=N(send_message=AsyncMock(), defer=AsyncMock()),
                   followup=N(send=AsyncMock()), edit_original_response=AsyncMock())

    async def test_private_manage_with_cached_avatar_order_and_no_extra_messages(self):
        with patch('cogs.squad_plans.can_read', return_value=True):
            await PlanView(self.cog, self.p).handle(self.i, 'manage')
        result = self.i.response.send_message.await_args.kwargs
        self.assertTrue(result['ephemeral'])
        self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
        rows = result['embeds']
        self.assertIn('發起人', rows[0].description)
        self.assertEqual(rows[1].author.name, 'Test（player）  ·  ✅ 已確認')
        self.assertEqual(rows[1].author.icon_url, self.avatar.with_size.return_value.url)
        self.assertIn('稍後到', rows[2].description)
        self.assertIn('待重新確認', rows[3].description)
        self.i.followup.send.assert_not_awaited()

    async def test_large_team_page_rereads_members_and_rejects_changed_source(self):
        self.p['members'] = list(range(11, 110))
        rows, page, last = roster_page(self.guild, self.p)
        self.assertEqual((len(rows), page, last), (6, 0, 16))
        view = RosterPages(self.cog, self.p, 3, 0, last)
        with patch('features.plan_roster.source', new=AsyncMock()) as check:
            self.i.user.id = 4
            await view.forward.callback(self.i)
            check.assert_not_awaited()
            self.i.user.id = 3
            check.side_effect = lambda *args: self.p['members'].remove(16)
            await view.forward.callback(self.i)
            result = self.i.edit_original_response.await_args.kwargs
            self.assertIn('<@17>', result['embeds'][0].description)
            self.assertEqual(result['allowed_mentions'].to_dict(), {'parse': []})
            for failure in [AccessError('denied'), lambda *args: self.p.update(message=99)]:
                check.side_effect = failure
                await view.forward.callback(self.i)
                result = self.i.edit_original_response.await_args.kwargs
                self.assertEqual(result['embeds'], [])
                self.assertIsNone(result['view'])
