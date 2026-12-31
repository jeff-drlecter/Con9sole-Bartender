"""Private member entries on the loaded cogs, with synthetic Discord replies."""
from time import monotonic
from types import SimpleNamespace as N
from unittest.mock import patch

from features.squad_plans import PlanBook
from resident_peer import require


class Panels:
    def __init__(self, bot, root):
        self.bot = bot
        self.guild = bot.get_guild(1)
        self.member = self.guild.get_member(100)
        self.book = PlanBook(root / 'resident-plans.json', clock=lambda: 10000)
        seeds = [(30, 'Here', 12000), (31, 'Sooner', 11000)]
        seeds.extend((n, f'Later{n}', 13000+n) for n in range(32, 36))
        for channel, game, start in seeds:
            plan = self.book.create(guild=self.guild.id, channel=channel, owner=channel, game=game,
                                    mode='PC', start=start, party=1, capacity=3)
            self.book.publish(plan['id'], 900 + channel)
        self.original = self.book.path.read_bytes()
        self.standard = None
        self.starts = 0
        self.replies = {}
        self.durations = []

    async def entry(self, callback):
        self.starts += 1
        iid = self.starts
        started = monotonic()
        deferred = False

        async def defer(*, ephemeral, thinking):
            nonlocal deferred
            require(ephemeral and thinking and not deferred, 'expected one private acknowledgement')
            deferred = True

        async def edit(**payload):
            require(deferred and iid not in self.replies, 'unexpected or duplicate panel reply')
            require(payload['allowed_mentions'].to_dict() == {'parse': []}, 'panel mentions')
            self.replies[iid] = payload
            self.durations.append((monotonic() - started) * 1000)

        await callback(N(id=iid, client=self.bot, user=self.member, guild=self.guild,
                         guild_id=self.guild.id, channel_id=30, edit_original_response=edit,
                         response=N(defer=defer, is_done=lambda: deferred)))
        require(iid in self.replies, 'missing panel reply')
        return self.replies[iid]

    async def verify(self, *, soonest, mine_first, places_first=False, short=False):
        async def source(cog, guild, actor, plan):
            require(guild is self.guild and actor == self.member.id, 'wrong plan reader')

        async def context(i, origin):
            return self.member, N(category=N(name='⚽｜EA SPORTS FC'))

        plans = self.bot.get_cog('SquadPlans')
        with patch.object(plans, 'book', self.book), patch('cogs.squad_plans.can_read', return_value=True), \
                patch('features.plan_services.source', source):
            result = await self.entry(plans.tonight_entry)
        games = [f.name.split(' · ')[0] for f in result['embed'].fields]
        expected = ['Sooner', 'Here'] if soonest else ['Here', 'Sooner']
        expected.extend(f'Later{n}' for n in range(32, 35 if short else 36))
        require(result['view'].tonight and games == expected, 'wrong tonight order')
        require(result['embed'].footer.text.startswith('1/2' if short else '1/1'), 'wrong page count')
        require(next(b for b in result['view'].children if b.label == '下一頁').disabled != short,
                'wrong page control')
        for field in result['embed'].fields:
            require(field.value.startswith('尚有 2 個名額' if places_first else '<t:'), 'wrong tonight layout')
            require(field.value.endswith(')') and field.value.count('前往原卡報名') == 1, 'lost card link')
        require(self.book.path.read_bytes() == self.original, 'listing changed stored plans')

        with patch('features.club_hub.member_context', context):
            result = await self.entry(self.bot.get_cog('Menu').club_hub_entry)
        rows = result['view'].to_components()
        buttons = {b['label']: pos for pos, row in enumerate(rows) for b in row['components']}
        require(len(buttons) == sum(len(row['components']) for row in rows), 'duplicate hub shortcut')
        if self.standard is None:
            require(not mine_first and buttons['我的約局'] == 3 and '新手同行' in buttons, 'wrong standard hub')
            self.standard = buttons
        require(buttons == {**self.standard, '我的約局': 0 if mine_first else 3}, 'wrong club layout')

    def report(self):
        require(len(self.replies) == self.starts and max(self.durations) < 1500, 'missing or slow panel')
        print('PANELS synthetic_interactions', self.starts, 'private_edits', len(self.replies),
              'duplicate 0 missing 0 max_ms %.2f' % max(self.durations), flush=True)
