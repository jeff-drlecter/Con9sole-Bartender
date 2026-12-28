"""Offline private Welcome lookup after the old sender has gone away."""
import asyncio
from contextlib import closing
import sqlite3

import discord
from discord.webhook.async_ import async_context

from bot import Bot
from gateway_search_peer import loopback, require
from gateway_search_trial import Responses, add_members


JOINED = '2023-11-14T22:13:20.000000+00:00'
GUIDE = '請先完成入群守則，再喺原歡迎卡按「我是人類」。'
DENY = '暫時未能查回指引。'


def pending(path, guild, member, joined, message):
    # Only read this join's receipt, never re-arm a public send or mark it read.
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            state = db.execute("""SELECT state FROM welcome_reminder
                                  WHERE guild=? AND member=? AND joined=? AND message=?""",
                               (guild, member, joined, message)).fetchone()
            return state in (('reserved',), ('needs_review',))
    except sqlite3.Error:
        return False


class WelcomeLookup(discord.ui.View):
    def __init__(self, path, resolve):
        super().__init__(timeout=None)
        self.path = path
        self.resolve = resolve

    @discord.ui.button(label='查回入群指引', custom_id='fixture:welcome:lookup')
    async def lookup(self, interaction, button):
        actor, card = interaction.user, interaction.message
        answer = DENY
        if (interaction.guild_id == 1 and interaction.channel_id == 72 and not actor.bot
                and card and card.author.id == interaction.client.user.id
                and card.webhook_id is None and actor.joined_at is not None):
            joined = actor.joined_at.isoformat(timespec='microseconds')
            key = (interaction.guild_id, actor.id, joined, card.id)
            if (await asyncio.to_thread(pending, self.path, *key)
                    and await self.resolve(*key) is True):
                answer = GUIDE
        await interaction.response.send_message(answer, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


async def exercise_lookup(folder, boundary):
    path = folder / 'community_stats.sqlite3'
    require((folder / 'dual-fixture').exists() and path.is_file(), 'fixture missing')
    allowed = True
    current_join = JOINED
    reading, resume = asyncio.Event(), asyncio.Event()
    resume.set()

    async def resolve(guild, member, joined, message):
        # Synthetic current membership, original message and effective permission.
        reading.set()
        await resume.wait()
        return (guild, member, joined, message) == (1, 100, current_join, 710) and allowed

    callbacks = Responses()
    ctx = async_context.set(callbacks)
    try:
        async with Bot() as bot:
            actor, other, *_ = add_members(bot)
            actor = dict(actor, joined_at=JOINED)
            other = dict(other, joined_at=JOINED)
            view = WelcomeLookup(path, resolve)
            bot.add_view(view)
            author = dict(id='99', username='synthetic', avatar=None, discriminator='0', bot=True)
            card = dict(id='710', channel_id='72', type=0, tts=False, content='fixture',
                        author=author, components=view.to_components(), flags=0)
            button = dict(component_type=2, custom_id=view.children[0].custom_id)
            async with loopback(bot) as (peer, gateway, reader):
                async def click(who, expected=DENY, **changes):
                    payload = await callbacks.send(peer, who, 3, button, message=dict(card, **changes))
                    data = payload['data']
                    require(payload['type'] == 4 and data['flags'] == 64
                            and data['content'] == expected and data['allowed_mentions'] == {'parse': []},
                            'wrong or nonprivate lookup result')

                uncertain = boundary in ('reserved', 'accepted')
                await click(other)
                await click(actor, id='711')
                await click(actor, channel_id='73')
                await click(actor, author=dict(author, id='98'))
                allowed = None
                await click(actor)
                if uncertain:
                    reading.clear()
                    resume.clear()
                    allowed = True
                    async with asyncio.TaskGroup() as group:
                        group.create_task(click(actor))
                        async with asyncio.timeout(1):
                            await reading.wait()
                        allowed = False
                        resume.set()
                allowed = False
                await click(actor)
                allowed = True
                current_join = '2023-11-15T22:13:20.000000+00:00'
                await click(actor)
                await click(dict(actor, joined_at=current_join))
                current_join = JOINED
                await asyncio.gather(click(actor, GUIDE if uncertain else DENY), click(other))
                await peer.check(gateway, reader, len(callbacks.starts))
                require(len(callbacks.sent) == 10 + int(uncertain)
                        and not callbacks.duplicates, 'lookup duplicates')
            view.stop()
    finally:
        async_context.reset(ctx)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        require(db.execute('SELECT * FROM welcome_reminder').fetchall()
                == [(1, 100, JOINED, 710, 'reserved' if uncertain else 'sent')], 'receipt changed')
    print('LOOKUP', boundary, 'private_guide', int(uncertain),
          'denied', len(callbacks.sent) - int(uncertain), 'resends 0 mutations 0', flush=True)
