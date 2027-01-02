"""Lab-only sender and authoritative receiver protocol. No Discord receipt API assumed."""
from contextlib import closing
import sqlite3

from restore import existing, dispatch


class Receiver:
    """Serialize acceptance and closure in an independent, durable synthetic inbox."""
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS inbox (
                ticket INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER, member INTEGER,
                joined TEXT, message INTEGER, channel INTEGER, status TEXT, delivery INTEGER)""")
            # One entry per accepted call. No uniqueness filter on member or notice.
            db.execute("""CREATE TABLE IF NOT EXISTS accepted (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ticket INTEGER)""")

    def request(self, op, key):
        with closing(existing(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if op == 'open':
                return db.execute("INSERT INTO inbox VALUES(NULL,?,?,?,?,?,'open',NULL)", key).lastrowid
            row = db.execute("""SELECT status,delivery FROM inbox
                WHERE (guild,member,joined,message,channel,ticket)=(?,?,?,?,?,?)""", key).fetchone()
            if row is None:
                return None  # absence alone cannot authorize a retry
            status, delivery = row
            if status == 'open':
                if op == 'submit':
                    status = 'accepted'
                    delivery = db.execute('INSERT INTO accepted(ticket) VALUES(?)', (key[-1],)).lastrowid
                elif op == 'resolve':
                    status = 'sealed'  # late requests for this ticket must be rejected
                else:
                    raise ValueError(op)
                db.execute('UPDATE inbox SET status=?,delivery=? WHERE ticket=?',
                           (status, delivery, key[-1]))
            elif op == 'submit':
                return ['rejected', *key, status]
            return [status, *key, delivery]


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS sender_receipt (
        guild INTEGER, member INTEGER, joined TEXT, message INTEGER, channel INTEGER,
        ticket INTEGER PRIMARY KEY, status TEXT, delivery INTEGER)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS sender_one_active
        ON sender_receipt(guild,member,joined,message) WHERE status='active'""")


def apply_receipt(path, key, reply, checkpoint):
    """Never interpret a timeout, stale answer or unknown ticket as proof of absence."""
    if type(reply) is not list or len(reply) != 8:
        return False
    status, *identity, delivery = reply
    if any(type(a) is not type(b) or a != b for a, b in zip(identity, key, strict=True)):
        return False
    if status == 'accepted' and type(delivery) is int and delivery > 0:
        phase, result = 'confirmed', 'sent'
    elif status == 'sealed' and delivery is None:
        phase, result = 'prepared', 'waiting'
    else:
        return False
    with closing(existing(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute("""UPDATE sender_receipt SET status=?,delivery=? WHERE status='active'
                AND (guild,member,joined,message,channel,ticket)=(?,?,?,?,?,?)""",
                          (status, delivery, *key)).rowcount:
            return False
        updated = db.execute("""UPDATE lab_dispatch SET phase=? WHERE phase='started'
                AND (guild,member,joined,message)=(?,?,?,?)""", (phase, *key[:4]))
        moved = db.execute("""UPDATE welcome_reminder SET state=?
                WHERE state IN ('reserved','needs_review')
                AND (guild,member,joined,message)=(?,?,?,?)""", (result, *key[:4]))
        if updated.rowcount != 1 or moved.rowcount != 1:
            raise RuntimeError('receipt does not match active reservation')
        checkpoint('during-' + status)
    return True


def submit(path, row, channel, rpc, checkpoint):
    """Open conveys no message. Persist the ticket before the first submit."""
    identity = (*row, channel)
    ticket = rpc('open', identity)
    if type(ticket) is not int or ticket <= 0:
        raise RuntimeError('invalid ticket')
    key = (*identity, ticket)

    def register(db):
        install(db)
        db.execute("INSERT INTO sender_receipt VALUES(?,?,?,?,?,?,'active',NULL)", key)

    def send():
        checkpoint('registered')
        reply = rpc('submit', key)
        checkpoint('ack-read')
        if not apply_receipt(path, key, reply, checkpoint):
            raise TimeoutError('unverified acknowledgement')
        checkpoint('committed')

    dispatch(path, row, send, register=register)


def reconcile(path, guild, channel, rpc, checkpoint):
    """Resolve each outstanding attempt once before the usual startup queue runs."""
    with closing(existing(path)) as db, db:
        install(db)
        entries = db.execute("""SELECT guild,member,joined,message,channel,ticket
            FROM sender_receipt WHERE guild=? AND channel=? AND status='active'""",
                             (guild, channel)).fetchall()
    for key in entries:
        try:
            reply = rpc('resolve', key)
        except TimeoutError:
            continue
        apply_receipt(path, key, reply, checkpoint)
