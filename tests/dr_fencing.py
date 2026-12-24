"""Synthetic cold-standby exercise. No Bot entry point, real accounts or network listeners.

One independent process owns both the decision and the synthetic effects. The
test supervisor models an authenticated, trusted transport and operator. Clients
get neither the authority file nor the operator connection. No timer grants ownership.
"""
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys


class Held(Exception):
    pass


def require(condition):
    if not condition:
        raise Held


def digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def state(db):
    epoch, site, boot = db.execute('SELECT epoch, site, boot FROM owner WHERE id=1').fetchone()
    used = db.execute('SELECT boot FROM used ORDER BY boot').fetchall()
    require(type(epoch) is int and epoch >= len(used))
    require((site is None and boot is None) or
            (site in ('primary', 'standby') and (boot,) in used))
    rows = db.execute('SELECT event, amount, recipient FROM ledger ORDER BY event').fetchall()
    notices = db.execute('SELECT event, recipient FROM sink ORDER BY event').fetchall()
    require(notices == [(event, recipient) for event, _, recipient in rows])
    return dict(epoch=epoch, site=site, boot=boot, retired_and_current=digest(used),
                checkpoint=digest(rows),
                entries=len(rows), credits=sum(row[1] for row in rows), notices=len(notices))


def start(path, create, checkpoint):
    # Only the harness may bootstrap a fresh, empty, temporary lab. Losing the
    # database on restart must never silently reinitialise an owner.
    if create:
        with path.open('xb'):
            pass
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.25)
    try:
        db.execute('PRAGMA synchronous=FULL')
        if create:
            db.executescript("""
                CREATE TABLE owner(id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER, site TEXT, boot TEXT);
                INSERT INTO owner VALUES(1,0,NULL,NULL);
                CREATE TABLE used(boot TEXT PRIMARY KEY);
                CREATE TABLE ledger(event INTEGER PRIMARY KEY, amount INTEGER, recipient TEXT);
                CREATE TABLE sink(event INTEGER PRIMARY KEY, recipient TEXT);
            """)
        with db:
            db.execute('BEGIN IMMEDIATE')
            require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
            previous = state(db)
            if not create:
                require(digest(previous) == digest(checkpoint))
                # Restart retires the grant. No restoration of a cached owner.
                db.execute('UPDATE owner SET epoch=epoch+1, site=NULL, boot=NULL')
            return db, state(db)
    except BaseException:
        db.close()
        raise


def apply(db, incarnation, request):
    with db:
        db.execute('BEGIN IMMEDIATE')
        before = state(db)
        action = request['action']
        if action == 'status':
            return before
        if action == 'grant':
            # Supervisor only. Match the entire prior observation, not just a count.
            require(digest(request['expected']) == digest(before)
                    and request['replica'] == before['checkpoint'])
            require(all(request.get(k) is True for k in ('stopped', 'restart_blocked', 'healthy')))
            site, boot = request['target']
            require(site in ('primary', 'standby') and isinstance(boot, str)
                    and re.fullmatch('[0-9a-f]{32}', boot))
            db.execute('INSERT INTO used VALUES(?)', (boot,))
            db.execute('UPDATE owner SET epoch=epoch+1, site=?, boot=?', (site, boot))
            return state(db)
        require(action == 'commit')
        # The transport binds the actual sender. A cached envelope from another
        # process, even with a valid event ID, confers no right to act.
        require(incarnation == [before['site'], before['boot']] and before['boot'] is not None)
        require(request['sender'] == incarnation and type(request['epoch']) is int
                and request['epoch'] == before['epoch'])
        event, amount, recipient = request['change']
        require(type(event) is int and 0 < event < 10**9 and type(amount) is int
                and 0 < amount <= 100 and recipient in ('example-a', 'example-b'))
        old = db.execute('SELECT amount, recipient FROM ledger WHERE event=?', (event,)).fetchone()
        if old is not None:
            require(old == (amount, recipient))
            return {'result': 'duplicate', 'event': event}
        db.execute('INSERT INTO ledger VALUES(?,?,?)', (event, amount, recipient))
        if request.get('abort_fixture'):
            raise Held
        if request.get('crash_fixture'):
            # Terminate this disposable authority before the effect and commit.
            os._exit(74)
        db.execute('INSERT INTO sink VALUES(?,?)', (event, recipient))
        return {'result': 'applied', 'event': event}


def exchange(handler):
    for line in sys.stdin:
        try:
            reply = handler(json.loads(line))
        except (Held, ValueError, KeyError, TypeError, sqlite3.Error):
            reply = {'result': 'held'}
        print(json.dumps(reply), flush=True)


def serve(mode):
    # Private pipes, no socket server. Only disposable harness directories.
    root = Path.cwd()
    require(root.name.startswith('fence-') and (root.stat().st_mode & 0o777) == 0o700)
    initial = json.loads(sys.stdin.readline())
    try:
        # Local singleton hygiene only. This is NOT a cross-host filesystem lock.
        guard = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db, current = start(root / 'arbiter.sqlite', mode == 'new', initial)
    except (Held, OSError, sqlite3.Error):
        print('{"result":"held"}', flush=True)
        return
    with closing(db):
        print(json.dumps(current), flush=True)

        def route(packet):
            sender, request = packet
            if sender is not None:
                require(request.get('action') == 'commit')
            else:
                require(request.get('action') in ('status', 'grant'))
            return apply(db, sender, request)

        exchange(route)


def intent(sender, epoch, event, amount=1, recipient='example-a'):
    return dict(action='commit', sender=sender, epoch=epoch, change=[event, amount, recipient])


def client(site):
    identity = [site, os.urandom(16).hex()]
    print(json.dumps(identity), flush=True)
    exchange(lambda req: intent(identity, **req))


if __name__ == '__main__':
    role, = sys.argv[1:]
    if role in ('primary', 'standby'):
        client(role)
    elif role in ('new', 'recover'):
        serve(role)
    else:
        raise SystemExit(2)
