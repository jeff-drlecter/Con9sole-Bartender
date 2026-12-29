"""Offline SDK owner for the supervised crash experiment. No login or real data."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

from discord.webhook.async_ import async_context

from bot import Bot
from cogs.menu import Menu
from features.menu_search import MenuSearchModal
from features.menu_views import QuickBarView
from gateway_search_pair import Cached, Pair
from gateway_search_peer import connect, require
from gateway_search_trial import add_members


def emit(kind, *values):
    print(json.dumps([kind, *values], separators=(',', ':')), flush=True)


class Receipts:
    """Synthetic single-owner journal. No message bodies, queries or credentials."""
    def __init__(self, db, fault):
        self.db = db
        self.fault = fault
        self.active = set()
        self.submits = {}
        db.executescript("""
            CREATE TABLE IF NOT EXISTS forms (form TEXT PRIMARY KEY, field TEXT, actor TEXT);
            CREATE TABLE IF NOT EXISTS attempts (iid TEXT PRIMARY KEY);
        """)

    def install(self, bot, cog):
        for form, field, _ in self.db.execute('SELECT * FROM forms'):
            modal = MenuSearchModal(cog, ranker=cog.search_ranker)
            modal.custom_id = form
            modal.query.custom_id = field
            bot._connection.store_view(modal)

        def parse(data):
            iid = data['id']
            actor = data['member']['user']['id']
            require(data['guild_id'] == '1' and actor == '100', 'unexpected fixture')
            if iid in self.active or self.db.execute(
                    'SELECT 1 FROM attempts WHERE iid=?', (iid,)).fetchone():
                emit('suppressed', iid)
                return
            if data['type'] == 5:
                form = data['data']['custom_id']
                require(self.db.execute('SELECT 1 FROM forms WHERE form=? AND actor=?',
                                        (form, actor)).fetchone(), 'unknown form')
                self.submits[iid] = form
            self.active.add(iid)
            bot._connection.parse_interaction_create(data)
        return parse

    async def interrupt(self, where, iid):
        if self.fault == where:
            emit('interrupt', where, iid)
            await asyncio.Event().wait()  # supervisor kills this process at the boundary

    async def execute_webhook(self, *args, **kwargs):
        emit('unexpected-followup')
        raise AssertionError('unexpected followup')

    async def create_interaction_response(self, interaction_id, token, *, params, **kwargs):
        iid, payload = str(interaction_id), params.payload
        require(token == 'fixture-' + iid and iid in self.active, 'crossed fixture')
        submit = payload['type'] == 4
        if submit:
            await self.interrupt('before-claim', iid)
        if submit and self.fault == 'separate-sender':
            # No local claim. The surviving sender takes sole responsibility for
            # this synthetic response, before any attempt can be recorded.
            emit('offer', iid, self.submits[iid], payload)
            await self.interrupt('separate-sender', iid)
        with self.db:
            self.db.execute('INSERT INTO attempts VALUES (?)', (iid,))
            if submit:
                self.db.execute('DELETE FROM forms WHERE form=?', (self.submits.pop(iid),))
            else:
                require(payload['type'] == 9, 'wrong response type')
                form = payload['data']
                row, = form['components']
                field = row['component'] if 'component' in row else row['components'][0]
                self.db.execute('INSERT INTO forms VALUES (?, ?, ?)',
                                (form['custom_id'], field['custom_id'], '100'))
        if submit:
            await self.interrupt('claimed-unsent', iid)
        emit('reply', iid, payload)
        if submit:
            await self.interrupt('accepted-no-ack', iid)
        self.active.remove(iid)
        return {'interaction': {'id': iid, 'type': payload['type'],
                                'response_message_id': str(interaction_id + 5000)}}


async def run(port, fault):
    route = Pair()
    with closing(sqlite3.connect(Path(os.environ['DRINK_DATA_DIR']) / 'synthetic.sqlite3')) as db:
        adapter = Receipts(db, fault)
        ctx = async_context.set(adapter)
        try:
            async with Bot() as bot:
                add_members(bot)
                with patch('cogs.menu.init_stats_db'):
                    cog = Menu(bot, search_ranker=route)
                bot.add_view(QuickBarView(cog))
                parser = adapter.install(bot, cog)
                async with connect(bot, port, parser) as (_, receiver):
                    emit('connected', os.getpid())
                    require(await route.old.prepare() and await route.promote(Cached()), 'startup')
                    emit('ready', route.old._worker.pid, route.current._worker.pid)
                    if fault.startswith('dual-'):
                        from gateway_dual_effects import voice
                        boundary = fault.removeprefix('dual-')
                        await asyncio.to_thread(voice, boundary)
                        emit('xp', boundary)
                    await receiver
        finally:
            await route.close()
            async_context.reset(ctx)


if __name__ == '__main__':
    asyncio.run(run(int(sys.argv[1]), sys.argv[2]))
