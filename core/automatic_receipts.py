"""Coalesce the publisher feed, Follow gateway and existing Update Publisher in one SQLite DB."""
from dataclasses import asdict, replace
import json

from core.automatic_updates import DESTINATIONS, HMT, HMT_ARCHIVE, Notice, riot_chinese
from core.fc27_publication import Receipts
from core.gta_translation import DISCORD_INFO, MAX_ATTEMPTS, TFT_CHANNEL_ID, TranslationQueue
from core.sqlite_storage import connect_sqlite


class AutomaticReceipts(Receipts):
    def __init__(self, path, now):
        super().__init__(path)
        with connect_sqlite(path) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS discord_info_start (singleton INTEGER PRIMARY KEY, started REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS tft_news_start (singleton INTEGER PRIMARY KEY, started REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS fc_news_start (singleton INTEGER PRIMARY KEY, started REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS auto_start (singleton INTEGER PRIMARY KEY, started REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS auto_follow_policy (singleton INTEGER PRIMARY KEY, started REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS auto_news (
                    id INTEGER PRIMARY KEY, packet TEXT NOT NULL, parent INTEGER, stage TEXT NOT NULL,
                    available REAL NOT NULL, sent_id INTEGER);
                CREATE TABLE IF NOT EXISTS auto_alias (
                    channel INTEGER, alias TEXT, news INTEGER NOT NULL REFERENCES auto_news(id),
                    PRIMARY KEY(channel,alias));
                CREATE INDEX IF NOT EXISTS auto_due ON auto_news(stage,available);
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO auto_start VALUES (1,?)", (now,))
            db.execute("INSERT OR IGNORE INTO fc_news_start VALUES (1,?)", (now,))
            db.execute("INSERT OR IGNORE INTO discord_info_start VALUES (1,?)", (now,))
            self.discord_started = db.execute("SELECT started FROM discord_info_start WHERE singleton=1").fetchone()[0]
            db.execute("INSERT OR IGNORE INTO tft_news_start VALUES (1,?)", (now,))
            self.tft_started = db.execute("SELECT started FROM tft_news_start WHERE singleton=1").fetchone()[0]
            self.fc_started = db.execute("SELECT started FROM fc_news_start WHERE singleton=1").fetchone()[0]
            fresh_policy = db.execute("INSERT OR IGNORE INTO auto_follow_policy VALUES (1,?)", (now,)).rowcount
            if fresh_policy:
                # This upgrade changes eligibility. Old held/pending work is a
                # baseline, never silently replayed through the broader policy.
                db.execute("UPDATE auto_news SET stage='baseline' WHERE stage IN ('pending','held')")
                db.execute("UPDATE posts SET stage='baseline',body='' WHERE stage IN ('translate','deliver')")
            original = db.execute("SELECT started FROM auto_start WHERE singleton=1").fetchone()[0]
            policy = db.execute("SELECT started FROM auto_follow_policy WHERE singleton=1").fetchone()[0]
            self.started = max(original, policy)
        self.follow_queue = TranslationQueue(path)

    def seen(self, channel, alias):
        with connect_sqlite(self.path) as db:
            return db.execute("SELECT 1 FROM auto_alias WHERE channel=? AND alias=?", (channel, alias)).fetchone() is not None

    def observe(self, item, parent=None, *, now):
        if item.channel == DISCORD_INFO and (not parent or not item.follow_source
                                             or item.published <= self.discord_started):
            return
        if not item.keys:
            return
        marks = ",".join("?" for _ in item.keys)
        packet = json.dumps(asdict(item), ensure_ascii=False)
        cutoff = self.tft_started if item.channel == TFT_CHANNEL_ID else self.started
        archived = item.channel == DESTINATIONS[HMT] and not HMT_ARCHIVE.isdisjoint(item.keys)
        old = item.published <= cutoff or item.follow_kind in ("chinese", "archived") or archived
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            matches = db.execute(f"SELECT DISTINCT news FROM auto_alias WHERE channel=? AND alias IN ({marks})",
                                 (item.channel, *item.keys)).fetchall()
            if len(matches) > 1:
                db.executemany("UPDATE auto_news SET stage='held' WHERE id=? AND stage='pending'", matches)
                return
            if matches:
                key = matches[0][0]
                row = db.execute("SELECT packet,parent,stage FROM auto_news WHERE id=?", (key,)).fetchone()
                existing = Notice(**json.loads(row[0]))
                if parent is None:
                    # Prefer canonical website metadata, but never lose a queued
                    # Follow's complete text when the feed arrives second.
                    preferred = item
                    if riot_chinese(existing) and not riot_chinese(item):
                        preferred = existing
                    merged = replace(preferred, body=existing.body, follow_source=existing.follow_source, follow_kind=existing.follow_kind)
                elif existing.follow_kind == "source_only" and item.follow_kind == "english":
                    merged = replace(existing, body=item.body, follow_source=item.follow_source, follow_kind="english")
                elif existing.follow_source:
                    merged = existing
                else:
                    merged = replace(existing, body=item.body, follow_source=item.follow_source, follow_kind=item.follow_kind)
                replace_parent = existing.follow_kind == "source_only" and item.follow_kind == "english"
                if row[2] == "linked" and (parent is None or replace_parent or old):
                    db.execute("UPDATE auto_news SET stage='pending' WHERE id=?", (key,))
                db.execute("UPDATE auto_news SET parent=CASE WHEN ? THEN ? ELSE coalesce(parent,?) END,packet=?,"
                           "stage=CASE WHEN ? THEN 'baseline' ELSE stage END,available=MIN(available,?) WHERE id=? AND stage='pending'",
                           (replace_parent, parent, parent, json.dumps(asdict(merged), ensure_ascii=False), old, now + 60, key))
            else:
                if item.follow_source and db.execute("SELECT 1 FROM posts WHERE source_id=?",
                                                     (item.follow_source,)).fetchone():
                    old = True  # Includes legacy sent, uncertain and upgrade baselines.
                key = db.execute("INSERT INTO auto_news(packet,parent,stage,available) VALUES (?,?,?,?)",
                                 (packet, parent, "baseline" if old else "linked" if item.follow_kind == "source_only" else "pending", now + 600)).lastrowid
            db.executemany("INSERT OR IGNORE INTO auto_alias VALUES (?,?,?)", [(item.channel, k, key) for k in item.keys])
            if not old:
                # Manual review/legacy delivery already owns an alias: never post a second recap.
                stage = db.execute("SELECT stage FROM auto_news WHERE id=?", (key,)).fetchone()[0]
                owner = "observed" if stage == "linked" else "automatic:" + str(key)
                for alias in item.keys:
                    held = db.execute("SELECT owner FROM fc27_delivery_owner WHERE version=?", (alias,)).fetchone()
                    if held and held[0] not in (owner, "observed"):
                        db.execute("UPDATE auto_news SET stage='held' WHERE id=? AND stage='pending'", (key,))
                db.executemany("INSERT INTO fc27_delivery_owner VALUES (?,?) ON CONFLICT(version) "
                               "DO UPDATE SET owner=excluded.owner WHERE owner='observed'",
                               [(alias, owner) for alias in item.keys])

    def refresh_wwm_preview(self, previous, updated, parent):
        """Update only the exact, unclaimed Follow packet. Keep the original due time."""
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM auto_news WHERE parent=? AND packet=? "
                             "AND stage IN ('linked','pending')",
                             (parent, json.dumps(asdict(previous), ensure_ascii=False))).fetchone()
            if not row or db.execute("SELECT 1 FROM posts WHERE message_id=? OR source_id=?",
                                     (parent, previous.follow_source)).fetchone():
                return
            key = row[0]
            owner = "automatic:" + str(key)
            aliases = {r[0] for r in db.execute("SELECT alias FROM auto_alias WHERE news=?", (key,))}
            if aliases != set(updated.keys):
                return
            for alias in aliases:
                held = db.execute("SELECT owner FROM fc27_delivery_owner WHERE version=?", (alias,)).fetchone()
                if held not in ((owner,), ("observed",)):
                    return
            db.executemany("UPDATE fc27_delivery_owner SET owner=? WHERE version=? AND owner='observed'",
                           [(owner, alias) for alias in aliases])
            db.execute("UPDATE auto_news SET packet=?,stage='pending' WHERE id=?",
                       (json.dumps(asdict(updated), ensure_ascii=False), key))

    def next(self, now):
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,packet,parent FROM auto_news WHERE stage='pending' AND available<=? "
                             "ORDER BY available,id LIMIT 1", (now,)).fetchone()
            if row:
                db.execute("UPDATE auto_news SET available=? WHERE id=?", (now + 3600, row[0]))
                item = Notice(**json.loads(row[1]))
                aliases = {v[0] for v in db.execute("SELECT alias FROM auto_alias WHERE news=?", (row[0],))}
                return row[0], item, row[2], aliases
        return None

    def follow_job(self, key, item, parent, now):
        if not parent or not item.follow_source or not item.body:
            return None
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT packet,parent FROM auto_news WHERE id=? AND stage='pending'", (key,)).fetchone()
            if not row or row[1] != parent or row[0] != json.dumps(asdict(item), ensure_ascii=False):
                return None
            db.execute("INSERT OR IGNORE INTO posts(message_id,source_id,stage,body,channel_id) "
                       "VALUES (?,?,'translate',?,?)", (parent, item.follow_source, item.body, item.channel))
        # One shared queue/budget, scoped to this auto receipt; never drain old work.
        job = self.follow_queue.claim(now, message_id=parent)
        if job is None:
            with connect_sqlite(self.path) as db:
                failed = db.execute("SELECT 1 FROM posts WHERE message_id=? AND stage='failed'", (parent,)).fetchone()
                if failed:
                    db.execute("UPDATE auto_news SET stage='held' WHERE id=? AND stage='pending'", (key,))
        return job

    def claim_send(self, key, expected_parent, *, item=None, follow_job=None):
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT packet,parent FROM auto_news WHERE id=? AND stage='pending'", (key,)).fetchone()
            if not row or row[1] != expected_parent:
                return False
            if item is not None and row[0] != json.dumps(asdict(item), ensure_ascii=False):
                return False
            if follow_job is not None and not db.execute("UPDATE posts SET stage='posting' WHERE message_id=? "
                    "AND stage='deliver' AND attempt=?", (follow_job.message_id, follow_job.attempt)).rowcount:
                return False
            db.execute("UPDATE auto_news SET stage='posting' WHERE id=?", (key,))
            return True

    def rejected_follow(self, key, job, now):
        """Reopen both claims only after a definite retryable rejection."""
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT parent FROM auto_news WHERE id=? AND stage='posting'", (key,)).fetchone()
            if not row or row[0] != job.message_id:
                return
            exhausted = job.attempt >= MAX_ATTEMPTS
            retry = now + min(3600, 300 * 2 ** (job.attempt - 1))
            changed = db.execute("UPDATE posts SET stage=?,available=? WHERE message_id=? "
                                 "AND stage='posting' AND attempt=?",
                                 ("failed" if exhausted else "deliver", retry, job.message_id, job.attempt)).rowcount
            if changed:
                db.execute("UPDATE auto_news SET stage=?,available=? WHERE id=? AND stage='posting'",
                           ("held" if exhausted else "pending", retry, key))

    def finish(self, key, stage, *, from_stage, message=None):
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE auto_news SET stage=?,sent_id=? WHERE id=? AND stage=?",
                                 (stage, message, key, from_stage)).rowcount
            if changed and stage == "sent":
                db.execute("UPDATE posts SET stage='sent',body='' WHERE stage='posting' "
                           "AND message_id=(SELECT parent FROM auto_news WHERE id=?)", (key,))
