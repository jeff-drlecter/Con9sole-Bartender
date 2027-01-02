"""Opt-in, single-grant OpenAI pilot. No startup registration or secrets here."""
import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.sqlite_storage import connect_sqlite

MODEL = "gpt-6.1-terra"
ENDPOINT = "https://api.openai.com/v1/responses"
# Microdollars. Up to 2,000 input including formatting, 1,000 generated.
# Hold a full cent per call, even on short answers. No tools, retry or rollover.
HOLD = 10_000
INSTRUCTIONS = "只回答遊戲問題，用繁體中文簡答。不索取個人資料，不附連結。"
NOTICE = ("只限身處 OpenAI 支援地區使用，香港暫不適用。確認即表示你符合條件，"
          "並同意將今次問題交予 OpenAI。請勿填寫私隱資料。OpenAI 安全紀錄一般可保留最多 30 日。")


@dataclass(frozen=True)
class Grant:
    exclusive: int
    ceiling: int
    start: datetime
    end: datetime

    def key(self):
        return (self.exclusive, self.ceiling, self.start.isoformat(), self.end.isoformat())

    def limit(self, now):
        if (type(self.exclusive) is not int or type(self.ceiling) is not int
                or self.exclusive <= 0 or self.ceiling <= 0
                or not self.start <= now < self.end - timedelta(seconds=30)):
            return 0
        return min(self.ceiling, self.exclusive * 4 // 5)


class Budget:
    """One private persistent file per grant. Opening an existing grant never resets it."""
    def __init__(self, path: Path, grant: Grant):
        self.path, self.grant = path, grant

    def initialize(self):
        # Explicit first provisioning only. Never recreate lost accounting on restart.
        self.path.touch(mode=0o600, exist_ok=False)
        with connect_sqlite(self.path) as db:
            db.execute("CREATE TABLE funding (amount INTEGER, cap INTEGER, start TEXT, end TEXT)")
            db.execute("INSERT INTO funding VALUES (?, ?, ?, ?)", self.grant.key())
            db.execute("CREATE TABLE pilot (request INTEGER PRIMARY KEY, state TEXT NOT NULL)")

            db.execute("CREATE TABLE offered (request INTEGER PRIMARY KEY)")

    def _available(self, db, now):
        if db.execute("SELECT * FROM funding").fetchall() != [self.grant.key()]:
            return False
        count, blocked = db.execute(
            "SELECT count(*), count(*) FILTER (WHERE state != 'complete') FROM pilot"
        ).fetchone()
        return not blocked and (count + 1) * HOLD <= self.grant.limit(now)

    def available(self, now):
        # Display only. Never block a modal on a busy writer or create a missing ledger.
        from contextlib import closing
        if self.path.is_symlink() or not self.path.is_file():
            return False
        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                db.execute("BEGIN")
                return self._available(db, now)
        except (sqlite3.Error, OSError):
            return False

    def offer(self, request, now):
        if type(request) is not int or not 0 < request < 2**63 or self.path.is_symlink() or not self.path.is_file():
            return False
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._available(db, now):
                return False
            return db.execute("INSERT OR IGNORE INTO offered VALUES (?)", (request,)).rowcount == 1

    def reserve(self, request, now):
        if type(request) is not int or not 0 < request < 2**63 or self.path.is_symlink() or not self.path.is_file():
            return False
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._available(db, now):
                return False
            return db.execute("INSERT OR IGNORE INTO pilot VALUES (?, 'held')",
                              (request,)).rowcount == 1

    def cancel_unsent(self, request):
        with connect_sqlite(self.path) as db:
            db.execute("DELETE FROM pilot WHERE request=? AND state='held'", (request,))

    def complete(self, request):
        with connect_sqlite(self.path) as db:
            if db.execute("UPDATE pilot SET state='complete' WHERE request=? AND state='held'",
                          (request,)).rowcount != 1:
                raise RuntimeError("unmatched reservation")


def answer(data):
    if not isinstance(data, dict) or data.get("status") != "completed" or data.get("model") != MODEL:
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    for key, bound in (("input_tokens", 2000), ("output_tokens", 1000)):
        if type(usage.get(key)) is not int or not 0 < usage[key] <= bound:
            return None
    items = data.get("output")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return None
    messages = [item for item in items if item.get("type") != "reasoning"]
    if (len(messages) != 1 or messages[0].get("type") != "message"
            or messages[0].get("role") != "assistant"):
        return None
    content = messages[0].get("content")
    if (not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict)
            or content[0].get("type") != "output_text"):
        return None
    text = content[0].get("text")
    if (type(text) is str and text.strip() and len(text) <= 1500
            and not any(t in text.lower() for t in ("@", "<#", "://", "discord.gg", "www."))):
        return text
    return None


class Pilot:
    def __init__(self, budget, *, post=None, enabled=False, clock=lambda: datetime.now(timezone.utc)):
        self.budget, self.post, self.enabled, self.clock = budget, post, enabled, clock

    def grant_active(self):
        return self.post is not None and self.budget.grant.limit(self.clock()) >= HOLD

    def accepting(self):
        return self.enabled is True and self.grant_active() and self.budget.available(self.clock())

    async def offer(self, request):
        return await asyncio.to_thread(self.budget.offer, request, self.clock())

    async def ask(self, request, prompt, *, consent=False, permitted):
        """Caller owns the user-specific, one-shot confirmation and private delivery."""
        if (self.enabled is not True or self.post is None or consent is not True
                or type(prompt) is not str or not prompt.strip() or len(prompt.encode()) > 512
                or (await permitted()) is not True):
            return None
        if not await asyncio.to_thread(self.budget.reserve, request, self.clock()):
            return None
        approved = False
        try:
            approved = ((await permitted()) is True and self.enabled is True and self.grant_active())
        except Exception:
            return None
        finally:
            if not approved:
                await asyncio.to_thread(self.budget.cancel_unsent, request)
        if not approved:
            return None
        # If dispatch or usage is uncertain, leave the hold intact.
        try:
            async with asyncio.timeout(25):
                async with self.post(ENDPOINT, json={
                        "model": MODEL, "input": prompt, "instructions": INSTRUCTIONS,
                        "max_output_tokens": 1000, "store": False, "truncation": "disabled",
                        "service_tier": "default", "tools": []}, allow_redirects=False) as response:
                    if response.status != 200:
                        return None
                    result = answer(await response.json())
        except Exception:
            return None
        if result is None:
            return None
        await asyncio.to_thread(self.budget.complete, request)
        if (await permitted()) is True and self.enabled is True and self.grant_active():
            return result
        return None
