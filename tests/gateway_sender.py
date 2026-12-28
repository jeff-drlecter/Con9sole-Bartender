"""One-shot sender for synthetic search responses. No network or Bot imports."""
from contextlib import closing
import hashlib
import json
import sqlite3
import sys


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
