"""Synthetic-only entitlement and spending exercise. No bot, wallet or provider adapter."""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from ai_trial_policy import COST, POOLS, UNKNOWN, Policy, current_total, increment

HK = ZoneInfo("Asia/Hong_Kong")
BOOST_POOLS = ("base", "bonus", "extra")
COINS = {"astra": 8, "sol": 2, "terra": 1}
UNIT = 7500
# Synthetic zero-start scenario only. The retained 20% is not an extra spending pool.
START_LIMIT = 40_000_000
START_SHARES = (0, 60, 5, 30, 5)
CREDIT_POOLS = BOOST_POOLS + ("daily",)
# Quarter microdollars per token, including a conservative short cache write.
RATES = {"astra": (40, 160), "sol": (10, 40), "terra": (5, 20)}


class Refused(ValueError):
    pass


def day(when):
    if not isinstance(when, datetime) or when.utcoffset() is None:
        raise Refused("timezone required")
    return when.astimezone(HK).date().toordinal()


def synthetic(key):
    if type(key) is not str or not re.fullmatch("sim-[A-Z]{1,3}", key):
        raise Refused("synthetic participants only")


@dataclass(frozen=True)
class Funding:
    """All inputs are simulated. Net already excludes other uses and unsettled holds."""
    net: int = 0
    cap: int = 0
    exclusive: bool = False
    approved: bool = False
    prices_known: bool = False
    full_term: bool = False

    def limit(self):
        if not all(v is True for v in (self.exclusive, self.approved, self.prices_known, self.full_term)):
            return 0
        if any(type(v) is not int or v < 0 for v in (self.net, self.cap)):
            return 0
        return min(self.cap, self.net * 4 // 5)


@dataclass(frozen=True)
class Ticket:
    cycle: date
    model: str
    pool: str
    remaining: int
    coins: int
    personal_warning: bool
    pool_warning: bool


def _policy(state):
    return Policy(**{**state["policy"], "shares": tuple(state["policy"]["shares"])})


def _requests(state):
    return [r for r in state["requests"].values() if r["state"] != "refunded"]


def _balance(state, member, pool):
    used = sum(r["debits"].get(pool, 0) for r in _requests(state) if r["member"] == member)
    return state["members"][member]["grants"][pool] - used


def held_savings(state, member):
    """Unconfirmed spending is unavailable but still occupies the storage cap."""
    return sum(r["debits"].get("daily", 0) for r in _requests(state)
               if r["member"] == member and r["state"] == "held")


def exposure(state):
    """Committed unused + reserved (incl. unknown) + actual. Never count a slot twice."""
    pools = dict.fromkeys(POOLS, 0)
    for member in state["members"].values():
        for pool, count in member["grants"].items():
            pools[pool] += count * UNIT
    for r in _requests(state):
        if not r["debits"]:
            pools[r["pool"]] += r["amount"]
            continue
        # Charge across committed slices in the same order as the debit. One question
        # may straddle the basic/check-in boundary. Savings never buy more coins.
        left = r["amount"]
        for pool in CREDIT_POOLS:
            reserved = r["debits"].get(pool, 0) * UNIT
            applied = min(reserved, left)
            pools[pool] -= reserved - applied
            left -= applied
    return pools


def warnings(state):
    """Local indicators only. Earmarked but unissued funds aren't usage."""
    used = exposure(state)
    alerts = {p for p, ceiling in state["pools"].items()
              if ceiling > 0 and used[p] * 5 >= ceiling * 4}
    if sum(used.values()) * 5 >= state["total"] * 4:
        alerts.add("overall")
    return alerts


def _room(state, pool, amount, elapsed):
    used = exposure(state)
    ceiling = state["pools"][pool]
    if pool in ("daily", "rank"):
        ceiling = ceiling * elapsed // state["days"]
    if used[pool] + amount > ceiling:
        raise Refused("pool exhausted")
    if sum(used.values()) + amount > state["total"]:
        raise Refused("overall limit")


def _member(level, boosts):
    if type(level) is not int or level < 0 or type(boosts) is not int or boosts < 0:
        raise Refused("unverified mock eligibility")
    return dict(level=level, boosts=boosts, peak=boosts, grants=dict.fromkeys(CREDIT_POOLS, 0))


class Trial:
    """Small fixture ledger. Serialize each decision and its receipt in one transaction."""
    def __init__(self, path, *, enabled=False):
        self.path = path
        self.enabled = enabled

    @contextmanager
    def _write(self):
        if self.enabled is not True:
            raise Refused("disabled")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS cycles(start INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            row = db.execute("SELECT body FROM cycles ORDER BY start DESC LIMIT 1").fetchone()
            state = json.loads(row[0]) if row else {}
            if state and state.get("format") != "saved-coins-v2":
                raise Refused("incompatible fixture ledger")
            yield state
            db.execute("INSERT OR REPLACE INTO cycles VALUES (?,?)",
                       (state["start"], json.dumps(state, sort_keys=True)))

    def open(self, start: date, days, funding, roster, policy=Policy(), *, opening=UNKNOWN):
        """Roster contains only synthetic (level, current verified weight) pairs."""
        if type(start) is not date or type(days) is not int or not 1 <= days <= 366:
            raise Refused("invalid cycle")
        first = start.toordinal()
        if type(funding) is not Funding or type(policy) is not Policy:
            raise Refused("fixture configuration required")
        total = funding.limit()
        if not total:
            raise Refused("no verified funding")
        members = {}
        for key, pair in roster.items():
            synthetic(key)
            members[key] = _member(*pair)
        weights = {k: v["boosts"] for k, v in members.items() if v["boosts"]}
        # A missing observation is not proof of an empty server. No invented members.
        zero_start = current_total(opening).count == 0
        if zero_start:
            if weights:
                raise Refused("inconsistent starting weights")
            total = min(total, START_LIMIT)
            policy = replace(policy, shares=START_SHARES)
        pools = policy.split(total)
        with self._write() as s:
            if s and (first < s["start"] + s["days"]
                      or any(r["state"] == "held" for r in _requests(s))):
                raise Refused("overlap or unsettled cycle")
            previous = {}
            if s and first == s["start"] + s["days"]:
                previous = {k: list(v.values()).count("booster")
                            for k, v in s["checkins"].items() if k in weights}
            k, grants = policy.grants(total, weights, previous)
            for key, (base, bonus) in grants.items():
                members[key]["grants"].update(base=base * COINS["astra"], bonus=bonus * COINS["astra"])
            seen = s.get("seen", []) + list(s.get("requests", {}))
            s.clear()
            # One reference share is at most 1/20 of the reserved pool. Units here
            # are whole groups of eight points, not already-issued entitlements.
            reference = pools["extra"] // (20 * COST["astra"]) if zero_start else k
            s.update(format="saved-coins-v2", start=first, days=days, total=total, pools=pools,
                     policy=asdict(policy), k=k, reference=reference, members=members,
                     checkins={}, requests={},
                     last=first, seen=seen)

    @staticmethod
    def _today(s, when):
        today = day(when)
        if not s or not s["last"] <= today < s["start"] + s["days"]:
            raise Refused("outside current cycle or stale date")
        s["last"] = today
        return today

    def credit(self, member, when, *, guild, recipient, posted_at, origin, coins, success,
               region_confirmed=False, observation=UNKNOWN):
        """Validate a synthetic event rather than infer a check-in from a wallet delta."""
        if (guild != "sim-home" or member != recipient or success is not True
                or day(posted_at) != day(when) or origin != "checkin"
                or type(coins) is not int or coins != 10):
            return False
        return self._record_checkin(member, when, region_confirmed=region_confirmed,
                                    capacity=current_total(observation).capacity)

    def checkin(self, member, when, *, origin="checkin", coins=10, region_confirmed=False,
                observation=UNKNOWN):
        """Convenience fixture for a matching successful same-day event."""
        return self.credit(member, when, guild="sim-home", recipient=member, posted_at=when,
                           origin=origin, coins=coins, success=True, region_confirmed=region_confirmed,
                           observation=observation)

    def _record_checkin(self, member, when, *, region_confirmed, capacity):
        """Observe a synthetic credit only. Never modify a wallet or reissue a missed award."""
        synthetic(member)
        with self._write() as s:
            today = self._today(s, when)
            if member not in s["members"]:
                raise Refused("unknown participant")
            dates = s["checkins"].setdefault(member, {})
            stamp = str(today)
            if stamp in dates:
                return False
            m = s["members"][member]
            reason = "unconfirmed"
            if region_confirmed is True:
                if m["boosts"]:
                    reason = "booster"
                elif m["level"] >= 350:
                    reason = "rank"
                else:
                    # Held points still occupy space because a later refund may restore them.
                    pending = held_savings(s, member)
                    if _balance(s, member, "daily") + pending >= capacity:
                        reason = "full"
                    else:
                        try:
                            _room(s, "daily", UNIT, today - s["start"] + 1)
                        except Refused:
                            reason = "empty"
                        else:
                            m["grants"]["daily"] += 1
                            reason = "saved"
            dates[stamp] = reason
            return reason

    def change(self, key, when, level, boosts):
        synthetic(key)
        new = _member(level, boosts)
        with self._write() as s:
            today = self._today(s, when)
            m = s["members"].setdefault(key, {**new, "peak": 0})
            m.update(level=level, boosts=boosts)
            if boosts <= m["peak"]:
                return "unchanged"
            days = s["days"]
            add = increment(s["reference"], m["peak"], boosts, s["start"] + days - today, days)
            if not add:
                return "next cycle"
            try:
                _room(s, "extra", add * COST["astra"], today - s["start"] + 1)
            except Refused:
                return "next cycle"
            m["grants"]["extra"] += add * COINS["astra"]
            m["peak"] = boosts
            return "allocated"

    def reserve(self, key, request, when, *, choice=None, region_confirmed=False, observation=UNKNOWN,
                expected_remaining=None, expected_expiry=None, expected_source=None):
        # Synthetic decision only. No location, ID, language or network data collected.
        if region_confirmed is not True:
            raise Refused("region not confirmed")
        if choice is not None and (type(choice) is not str or choice not in COINS):
            raise Refused("unsupported model")
        synthetic(key)
        if type(request) is not int or not 1 <= request <= 999999:
            raise Refused("synthetic request number required")
        with self._write() as s:
            today = self._today(s, when)
            if str(request) in s["requests"] or str(request) in s["seen"]:
                raise Refused("duplicate request")
            m = s["members"].get(key)
            if not m:
                raise Refused("unknown participant")
            debits = {}
            spend = 1
            tier, limit = _policy(s).tier(m["level"], observation)
            source = "booster" if m["boosts"] else tier
            if expected_source is not None and source != expected_source:
                raise Refused("stale source")
            if m["boosts"]:
                model = "astra" if choice is None else choice
                spend = COINS[model]
                balances = {p: _balance(s, key, p) for p in BOOST_POOLS}
                remaining = sum(balances.values())
                if remaining < spend:
                    raise Refused("personal limit")
                left = spend
                for pool, available in balances.items():
                    take = min(left, available)
                    if take:
                        debits[pool] = take
                        left -= take
                pool = next(iter(debits))
                limit = sum(m["grants"][p] for p in BOOST_POOLS)
                additional = 0
            elif tier == "saved":
                model, pool = choice or "terra", "daily"
                spend = COINS[model]
                remaining = _balance(s, key, pool)
                if not remaining:
                    raise Refused("check in to save a point first")
                if remaining < spend:
                    raise Refused(f"short by {spend - remaining} AI points")
                debits[pool] = spend
                additional = 0
            else:
                model = tier
                if choice is not None and choice != model:
                    raise Refused("model not available")
                used = sum(r["member"] == key and r["day"] == today for r in _requests(s))
                remaining = limit - used
                if remaining <= 0:
                    raise Refused("daily limit")
                checked = s["checkins"].get(key, {}).get(str(today)) == "rank"
                pool = "daily" if checked and used == 0 else "rank"
                additional = COST[model]
            if expected_remaining is not None and (type(expected_remaining) is not int
                                                   or remaining != expected_remaining):
                raise Refused("stale balance")
            if expected_expiry is not None and expected_expiry != date.fromordinal(s["start"] + s["days"] - 1):
                raise Refused("stale period")
            if any(r["state"] == "held" and (r["model"] == model or r["member"] == key)
                   for r in _requests(s)):
                raise Refused("awaiting reconciliation")
            _room(s, pool, additional, today - s["start"] + 1)
            s["requests"][str(request)] = dict(member=key, model=model, pool=pool, day=today,
                                               state="held", amount=COST[model], debits=debits)
            alerts = warnings(s)
            shared = "overall" in alerts or any(p in alerts for p in (debits or [pool]))
            personal = (limit - remaining + spend) * 5 >= limit * 4
            if "daily" in debits:
                # A storage cap is not a daily spending quota.
                personal = (remaining - spend) * 5 <= limit
            return Ticket(date.fromordinal(s["start"]), model, pool, remaining - spend,
                          spend if debits else 0, personal, shared)

    def settle(self, start, request, model, inputs, outputs, *, confirmed_free=False):
        """Only a matching, complete synthetic bill or explicit zero-charge proof releases a hold."""
        with self._write() as s:
            if type(start) is not date or not s or s["start"] != start.toordinal() or type(request) is not int:
                raise Refused("wrong cycle or request")
            r = s["requests"].get(str(request))
            if not r or r["state"] != "held" or model != r["model"]:
                raise Refused("not an open matching request")
            if type(inputs) is not int or type(outputs) is not int:
                raise Refused("unknown usage")
            if confirmed_free is True and inputs == outputs == 0:
                r.update(state="refunded", amount=0)
                return
            if not (confirmed_free is False and 0 < inputs <= 2000 and 0 <= outputs <= 1000):
                raise Refused("unknown usage")
            inp, out = RATES[model]
            amount = (inputs * inp + outputs * out + 3) // 4
            if amount > r["amount"]:
                raise Refused("above reservation")
            r.update(state="settled", amount=amount, inputs=inputs, outputs=outputs)

    def snapshot(self):
        with self._write() as s:
            if not s:
                raise Refused("no open cycle")
            return s
