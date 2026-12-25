"""Kill only disposable senders. Keep the receipt authority outside their lifecycle."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Barrier
import time

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
from effects import Effects, GUILD, JOINED
from limits import inspect, MIB, require
from receipts import Receiver, reconcile, submit
from restore import existing, stage_notice, startup

CHANNEL = 72
MEMBER = 2
ROW = GUILD, MEMBER, JOINED, 1002
IDENTITY = (*ROW, CHANNEL)

# Faults and expected counts belong only to the observer, never the child.
# initial barrier, second barrier, raw submit RPCs, acceptances, terminal local status
CASES = {
    'prepared':       ('prepared', None, 1, 1, 'sent'),
    'registered':     ('registered', None, 1, 1, 'sent'),
    'delayed-loses':  ('delayed', None, 2, 1, 'sent'),
    'delayed-wins':   ('delayed', None, 1, 1, 'sent'),
    'lost-ack':       ('lost-ack', None, 1, 1, 'sent'),
    'ack-read':       ('ack-read', None, 1, 1, 'sent'),
    'receipt-open':   ('during-accepted', None, 1, 1, 'sent'),
    'receipt-commit': ('committed', None, 1, 1, 'sent'),
    'seal-interrupt': ('registered', 'during-sealed', 1, 1, 'sent'),
    'ack-interrupt':  ('lost-ack', 'during-accepted', 1, 1, 'sent'),
    'revoked':        ('registered', None, 0, 0, 'skipped'),
    'later-proof':    ('lost-ack', None, 1, 1, 'sent'),
    'unavailable':    ('registered', None, 0, 0, 'needs_review'),
    'missing':        ('registered', None, 0, 0, 'needs_review'),
    'wrong-guild':    ('lost-ack', None, 1, 1, 'needs_review'),
    'wrong-join':     ('registered', None, 0, 0, 'needs_review'),
    'wrong-card':     ('lost-ack', None, 1, 1, 'needs_review'),
    'wrong-member':   ('lost-ack', None, 1, 1, 'needs_review'),
    'wrong-channel':  ('registered', None, 0, 0, 'needs_review'),
    'bad-id':         ('lost-ack', None, 1, 1, 'needs_review'),
    'stale-seal':     ('registered', 'lost-ack', 1, 1, 'needs_review'),
}


class Sender(Effects):
    def __init__(self, pipe, first):
        self.pipe = pipe
        super().__init__(HERE.parents[2], Path.cwd(), initialize=first)

    def rpc(self, op, key):
        self.pipe.write(json.dumps([op, key]).encode() + b'\n')
        self.pipe.flush()
        reply = json.loads(self.pipe.readline())
        if reply == 'timeout':
            raise TimeoutError
        return reply

    def checkpoint(self, point):
        require(self.rpc('barrier', point) == 'ok', 'unacknowledged checkpoint')

    async def prepare(self, bot, member, joined, message):
        channel, content, view = await super().prepare(bot, member, joined, message)
        row = self.q.Welcome(channel.guild.id, member, self.q._key(joined), message)
        await asyncio.to_thread(stage_notice, self.q.STATS_DB, row)

        async def deliver(target, *, view, nonce, allowed_mentions):
            require(target == member and nonce == f'c9wr:{message}' and
                    allowed_mentions.to_dict()['users'] == [target], 'wrong notification')
            self.checkpoint('prepared')
            await asyncio.to_thread(submit, self.q.STATS_DB, row, channel.id, self.rpc, self.checkpoint)

        channel.send = deliver
        return channel, content, view


async def worker(pipe, first):
    app = Sender(pipe, first)
    app.checkpoint('ready')
    if first:
        app.seed([MEMBER])
        await app.queue().process_next()
    else:
        await asyncio.to_thread(reconcile, app.q.STATS_DB, GUILD, CHANNEL, app.rpc, app.checkpoint)
        await startup(app.ledger, app.q.STATS_DB, app.queue(), GUILD)
    app.checkpoint('done')


class Observer:
    def __init__(self, root, case):
        self.data = root / 'worker'
        self.data.mkdir()
        self.receiver = root / 'receiver.db'
        self.case = case
        self.calls = 0
        self.lookups = 0
        self.deferred = None
        self.previous = None
        self.rejections = 0

    def handle(self, op, key, fault):
        # Only the receiver knows delivery outcomes. Reopen its DB on every RPC.
        receiver = Receiver(self.receiver)
        require(tuple(key[:5]) == IDENTITY, 'wrong recipient or route')
        if op == 'open':
            return receiver.request(op, key)
        if op == 'submit':
            self.calls += 1
            if fault == 'delayed':
                self.deferred = key
                return 'kill'
            receipt = receiver.request(op, key)
            require(receipt[0] == 'accepted', 'unexpected duplicate submit')
            return 'kill' if fault == 'lost-ack' else receipt
        require(op == 'resolve', 'unknown sender operation')
        self.lookups += 1
        if self.case == 'unavailable' or (self.case == 'later-proof' and self.lookups == 1):
            return 'timeout'
        if self.case == 'missing':
            return receiver.request(op, [*key[:-1], key[-1]+100])
        if self.case == 'delayed-wins' and self.deferred:
            require(receiver.request('submit', self.deferred)[0] == 'accepted', 'late acceptance')
            self.deferred = None
        if self.case == 'stale-seal' and self.previous:
            require(self.previous[-2] != key[-1], 'attempt key reused')
            return self.previous
        reply = receiver.request(op, key)
        if self.case == 'stale-seal':
            require(reply[0] == 'sealed', 'expected first seal')
            self.previous = reply
        bad_field = {'wrong-guild': 1, 'wrong-member': 2, 'wrong-join': 3,
                     'wrong-card': 4, 'wrong-channel': 5}.get(self.case)
        if bad_field:
            reply[bad_field] += 'x' if bad_field == 3 else 1
        if self.case == 'bad-id':
            reply[-1] = True  # bool must not stand in for a delivery ID
        return reply

    def run(self, first, fault, linux):
        parent, child = socket.socketpair()
        start = time.monotonic()
        command = [sys.executable, '-IB', str(HERE), 'worker', str(child.fileno()),
                   'first' if first else 'restart']
        env = {'LANG': 'C.UTF-8', 'TMPDIR': str(self.data.parent.parent)}
        with parent, child, subprocess.Popen(command, cwd=self.data, env=env,
                pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL) as proc:
            child.close()
            parent.settimeout(8)
            try:
                with parent.makefile('rwb') as pipe:
                    while True:
                        op, key = json.loads(pipe.readline())
                        if op == 'barrier':
                            if key == 'ready' and linux:
                                current = Path('/sys/fs/cgroup/memory.current')
                                padding = b'x' * max(0, 180*MIB - int(current.read_text()))
                                require(int(current.read_text()) >= 175*MIB, 'missing pressure')
                            reply = 'kill' if key == fault else 'ok'
                        else:
                            reply = self.handle(op, key, fault)
                        if reply == 'kill':
                            require(fault is not None, 'unexpected death')
                            proc.kill()
                            require(proc.wait(timeout=5) == -signal.SIGKILL, 'expected SIGKILL')
                            return
                        pipe.write(json.dumps(reply).encode() + b'\n')
                        pipe.flush()
                        if op == 'barrier' and key == 'done':
                            require(fault is None, 'failed to reach crash point')
                            elapsed = (time.monotonic() - start) * 1000
                            require(proc.wait(timeout=5) == 0, 'abnormal recovery exit')
                            return elapsed
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def verify(self, expected_state, count):
        with closing(existing(self.receiver)) as remote:
            require(remote.execute('PRAGMA integrity_check').fetchone() == ('ok',), 'receiver integrity')
            received = remote.execute("""SELECT guild,member,joined,message,channel,ticket,id
                FROM accepted JOIN inbox USING(ticket) WHERE status='accepted' AND id=delivery""").fetchall()
            require(remote.execute('SELECT COUNT(*) FROM accepted').fetchone() == (count,)
                    and len(received) == count and all(r[:5] == IDENTITY for r in received),
                    'missing, duplicated or misdirected delivery')
        with closing(existing(self.data / 'stats.sqlite3')) as db:
            require(db.execute('PRAGMA integrity_check').fetchone() == ('ok',), 'sender integrity')
            require(db.execute('SELECT * FROM welcome_reminder').fetchall() ==
                    [(*ROW, expected_state)], 'wrong local state')
            confirmed = db.execute("""SELECT guild,member,joined,message,channel,ticket,delivery
                FROM sender_receipt WHERE status='accepted'""").fetchall()
            require(confirmed == (received if expected_state == 'sent' else []), 'false receipt')


def scenario(case, linux):
    first, second, calls, count, state = CASES[case]
    with tempfile.TemporaryDirectory(prefix='c932-sender-') as tmp:
        observer = Observer(Path(tmp).resolve(), case)
        observer.run(True, first, linux)
        if second:
            observer.run(False, second, linux)
        if case == 'revoked':
            with closing(existing(observer.data / 'stats.sqlite3')) as db, db:
                db.execute('CREATE TABLE welcome_verification_used(member_id INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO welcome_verification_used VALUES(?)', (MEMBER,))
        times = []
        for i in range(2):
            times.append(observer.run(False, None, linux))
            if case == 'delayed-loses' and not i:
                # Deliver the original packet only after its replacement is accepted.
                result = Receiver(observer.receiver).request('submit', observer.deferred)
                require(result[0] == 'rejected' and result[-1] == 'sealed', 'old packet not fenced')
                observer.rejections += 1
            observer.verify('needs_review' if case == 'later-proof' and not i else state, count)
            require(observer.calls == calls, 'unexpected number of submit attempts')
        print('SENDER', case, 'kills', 1+int(bool(second)), 'submits', observer.calls,
              'accepted', count, 'state', state, 'late_rejected', observer.rejections,
              'lookups', observer.lookups, 'restore_ms %.2f %.2f' % tuple(times), flush=True)
        if linux:
            inspect()


def race():
    # The two requests start on separate SQLite connections. Either may win.
    with tempfile.TemporaryDirectory(prefix='c932-race-') as tmp, ThreadPoolExecutor(2) as pool:
        path = Path(tmp) / 'inbox.db'
        receiver = Receiver(path)
        trials = 32
        delivered = 0
        for i in range(trials):
            identity = (*ROW[:3], 2000+i, CHANNEL)
            key = (*identity, receiver.request('open', identity))
            barrier = Barrier(2, timeout=3)

            def request(op):
                barrier.wait()
                return receiver.request(op, key)

            ops = ['submit', 'resolve'] if i % 2 else ['resolve', 'submit']
            replies = dict(zip(ops, pool.map(request, ops), strict=True))
            original, proof = replies['submit'], replies['resolve']
            if proof[0] == 'accepted':
                require(original == proof, 'acceptance receipt changed')
                delivered += 1
            else:
                require(proof == ['sealed', *key, None] and original == ['rejected', *key, 'sealed'],
                        'conflicting acceptance and seal')
            require(receiver.request('resolve', key) == proof, 'non-durable decision')
            require(receiver.request('submit', key) == ['rejected', *key, proof[0]], 'late duplicate')
        with closing(existing(path)) as db:
            require(db.execute('SELECT COUNT(*),COUNT(DISTINCT ticket) FROM accepted').fetchone()
                    == (delivered, delivered), 'conflicting external effects')
        print('SENDER_RACE trials', trials, 'accepted', delivered, 'sealed', trials-delivered,
              'conflicts 0', flush=True)


if __name__ == '__main__':
    if sys.argv[1:] in (['linux'], ['local']):
        linux = sys.argv[1] == 'linux'
        if linux:
            inspect()
        race()
        for name in CASES:
            scenario(name, linux)
        print('SENDER_RESULT cases', len(CASES), 'kills', len(CASES)+sum(bool(c[1]) for c in CASES.values()),
              'completed_restarts', 2*len(CASES), 'duplicate_notices 0 false_receipts 0', flush=True)
    elif len(sys.argv) == 4 and sys.argv[1] == 'worker':
        here = Path.cwd()
        require(here.name == 'worker' and here.parent.name.startswith('c932-sender-')
                and here.parent.parent == Path(tempfile.gettempdir()).resolve(), 'isolated folder required')
        with socket.socket(fileno=int(sys.argv[2])) as sock, sock.makefile('rwb') as pipe:
            asyncio.run(worker(pipe, sys.argv[3] == 'first'))
    else:
        raise SystemExit('Select local or linux')
