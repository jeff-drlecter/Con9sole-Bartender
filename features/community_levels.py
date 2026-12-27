"""Con9sole XP ledger. No message bodies, tokens or usernames are persisted."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core.sqlite_storage import connect_sqlite, enable_wal

from core.storage_paths import DATA_DIR

DEFAULT_CARD_STYLE = "jade"
CARD_STYLES = {
    "jade": ("翡翠金章", 0x25987E),
    "classic": ("經典吧台", 0xE5B65B),
    "arcade": ("霓虹街機", 0x9971F3),
    "coast": ("海岸日光", 0x48B6A3),
}

TZ = ZoneInfo('Asia/Hong_Kong')
GUIDE_THREAD_BONUS = 50
LEGACY_LEVEL5_TEMPLATE = '👋 {user} 升至 Lv.{level}，成為【註冊會員】！正式開展你嘅會員旅程啦～'
LEGACY_LEVEL_TEMPLATES = {'5': '🌱 {user} 升至 Lv.{level}，成為【俱樂部新秀】！歡迎展開你的俱樂部旅程！', '10': '🎮 {user} 升至 Lv.{level}，成為【俱樂部熟客】！', '15': '✨ {user} 達到 Lv.{level}，升為【活躍會員】！繼續保持好表現！', '30': '💬 {user} 升到 Lv.{level}，晉升【常駐會員】，你已成為群內熟悉的存在～', '50': '📈 {user} 成功達成 Lv.{level}，晉身【高級會員】行列，邁向社群中層！', '75': '🛡️ {user} 獲得 Lv.{level} 成就，晉升為【資深會員】！長期守候有目共睹！', '100': '🎯 {user} 升至 Lv.{level}，正式踏入【核心會員】階層，歡迎加入主力陣線！', '150': '💎 {user} 現已晉升 Lv.{level}，榮獲【白金會員】稱號！高活躍代表！', '200': '🔥 {user} 升至 Lv.{level}，解鎖尊貴角色【黑金會員】！實至名歸！', '300': '🏅 {user} 成為 Lv.{level} 的《榮譽會員》！你嘅持續參與係社群中不可多得！', '400': '🎉 {user} 達成 Lv.{level}！正式晉升為【傳奇會員】👑 無人能及，傳奇由你創！'}
LEGACY_REWARD_NAMES = {5:'俱樂部新秀',10:'俱樂部熟客',15:'活躍會員',30:'常駐會員',50:'高級會員',75:'資深會員',
                       100:'核心會員',150:'白金會員',200:'黑金會員',300:'榮譽會員',400:'傳奇會員'}
REWARD_NAMES = {1:'俱樂部新朋友',5:'俱樂部新秀',10:'俱樂部熟客',15:'俱樂部會員',30:'俱樂部會員',
                **{level:f'★{star}｜俱樂部會員' for star,level in enumerate(range(50,401,50),1)}}
RETIRED_REWARD_LEVELS = frozenset({75})
LEGACY_REWARD_LEVELS = frozenset(LEGACY_REWARD_NAMES) - {10}
STAR_REWARD_LEVELS = frozenset(REWARD_NAMES) - {1,10}
REWARD_LEVEL_SETS = tuple(levels | extra for levels in (LEGACY_REWARD_LEVELS - RETIRED_REWARD_LEVELS,STAR_REWARD_LEVELS)
                          for extra in (frozenset(),frozenset({10}),frozenset({1}),frozenset({1,10})))
LEVEL_TEMPLATES = {str(level):f'🎖️ {{user}} 達到 Lv.{{level}}，目前的等級稱號為【{name}】！'
                   for level,name in REWARD_NAMES.items()}
LEVEL_TEMPLATES.update({key:LEGACY_LEVEL_TEMPLATES[key] for key in ('5','10')})

LEGACY_ANNOUNCEMENT_TEMPLATE = '恭喜 {user.ping} 升級! 依家你係 等級{level}'

DEFAULTS = dict(mode='off', text_cooldown=60, activity_cooldown=60,
                activity_daily_cap=0, voice_interval=300, voice_xp=25,
                booster_multiplier=2, announcement_channel=0, announcement_ping=True,
                excluded_channels=[], excluded_roles=[], sources=[], rewards={},
                announcement_mode='all', announcement_template='恭喜 {user.ping} 升到 Lv.{level}！',
                level_templates=LEVEL_TEMPLATES,clear_on_leave=True)


def effective_rewards(rewards):
    """Current rank policy, without rewriting historical persisted reward rows."""
    return {int(level): int(rid) for level, rid in rewards.items()
            if int(level) not in RETIRED_REWARD_LEVELS}


def preserve_retired_rewards(existing, current):
    """Explicit sync replaces active mappings but retains retired source evidence."""
    return {**{str(level): rid for level, rid in existing.items()
               if int(level) in RETIRED_REWARD_LEVELS},
            **{str(level): rid for level, rid in current.items()}}


def settings_defaults(saved):
    value = {**DEFAULTS, **saved}
    if value['announcement_template'] == LEGACY_ANNOUNCEMENT_TEMPLATE:
        value['announcement_template'] = DEFAULTS['announcement_template']
    templates = dict(value['level_templates'])
    for key in ('10','250','350'):
        templates.setdefault(key, LEVEL_TEMPLATES[key])
    for key, stock in LEGACY_LEVEL_TEMPLATES.items():
        if int(key) in RETIRED_REWARD_LEVELS:
            continue
        if templates.get(key) == stock or (key == '5' and templates.get(key) == LEGACY_LEVEL5_TEMPLATE):
            templates[key] = LEVEL_TEMPLATES[key]
    value['level_templates'] = templates
    return value


def rank_name(total):
    level = level_for(total)
    return REWARD_NAMES.get(max((rank for rank in REWARD_NAMES if rank <= level), default=0))


def next_title(level: int, current: str | None) -> tuple[int, str] | None:
    """The next distinct title is a public milestone, independent of exact XP."""
    return next(((rank, name) for rank, name in sorted(REWARD_NAMES.items())
                 if rank > level and name != current), None)


def next_rank(total: int) -> tuple[int, str, int] | None:
    """Add the remaining XP for the owner's private card only."""
    upcoming = next_title(level_for(total), rank_name(total))
    if upcoming is None:
        return None
    rank, name = upcoming
    return rank, name, threshold(rank) - total


def legacy_threshold(level: int) -> int:
    """Original Amari curve, retained for external historical input validation."""
    if level < 0:
        raise ValueError("Level cannot be negative")
    return 0 if level == 0 else 20 * (level - 1) ** 2 + 35


def legacy_level_for(xp: int) -> int:
    from math import isqrt
    return 0 if xp < 35 else 1 + isqrt((xp - 35) // 20)


def threshold(level: int) -> int:
    """One earned XP starts Lv1; every Lv2+ threshold stays unchanged."""
    return 1 if level == 1 else legacy_threshold(level)


def level_for(xp: int) -> int:
    return 1 if 1 <= xp < 55 else legacy_level_for(xp)


def calendar(now: float) -> tuple[str, str]:
    dt = datetime.fromtimestamp(now, TZ)
    iso = dt.isocalendar()
    return dt.date().isoformat(), f'{iso.year}-W{iso.week:02}'


def compare_membership_joins(left: float, right: float) -> int:
    """Compare Discord join stamps at their available precision.

    REST can truncate Gateway microseconds to milliseconds. Only consider the
    same millisecond equivalent when at least one stamp is millisecond-aligned;
    two distinct precise stamps still identify different memberships.
    """
    left_us, right_us = round(left * 1_000_000), round(right * 1_000_000)
    if (left_us // 1000 == right_us // 1000 and
            (left_us % 1000 == 0 or right_us % 1000 == 0)):
        return 0
    return (left_us > right_us) - (left_us < right_us)


VOICE_PENDING_SCHEMA = """CREATE TABLE IF NOT EXISTS voice_pending(
    guild INTEGER NOT NULL, user INTEGER NOT NULL, event TEXT NOT NULL,
    joined REAL NOT NULL, stamp REAL NOT NULL, amount INTEGER NOT NULL CHECK(amount>0),
    PRIMARY KEY(guild,event))"""


class Ledger:
    def __init__(self, path: Path | None = None):
        self.path = path or DATA_DIR / 'community_levels.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with connect_sqlite(self.path) as db:
            enable_wal(db)
            db.execute(VOICE_PENDING_SCHEMA)
            db.executescript('''
            CREATE TABLE IF NOT EXISTS settings(guild INTEGER PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS xp(guild INTEGER, user INTEGER, total INTEGER NOT NULL DEFAULT 0,
              text INTEGER NOT NULL DEFAULT 0, activity INTEGER NOT NULL DEFAULT 0,
              voice INTEGER NOT NULL DEFAULT 0, imported INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(guild,user));
            CREATE TABLE IF NOT EXISTS card_style(guild INTEGER, user INTEGER, style TEXT NOT NULL,
              PRIMARY KEY(guild,user));
            CREATE TABLE IF NOT EXISTS periods(guild INTEGER,user INTEGER,week TEXT,points INTEGER NOT NULL,
              PRIMARY KEY(guild,user,week));
            CREATE TABLE IF NOT EXISTS cooldowns(guild INTEGER,user INTEGER,bucket TEXT,stamp REAL,
              day TEXT,count INTEGER,PRIMARY KEY(guild,user,bucket));
            CREATE TABLE IF NOT EXISTS receipts(guild INTEGER,event TEXT,stamp REAL,
              PRIMARY KEY(guild,event));
            CREATE INDEX IF NOT EXISTS receipts_stamp ON receipts(guild,stamp);
            CREATE TABLE IF NOT EXISTS guide_receipts(guild INTEGER,thread INTEGER,user INTEGER,stamp REAL,
              PRIMARY KEY(guild,thread));
            CREATE TABLE IF NOT EXISTS adjustments(id INTEGER PRIMARY KEY,guild INTEGER,user INTEGER,
              actor INTEGER,delta INTEGER,reason TEXT,stamp REAL);
            CREATE TABLE IF NOT EXISTS bindings(guild INTEGER,bot INTEGER,namehash TEXT,user INTEGER,
              PRIMARY KEY(guild,bot,namehash));
            CREATE TABLE IF NOT EXISTS xp_events(guild INTEGER,event TEXT,user INTEGER,source TEXT,amount INTEGER,stamp REAL,
              PRIMARY KEY(guild,event));
            CREATE INDEX IF NOT EXISTS xp_task_progress ON xp_events(guild,user,source,stamp);
            CREATE TABLE IF NOT EXISTS role_jobs(guild INTEGER,user INTEGER,total INTEGER,old_total INTEGER,
              PRIMARY KEY(guild,user));
            CREATE TABLE IF NOT EXISTS departed_users(id INTEGER PRIMARY KEY,guild INTEGER,user INTEGER,stamp REAL,snapshot TEXT);
            CREATE TABLE IF NOT EXISTS weekly_notices(guild INTEGER,period TEXT,PRIMARY KEY(guild,period));
            CREATE TABLE IF NOT EXISTS repair_attempts(guild INTEGER,user INTEGER,attempts INTEGER,not_before REAL,PRIMARY KEY(guild,user));
            CREATE TABLE IF NOT EXISTS migration_manifests(guild INTEGER PRIMARY KEY,digest TEXT,cutover REAL,count INTEGER,
              period TEXT,backup_path TEXT,backup_sha TEXT);
            CREATE TABLE IF NOT EXISTS notice_state(guild INTEGER,user INTEGER,level INTEGER,
              PRIMARY KEY(guild,user));
            CREATE TABLE IF NOT EXISTS imports(guild INTEGER PRIMARY KEY,digest TEXT,stamp REAL);
            CREATE TABLE IF NOT EXISTS hybrid_public(guild INTEGER,batch TEXT,part INTEGER,parts INTEGER,stamp REAL,rows TEXT,PRIMARY KEY(guild,batch,part));
            CREATE TABLE IF NOT EXISTS hybrid_plans(guild INTEGER,plan TEXT PRIMARY KEY,actor INTEGER,stamp REAL,manifest TEXT,digest TEXT,state TEXT,backup_path TEXT,backup_sha TEXT);
            CREATE TABLE IF NOT EXISTS hybrid_shadow(guild INTEGER,plan TEXT,user INTEGER,profile TEXT,events TEXT,periods TEXT,PRIMARY KEY(guild,plan,user));
            ''')

    def settings(self, guild):
        with connect_sqlite(self.path) as db:
            row = db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
        return settings_defaults(json.loads(row[0]) if row else {})

    def configure(self, guild, **changes):
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            value = settings_defaults({**(json.loads(row[0]) if row else {}), **changes})
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(guild,json.dumps(value)))
        return value

    def start_guide_bonus(self, guild, now):
        """Persist the first observation boundary; never backfill existing guides."""
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
            cfg = settings_defaults(json.loads(row[0]) if row else {})
            cfg.setdefault('guide_bonus_started_at', now)
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (guild, json.dumps(cfg)))
        return cfg

    def guide_bonus(self, guild, user, thread, created_at):
        """Fixed earned text XP, independent of cooldown/Booster; one durable receipt per guide.

        The caller verifies an actual new human-authored game-forum starter. Receipts
        deliberately outlive short-lived message receipts and membership resets.
        """
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
            cfg = settings_defaults(json.loads(row[0]) if row else {})
            cutoff = cfg.get('guide_bonus_started_at')
            if (cfg['mode'] == 'off' or cutoff is None or
                    created_at < max(cutoff, cfg.get('cutover_at', 0))):
                return None
            if not db.execute('INSERT OR IGNORE INTO guide_receipts VALUES(?,?,?,?)',
                              (guild, thread, user, created_at)).rowcount:
                return None
            event = f'guide:{thread}'
            if not db.execute('INSERT OR IGNORE INTO xp_events VALUES(?,?,?,?,?,?)',
                              (guild, event, user, 'text', GUIDE_THREAD_BONUS, created_at)).rowcount:
                return None
            db.execute('INSERT OR IGNORE INTO xp(guild,user) VALUES(?,?)', (guild, user))
            old = db.execute('SELECT total FROM xp WHERE guild=? AND user=?', (guild, user)).fetchone()[0]
            db.execute('UPDATE xp SET total=total+?,text=text+? WHERE guild=? AND user=?',
                       (GUIDE_THREAD_BONUS, GUIDE_THREAD_BONUS, guild, user))
            db.execute('INSERT INTO periods VALUES(?,?,?,?) ON CONFLICT(guild,user,week) DO UPDATE SET points=points+excluded.points',
                       (guild, user, calendar(created_at)[1], GUIDE_THREAD_BONUS))
            if cfg['mode'] == 'active':
                db.execute('INSERT INTO role_jobs VALUES(?,?,?,?) ON CONFLICT(guild,user) DO UPDATE SET total=excluded.total',
                           (guild, user, old + GUIDE_THREAD_BONUS, old))
        return old, old + GUIDE_THREAD_BONUS

    @staticmethod
    def _clear_membership(db,guild,user,now):
        row=db.execute('SELECT * FROM xp WHERE guild=? AND user=?',(guild,user)).fetchone()
        periods=db.execute('SELECT * FROM periods WHERE guild=? AND user=?',(guild,user)).fetchall()
        if row:
            db.execute('INSERT INTO departed_users(guild,user,stamp,snapshot) VALUES(?,?,?,?)',
                       (guild,user,now,json.dumps(dict(xp=row,periods=periods))))
        for table in ('voice_pending','card_style','xp','periods','cooldowns','bindings','notice_state','role_jobs','repair_attempts'):
            db.execute(f'DELETE FROM {table} WHERE guild=? AND user=?',(guild,user))

    def ensure_membership(self,guild,user,joined,now,*,previous_join=None):
        """Fence a membership generation and seed proven returners once, without weekly XP."""
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            cfg={**DEFAULTS,**(json.loads(raw[0]) if raw else {})}
            records=dict(cfg.get('member_lifecycles',{}));key=str(user);prior=records.get(key)
            comparison=compare_membership_joins(joined,prior['joined']) if prior else None
            if comparison is not None and comparison<0:return False
            same=comparison==0
            if same and prior.get('departed'):return False
            if same:
                # Retain Gateway precision across REST refreshes and restarts.
                if joined>prior['joined']:
                    records[key]={**prior,'joined':joined}
                    cfg['member_lifecycles']=records
                    db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(guild,json.dumps(cfg)))
                # Ready/resume and every later live credit confirm the actual
                # membership before a pending award can affect this balance.
                if cfg['mode'] == 'active':
                    self._finish_voice(db, guild, user, cfg)
                return True
            db.execute('DELETE FROM voice_pending WHERE guild=? AND user=?', (guild, user))
            returning=bool(prior or (previous_join is not None and compare_membership_joins(previous_join,joined)!=0) or
                db.execute('SELECT 1 FROM departed_users WHERE guild=? AND user=? LIMIT 1',(guild,user)).fetchone())
            reset=cfg['mode']=='active' and cfg['clear_on_leave'] and returning
            if reset:
                self._clear_membership(db,guild,user,now)
                base=threshold(5)
                db.execute('INSERT INTO xp(guild,user,total,imported) VALUES(?,?,?,?)',(guild,user,base,base))
                db.execute('INSERT INTO notice_state VALUES(?,?,?)',(guild,user,5))
                db.execute('INSERT INTO role_jobs VALUES(?,?,?,?)',(guild,user,base,base))
            records[key]=dict(joined=joined,departed=False,returning=returning,
                              reset_at=joined if reset else (prior or {}).get('reset_at'),seeded=reset)
            cfg['member_lifecycles']=records
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(guild,json.dumps(cfg)))
        return True

    def award(self, guild, user, source, event, now, *, multiplier=1):
        if source not in ('text','activity','voice'):
            raise ValueError('Unknown XP source')
        if source == 'activity' and event.startswith(('interest:', 'i:interest:')):
            return None  # Defense for queued/legacy callers; never alter historical XP.
        cfg = self.settings(guild)
        if cfg['mode'] == 'off' or now < cfg.get('cutover_at',0):
            return None
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            if not self._reserve(db, guild, user, source, event, now, cfg):
                return None
            amount = cfg['voice_xp'] if source == 'voice' else max(1, int(multiplier))
            return self._record_award(db,guild,user,source,event,now,amount,calendar(now)[1],cfg)

    @staticmethod
    def _reserve(db, guild, user, source, event, now, cfg):
        day = calendar(now)[0]
        bucket = 'voice' if source == 'voice' else 'engagement'
        cooldown = cfg['voice_interval'] if source == 'voice' else max(cfg['text_cooldown'], cfg['activity_cooldown'])
        # A message ID is consumed even during cooldown. Later embed edits cannot farm XP.
        db.execute('DELETE FROM receipts WHERE guild=? AND stamp<?',(guild,now-7*86400))
        if db.execute('INSERT OR IGNORE INTO receipts VALUES(?,?,?)',(guild,event,now)).rowcount == 0:
            return None
        row = db.execute('SELECT stamp,day,count FROM cooldowns WHERE guild=? AND user=? AND bucket=?',
                         (guild,user,bucket)).fetchone()
        if row and now-row[0] < cooldown:
            return None
        countrow = db.execute('SELECT day,count FROM cooldowns WHERE guild=? AND user=? AND bucket=?',
                             (guild,user,'activity_cap')).fetchone()
        count = countrow[1] if countrow and countrow[0] == day else 0
        if source == 'activity' and cfg['activity_daily_cap']>0 and count >= cfg['activity_daily_cap']:
            return None
        if source == 'activity':
            db.execute('INSERT OR REPLACE INTO cooldowns VALUES(?,?,?,?,?,?)',
                       (guild,user,'activity_cap',now,day,count+1))
        db.execute('INSERT OR REPLACE INTO cooldowns VALUES(?,?,?,?,?,?)',(guild,user,bucket,now,day,0))
        return True

    def settle_voice(self, guild, user, joined, *, ordinary=None, shares=()):
        """Reserve already observed awards, then materialize them on the same ledger.

        Only the live, membership-fenced path calls this. A share may be due
        independently of the voice interval. No inference from a clock or a
        cooldown receipt is valid after process loss.
        """
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            cfg = self._active_membership(db, guild, user, joined)
            if cfg is None:
                return False, None
            due = []
            if ordinary:
                event, stamp = ordinary
                due.append((event, stamp, cfg['voice_xp'], True))
            for channel, session, segment, stamp in shares:
                due.append((f'vs:{channel}:{user}:{session}:{segment}', stamp, 1, False))
            reserved = False
            for event, stamp, amount, regular in due:
                if stamp < max(cfg['member_lifecycles'][str(user)]['joined'], cfg.get('cutover_at', 0)):
                    continue
                if db.execute('SELECT 1 FROM xp_events WHERE guild=? AND event=? UNION ALL '
                              'SELECT 1 FROM voice_pending WHERE guild=? AND event=?',
                              (guild, event, guild, event)).fetchone():
                    continue
                if regular and not self._reserve(db, guild, user, 'voice', event, stamp, cfg):
                    continue
                db.execute('INSERT INTO voice_pending VALUES(?,?,?,?,?,?)',
                           (guild, user, event, cfg['member_lifecycles'][str(user)]['joined'], stamp, amount))
                reserved = True
            if not reserved:
                return False, None
            # Includes the ordinary receipt and cooldown. A crash after this
            # point must not rerun cooldown checks or depend on today's rates.
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            cfg = self._active_membership(db, guild, user, joined)
            if cfg is None:
                return False, None
            return self._finish_voice(db, guild, user, cfg, ordinary)

    @staticmethod
    def _active_membership(db, guild, user, joined):
        row = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
        cfg = json.loads(row[0]) if row else {}
        prior = cfg.get('member_lifecycles', {}).get(str(user))
        if (cfg.get('mode') == 'active' and prior and not prior.get('departed')
                and compare_membership_joins(prior['joined'], joined) == 0):
            return settings_defaults(cfg)
        return None

    def _finish_voice(self, db, guild, user, cfg, ordinary=None):
        """Caller holds BEGIN IMMEDIATE and has verified the active membership."""
        joined = cfg['member_lifecycles'][str(user)]['joined']
        pending = db.execute('SELECT event,joined,stamp,amount FROM voice_pending '
                             'WHERE guild=? AND user=? ORDER BY stamp,rowid', (guild, user)).fetchall()
        normal, result = False, None
        for event, generation, stamp, amount in pending:
            if (compare_membership_joins(generation, joined) != 0 or
                    stamp < max(generation, cfg.get('cutover_at', 0))):
                continue
            proof = db.execute('SELECT user,source,stamp,amount FROM xp_events WHERE guild=? AND event=?',
                               (guild, event)).fetchone()
            parts = event.split(':')
            if (len(parts) < 3 or parts[2] != str(user) or
                    not ((parts[0] in ('v', 'vsolo') and len(parts) == 4 and 1 <= amount <= 100)
                         or (parts[0] == 'vs' and len(parts) == 5 and amount == 1))):
                continue
            if proof is None:
                old, new = self._record_award(db, guild, user, 'voice', event, stamp, amount,
                                              calendar(stamp)[1], cfg)
                result = (result[0] if result else old, new)
                normal |= ordinary == (event, stamp)
            elif proof != (user, 'voice', stamp, amount):
                continue  # Conflicting evidence stays pending for review.
            db.execute('DELETE FROM voice_pending WHERE guild=? AND event=?', (guild, event))
        return normal, result

    def share_bonus(self, guild, user, channel, session, segment, completed):
        """One receipt per completed Go Live segment, separate from normal voice cooldown."""
        event = f'vs:{channel}:{user}:{session}:{segment}'
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
            if not row:
                return None
            cfg = json.loads(row[0])
            if cfg['mode'] not in ('active', 'preview') or completed < cfg.get('cutover_at', 0):
                return None
            return self._record_award(db, guild, user, 'voice', event, completed, 1,
                                      calendar(completed)[1], cfg)

    @staticmethod
    def _record_award(db,guild,user,source,event,now,amount,week,cfg):
        db.execute('INSERT OR IGNORE INTO xp(guild,user) VALUES(?,?)',(guild,user))
        old = db.execute('SELECT total FROM xp WHERE guild=? AND user=?',(guild,user)).fetchone()[0]
        if db.execute('INSERT OR IGNORE INTO xp_events VALUES(?,?,?,?,?,?)',(guild,event,user,source,amount,now)).rowcount==0:
            return None
        if cfg['mode']=='active':
            db.execute('INSERT INTO role_jobs VALUES(?,?,?,?) ON CONFLICT(guild,user) DO UPDATE SET total=excluded.total',(guild,user,old+amount,old))
        db.execute(f'UPDATE xp SET total=total+?,{source}={source}+? WHERE guild=? AND user=?',
                   (amount,amount,guild,user))
        db.execute('INSERT INTO periods VALUES(?,?,?,?) ON CONFLICT(guild,user,week) DO UPDATE SET points=points+excluded.points',
                   (guild,user,week,amount))
        return old, old+amount

    def daily_task_count(self, guild, user, source, now, *, joined=0):
        """Count committed source events, not multiplied XP or imported history."""
        if source not in ('text', 'voice'):
            return 0
        current = datetime.fromtimestamp(now, TZ)
        start = current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with connect_sqlite(self.path) as db:
            return db.execute(
                "SELECT COUNT(*) FROM xp_events WHERE guild=? AND user=? AND source=? AND event NOT LIKE 'guide:%' AND event NOT LIKE 'vs:%' AND event NOT LIKE 'vsolo:%' AND stamp>=? AND stamp<=?",
                (guild, user, source, max(start, joined), now)).fetchone()[0]

    def daily_bonus(self,guild,user,day,now):
        """One +5 task reward per Hong Kong day; no engagement cooldown changes."""
        if day != calendar(now)[0]:raise ValueError('Invalid task day')
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            if not row or json.loads(row[0]).get('mode')!='active':return None
            if not db.execute('INSERT OR IGNORE INTO xp_events VALUES(?,?,?,?,?,?)',
                              (guild,f'daily-task:{day}:{user}',user,'daily_task',5,now)).rowcount:return None
            db.execute('INSERT OR IGNORE INTO xp(guild,user) VALUES(?,?)',(guild,user))
            old=db.execute('SELECT total FROM xp WHERE guild=? AND user=?',(guild,user)).fetchone()[0]
            db.execute('UPDATE xp SET total=total+5,activity=activity+5 WHERE guild=? AND user=?',(guild,user))
            db.execute('INSERT INTO periods VALUES(?,?,?,?) ON CONFLICT(guild,user,week) DO UPDATE SET points=points+excluded.points',
                       (guild,user,calendar(now)[1],5))
            db.execute('INSERT INTO role_jobs VALUES(?,?,?,?) ON CONFLICT(guild,user) DO UPDATE SET total=excluded.total',(guild,user,old+5,old))
        return old,old+5

    def public_card(self, guild, user):
        """A public view never requests XP sources, position, wallet or private handles."""
        with connect_sqlite(self.path) as db:
            total, style = db.execute(
                """SELECT (SELECT total FROM xp WHERE guild=? AND user=?),
                          (SELECT style FROM card_style WHERE guild=? AND user=?)""",
                (guild, user, guild, user)).fetchone()
        return level_for(total or 0), rank_name(total or 0), style or DEFAULT_CARD_STYLE

    def card_style(self, guild, user):
        with connect_sqlite(self.path) as db:
            row = db.execute('SELECT style FROM card_style WHERE guild=? AND user=?', (guild, user)).fetchone()
        return row[0] if row else DEFAULT_CARD_STYLE

    def set_card_style(self, guild, user, style):
        if style not in CARD_STYLES:
            raise ValueError("Unknown card style")
        with connect_sqlite(self.path) as db:
            db.execute('INSERT OR REPLACE INTO card_style(guild,user,style) VALUES (?,?,?)', (guild, user, style))

    def profile(self, guild, user):
        with connect_sqlite(self.path) as db:
            row = db.execute('SELECT total,text,activity,voice,imported FROM xp WHERE guild=? AND user=?',
                             (guild,user)).fetchone() or (0,0,0,0,0)
        return dict(zip(('total','text','activity','voice','imported'),row))

    def voice_totals(self, guild, users):
        """Read just the voice totals on one private diagnostic page."""
        if not users:
            return {}
        params = ",".join("?" for _ in users)
        with connect_sqlite(self.path) as db:
            return dict(db.execute(
                f"SELECT user, voice FROM xp WHERE guild=? AND user IN ({params})",
                (guild, *users)))

    def event_proof(self,guild,event):
        with connect_sqlite(self.path) as db:
            return db.execute('SELECT user,amount,stamp FROM xp_events WHERE guild=? AND event=?',
                              (guild,event)).fetchone()

    def engagement_events(self,guild,start,cutoff):
        with connect_sqlite(self.path) as db:
            return db.execute("SELECT event,user,stamp FROM xp_events WHERE guild=? AND source IN ('text','activity') AND event NOT LIKE 'guide:%' AND stamp>=? AND stamp<=?",(guild,start,cutoff)).fetchall()

    def leaderboard(self,guild,week=None,page=1):
        if type(page) is not int or not 1<=page<=10000: raise ValueError("Invalid page")
        offset=(page-1)*10
        with connect_sqlite(self.path) as db:
            if week:
                return db.execute('SELECT user,points FROM periods WHERE guild=? AND week=? ORDER BY points DESC,user LIMIT 10 OFFSET ?',
                                  (guild,week,offset)).fetchall()
            return db.execute('SELECT user,total FROM xp WHERE guild=? ORDER BY total DESC,user LIMIT 10 OFFSET ?',(guild,offset)).fetchall()

    def bind(self,guild,bot,name,user):
        digest = hashlib.sha256(name.encode()).hexdigest()
        with connect_sqlite(self.path) as db:
            db.execute('INSERT OR REPLACE INTO bindings VALUES(?,?,?,?)',(guild,bot,digest,user))

    def resolve(self,guild,bot,name):
        digest = hashlib.sha256(name.encode()).hexdigest()
        with connect_sqlite(self.path) as db:
            row = db.execute('SELECT user FROM bindings WHERE guild=? AND bot=? AND namehash=?',(guild,bot,digest)).fetchone()
        return row[0] if row else None

    def engagement_inventory(self,guild,start,cutoff):
        """Distinguish retained XP from pre-baseline shadow, keyed by durable event ID."""
        with connect_sqlite(self.path) as db:
            live=db.execute("SELECT event,user,source,amount,stamp FROM xp_events WHERE guild=? AND source IN ('text','activity') AND event NOT LIKE 'guide:%' AND stamp>=? AND stamp<=?",(guild,start,cutoff)).fetchall()
            archived=db.execute("SELECT s.events FROM hybrid_shadow s JOIN hybrid_plans p ON p.plan=s.plan AND p.guild=s.guild WHERE s.guild=? AND p.state='applied'",(guild,)).fetchall()
        lifecycles=self.settings(guild).get('member_lifecycles',{})
        retained={row[0]:dict(user=row[1],source=row[2],amount=row[3],stamp=row[4]) for row in live
                  if not lifecycles.get(str(row[1]),{}).get('departed') and
                  row[4]>=(lifecycles.get(str(row[1]),{}).get('reset_at') or 0)}
        shadow={}
        for (encoded,) in archived:
            for event,user,source,amount,stamp in json.loads(encoded):
                if source in ('text','activity') and not event.startswith('guide:') and start<=stamp<=cutoff and event not in retained:
                    shadow[event]=dict(user=user,source=source,amount=amount,stamp=stamp)
        return dict(retained=retained,archived=shadow)

    def adjust(self,guild,user,actor,delta,reason,now):
        if not reason.strip() or len(reason)>200 or abs(delta)>1_000_000:
            raise ValueError('需要原因（最多 200 字），每次最多調整 1,000,000 XP。')
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO xp(guild,user) VALUES(?,?)',(guild,user))
            old = db.execute('SELECT total FROM xp WHERE guild=? AND user=?',(guild,user)).fetchone()[0]
            new = max(0,old+delta)
            db.execute('UPDATE xp SET total=? WHERE guild=? AND user=?',(new,guild,user))
            cfgrow=db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            if cfgrow and json.loads(cfgrow[0]).get('mode')=='active':
                db.execute('INSERT INTO role_jobs VALUES(?,?,?,?) ON CONFLICT(guild,user) DO UPDATE SET total=excluded.total',(guild,user,new,old))
            db.execute('INSERT INTO adjustments(guild,user,actor,delta,reason,stamp) VALUES(?,?,?,?,?,?)',
                       (guild,user,actor,new-old,reason,now))
        return old,new

    def rank_position(self,guild,user):
        with connect_sqlite(self.path) as db:
            row=db.execute('SELECT total FROM xp WHERE guild=? AND user=?',(guild,user)).fetchone()
            if row is None: return None
            return 1+db.execute('SELECT count(*) FROM xp WHERE guild=? AND (total>? OR (total=? AND user<?))',(guild,row[0],row[0],user)).fetchone()[0]

    def member_left(self,guild,user,now,joined=None):
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            cfg={**DEFAULTS,**(json.loads(raw[0]) if raw else {})}
            records=dict(cfg.get('member_lifecycles',{}));key=str(user);prior=records.get(key)
            if joined is not None and prior:
                if compare_membership_joins(prior['joined'],joined)!=0:return False
                joined=max(joined,prior['joined'])
            if prior and prior.get('departed'):return False
            self._clear_membership(db,guild,user,now)
            records[key]={**(prior or {}),'joined':joined if joined is not None else (prior or {}).get('joined',0),
                          'departed':True,'reset_at':now}
            cfg['member_lifecycles']=records
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(guild,json.dumps(cfg)))
        return True

    def claim_weekly_notice(self,guild,period):
        with connect_sqlite(self.path) as db:
            return bool(db.execute('INSERT OR IGNORE INTO weekly_notices VALUES(?,?)',(guild,period)).rowcount)

    def begin_weekly_publication(self,guild,period):
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            cfg={**DEFAULTS,**(json.loads(raw[0]) if raw else {})}
            publications=dict(cfg.get('weekly_publications',{}));old=publications.get(period)
            if not old and db.execute('SELECT 1 FROM weekly_notices WHERE guild=? AND period=?',(guild,period)).fetchone():
                old=dict(state='uncertain',attempt='legacy')
            if old and old['state']!='failed':
                if old['state']=='pending':old={**old,'state':'uncertain'}
                publications[period]=old
                claimed=False
            else:
                old=dict(state='pending',attempt=uuid.uuid4().hex)
                publications[period]=old;claimed=True
            cfg['weekly_publications']=publications
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(guild,json.dumps(cfg)))
        return {**old,'claimed':claimed}

    def finish_weekly_publication(self,guild,period,attempt,state,message=None):
        if state not in ('sent','failed','uncertain'):raise ValueError('Invalid publication state')
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            raw=db.execute('SELECT value FROM settings WHERE guild=?',(guild,)).fetchone()
            cfg=json.loads(raw[0]);publications=dict(cfg.get('weekly_publications',{}))
            old=publications.get(period)
            if not old or old['attempt']!=attempt:return
            publications[period]={**old,'state':state,'message':message}
            cfg['weekly_publications']=publications
            db.execute('UPDATE settings SET value=? WHERE guild=?',(json.dumps(cfg),guild))

    def release_weekly_notice(self,guild,period):
        with connect_sqlite(self.path) as db:db.execute('DELETE FROM weekly_notices WHERE guild=? AND period=?',(guild,period))

    def pending_roles(self,guild,limit=5,now=None):
        import time
        now=time.time() if now is None else now
        with connect_sqlite(self.path) as db:
            return db.execute('SELECT j.user,j.total,j.old_total FROM role_jobs j LEFT JOIN repair_attempts a ON j.guild=a.guild AND j.user=a.user WHERE j.guild=? AND coalesce(a.not_before,0)<=? ORDER BY coalesce(a.not_before,0),j.user LIMIT ?',(guild,now,limit)).fetchall()

    def mark_repaired(self,guild,user,total):
        with connect_sqlite(self.path) as db:
            removed=db.execute('DELETE FROM role_jobs WHERE guild=? AND user=? AND total=?',(guild,user,total)).rowcount
            if removed: db.execute('DELETE FROM repair_attempts WHERE guild=? AND user=?',(guild,user))

    def defer_repair(self,guild,user,now):
        with connect_sqlite(self.path) as db:
            row=db.execute('SELECT attempts FROM repair_attempts WHERE guild=? AND user=?',(guild,user)).fetchone()
            attempts=(row[0] if row else 0)+1
            delay=min(3600,30*2**min(attempts,7))
            db.execute('INSERT OR REPLACE INTO repair_attempts VALUES(?,?,?,?)',(guild,user,attempts,now+delay))

    def notice_level(self,guild,user,initial):
        with connect_sqlite(self.path) as db:
            db.execute('INSERT OR IGNORE INTO notice_state VALUES(?,?,?)',(guild,user,initial))
            return db.execute('SELECT level FROM notice_state WHERE guild=? AND user=?',(guild,user)).fetchone()[0]

    def mark_notice(self,guild,user,level):
        with connect_sqlite(self.path) as db:
            db.execute('INSERT INTO notice_state VALUES(?,?,?) ON CONFLICT(guild,user) DO UPDATE SET level=max(level,excluded.level)',(guild,user,level))

    def import_levels(self,guild,rows,now,*,commit=False):
        """One-time verified level baseline. Preserves earned XP; never guesses Amari raw-XP curve."""
        ids=set()
        for uid,level in rows:
            if uid<=0 or uid>=2**63 or uid in ids or not 0<=level<=10000:
                raise ValueError('ID／等級無效，或有重複玩家。')
            ids.add(uid)
        if not rows or len(rows)>10000:
            raise ValueError('匯入需有 1–10,000 位玩家。')
        digest=hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM imports WHERE guild=?',(guild,)).fetchone():
                raise ValueError('已匯入過；禁止重複或覆蓋，請使用管理調整。')
            if not commit:
                return len(rows)
            for uid,level in rows:
                amount=legacy_threshold(level)
                db.execute('INSERT OR IGNORE INTO xp(guild,user) VALUES(?,?)',(guild,uid))
                db.execute('UPDATE xp SET total=total+?,imported=? WHERE guild=? AND user=?',(amount,amount,guild,uid))
            db.execute('INSERT INTO imports VALUES(?,?,?)',(guild,digest,now))
        return len(rows)


def battle_identity(embeds):
    """Return (mention ID, author username) or (None, pet owner's username).

    Only call after exact bot ID + thread allowlist verification. No generic mention guessing.
    """
    import re
    if len(embeds)<2:
        return None
    header, result = embeds[0], embeds[1]
    title = result.get('title','')
    if not title.endswith(' attack!'):
        return None
    text = result.get('description','')+' '+ ' '.join(str(f.get('name',''))+' '+str(f.get('value','')) for f in result.get('fields',[]))
    if not any(marker in text for marker in ('Damage Taken','You tried attacking','saved you from death','You defeated','You casted')):
        return None
    desc=header.get('description','')
    mentions=re.findall(r'<@!?(\d+)>',desc)
    name=header.get('author',{}).get('name','') or header.get('title','')
    if len(set(mentions))==1 and name:
        return int(mentions[0]),name
    # Real pet cards append level and species details after the owner line.
    pet=re.fullmatch(r"\*?([a-zA-Z0-9_.]+)'s pet attacking\*?",desc.strip().split('\n',1)[0])
    if pet and not mentions:
        return None,pet[1]
    return None


LEVEL_NOTICE_NOTE = "等級記錄你在這裡參與的點滴。每位玩家都同樣重要，祝你繼續玩得開心！"


def render_notice(cfg,member,level,milestone):
    import discord
    template=(cfg['announcement_template'] if milestone in RETIRED_REWARD_LEVELS else
              cfg['level_templates'].get(str(milestone),cfg['announcement_template']))
    return template.replace('{user.ping}',member.mention).replace('{user}',discord.utils.escape_mentions(discord.utils.escape_markdown(member.display_name))).replace('{level}',str(level))[:1900]



def build_level_notice_embed(cfg, member, level, milestone, *, rank_promotion):
    """Amari-style box; reuse the configured announcement template verbatim."""
    import discord
    name = getattr(member, 'global_name', None) or getattr(member, 'name', None) or member.display_name
    embed = discord.Embed(title=f'{name} leveled up!'[:256],
        description=render_notice(cfg, member, level, milestone), color=0xFFF0B3)
    guild = member.guild
    footer = dict(text=getattr(guild, 'name', 'Con9sole【家用夠】'))
    if rank_promotion:
        footer['text'] += f' · {LEVEL_NOTICE_NOTE}'
    icon = getattr(guild, 'icon', None)
    if icon:
        footer['icon_url'] = str(icon.url)
    embed.set_footer(**footer)
    return embed
