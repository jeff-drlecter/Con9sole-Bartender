"""Offline, synthetic, read-only last-result recovery through the SDK after a hard exit."""
import asyncio
from contextlib import closing
from functools import cache
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import tempfile
import threading
from time import monotonic
from unittest.mock import AsyncMock, patch

from gateway_full_budget import check, cpu, loaded, offline, sample, sandbox
from gateway_sender import fingerprint


@cache
def catalog():
    from features.search_handoff import TERMS, LANGUAGES
    from features.menu_search import find_paths
    cards = {}
    for code in LANGUAGES:
        heading = '喺主選單可以咁搵：' if code == 'hk' else '你可以在這些位置找到功能：'
        for term in TERMS:
            paths = find_paths(term, code)
            if paths:
                body = heading + '\n' + '\n'.join('• ' + path for path in paths)
                cards[fingerprint('static', code, body)] = body
    return cards


def initialize(db):
    db.execute("""CREATE TABLE latest(
        owner TEXT PRIMARY KEY, iid INTEGER NOT NULL UNIQUE, started REAL NOT NULL,
        template TEXT NOT NULL, state TEXT NOT NULL, binding TEXT NOT NULL)""")


def retain(db, key, iid, started, code, body):
    # One current slot per scope, ordered by synthetic submission ID, never completion order.
    # An unsupported newer result also invalidates the previous lookup.
    owner = fingerprint('scope', 1, key)
    template = fingerprint('static', code, body)
    state = 'uncertain' if template in catalog() else 'unsupported'
    if state == 'unsupported':
        template = ''
    binding = fingerprint(iid, key, [float(started), template, state])
    with db:
        return db.execute("""INSERT INTO latest VALUES (?,?,?,?,?,?)
            ON CONFLICT(owner) DO UPDATE SET iid=excluded.iid, started=excluded.started,
                template=excluded.template, state=excluded.state, binding=excluded.binding
            WHERE latest.iid < excluded.iid""",
            (owner, iid, started, template, state, binding)).rowcount == 1


def latest(root, key, clock=monotonic):
    from gateway_private_lookup import TTL
    try:
        uri = (root / 'multi.sqlite3').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            row = db.execute('SELECT iid, started, template, state, binding FROM latest WHERE owner=?',
                             (fingerprint('scope', 1, key),)).fetchone()
        if row:
            iid, started, template, state, proof = row
            if (state == 'uncertain' and 0 <= clock() - started < TTL
                    and proof == fingerprint(iid, key, [started, template, state])
                    and template in catalog()):
                return catalog()[template], started + TTL, iid
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass
    return None


def event_id(callbacks, response):
    # Associate by the exact SDK callback object, not by arrival order or equal text.
    iid, = [k for k, v in callbacks.sent.items() if v is response]
    return iid


async def capture(root, peer, actors, callbacks):
    from features.search_handoff import LANGUAGES
    terms = ('公會', '今晚有空', '每日任務', '約局', '排', 'ＢＬＡＣＫＪＡＣＫ',
             'exp', '簽到', '語言設定', 'IG')
    with closing(sqlite3.connect(root / 'multi.sqlite3')) as db:
        initialize(db)
        previous = {}
        oracle = []
        for wave in range(2):
            async def search(n, actor):
                form = await callbacks.open(peer, actor)
                # Include pairs with identical language and text but distinct submissions.
                term = terms[((n % 18) + 3 * wave) % len(terms)]
                body, _ = await callbacks.submit(peer, actor, form, term)
                user = actor['user']['id']
                iid = callbacks.forms[form['custom_id']]
                check(previous.get(user) != body, 'test needs two different results')
                previous[user] = body
                key = ('1', '72', user, actor['joined_at'])
                check(retain(db, key, iid, callbacks.starts[iid], LANGUAGES[n % 3], body), 'lost slot')
                return fingerprint(user, iid, body)
            oracle = await asyncio.gather(*(search(n, a) for n, a in enumerate(actors)))
        check(db.execute("SELECT COUNT(*) FROM latest WHERE state='uncertain'").fetchone()
              == (len(actors),) and len(callbacks.forms) == 2 * len(actors), 'incomplete capture')
        return oracle, len(set(previous.values()))


async def recover(root, bot, peer, actors, callbacks):
    import discord
    from features.bar_navigation import BarNavigation
    from gateway_private_lookup import Lookup, LABEL
    allowed = {('1', '72', a['user']['id'], a['joined_at']) for a in actors}
    panels = {}
    release = threading.Event()

    def read(folder, key):
        # Hold the concurrent worker reads until the second click reaches each busy panel.
        if threading.current_thread() is not threading.main_thread():
            check(release.wait(1.2), 'missing competing clicks')
        return latest(folder, key)

    class PrivateBar(BarNavigation):
        def __init__(self, i):
            super().__init__(i)
            self.lookup = Lookup(root, allowed.__contains__, i, read)
            panels[i.id] = self.lookup

        def bind_home(self, view):
            super().bind_home(view)
            self.lookup.bind(self, view)

    async def open_menu(actor):
        cmd = dict(name='menu', type=1, id='555', guild_id='1', options=[])
        result = await callbacks.event(peer, actor, 2, cmd)
        iid = event_id(callbacks, result)
        check(result['type'] == 4 and result['data']['flags'] == 64, 'expected private home')
        components = result['data']['components']
        button, = [b for row in components for b in row['components'] if b.get('label') == LABEL]
        message = dict(id=str(iid+5000), channel_id='72', type=0, tts=False, content='',
                       author=dict(id='99', username='fixture', avatar=None, discriminator='0', bot=True),
                       interaction_metadata=dict(id=str(iid), type=2, user=actor['user'],
                                                 authorizing_integration_owners={}),
                       components=components, flags=64)
        data = dict(component_type=2, custom_id=button['custom_id'])
        return panels[iid], message, data

    bot.tree.add_command(bot.get_cog('Menu').menu, guild=discord.Object(id=1), override=True)
    with (patch('features.bar_navigation.BarNavigation', PrivateBar),
          patch('features.menu_actions.banner_file', return_value=None),
          patch('features.menu_actions.add_member_hint', new_callable=AsyncMock),
          patch('features.menu_actions.record_usage', new_callable=AsyncMock)):
        menus = await asyncio.gather(*(open_menu(a) for a in actors))

    async def click(n, actor):
        _, message, data = menus[n]
        return await callbacks.event(peer, actor, 3, data, message)

    count = len(actors)
    # Rotate the actual clicker, keeping the original message and its legitimate owner.
    for shift in (1, 18):
        wrong = await asyncio.gather(*(click(n, actors[(n+shift) % count]) for n in range(count)))
        check(all(p['type'] == 6 for p in wrong), 'disclosed a result to another actor')

    callbacks.repeat = True
    pending = [asyncio.create_task(click(n, actor)) for n, actor in enumerate(actors) for _ in range(2)]
    try:
        async with asyncio.timeout(1):
            while sum(t.done() for t in pending) < count:
                await asyncio.sleep(.001)
            check(all(p.active for p in panels.values()) and len(panels) == count, 'no overlap')
    finally:
        release.set()
    results = await asyncio.gather(*pending)
    proofs = []
    for n, actor in enumerate(actors):
        panel, message, _ = menus[n]
        pair = results[2*n:2*n+2]
        check(sorted(r['type'] for r in pair) == [6, 7] and panel.used, 'missing or repeated edit')
        edit, = [r['data'] for r in pair if r['type'] == 7]
        text, _, iid = panel.offered
        check(edit['content'] == '上次搜尋（只供本人查閱）\n' + text
              and edit['allowed_mentions'] == {'parse': []}
              and message['id'] == str(panel.command_id + 5000), 'wrong private edit')
        proofs.append(fingerprint(actor['user']['id'], iid, text))
    return proofs, len(set(p.offered[0] for p in panels.values()))


async def child(stage):
    from discord.webhook.async_ import async_context
    from gateway_private_lookup import Clicks
    from gateway_search_peer import loopback
    from gateway_search_trial import add_members, COUNT

    class Probe(Clicks):
        event_base = 100000000000000000 if stage == 'capture' else Clicks.event_base

        async def send(self, peer, actor, kind, data, *, message=None):
            response = await self.event(peer, actor, kind, data, message)
            if kind == 5:
                self.forms[data['custom_id']] = event_id(self, response)
            return response

    root = Path(os.environ['DRINK_DATA_DIR'])
    check((root / 'multi-fixture').is_file(), 'not a fixture')
    callbacks = Probe()
    callbacks.forms = {}
    token = async_context.set(callbacks)
    try:
        async with loaded() as (bot, _):
            actors = [dict(a, joined_at='2023-11-14T22:13:20.000000+00:00', permissions='1024')
                      for a in add_members(bot)]
            async with loopback(bot) as (peer, gateway, reader):
                if stage == 'capture':
                    result = await capture(root, peer, actors, callbacks)
                else:
                    result = await recover(root, bot, peer, actors, callbacks)
                await peer.check(gateway, reader, callbacks.sequence)
                kinds = [p['type'] for p in callbacks.sent.values()]
                check(not callbacks.duplicates and not callbacks.returns
                      and len(kinds) == len(callbacks.starts), 'duplicate or extra callback')
                if stage == 'recover':
                    check(kinds.count(4) == kinds.count(7) == COUNT and kinds.count(6) == 3*COUNT
                          and callbacks.sequence == 7*COUNT, 'unexpected reply counts')
                else:
                    check(kinds.count(4) == kinds.count(9) == 2*COUNT, 'missing submissions')
                print(json.dumps(result), flush=True)
                if stage == 'capture':
                    await asyncio.Event().wait()
    finally:
        async_context.reset(token)


async def generation(folder, stage):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-m', 'gateway_multi_lookup', stage, env=sandbox(folder),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(20):
            heartbeat = (await proc.stdout.readline()).decode().strip()
            check(heartbeat.startswith('HEARTBEAT '), 'missing heartbeat')
            print('MULTI', stage, heartbeat, flush=True)
            line = await proc.stdout.readline()
            check(line, 'missing child evidence')
            result = json.loads(line)
            if stage == 'capture':
                proc.kill()
                check(await proc.wait() == -signal.SIGKILL, 'capture not killed')
            else:
                check(await proc.wait() == 0 and not await proc.stdout.read(), 'recovery failed')
            return result
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def run():
    start, used = monotonic(), cpu()
    sample('multi_start', start, used)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / 'multi-fixture').touch()
        original = await generation(root, 'capture')
        journal = root / 'multi.sqlite3'
        before = journal.read_bytes()
        actual = await generation(root, 'recover')
        check(journal.read_bytes() == before and actual == original, 'wrong receipt or journal mutation')
        proofs, variants = actual
        check(len(set(proofs)) == len(proofs) == 24 and 10 <= variants < 24, 'fixture diversity')
        sample('multi_restart', start, used)
        print('MULTI verified members 24 searches 48 distinct_texts', variants,
              'overlap 24 wrong_user_denied 48 clicks 48 replays 48 edits 24',
              'mismatch 0 extra_messages 0 duplicate_callbacks 0 journal unchanged', flush=True)


if __name__ == '__main__':
    sys.addaudithook(offline)
    mode = sys.argv[-1]
    asyncio.run(child(mode) if mode in ('capture', 'recover') else run())
