"""A durable single delivery attempt per form. Never store a message body here."""
from pathlib import Path

from core.sqlite_storage import connect_sqlite


def reserve(path: Path, form_id: int, sender: int, now: int) -> bool:
    # A form is valid for five minutes. Keep receipts across restarts beyond that
    # window, including interrupted deliveries with an uncertain outcome.
    with connect_sqlite(path) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS private_contact_attempt ('
                   'form TEXT PRIMARY KEY, sender TEXT NOT NULL, created INTEGER NOT NULL)')
        db.execute('DELETE FROM private_contact_attempt WHERE created <= ?', (now - 3600,))
        if db.execute('SELECT 1 FROM private_contact_attempt WHERE form=? OR '
                      '(sender=? AND created>?) LIMIT 1',
                      (str(form_id), str(sender), now - 60)).fetchone():
            return False
        # Bound the rate of group notices even if several members submit together.
        if db.execute('SELECT count(*) FROM private_contact_attempt WHERE created>?',
                      (now - 60,)).fetchone()[0] >= 5:
            return False
        db.execute('INSERT INTO private_contact_attempt VALUES (?,?,?)',
                   (str(form_id), str(sender), now))
        return True
