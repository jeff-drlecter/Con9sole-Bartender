"""Private retry fixture. The old interaction stays uncertain, never replayed."""
import asyncio
from contextlib import closing
from copy import deepcopy
import sqlite3
from time import monotonic
from unittest.mock import patch

import discord
from discord.webhook.async_ import async_context

from bot import Bot
from cogs.menu import Menu
from features.menu_search import MenuSearchModal
from features.menu_views import QuickBarView
from gateway_original import Original, ACTOR
from gateway_original_trial import Peer
from gateway_search_peer import loopback, require
from gateway_search_trial import Responses, add_members
from gateway_sender import claim, stage


async def deny(interaction):
    await interaction.response.send_message('請重新開啟搜尋。', ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


class FreshSearch(MenuSearchModal):
    def __init__(self, card):
        super().__init__(card.cog)
        self.card = card
        self.used = False

    async def on_submit(self, interaction):
        if self.used or not self.card.eligible(interaction):
            return await deny(interaction)
        self.used = True
        # The original query is never copied. Resolve paths and permissions afresh.
        await super().on_submit(interaction)


class Retry(discord.ui.View):
    def __init__(self, cog, original, allowed):
        super().__init__(timeout=120)
        self.cog, self.original, self.allowed = cog, original, allowed
        self.taken = False

    def eligible(self, interaction):
        return (interaction.guild_id == 1 and str(interaction.user.id) == ACTOR
                and not interaction.user.bot and self.allowed(interaction.user) is True
                and self.original.current('uncertain', 120))

    @discord.ui.button(label='重新查詢', style=discord.ButtonStyle.primary)
    async def search(self, interaction, button):
        message = interaction.message
        if (not self.eligible(interaction) or not message or not message.flags.ephemeral
                or str(message.id) != self.original.bound_id or self.taken
                or await self.original.lookup() != 'pending'
                or self.taken or not self.eligible(interaction)):
            return await deny(interaction)
        self.taken = True
        await interaction.response.send_modal(FreshSearch(self))


class Intercept(Responses):
    """Capture one SDK offer before simulated delivery, not as a successful result."""
    offer = False

    async def create_interaction_response(self, iid, token, *, params, **kwargs):
        if self.offer:
            self.offer = False
            require(params.payload['type'] == 4 and token == f'fixture-{iid}', 'wrong offer')
            self.waiting[iid].set_result(params.payload)
            raise TimeoutError('fixture intercept')
        return await super().create_interaction_response(iid, token, params=params, **kwargs)


async def exercise(bot, callbacks, db, cog):
    actor, other, *_ = add_members(bot)
    bot.add_view(QuickBarView(cog))
    db.executescript("""
        CREATE TABLE forms(form TEXT PRIMARY KEY, actor TEXT);
        CREATE TABLE attempts(iid TEXT PRIMARY KEY);
        CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT);
        CREATE TABLE originals(iid TEXT PRIMARY KEY, digest TEXT, phase INT);
    """)
    async with loopback(bot) as (peer, gateway, reader):
        for fault in ('dropped', 'revoked', 'expired', 'late'):
            form = await callbacks.open(peer, actor)
            callbacks.offer = True
            start = monotonic()
            expected = await callbacks.submit(peer, actor, form, '公會')
            iid = max(callbacks.starts)
            job = (str(iid), form['custom_id'], callbacks.waiting[iid].result())
            db.execute("INSERT INTO forms VALUES (?, '100')", (form['custom_id'],))
            service = Peer(str(iid))
            original = Original(db, job, service, start)
            allowed = True
            card = Retry(cog, original, lambda user: allowed)
            require(stage(db, *job) and await original.prepare(view=card), 'no private card')
            bot._connection.store_view(card, int(service.mid))
            require(claim(db, str(iid), original.digest), 'no result claim')
            service.fault = 'late' if fault == 'late' else 'dropped'
            await original.edit()
            require(not await original.recover(), 'ambiguous write confirmed')
            message = dict(deepcopy(service.cards[0]), channel_id='7', type=0, tts=False,
                           author=dict(id='99', username='fixture', avatar=None, discriminator='0', bot=True))
            message['interaction_metadata']['user'] = actor['user']
            button, = message['components'][0]['components']
            require(button['label'] == '重新查詢', 'wrong button')
            data = dict(component_type=2, custom_id=button['custom_id'])

            async def click(who=actor, **override):
                return await callbacks.send(peer, who, 3, data, message=dict(message, **override))

            def refused(payload):
                require(payload['type'] == 4 and payload['data']['flags'] == 64
                        and payload['data']['content'] == '請重新開啟搜尋。'
                        and not payload['data']['allowed_mentions']['parse'], 'unsafe denial')

            refused(await click(other))
            refused(await click(flags=0))
            if fault == 'expired':
                original.started -= 121
                refused(await click())
            elif fault == 'late':
                service.apply(*service.delay)
                refused(await click())
            else:
                replies = await asyncio.gather(click(), click())
                modal, = [r['data'] for r in replies if r['type'] == 9]
                denial, = [r for r in replies if r['type'] != 9]
                refused(denial)
                require(modal['custom_id'] != form['custom_id'] and '公會' not in str(modal),
                        'original form or data reused')
                allowed = fault != 'revoked'
                row, = modal['components']
                field = row.get('component') or row['components'][0]
                query = dict(custom_id=modal['custom_id'], components=[dict(type=1, components=[
                    dict(type=4, custom_id=field['custom_id'], value='公會')])])
                response = await callbacks.send(peer, actor, 5, query)
                if not allowed:
                    refused(response)
                else:
                    body = response['data']
                    buttons = tuple((b['custom_id'], b.get('label')) for group in body['components']
                                    for b in group['components'])
                    require(response['type'] == 4 and body['flags'] == 64
                            and not body['allowed_mentions']['parse']
                            and (body['content'], buttons) == expected and max(callbacks.sent) != iid,
                            'fresh lookup failed')
            require(service.posts == service.patches == 1 and iid not in callbacks.sent
                    and not callbacks.duplicates and original.current('uncertain', 900),
                    'original was replayed or misreported')
            card.stop()
            print('REQUERY', fault, 'new_search', int(fault == 'dropped'), 'old_resends 0', flush=True)
        await peer.check(gateway, reader, len(callbacks.starts))


async def run():
    callbacks = Intercept()
    ctx = async_context.set(callbacks)
    try:
        async with Bot() as bot:
            with closing(sqlite3.connect(':memory:')) as db, patch('cogs.menu.init_stats_db'):
                from features.search_handoff import SearchHandoff
                await exercise(bot, callbacks, db, Menu(bot, search_ranker=SearchHandoff()))
    finally:
        async_context.reset(ctx)


if __name__ == '__main__':
    asyncio.run(run())
