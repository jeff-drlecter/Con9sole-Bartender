"""One extra attempt in a controlled, same-supervisor loopback experiment."""
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
import json
import time

from limits import require
from restore import existing

# The test receiver explicitly retains nonces for 60s. This safety margin is
# a fixture parameter. Never infer a guaranteed Discord TTL from the docs.
WINDOW = 30
current = ContextVar('submission')
KEY = '(guild,member,joined,message)=(?,?,?,?)'


@dataclass
class Attempt:
    row: tuple
    replay: bool
    payload: str = ''
    start: float = 0


def setup(path):
    with closing(existing(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS retry_ticket(
            guild,member,joined,message,reason,epoch,started,payload,used DEFAULT 0,
            PRIMARY KEY(guild,member,joined,message))""")


def validate(data, row, content):
    _, member, _, message = row
    require(data.get('content') == content and data.get('nonce') == f'c9wr:{message}'
            and data.get('enforce_nonce') is True
            and data.get('allowed_mentions') == {'parse': [], 'users': [member]},
            'unsafe payload')
    return json.dumps(data, sort_keys=True, separators=(',', ':'))


def record(path, epoch, reason):
    item = current.get()
    if item.replay:
        return
    require(item.start > 0 and item.payload and reason in ('global', 'disconnect'), 'bad attempt')
    with closing(existing(path)) as db, db:
        db.execute(f"""INSERT INTO retry_ticket(guild,member,joined,message,reason,epoch,started,payload)
            SELECT guild,member,joined,message,?,?,?,? FROM welcome_reminder
            WHERE {KEY} AND state='reserved'""", (reason, epoch, item.start, item.payload, *item.row))


def allowed(reason, owner, start, epoch, *, enforced=False):
    if reason == 'global':
        return True  # A parsed rejection. The persisted global gate still applies.
    return (reason == 'disconnect' and enforced is True and owner == epoch and bool(epoch)
            and 0 < start and 0 <= time.monotonic() - start < WINDOW)


def take(path, row, epoch, *, enforced=False):
    # Consume before any await. Uncertainty after an interrupted retry is
    # terminal, even on the next process start.
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        ticket = db.execute(f"""SELECT reason,epoch,started FROM retry_ticket
                            WHERE {KEY} AND used=0""", row).fetchone()
        if ticket is None or not allowed(*ticket, epoch, enforced=enforced):
            return False
        if db.execute(f"""UPDATE welcome_reminder SET state='checking'
                       WHERE {KEY} AND state='needs_review'""", row).rowcount != 1:
            return False
        require(db.execute(f'UPDATE retry_ticket SET used=1 WHERE {KEY} AND used=0',
                           row).rowcount == 1, 'ticket race')
        return True


def candidates(path):
    with closing(existing(path)) as db:
        return db.execute("""SELECT guild,member,joined,message FROM retry_ticket
                             WHERE used=0 ORDER BY started""").fetchall()


def before_wire(path, epoch, *, enforced=False):
    # Called after SDK, pacing and global admission waits. No cache of the
    # claim-time decision. Route is pinned by the existing trace.
    item = current.get()
    if not item.replay:
        item.start = time.monotonic()
        return
    with closing(existing(path)) as db:
        ticket = db.execute(f"""SELECT reason,epoch,started,payload FROM retry_ticket
                            WHERE {KEY} AND used=1""", item.row).fetchone()
        reserved = db.execute(f"""SELECT 1 FROM welcome_reminder
                              WHERE {KEY} AND state='reserved'""", item.row).fetchone()
    if not (reserved and ticket and ticket[3] == item.payload
            and allowed(*ticket[:3], epoch, enforced=enforced)):
        raise TimeoutError('retry no longer safe')


def controls(folder, row, payload):
    """Disposable control, using the same ticket transitions as the live fixture."""
    from unittest.mock import patch

    path = folder / 'controls.sqlite3'
    path.touch()
    setup(path)
    with closing(existing(path)) as db, db:
        db.execute('CREATE TABLE welcome_reminder(guild,member,joined,message,state)')
        db.execute("INSERT INTO welcome_reminder VALUES(?,?,?,?,'reserved')", row)
    token = current.set(Attempt(row, False, payload, 100))
    try:
        record(path, 'owner', 'disconnect')
    finally:
        current.reset(token)
    with closing(existing(path)) as db, db:
        db.execute("UPDATE welcome_reminder SET state='needs_review'")
    for now, epoch, enforced in [(99, 'owner', True), (130, 'owner', True),
                                 (110, 'new-owner', True), (110, 'owner', False)]:
        with patch.object(time, 'monotonic', return_value=now):
            require(not take(path, row, epoch, enforced=enforced), 'unsafe retry claimed')
    with patch.object(time, 'monotonic', return_value=110):
        require(not take(path, (*row[:3], -1), 'owner', enforced=True), 'wrong original')
        require(take(path, row, 'owner', enforced=True), 'valid retry refused')
    with closing(existing(path)) as db, db:
        db.execute("UPDATE welcome_reminder SET state='reserved'")
    token = current.set(Attempt(row, True, payload))
    try:
        for now, data in [(130, payload), (111, payload + 'changed')]:
            current.get().payload = data
            with patch.object(time, 'monotonic', return_value=now):
                try:
                    before_wire(path, 'owner', enforced=True)
                except TimeoutError:
                    continue
                raise AssertionError('stale or changed replay admitted')
        current.get().payload = payload
        with patch.object(time, 'monotonic', return_value=112):
            before_wire(path, 'owner', enforced=True)
            record(path, 'owner', 'disconnect')  # lost the second acknowledgement too
            with closing(existing(path)) as db, db:
                db.execute("UPDATE welcome_reminder SET state='needs_review'")
            require(not candidates(path) and not take(path, row, 'owner', enforced=True),
                    'second loss rearmed the ticket')
    finally:
        current.reset(token)
    print('RETRY controls disabled_epoch_clock 4 wrong_card 1 pre_wire 2 second_loss_held 1', flush=True)
