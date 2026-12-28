"""Synthetic private menu recovery. Never dispatch the old interaction or write its journal."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic
from unittest.mock import AsyncMock, patch

import discord
from discord.webhook.async_ import async_context

from gateway_full_budget import loaded, offline
from gateway_cold_relay import ColdSender, IID, WINDOW
from gateway_search_peer import loopback, require
from gateway_search_trial import Responses, add_members
from gateway_sender import fingerprint

LABEL = '查回上次搜尋 (Beta)'
TTL = 120


def capture(db, parse):
    """Only the first synthetic submission can bind its origin, before handoff."""
    def receive(data):
        if data['id'] == IID and data['type'] == 5:
            actor = data['member']
            form = data['data']['custom_id']
            identity = (data['guild_id'], data['channel_id'], actor['user']['id'], actor['joined_at'])
            require(data['application_id'] == '99' and not actor['user'].get('bot')
                    and all(identity) and int(actor['permissions']) & 1024, 'invalid source')
            with db:
                db.execute('CREATE TABLE IF NOT EXISTS source(iid TEXT PRIMARY KEY, binding TEXT)')
                db.execute("""INSERT OR IGNORE INTO source SELECT ?, ? FROM forms
                              WHERE form=? AND actor=?""",
                           (IID, fingerprint(IID, form, identity), form, identity[2]))
        return parse(data)
    return receive


def read_result(root, identity, clock=monotonic):
    """A separate read-only lifetime. Never extend the initial send window."""
    try:
        card = json.loads((root / 'template.json').read_text())
        uri = (root / 'synthetic.sqlite3').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            row = ColdSender(db, card).record()
            if not row:
                return None
            form, started, _, state = row
            age = clock() - started
            if not (0 <= age < TTL and (state == 'uncertain'
                    or (state in ('queued', 'reserved') and age >= WINDOW))):
                return None
            if not db.execute('SELECT 1 FROM source WHERE iid=? AND binding=?',
                              (IID, fingerprint(IID, form, identity))).fetchone():
                return None
            body = card['data']
            if (card['type'] == 4 and body['flags'] == 64
                    and body['allowed_mentions'] == {'parse': []}):
                return body['content'], started + TTL
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        pass
    return None


def identity(i):
    actor = i.user
    if (not isinstance(actor, discord.Member) or actor.bot or not actor.joined_at
            or not i.guild_id or not i.channel_id or not i.permissions.view_channel):
        return None
    return (str(i.guild_id), str(i.channel_id), str(actor.id),
            actor.joined_at.isoformat(timespec='microseconds'))


class Lookup:
    def __init__(self, root, resolve, source, read=read_result):
        self.root, self.resolve = root, resolve
        self.read = read
        self.active = False
        self.used = False
        self.seen = set()
        self.command_id = source.id
        self.owner = identity(source)

    def bind(self, bar, view):
        # This hook is installed on the isolated private /menu render only.
        if self.used or not self.owner or self.resolve(self.owner) is not True:
            return
        self.offered = self.read(self.root, self.owner)
        if not self.offered:
            return
        self.bar, self.view = bar, view
        button = discord.ui.Button(label=LABEL, style=discord.ButtonStyle.secondary, row=4)
        button.callback = self.press
        view.add_item(button)

    def eligible(self, i, key):
        msg = i.message
        meta = getattr(msg, 'interaction_metadata', None)
        source = getattr(meta, 'user', None)
        return (key and identity(i) == key == self.owner and self.resolve(key) is True
                and i.application_id == i.client.user.id and msg and msg.flags.ephemeral
                and meta and meta.id == self.command_id and meta.type == discord.InteractionType.application_command
                and msg.id and msg.author.id == i.client.user.id
                and msg.webhook_id is None and source and source.id == i.user.id
                and (self.bar.guild, self.bar.channel, self.bar.owner)
                == (i.guild_id, i.channel_id, i.user.id)
                and self.bar.current is self.view and not self.bar.expired())

    async def press(self, i):
        if i.id in self.seen:
            return
        self.seen.add(i.id)
        key = identity(i)
        if self.active or self.used or self.bar.busy or not self.eligible(i, key):
            return await i.response.defer()
        self.active = self.bar.busy = True
        try:
            result = await asyncio.to_thread(self.read, self.root, key)
            if (not result or result != self.offered or not self.eligible(i, key)
                    or monotonic() >= result[1]):
                return await i.response.defer()
            self.used = True
            view = discord.ui.View()
            self.bar.add_back(view)
            await i.response.edit_message(content='上次搜尋（只供本人查閱）\n' + result[0],
                                          attachments=[], embed=None, view=view,
                                          allowed_mentions=discord.AllowedMentions.none())
        finally:
            self.active = self.bar.busy = False


class Clicks(Responses):
    event_base = 200000000000000000
    sequence = 0
    repeat = False
    returns = 0

    async def edit_original_interaction_response(self, application_id, token, *, payload, **kwargs):
        self.returns += 1
        require(self.returns == 1 and application_id == 99 and token == self.back_token
                and self.back_card['flags'] == 64, 'unexpected original edit')
        home = dict(self.back_card, **payload)
        self.returned.set_result(home)
        return home

    async def back(self, peer, actor, message, edit):
        self.repeat = False
        self.returned = asyncio.get_running_loop().create_future()
        self.back_card = dict(message, **edit)
        self.back_token = 'fixture-' + str(200000000000000001 + len(self.starts))
        button = edit['components'][0]['components'][0]
        data = dict(component_type=2, custom_id=button['custom_id'])
        async with asyncio.timeout(1.5):
            ack = await self.event(peer, actor, 3, data, self.back_card)
            home = await self.returned
        labels = [b.get('label') for row in home['components'] for b in row['components']]
        require(ack['type'] == 6 and home['id'] == message['id'] and home['flags'] == 64
                and len(labels) > 1 and LABEL not in labels and not home.get('content'),
                'stale lookup button or wrong private home')

    async def event(self, peer, actor, kind, data, message=None):
        seq = len(self.starts) + 1
        iid = self.event_base + seq
        self.starts[iid] = monotonic()
        self.waiting[iid] = asyncio.get_running_loop().create_future()
        channel = message['channel_id'] if message else '72'
        payload = dict(id=str(iid), type=kind, application_id='99', version=1,
                       attachment_size_limit=1024, token=f'fixture-{iid}', guild_id='1',
                       channel_id=channel, member=actor, data=data,
                       channel=dict(id=channel, type=0, name='fixture', position=0,
                                    permission_overwrites=[]))
        if message is not None:
            payload['message'] = message
        for _ in range(2 if self.repeat else 1):
            self.sequence += 1
            await peer.socket.send_json(dict(op=0, t='INTERACTION_CREATE', s=self.sequence, d=payload))
        async with asyncio.timeout(1.5):
            return await self.waiting[iid]


async def exercise(bot, root, callbacks):
    from features.bar_navigation import BarNavigation
    actor, other, *_ = add_members(bot)
    joined = '2023-11-14T22:13:20.000000+00:00'
    actor = dict(actor, joined_at=joined, permissions='1024')
    other = dict(other, joined_at=joined, permissions='1024')
    key = ('1', '72', '100', joined)
    expected = read_result(root, key)
    allowed = True
    revoke = []

    def resolve(current):
        return current == key and (revoke.pop(0) if revoke else allowed)

    class PrivateBar(BarNavigation):
        def __init__(self, i):
            super().__init__(i)
            self.lookup = Lookup(root, resolve, i)

        def bind_home(self, view):
            super().bind_home(view)
            self.lookup.bind(self, view)

    menu = bot.get_cog('Menu')
    bot.tree.add_command(menu.menu, guild=discord.Object(id=1), override=True)
    async with loopback(bot) as (peer, gateway, reader):
        with (patch('features.bar_navigation.BarNavigation', PrivateBar),
              patch('features.menu_actions.banner_file', return_value=None),
              patch('features.menu_actions.add_member_hint', new_callable=AsyncMock),
              patch('features.menu_actions.record_usage', new_callable=AsyncMock)):
            command = dict(name='menu', type=1, id='555', guild_id='1', options=[])
            opened = await callbacks.event(peer, actor, 2, command)
            unrelated = await callbacks.event(peer, other, 2, command)
            require(unrelated['data']['flags'] == 64 and all(
                b.get('label') != LABEL for row in unrelated['data']['components']
                for b in row['components']), 'lookup disclosed to another user')
        body = opened['data']
        require(opened['type'] == 4 and body['flags'] == 64, 'not a private menu')
        buttons = [b for row in body['components'] for b in row['components'] if b.get('label') == LABEL]
        require(len(buttons) == int(bool(expected)), 'wrong lookup visibility')
        if buttons:
            cmd = str(min(callbacks.sent))
            mid = int(cmd) + 5000
            message = dict(id=str(mid), channel_id='72', type=0, tts=False, content='',
                           author=dict(id='99', username='fixture', avatar=None, discriminator='0', bot=True),
                           interaction_metadata=dict(id=cmd, type=2, user=actor['user'], authorizing_integration_owners={}),
                           components=body['components'], flags=64)
            data = dict(component_type=2, custom_id=buttons[0]['custom_id'])

            async def click(who=actor, **changes):
                return await callbacks.event(peer, who, 3, data, dict(message, **changes))

            async def denied(*args, **kwargs):
                require((await click(*args, **kwargs))['type'] == 6, 'unauthorized lookup')

            await denied(other)
            await denied(dict(actor, permissions='0'))
            await denied(dict(actor, joined_at='2024-01-01T00:00:00.000000+00:00'))
            await denied(channel_id='73')
            await denied(author=dict(message['author'], id='98'))
            await denied(flags=0)
            await denied(interaction_metadata=dict(message['interaction_metadata'], user=other['user']))
            await denied(interaction_metadata=dict(message['interaction_metadata'], id='111'))
            allowed = None
            await denied()
            allowed = True
            # Access is lost while the read is in progress. Do not consume the panel.
            revoke.extend([True, False])
            await denied()
            require(not revoke, 'missing final access check')
            callbacks.repeat = True
            replies = await asyncio.gather(click(), click())
            require(sorted(p['type'] for p in replies) == [6, 7], 'duplicate edit')
            edit, = [p['data'] for p in replies if p['type'] == 7]
            require(edit['content'].endswith(expected[0]) and edit['allowed_mentions'] == {'parse': []}
                    and edit['components'][0]['components'][0]['label'] == '返回主選單', 'unsafe result')
            with (patch('features.menu_actions.banner_file', return_value=None),
                  patch('features.menu_actions.add_member_hint', new_callable=AsyncMock),
                  patch('features.menu_actions.record_usage', new_callable=AsyncMock)):
                await callbacks.back(peer, actor, message, edit)
        await peer.check(gateway, reader, callbacks.sequence)
    kinds = [p['type'] for p in callbacks.sent.values()]
    require(not callbacks.duplicates and len(kinds) == len(callbacks.starts), 'duplicate reply')
    print(json.dumps(dict(edits=kinds.count(7), new_messages=kinds.count(4)-2,
                          replays=callbacks.sequence-len(kinds), returns=callbacks.returns,
                          silent=kinds.count(6), controls=len(buttons))), flush=True)


async def main():
    root = Path(os.environ['DRINK_DATA_DIR'])
    require((root / 'supervisor-fixture').is_file(), 'not a fixture')
    callbacks = Clicks()
    ctx = async_context.set(callbacks)
    try:
        async with loaded() as (bot, _):
            await exercise(bot, root, callbacks)
    finally:
        async_context.reset(ctx)


if __name__ == '__main__':
    import sys
    sys.addaudithook(offline)
    asyncio.run(main())
