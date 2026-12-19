"""Self-drink claims in the shared wallet. No Discord request runs inside a transaction."""
from __future__ import annotations

from datetime import datetime

from core.sqlite_storage import connect_sqlite
from features.daily_checkin import CheckinStore, DRINK_PRICE, local_day


def reserve_drink(store: CheckinStore, guild: int, user: int, request: int,
                  when: datetime, *, paid_day: str | None = None) -> str:
    """Only 'free' and 'paid' authorize one send, with the original interaction ID.

    The private view supplies paid_day only on explicit owner confirmation of
    the displayed price. A quote alone neither reserves coins nor consumes a cup.
    """
    store._validate_adjustment_ids(guild, user, request)
    day = local_day(when)
    with connect_sqlite(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("""SELECT 1 FROM club_self_drinks WHERE guild=? AND request_id=?
            UNION ALL SELECT 1 FROM club_coin_adjustments WHERE guild=? AND request_id=?""",
                      (guild, request) * 2).fetchone():
            return "duplicate"
        if paid_day is not None and paid_day != day:
            return "expired"
        if db.execute("""SELECT 1 FROM club_self_drinks
            WHERE guild=? AND user=? AND day=? AND status='pending'""", (guild, user, day)).fetchone():
            return "busy"
        used = db.execute("""SELECT 1 FROM club_self_drinks
            WHERE guild=? AND user=? AND day=? AND price=0 AND status='delivered'""",
                          (guild, user, day)).fetchone()
        if used:
            balance = store._balance(db, guild, user)
            if balance < DRINK_PRICE:
                return "insufficient"
            store._adjustment_after(db, guild, user, balance, -DRINK_PRICE)
            if paid_day is None:
                return "confirm"
        elif paid_day is not None:
            return "expired"
        db.execute("""INSERT INTO club_self_drinks
            (guild,user,request_id,day,price,status,reserved_at) VALUES(?,?,?,?,?,'pending',?)""",
            (guild, user, request, day, DRINK_PRICE if used else 0, when.timestamp()))
        return "paid" if used else "free"


def finish_drink(store: CheckinStore, guild: int, user: int, request: int,
                 when: datetime, *, delivered: bool, bot_id: int) -> bool:
    """Consume a confirmed send or release a failed one. Never resend on restart.

    A crash leaves the claim pending for reconciliation. Resolve these claims
    before rolling back to a version that cannot see holds. Settled debits use
    the existing adjustment ledger and remain visible after rollback.
    """
    store._validate_adjustment_ids(guild, user, request)
    if type(delivered) is not bool:
        raise ValueError("Delivery outcome must be explicit")
    local_day(when)
    with connect_sqlite(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT price FROM club_self_drinks
            WHERE guild=? AND user=? AND request_id=? AND status='pending'""",
            (guild, user, request)).fetchone()
        if not row:
            return False
        price = row[0]
        db.execute("""UPDATE club_self_drinks SET status=?,finished_at=?
            WHERE guild=? AND user=? AND request_id=?""",
            ("delivered" if delivered else "failed", when.timestamp(), guild, user, request))
        if delivered and price:
            store._validate_adjustment_ids(bot_id)
            # Convert the released hold to a settled debit in the same commit.
            before = store._balance(db, guild, user)
            after = store._adjustment_after(db, guild, user, before, -price)
            db.execute("""INSERT INTO club_coin_adjustments
                (guild,actor,target,request_id,delta,reason,adjusted_at,balance_before,balance_after)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (guild, bot_id, user, request, -price, "self-drink", when.timestamp(), str(before), after))
        return True
