"""Crash only a disposable owner. The supervisor observes every fake send independently."""
import asyncio
from collections import Counter
from contextlib import closing
import json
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
from restore import IdentityConflict, dispatch, drain_segments, record_segment, stage_notice, startup

OLD, TARGET, NEW = 1, 2, 3
# At death: committed target XP, reminder state, external acceptances.
CUTS = {
    'journaled': (0, 'waiting', 0),
    'voice-open': (0, 'waiting', 0),
    'voice-commit': (25, 'waiting', 0),
    'share-open': (25, 'waiting', 0),
    'share-commit': (26, 'waiting', 0),
    'checking': (26, 'checking', 0),
    'reserved': (26, 'reserved', 0),
    'before-handoff': (26, 'reserved', 0),
    'revoked': (26, 'reserved', 0),
    'legacy': (26, 'reserved', 0),
    'sender-active': (26, 'reserved', 1),
    'lost-ack': (26, 'reserved', 1),
    'uncertain': (26, 'needs_review', 1),
    'confirmed': (26, 'sent', 1),
}


def reopen(path):
    # No CREATE on recovery. The first read must precede schema setup and replay.
    return sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)


def check_journal(folder):
    with closing(reopen(folder / 'xp.sqlite3')) as db:
        rows = db.execute('SELECT * FROM segment_journal').fetchall()
        require(rows == [(GUILD, TARGET, f'voice:{TARGET}:1', 73, 'lab', 1, STAMP, 1)],
                'lost pairing or unretired segment')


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
        require(set(db.execute('SELECT DISTINCT week FROM periods')) == {('2023-W46',)}, 'XP week')
        for table in ('xp_events', 'receipts', 'cooldowns'):
            require(db.execute(f'SELECT DISTINCT stamp FROM {table}').fetchall() == [(STAMP,)],
                    'changed original timestamp')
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
        self.cut = cut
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
        card = await super().prepare(bot, member, joined, message)
        if card:
            row = self.q.Welcome(GUILD, member, self.q._key(joined), message)
            await asyncio.to_thread(stage_notice, self.q.STATS_DB, row)
            # Carry the exact reservation across the handoff, not just the member.
            channel = card[0]
            async def handoff(*args, **kwargs):
                return await self.send(*args, row=row, **kwargs)
            channel.send = handoff
        return card

    async def send(self, member, *, row, view, nonce, allowed_mentions):
        require(nonce == f'c9wr:{member+1000}' and
                allowed_mentions.to_dict()['users'] == [member], 'wrong nonce or audience')
        if member == TARGET:
            self.stop_at('before-handoff')
        reply = self.exchange('send ' + json.dumps(row))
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
                self.stop_at('revoked')
                self.stop_at('legacy')
            return claimed

        self.q._reserve = reserved

    async def before_crash(self):
        require(self.award(OLD, False) == 2, 'control XP')
        self.seed([OLD])
        require(await self.queue().process_next() == 0, 'control notice')
        self.seed([TARGET])
        self.instrument()
        record_segment(self.path, GUILD, TARGET, f'voice:{TARGET}:1', 73, 'lab', 1, STAMP)
        self.stop_at('journaled')
        drain_segments(self.ledger, GUILD, self.stop_at)
        await self.queue().process_next()
        self.stop_at('confirmed')
        self.stop_at('uncertain')
        raise RuntimeError('expected fault boundary not reached')

    async def duplicate_controls(self):
        # Called only AFTER the supervisor has independently verified full recovery.
        # Reuse either half of a completed pair with altered data. Both must fail.
        key = f'voice:{TARGET}:1'
        for voice, session, stamp in ((key, 'other', STAMP), (f'voice:{TARGET}:2', 'lab', STAMP+301),
                                      (key, 'lab', STAMP+301)):
            try:
                record_segment(self.path, GUILD, TARGET, voice, 73, session, 1, stamp)
            except IdentityConflict:
                continue
            raise RuntimeError('conflicting voice/share pairing accepted')
        # Exact redelivery remains harmless.
        for _ in range(2):
            record_segment(self.path, GUILD, TARGET, f'voice:{TARGET}:1', 73, 'lab', 1, STAMP)
        drain_segments(self.ledger, GUILD)
        self.seed([OLD, TARGET])
        require(await self.queue().process_next() is None, 'reminder rearmed')
        results = await asyncio.gather(*(asyncio.to_thread(self.award, TARGET, True) for _ in range(4)))
        require(not any(results) and self.award(OLD, True) == 0, 'XP duplicated by late retries')
        require(self.award(NEW, False) == 2, 'fresh XP blocked')
        self.seed([NEW])
        require(await self.queue().process_next() == 0, 'fresh notice blocked')


async def owner_main(folder, pipe, fault, mode):
    # Restart receives no target, expected state, award or original fault name.
    app = Owner(folder, pipe, fault, mode == 'initial')
    from heartbeat import loopback
    with closing(reopen(app.path)) as pin:
        pin.execute('SELECT count(*) FROM xp').fetchone()
        async with loopback(lambda _: None) as (peer, gateway, receiver):
            require(peer.acks and gateway.open and not receiver.done(), 'no Gateway ACK')
            require(app.exchange('ready') == b'ok\n', 'missing supervisor')
            if mode == 'initial':
                await app.before_crash()
            else:
                await startup(app.ledger, app.q.STATS_DB, app.queue(), GUILD, app.stop_at)
                require(app.exchange('restored') == b'ok\n', 'automatic recovery incomplete')
                if mode == 'controls':
                    await app.duplicate_controls()
                require(app.exchange('verified') == b'ok\n', 'missing completion')


def launch(folder, fault, mode, calls, accepted, linux, verify):
    parent, child = socket.socketpair()
    started = time.monotonic()
    command = [sys.executable, '-IB', str(HERE), 'owner', str(child.fileno()), fault, mode]
    env = {'LANG': 'C.UTF-8', 'TMPDIR': str(folder.parent)}
    with parent, child, subprocess.Popen(command, cwd=folder, env=env, pass_fds=(child.fileno(),),
                                         stdin=subprocess.DEVNULL) as proc:
        def kill_owner():
            proc.kill()
            require(proc.wait(timeout=5) == -signal.SIGKILL, 'not an abrupt exit')
            # During the second notice-only kill there are no new XP writes.
            # Verify the durable checking row separately immediately after exit.
            if mode == 'initial' or fault == 'voice-commit':
                require((folder / 'xp.sqlite3-wal').stat().st_size > 32, 'no retained WAL')

        child.close()
        parent.settimeout(8)
        try:
            with parent.makefile('rwb') as pipe:
                require(pipe.readline() == b'ready\n', 'owner did not start')
                restored_ms = None
                if linux:
                    # Include the SDK, supervisor and simulated background pressure.
                    padding = b'x' * max(0, 180*MIB - inspect_quiet())
                    require(inspect_quiet() >= 175*MIB, 'insufficient pressure')
                reply = b'ok\n'
                while True:
                    pipe.write(reply)
                    pipe.flush()
                    line = pipe.readline().decode().strip()
                    if line == 'restored' and mode != 'initial':
                        require(restored_ms is None, 'duplicate recovery')
                        restored_ms = (time.monotonic() - started) * 1000
                        verify()
                        reply = b'ok\n'
                        continue
                    if line == 'verified' and restored_ms is not None:
                        pipe.write(b'ok\n')
                        pipe.flush()
                        require(proc.wait(timeout=5) == 0, 'recovery exit')
                        return restored_ms
                    if line.startswith('send '):
                        row = tuple(json.loads(line[5:]))
                        user = row[1]
                        require(row == (GUILD, user, JOINED, user+1000), 'wrong notification identity')
                        calls[user] += 1
                        # The surviving sender drains this synchronous handoff before
                        # launching the next owner. The external sink never deduplicates.
                        def transport():
                            if user == TARGET and fault == 'sender-active':
                                kill_owner()  # finish delivery with the owner already dead
                            accepted.update([user])

                        dispatch(folder / 'stats.sqlite3', row, transport)
                        if user == TARGET and fault == 'sender-active':
                            return None
                        if user == TARGET and fault == 'lost-ack':
                            break  # kill after acceptance, before replying
                        reply = b'unknown\n' if user == TARGET and fault == 'uncertain' else b'ok\n'
                    else:
                        require(line == 'cut ' + fault, 'wrong crash boundary')
                        break
                require(fault in CUTS, 'unexpected crash during recovery')
                kill_owner()
                return None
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
        launch(folder, cut, 'initial', calls, accepted, linux, None)
        check_store(folder, points, state)
        original = Counter([OLD, TARGET] if sent else [OLD])
        require(calls == accepted == original, 'unexpected delivery before death')
        if cut == 'journaled':
            # Kill the recovering interpreter too, after committing only voice.
            launch(folder, 'voice-commit', 'restart', calls, accepted, linux, None)
            check_store(folder, 25, 'waiting')
            require(calls == accepted == original, 'early delivery')
        if cut == 'reserved':
            # Crash again during eligibility re-check, before the sender takes over.
            launch(folder, 'checking', 'restart', calls, accepted, linux, None)
            check_store(folder, 26, 'checking')
            require(calls == accepted == original, 'early retry delivery')
        if cut in ('revoked', 'legacy'):
            with closing(reopen(folder / 'stats.sqlite3')) as db, db:
                if cut == 'revoked':
                    db.execute('CREATE TABLE welcome_verification_used(member_id INTEGER PRIMARY KEY)')
                    db.execute('INSERT INTO welcome_verification_used VALUES(?)', (TARGET,))
                else:
                    require(db.execute('DELETE FROM lab_dispatch WHERE member=?', (TARGET,)).rowcount == 1,
                            'missing marker control')

        # The observer never supplies a decision or event to the restarting owner.
        final = {'legacy': 'needs_review', 'revoked': 'skipped', 'lost-ack': 'needs_review',
                 'sender-active': 'needs_review', 'uncertain': 'needs_review'}.get(cut, 'sent')
        expected = Counter([OLD] if cut in ('revoked', 'legacy') else [OLD, TARGET])

        def verify():
            check_store(folder, 26, final)
            check_journal(folder)
            require(calls == accepted == expected, 'wrong automatic delivery')

        times = []
        for mode in ('restart', 'controls'):
            times.append(launch(folder, '-', mode, calls, accepted, linux, verify))
        check_store(folder, 26, final, fresh=True)
        check_journal(folder)
        require(calls == accepted == expected + Counter([NEW]), 'extra, missing or misdirected notice')
        print('AUTO', cut, 'xp_at_crash', points, 'automatic_xp 26',
              'initial', state, 'final', final, 'sent', accepted[TARGET],
              'restart_to_restored_ms %.2f %.2f' % tuple(times), flush=True)
        if linux:
            inspect()


if __name__ == '__main__':
    if sys.argv[1:] in (['local'], ['linux']):
        linux = sys.argv[1] == 'linux'
        if linux:
            inspect()
        for cut in CUTS:
            scenario(cut, linux)
        print('AUTO_RESULT cases', len(CUTS), 'crashes', len(CUTS)+2, 'completed_restarts', 2*len(CUTS),
              'conflicts_rejected', 3*len(CUTS), 'duplicate_xp 0 duplicate_notices 0', flush=True)
    elif len(sys.argv) == 5 and sys.argv[1] == 'owner':
        cwd = Path.cwd()
        require(cwd.name.startswith('c932-recovery-') and cwd.parent == Path(tempfile.gettempdir()).resolve(),
                'isolated temporary directory required')
        with socket.socket(fileno=int(sys.argv[2])) as sock, sock.makefile('rwb') as pipe:
            asyncio.run(owner_main(cwd, pipe, sys.argv[3], sys.argv[4]))
    else:
        raise SystemExit('Select local or linux')
