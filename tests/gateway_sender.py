"""One-shot sender for synthetic search responses. No network or Bot imports."""
from contextlib import closing
import hashlib
import json
import sqlite3
import sys
from time import monotonic


def fingerprint(iid, form, payload):
    data = json.dumps([iid, form, payload], sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(data.encode()).hexdigest()


def stage(db, iid, form, payload):
    """Transfer the form and reserve the interaction atomically with the queued job."""
    digest = fingerprint(iid, form, payload)
    with db:
        if not db.execute('INSERT OR IGNORE INTO attempts VALUES (?)', (iid,)).rowcount:
            return False
        if db.execute('DELETE FROM forms WHERE form=? AND actor=?', (form, '100')).rowcount != 1:
            raise ValueError('wrong fixture')
        db.execute('INSERT INTO jobs VALUES (?, ?, ?)', (iid, digest, 'queued'))
    return True


def claim(db, iid, digest):
    with db:
        return db.execute("""UPDATE jobs SET state='uncertain'
                             WHERE iid=? AND digest=? AND state='queued'""",
                          (iid, digest)).rowcount == 1


def confirm(db, iid, digest, ack):
    if ack != ['accepted', iid, digest]:
        return False
    with db:
        return db.execute("""UPDATE jobs SET state='confirmed'
                             WHERE iid=? AND digest=? AND state='uncertain'""",
                          (iid, digest)).rowcount == 1


class PrivateRelay:
    """One serialized, surviving sender. Never reconstruct a grant from the journal."""
    def __init__(self, db, started, job, clock=monotonic):
        self.db, self.started, self.clock = db, started, clock
        self.job = json.loads(json.dumps(job))
        self.digest = fingerprint(*self.job)
        self.armed = False

    def valid(self):
        iid, _, payload = self.job
        data = payload['data']
        return (payload['type'] == 4 and data.get('flags') == 64
                and data.get('allowed_mentions') == {'parse': []}
                and fingerprint(*self.job) == self.digest
                and self.db.execute('SELECT 1 FROM attempts WHERE iid=?', (iid,)).fetchone()
                and 0 <= self.clock() - self.started < 1.5)

    def reserve(self):
        if not self.valid():
            self.armed = False
            return False
        if not self.armed:
            self.armed = claim(self.db, self.job[0], self.digest)
        return self.armed

    def deliver(self, transport):
        if not self.reserve():
            return 'held'
        # Consume the in-memory grant BEFORE touching the transport. A second
        # drain (including after process loss) can never recreate it from uncertain.
        self.armed = False
        iid, _, payload = self.job
        if (not self.db.execute("""SELECT 1 FROM jobs
                WHERE iid=? AND digest=? AND state='uncertain'""", (iid, self.digest)).fetchone()
                or not self.valid()):
            return 'held'
        try:
            ack = transport(iid, payload)
        except (TimeoutError, OSError, EOFError):
            return 'uncertain'
        return 'confirmed' if confirm(self.db, iid, self.digest, ack) else 'uncertain'


def exchange(*frame):
    print(json.dumps(frame, separators=(',', ':')), flush=True)
    return json.loads(input())


def send(db, iid, form, payload):
    # Test barriers only. No fault name, receiver history or oracle is available.
    digest = fingerprint(iid, form, payload)
    if exchange('ready', iid) != 'continue':
        return
    if not claim(db, iid, digest):
        print(json.dumps(['held', iid]), flush=True)
        return
    if exchange('reserved', iid) != 'continue':
        return
    ack = exchange('submit', iid, payload)
    confirmed = confirm(db, iid, digest, ack)
    exchange('settled', iid, confirmed)


if __name__ == '__main__':
    with closing(sqlite3.connect('file:synthetic.sqlite3?mode=rw', uri=True)) as db:
        send(db, *json.loads(input()))
