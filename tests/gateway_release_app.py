"""Entrypoint inside each disposable app archive. Fixture inputs, zero network I/O."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

import discord
from discord.webhook.async_ import async_context

from bot import Bot
from cogs.menu import Menu
from features.menu_search import MenuSearchModal, _matches
from features.menu_views import QuickBarView
from features.search_handoff import TERMS, LANGUAGES
from revision import VERSION, PROTOCOL


def emit(*data):
    print(json.dumps(data, separators=(',', ':')), flush=True)


class Ranker:
    def __init__(self):
        self.table = {}
        if VERSION == 'B':
            self.table = {(term, code): _matches(term, code) for code in LANGUAGES for term in TERMS}

    async def lookup(self, text, code):
        if (text, code) in self.table:
            return self.table[text, code]
        return _matches(text, code)


class Capture:
    """Compute an SDK response, never deliver one from a replaceable process."""
    async def create_interaction_response(self, iid, token, *, params, **kwargs):
        if iid != self.request or token != 'fixture' or self.reply.done():
            raise AssertionError('wrong request')
        self.reply.set_result(params.payload)
        return {'interaction': {'id': str(iid), 'type': 5 if params.payload['type'] == 4 else 3,
                                'response_message_id': str(iid+5000)}}


async def run():
    for module in ('bot', 'cogs.menu', 'features.menu_search'):
        location = Path(sys.modules[module].__file__)
        if location.suffix != '.pyc' or not location.is_relative_to(Path(sys.argv[0])):
            raise RuntimeError('unexpected application source')
    capture = Capture()
    async_context.set(capture)
    async with Bot() as bot:
        state = bot._connection
        state.user = discord.ClientUser(state=state, data=dict(
            id='99', username='synthetic', avatar=None, discriminator='0', bot=True))
        actors = {str(uid): dict(user=dict(id=str(uid), username='fixture', avatar=None, discriminator='0'),
                                 roles=[], joined_at=None, flags=0) for uid in range(100, 124)}
        state._guilds[1] = discord.Guild(state=state, data=dict(
            id='1', name='fixture', owner_id='999', members=list(actors.values()),
            roles=[dict(id='1', name='@everyone', permissions='0')]))
        ranker = Ranker()
        with patch('cogs.menu.init_stats_db'):
            cog = Menu(bot, search_ranker=ranker)
        bot.add_view(QuickBarView(cog))
        matrix = [[m.path for m in await ranker.lookup(q, c)] for q in TERMS for c in LANGUAGES]
        emit('ready', PROTOCOL, VERSION, os.getpid(),
             hashlib.sha256(Path(sys.argv[0]).read_bytes()).hexdigest(), matrix)
        for line in sys.stdin:
            iid, kind, data, uid = json.loads(line)
            actor = actors[uid]
            if kind == 5:
                # The supervisor already verified the actor, form, field and single use.
                modal = MenuSearchModal(cog, ranker=ranker)
                modal.custom_id = data['custom_id']
                modal.query.custom_id = data['components'][0]['components'][0]['custom_id']
                state.store_view(modal)
            capture.request = int(iid)
            capture.reply = asyncio.get_running_loop().create_future()
            state.parse_interaction_create(dict(id=iid, type=kind, application_id='99', version=1,
                token='fixture', attachment_size_limit=1024, guild_id='1', member=actor, data=data))
            payload = await asyncio.wait_for(capture.reply, 1)
            emit('proposal', VERSION, os.getpid(), iid, uid, payload)


if __name__ == '__main__':
    asyncio.run(run())
