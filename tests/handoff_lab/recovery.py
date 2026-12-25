"""Crash only a disposable owner. The supervisor observes every fake send independently."""
import asyncio
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
from effects import Effects, GUILD, JOINED, STAMP
from limits import MIB, inspect, require

OLD, TARGET, NEW = 1, 2, 3
# At death: committed target XP, reminder state, external acceptances.
CUTS = {
    'voice-open': (0, 'waiting', 0),
    'voice-commit': (25, 'waiting', 0),
    'share-open': (25, 'waiting', 0),
    'share-commit': (26, 'waiting', 0),
    'checking': (26, 'checking', 0),
    'reserved': (26, 'reserved', 0),
    'lost-ack': (26, 'reserved', 1),
    'uncertain': (26, 'needs_review', 1),
    'confirmed': (26, 'sent', 1),
}


def reopen(path):
    # No CREATE on recovery. The first read must precede schema setup and replay.
    return sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)


def check_store(folder, points, state, *, fresh=False):
    totals = {OLD: 26}
    if points:
        totals[TARGET] = points
    notices = {OLD: 'sent', TARGET: state}
    if fresh:
        totals[NEW] = 26
        notices[NEW] = 'sent'
    with closing(reopen(folder / 'xp.sqlite3')) as db:
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'XP integrity')
        require(db.execute('PRAGMA journal_mode').fetchone() == ('wal',), 'expected WAL')
        cfg = db.execute('SELECT value FROM settings WHERE guild=?', (GUILD,)).fetchone()
        require(json.loads(cfg[0])['mode'] == 'preview', 'missing original settings')
        for table, column in (('xp', 'total'), ('xp', 'voice'), ('periods', 'points')):
            rows = db.execute(f'SELECT guild,user,{column} FROM {table} ORDER BY user').fetchall()
            require(rows == [(GUILD, u, n) for u, n in totals.items()], f'wrong {column}')
        voice = {(GUILD, f'voice:{u}:1', u, 'voice', 25) for u in totals}
        bonus = {(GUILD, f'vs:73:{u}:lab:1', u, 'voice', 1) for u, n in totals.items() if n == 26}
        require(set(db.execute('SELECT guild,event,user,source,amount FROM xp_events')) ==
                voice | bonus, 'partial or duplicate event')
        require(set(db.execute('SELECT guild,event FROM receipts')) ==
                {v[:2] for v in voice}, 'bad voice receipt')
        require(set(db.execute('SELECT guild,user,bucket FROM cooldowns')) ==
                {(GUILD, u, 'voice') for u in totals}, 'lost or orphaned cooldown')
    with closing(reopen(folder / 'stats.sqlite3')) as db:
        require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)], 'notice integrity')
        rows = db.execute('SELECT guild,member,joined,message,state FROM welcome_reminder ORDER BY member')
        require(list(rows) == [(GUILD, u, JOINED, u+1000, s) for u, s in notices.items()],
                'unexpected queue or receipt state')


class Owner(Effects):
    def __init__(self, folder, pipe, cut, initial):
        self.pipe = pipe
        self.cut = cut if initial else None
        super().__init__(HERE.parents[2], folder, initialize=initial)

    def exchange(self, line):
        self.pipe.write((line + '\n').encode())
        self.pipe.flush()
        return self.pipe.readline()

    def stop_at(self, point):
        if point == self.cut:
            # This call never returns. Only the supervisor can advance or kill us.
            self.exchange('cut ' + point)
            raise RuntimeError('supervisor did not terminate owner')

    async def prepare(self, bot, member, joined, message):
        if member == TARGET:
            self.stop_at('checking')
        return await super().prepare(bot, member, joined, message)

    async def send(self, member, *, view, nonce, allowed_mentions):
        require(nonce == f'c9wr:{member+1000}' and
                allowed_mentions.to_dict()['users'] == [member], 'wrong nonce or audience')
        reply = self.exchange(f'send {member}')
        if reply == b'unknown\n':
            raise TimeoutError
        require(reply == b'ok\n', 'sink unavailable')

    def instrument(self):
        # Stop after the real SQL statements, before the surrounding context commits.
        ledger = type(self.ledger)
        record = ledger._record_award

        def wrapped(db, *args):
            result = record(db, *args)
            require(db.in_transaction and result is not None, 'missed active XP transaction')
            self.stop_at('voice-open' if result == (0, 25) else 'share-open')
            return result

        ledger._record_award = staticmethod(wrapped)
        reserve = self.q._reserve

        def reserved(row):
            claimed = reserve(row)
            if claimed:
                self.stop_at('reserved')
            return claimed

        self.q._reserve = reserved

    async def before_crash(self):
        require(self.award(OLD, False) == 2, 'control XP')
        self.seed([OLD])
        require(await self.queue().process_next() == 0, 'control notice')
        self.seed([TARGET])
        self.instrument()
        require(self.ledger.award(GUILD, TARGET, 'voice', f'voice:{TARGET}:1', STAMP) ==
                (0, 25), 'voice award')
        self.stop_at('voice-commit')
        require(self.ledger.share_bonus(GUILD, TARGET, 73, 'lab', 1, STAMP) ==
                (25, 26), 'share award')
        self.stop_at('share-commit')
        await self.queue().process_next()
        self.stop_at('confirmed')
        self.stop_at('uncertain')
        raise RuntimeError('expected fault boundary not reached')

    async def recover(self, folder, points, state, first):
        # Let the real queue process pending work BEFORE injecting duplicate events.
        waiting = state == 'waiting'
        require(await self.queue().process_next() == (0 if waiting else None), 'queue recovery')
        final = 'sent' if waiting else state
        check_store(folder, points, final)
        self.seed([OLD, TARGET])
        require(await self.queue().process_next() is None, 'reminder rearmed')
        # Synthetic retries are explicit. No claim that Discord replays a lost event.
        results = await asyncio.gather(*(asyncio.to_thread(self.award, TARGET, True) for _ in range(4)))
        require(sum(results) == {0: 2, 25: 1, 26: 0}[points], 'incorrect XP replay')
        require(self.award(OLD, True) == 0, 'control XP duplicated')
        if not first:
            require(self.award(NEW, False) == 2, 'fresh XP blocked')
            self.seed([NEW])
            require(await self.queue().process_next() == 0, 'fresh notice blocked')
        check_store(folder, 26, final, fresh=not first)


async def owner_main(folder, pipe, cut, generation):
    points, state, _ = CUTS[cut]
    if generation == 2:
        points, state = 26, 'sent' if state == 'waiting' else state
    if generation:
        check_store(folder, points, state)
    app = Owner(folder, pipe, cut, generation == 0)
    from heartbeat import loopback
    # Keep WAL open on the original process, so a normal last-close checkpoint
    # cannot make the crash test vacuous.
    with closing(reopen(app.path)) as pin:
        pin.execute('SELECT count(*) FROM xp').fetchone()
        async with loopback(lambda _: None) as (peer, gateway, receiver):
            require(peer.acks and gateway.open and not receiver.done(), 'no Gateway ACK')
            require(app.exchange('ready') == b'ok\n', 'missing supervisor')
            if not generation:
                await app.before_crash()
            else:
                await app.recover(folder, points, state, generation == 1)
                require(app.exchange('verified') == b'ok\n', 'missing completion')


def launch(folder, cut, generation, calls, accepted, linux):
    parent, child = socket.socketpair()
    started = time.monotonic()
    command = [sys.executable, '-IB', str(HERE), 'owner', str(child.fileno()), cut, str(generation)]
    env = {'LANG': 'C.UTF-8', 'TMPDIR': str(folder.parent)}
    with parent, child, subprocess.Popen(command, cwd=folder, env=env, pass_fds=(child.fileno(),),
                                         stdin=subprocess.DEVNULL) as proc:
        child.close()
        parent.settimeout(8)
        try:
            with parent.makefile('rwb') as pipe:
                require(pipe.readline() == b'ready\n', 'owner did not start')
                ready_ms = (time.monotonic() - started) * 1000
                if linux:
                    # Include the SDK, supervisor and simulated background pressure.
                    padding = b'x' * max(0, 180*MIB - inspect_quiet())
                    require(inspect_quiet() >= 175*MIB, 'insufficient pressure')
                reply = b'ok\n'
                while True:
                    pipe.write(reply)
                    pipe.flush()
                    line = pipe.readline().decode().strip()
                    if line == 'verified' and generation:
                        pipe.write(b'ok\n')
                        pipe.flush()
                        require(proc.wait(timeout=5) == 0, 'recovery exit')
                        return ready_ms
                    if line.startswith('send '):
                        user = int(line.split()[1])
                        calls[user] += 1
                        # External sink intentionally does NOT deduplicate.
                        accepted[user] += 1
                        if user == TARGET and not generation and cut == 'lost-ack':
                            break  # kill after acceptance, before replying
                        reply = b'unknown\n' if user == TARGET and cut == 'uncertain' else b'ok\n'
                    else:
                        require(line == 'cut ' + cut, 'wrong crash boundary')
                        break
                require(generation == 0, 'unexpected crash during recovery')
                proc.kill()
                require(proc.wait(timeout=5) == -signal.SIGKILL, 'not an abrupt exit')
                require((folder / 'xp.sqlite3-wal').stat().st_size > 32, 'no retained WAL')
                return ready_ms
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def inspect_quiet():
    return int(Path('/sys/fs/cgroup/memory.current').read_text())


def scenario(cut, linux):
    points, state, sent = CUTS[cut]
    with tempfile.TemporaryDirectory(prefix='c932-recovery-') as tmp:
        folder = Path(tmp).resolve()
        calls, accepted = Counter(), Counter()
        times = []
        for generation in range(3):
            times.append(launch(folder, cut, generation, calls, accepted, linux))
            expected = Counter([OLD])
            if sent or (generation and state == 'waiting'):
                expected[TARGET] += 1
            if generation == 2:
                expected[NEW] += 1
            require(calls == accepted == expected, 'extra, missing or misdirected notice')
        print('RECOVERY', cut, 'xp_before_replay', points, 'xp_after_replay 26',
              'state_at_restart', state, 'target_sends', calls[TARGET],
              'restart_to_ready_ms %.2f %.2f' % tuple(times[1:]), flush=True)
        if linux:
            inspect()


if __name__ == '__main__':
    if sys.argv[1:] in (['local'], ['linux']):
        linux = sys.argv[1] == 'linux'
        if linux:
            inspect()
        for cut in CUTS:
            scenario(cut, linux)
        print('RECOVERY_RESULT crashes', len(CUTS), 'restarts', 2*len(CUTS),
              'duplicate_xp 0 duplicate_notices 0', flush=True)
    elif len(sys.argv) == 5 and sys.argv[1] == 'owner':
        cwd = Path.cwd()
        require(cwd.name.startswith('c932-recovery-') and cwd.parent == Path(tempfile.gettempdir()).resolve(),
                'isolated temporary directory required')
        with socket.socket(fileno=int(sys.argv[2])) as sock, sock.makefile('rwb') as pipe:
            asyncio.run(owner_main(cwd, pipe, sys.argv[3], int(sys.argv[4])))
    else:
        raise SystemExit('Select local or linux')
