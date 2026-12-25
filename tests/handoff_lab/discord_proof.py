"""Real discord.py, local HTTP only. No login, Discord host, historical scan or send on recovery."""
import asyncio
from contextlib import closing
from contextvars import ContextVar
from copy import deepcopy
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from aiohttp import web
import discord

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
from effects import Effects, GUILD, JOINED
from limits import inspect, require
from restore import existing

BOT, CHANNEL, MEMBER = 701, 72, 2
WELCOME = 1002
ROW = GUILD, MEMBER, JOINED, WELCOME
NONCE = f'c9wr:{WELCOME}'
LINK = f'https://discord.com/channels/{GUILD}/{CHANNEL}/{WELCOME}'
BODY = f'<@{MEMBER}>\n-# [打開歡迎卡]({LINK})'
ROUTE = f'/channels/{CHANNEL}/messages'
# Only a scoped, single-operation guard. Other requests retain SDK behaviour.
attempt = ContextVar('reminder_attempt', default=None)


def user(uid, bot=False):
    return dict(id=str(uid), username='fixture', discriminator='0', avatar=None, bot=bot)


def json_reply(data, **options):
    return web.Response(body=json.dumps(data).encode(), content_type='application/json', **options)


REST_VARIANTS = ('channel', 'guild', 'missing-channel', 'null-guild', 'omit-guild')
LOOKUPS = ('403', '404', 'stored-id', 'wrong-id') + tuple('get-' + k for k in REST_VARIANTS)


class InvalidDestination(Exception):
    """The raw REST response must agree with the request before SDK hydration."""


def checked_parser(parse):
    def create_message(*, channel, data):
        if (data.get('channel_id') != str(CHANNEL)
                or data.get('guild_id', str(GUILD)) != str(GUILD)):
            raise InvalidDestination
        return parse(channel=channel, data=data)

    return create_message


def rest_reply(case, method, original):
    msg = deepcopy(original)
    if case == method + '-channel':
        msg['channel_id'] = str(CHANNEL+1)
    elif case == method + '-guild':
        msg['guild_id'] = str(GUILD+1)
    elif case == method + '-missing-channel':
        del msg['channel_id']
    elif case == method + '-null-guild':
        msg['guild_id'] = None
    elif case == method + '-omit-guild':
        del msg['guild_id']
    return json_reply(msg)


class LocalHTTP:
    """Two deliberately different nonce lifetimes, not a measurement of Discord's TTL."""
    def __init__(self, case):
        self.case = case
        self.posts, self.created, self.gets = [], [], []
        self.blocked = 0

    async def respond(self, request):
        if request.method == 'GET':
            self.gets.append(request.path)
            if self.case in ('403', '404'):
                return json_reply({'message': 'unavailable'}, status=int(self.case))
            msg = deepcopy(self.created[0])
            msg.pop('nonce', None)  # never require a historical nonce
            if self.case == 'wrong-id':
                msg['id'] = '9999'
            return rest_reply(self.case, 'get', msg)
        data = await request.json()
        self.posts.append(data)
        if self.case == 'redirect':
            return web.Response(status=307, headers={'Location': ROUTE})
        if self.case == 'rate-limit':
            return json_reply(dict(retry_after=0.01, **{'global': False}),
                                     headers={'Via': 'lab'}, status=429)
        if self.case == 'not-accepted':
            return json_reply({}, status=502)
        if self.created and self.case == 'window-open':
            return json_reply(self.created[0])
        # With no retention, even an identical second POST can create another message.
        msg = dict(id=str(2000+len(self.created)), nonce=data['nonce'], guild_id=str(GUILD),
                   channel_id=str(CHANNEL), author=user(BOT, True), content=data['content'],
                   mentions=[user(MEMBER)], mention_everyone=False, mention_roles=[],
                   type=0, embeds=[], attachments=[], tts=False, pinned=False, flags=0)
        self.created.append(msg)
        if self.case == 'rest-no-nonce':
            return json_reply({k: v for k, v in msg.items() if k != 'nonce'})
        if self.case.startswith('post-') or self.case in LOOKUPS:
            return rest_reply(self.case, 'post', msg)
        if len(self.posts) == 1 and self.case != 'ok':
            return json_reply({}, status=502)
        return json_reply(msg)


def trace_for(base, http):
    trace = aiohttp.TraceConfig()

    async def start(session, context, params):
        url = str(params.url)
        if params.method == 'GET' and url == base + ROUTE + '/2000':
            return
        require(params.method == 'POST' and url == base + ROUTE, 'unexpected HTTP route')
        budget = attempt.get()
        if budget is not None:
            if budget['used']:
                http.blocked += 1
                raise TimeoutError('do not replay a reminder POST')
            budget['used'] = True

    async def redirect(session, context, params):
        http.blocked += 1
        raise TimeoutError('never follow redirects in the lab')

    trace.on_request_redirect.append(redirect)
    trace.on_request_start.append(start)
    return trace


def observe(path, message, *, known_id=None, direct=False):
    """Record only matching creation evidence. A Gateway event needs its nonce."""
    if (getattr(message.guild, 'id', None) != GUILD or message.channel.id != CHANNEL
            or message.author.id != BOT or not message.author.bot or message.webhook_id is not None
            or message.type != discord.MessageType.default or message.content != BODY
            or message.mention_everyone or message.raw_role_mentions
            or [u.id for u in message.mentions] != [MEMBER] or message.id <= WELCOME):
        return False
    if known_id is not None and message.id != known_id:
        return False
    if message.nonce != NONCE and not (message.nonce is None and (known_id is not None or direct)):
        return False
    with closing(existing(path)) as db, db:
        db.execute("""INSERT OR IGNORE INTO proofs
            SELECT guild,member,joined,message,? FROM welcome_reminder
            WHERE (guild,member,joined,message)=(?,?,?,?) AND state IN ('reserved','needs_review','sent')""",
                   (message.id, *ROW))
    return True


def reconcile(path):
    # A second, conflicting creation is not a single verified receipt.
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        ids = db.execute("""SELECT created FROM proofs
                    WHERE (guild,member,joined,message)=(?,?,?,?)""", ROW).fetchall()
        state = 'sent' if len(ids) == 1 else 'needs_review'
        db.execute("""UPDATE welcome_reminder SET state=?
            WHERE (guild,member,joined,message)=(?,?,?,?) AND state IN ('reserved','needs_review','sent')""",
                   (state, *ROW))


class Trial(Effects):
    async def prepare(self, bot, member, joined, message):
        require((GUILD, member, self.q._key(joined), message) == ROW, 'unrelated welcome')
        return SimpleNamespace(guild=self.channel.guild, id=CHANNEL, send=self.deliver), BODY, None

    async def deliver(self, *args, **kwargs):
        token = attempt.set({'used': False} if self.guarded else None)
        try:
            msg = await self.channel.send(*args, **kwargs)
            if self.http.case in LOOKUPS:
                with closing(existing(self.q.STATS_DB)) as db, db:
                    db.execute('INSERT INTO pending_lookup VALUES(?,?,?,?,?)', (*ROW, msg.id))
                raise TimeoutError('interrupted before final confirmation')
            if not observe(self.q.STATS_DB, msg, direct=True):
                raise TimeoutError('receipt did not match')
        except InvalidDestination as exc:
            raise TimeoutError('unverified REST destination') from exc
        except TimeoutError:
            raise
        except Exception as exc:
            self.unexpected = exc
            raise
        finally:
            attempt.reset(token)


def state(path):
    with closing(existing(path)) as db:
        return db.execute('SELECT state FROM welcome_reminder').fetchone()[0]


def gateway_payload(case, original):
    msg = deepcopy(original)
    if case == 'wrong-author':
        msg['author'] = user(BOT+1, True)
    elif case == 'webhook':
        msg['webhook_id'] = '42'
    elif case == 'wrong-member':
        msg['mentions'] = [user(MEMBER+1)]
    elif case == 'wrong-card':
        msg['content'] = BODY.replace('1002', '1003')
    elif case == 'wrong-channel':
        msg['channel_id'] = '73'
    elif case == 'no-nonce':
        del msg['nonce']
    elif case == 'wrong-nonce':
        msg['nonce'] = 'c9wr:1003'
    return msg


async def exercise(case, guarded, base, http, path):
    lab = Trial(HERE.parents[2], path)
    lab.http, lab.guarded = http, guarded
    client = discord.Client(intents=discord.Intents.none(), http_trace=trace_for(base, http))
    conn = client._connection
    # send and fetch supply their requested channel to the SDK constructor.
    # Validate the wire fields first, only on this trial's private client.
    conn.create_message = checked_parser(conn.create_message)
    guild = discord.Guild(data=dict(id=str(GUILD), roles=[], name='lab',
                          channels=[dict(id=str(CHANNEL), name='fixture', type=0, position=0)]), state=conn)
    conn._add_guild(guild)
    lab.channel = guild.get_channel(CHANNEL)
    dbpath = lab.q.STATS_DB
    lab.seed([MEMBER])
    with closing(existing(dbpath)) as db, db:
        for table in ('proofs', 'pending_lookup'):
            db.execute(f"""CREATE TABLE {table}(guild,member,joined,message,created,
                        PRIMARY KEY(guild,member,joined,message,created))""")
    # Inject only an unauthenticated session with the client's actual trace.
    # Route.BASE and the entire interpreter are private to this lab.
    require(client.http.token is None and discord.__version__ == '2.7.1', 'unexpected client')
    client.http._global_over = asyncio.Event()
    client.http._global_over.set()
    async with aiohttp.ClientSession(trace_configs=[client.http.http_trace],
                                     trust_env=False) as session:
        client.http._HTTPClient__session = session
        require(await lab.queue().process_next() == 0, 'no reminder')
        if hasattr(lab, 'unexpected'):
            raise lab.unexpected
        before = state(dbpath)
        if (case.startswith('wrong-') and case != 'wrong-id') or case in (
                'gateway', 'webhook', 'no-nonce', 'conflicting'):
            parsed = []
            conn.dispatch = lambda event, msg: parsed.append(msg) if event == 'message' else None
            payload = gateway_payload(case, http.created[0])
            conn.parse_message_create(payload)
            conn.parse_message_create(deepcopy(payload))
            if case == 'conflicting':
                conn.parse_message_create(dict(payload, id='2001'))
            require(len(parsed) >= 2, 'gateway parser skipped')
            for msg in parsed:
                observe(dbpath, msg)
                reconcile(dbpath)  # exercise a conflict after earlier positive evidence

        # Reopen the receipt database. A GET is allowed only for an already captured ID.
        with closing(existing(dbpath)) as db:
            pending = db.execute('SELECT created FROM pending_lookup WHERE (guild,member,joined,message)=(?,?,?,?)',
                                 ROW).fetchone()
        if pending:
            try:
                msg = await lab.channel.fetch_message(pending[0])
            except (discord.Forbidden, discord.NotFound, InvalidDestination):
                pass
            else:
                observe(dbpath, msg, known_id=pending[0])
        for _ in range(2):
            reconcile(dbpath)
            lab.seed([MEMBER])
            require(await lab.queue().process_next() is None, 'reminder rearmed')
        return before, state(dbpath)


CASES = ['window-open', 'window-expired', 'guarded-expired', 'ok', 'rest-no-nonce', 'not-accepted',
             'rate-limit', 'redirect', 'gateway', 'stored-id', '403', '404', 'wrong-id', 'wrong-author',
             'webhook', 'wrong-member', 'wrong-channel', 'wrong-card', 'no-nonce', 'wrong-nonce',
             'conflicting']
CASES.extend(method + '-' + k for method in ('post', 'get') for k in REST_VARIANTS)


async def run(case):
    require(0 < len('c9wr:' + str(2**64-1)) <= 25, 'nonce too long')
    guarded = not case.startswith('window-')
    http = LocalHTTP(case)
    app = web.Application()
    app.router.add_route('*', '/{tail:.*}', http.respond)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    sock = socket.socket()
    try:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        await web.SockSite(runner, sock).start()
        base = f'http://127.0.0.1:{port}'
        with tempfile.TemporaryDirectory(prefix='discord-proof-') as tmp, patch.object(
                discord.http.Route, 'BASE', base):
            before, final = await exercise(case, guarded, base, http, Path(tmp))
    finally:
        await runner.cleanup()
        sock.close()
    get = case in LOOKUPS
    raw = 1 if guarded else 2
    created = 0 if case in ('not-accepted', 'rate-limit', 'redirect') else 2 if case == 'window-expired' else 1
    direct = case in ('window-open', 'window-expired', 'ok', 'rest-no-nonce', 'post-omit-guild')
    sent = direct or case in ('gateway', 'stored-id', 'get-omit-guild')
    require(len(http.posts) == raw and len(http.created) == created, 'wire count')
    require(all(p == http.posts[0] and p['nonce'] == NONCE and p['enforce_nonce'] is True
                and p['allowed_mentions'] == {'parse': [], 'users': [MEMBER]}
                for p in http.posts), 'SDK payload')
    require(http.gets == ([ROUTE + '/2000'] if get else []), 'unexpected read')
    require(http.blocked == int(not direct and not get and not case.startswith('post-')), 'unexpected retry')
    require(before == ('sent' if direct else 'needs_review'), 'initial outcome')
    require(final == ('sent' if sent else 'needs_review'), 'false confirmation or lost proof')
    print('PROOF', case, 'post', raw, 'created', created, 'blocked', http.blocked,
          'get', len(http.gets), 'before', before, 'after', final, flush=True)


if __name__ == '__main__':
    if sys.argv[1:] in (['local'], ['linux']):
        linux = sys.argv[1] == 'linux'
        if linux:
            inspect()
        for case in CASES:
            # Each interpreter binds its own synthetic storage and reminder callbacks.
            subprocess.run([sys.executable, '-IB', str(HERE), 'trial', case],
                           stdin=subprocess.DEVNULL, env={'LANG': 'C.UTF-8'}, check=True, timeout=8)
        if linux:
            inspect()
        print('PROOF_RESULT sdk', discord.__version__, 'cases', len(CASES),
              'guarded', len(CASES)-2, 'guarded_duplicates 0 false_confirmations 0', flush=True)
    elif len(sys.argv) == 3 and sys.argv[1] == 'trial' and sys.argv[2] in CASES:
        asyncio.run(run(sys.argv[2]))
    else:
        raise SystemExit('Select local or linux')
