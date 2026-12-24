"""Minimal, observational squad outcomes. No XP or message-content access."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import time

from core.sqlite_storage import connect_sqlite
from features.squad_outcome_state import evidence, plan_outcome

HK = ZoneInfo('Asia/Hong_Kong')


def window(period, now):
    local = datetime.fromtimestamp(now, HK)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period in ('week', 'previous_week'):
        start -= timedelta(days=start.weekday())
        if period == 'previous_week':
            return (start - timedelta(days=7)).timestamp(), start.timestamp()
    elif period != 'day':
        raise ValueError('Unknown period')
    return start.timestamp(), now


def test_channel(channel):
    """Conservative labels supplement explicit persisted test flags/ID exclusions."""
    from features.squad_game_chat import pinned_chat
    # An audited game chat may be called e.g. "contest". Keep category and
    # persisted test exclusions, and the old heuristic for all other channels.
    names = [getattr(getattr(channel, 'category', None), 'name', '')]
    if not pinned_chat(channel):
        names.append(getattr(channel, 'name', ''))
    return any(token in name.casefold() for name in names
               for token in ('測試', 'sandbox', 'test'))


class Outcomes:
    def __init__(self, path, clock=time.time):
        self.path, self.clock = Path(path), clock
        with connect_sqlite(self.path) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS outcome_meta (key TEXT PRIMARY KEY, stamp REAL);
                CREATE TABLE IF NOT EXISTS outcome_sessions (
                    guild INTEGER, session TEXT, plan TEXT, first_seen REAL,
                    test INTEGER NOT NULL, PRIMARY KEY(guild,session));
                CREATE TABLE IF NOT EXISTS outcome_coplay (
                    guild INTEGER, session TEXT, voice INTEGER, qualified REAL, rule TEXT,
                    PRIMARY KEY(guild,session));
                CREATE TABLE IF NOT EXISTS outcome_observer_runs (
                    run TEXT PRIMARY KEY, started REAL, last_success REAL, failures INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS outcome_attendance (
                    guild INTEGER, session TEXT, user INTEGER, first_seen REAL,
                    PRIMARY KEY(guild,session,user));
            ''')
            from features.observed_returns import migrate
            migrate(db)
            columns = {row[1] for row in db.execute('PRAGMA table_info(outcome_sessions)')}
            if 'recorded_game' not in columns:
                db.execute('ALTER TABLE outcome_sessions ADD COLUMN recorded_game TEXT')
            db.execute('INSERT OR IGNORE INTO outcome_meta VALUES(?,?)', ('since', self.clock()))
            db.execute('INSERT OR IGNORE INTO outcome_meta VALUES(?,?)', ('natural_since', self.clock()))
            db.execute('INSERT OR IGNORE INTO outcome_meta VALUES(?,?)', ('coplay_since', self.clock()))

    def heartbeat(self, run, *, success, guild=None):
        """Record observation coverage only; offline intervals are never filled in."""
        now = self.clock()
        if guild is not None:
            from features.observed_returns import coverage_sample
            with connect_sqlite(self.path) as db:
                coverage_sample(db, guild, run, now, success)
        with connect_sqlite(self.path) as db:
            db.execute("INSERT OR IGNORE INTO outcome_observer_runs VALUES(?,?,NULL,0)", (run, now))
            if success:
                db.execute("UPDATE outcome_observer_runs SET last_success=? WHERE run=?", (now, run))
            else:
                db.execute("UPDATE outcome_observer_runs SET failures=failures+1 WHERE run=?", (run,))

    def observe(self, guild, session, plan, members, *, test=False, source=None):
        """Caller supplies current Gateway humans only, never accumulated names/RSVPs."""
        now = self.clock()
        with connect_sqlite(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT source_channel,voice_channel,origin,recorded_game FROM outcome_sessions WHERE guild=? AND session=?', (guild,session)).fetchone()
            if source and previous:
                if previous[0] is None:
                    return  # Preserve all legacy rows; today's source cannot explain old attendance.
                if previous[:3] != (source['channel'],source['voice'],source['origin']):
                    raise ValueError('Session source changed; observation is unknown')
                if previous[3] and 'game' in source and previous[3] != source['game']:
                    # A mixed/changed-game session cannot provide a reliable
                    # first-game anchor. Invalidate, never reattribute history.
                    db.execute('UPDATE outcome_sessions SET recorded_game=NULL WHERE guild=? AND session=?',
                               (guild,session))
            db.execute('''INSERT INTO outcome_sessions (guild,session,plan,first_seen,test) VALUES(?,?,?,?,?)
                ON CONFLICT(guild,session) DO UPDATE SET
                plan=COALESCE(outcome_sessions.plan,excluded.plan),
                test=MAX(outcome_sessions.test,excluded.test)''',
                (guild, session, plan, now, int(test)))
            if source:
                # Do not backfill pre-migration attendance with today's source.
                # Preserve legacy session rows as unknown until a genuinely new session.
                db.execute('''UPDATE outcome_sessions SET source_channel=?,voice_channel=?,origin=?,plan_origin=?
                    WHERE guild=? AND session=? AND first_seen=? AND source_channel IS NULL
                    AND NOT EXISTS (SELECT 1 FROM outcome_attendance WHERE guild=? AND session=?)''',
                    (source['channel'],source['voice'],source['origin'],source.get('plan_origin'),
                     guild,session,now,guild,session))
                # Game attribution is prospective and immutable. Today's route or
                # plan must never relabel an earlier person's attendance.
                if previous is None and 'game' in source:
                    db.execute('UPDATE outcome_sessions SET recorded_game=? WHERE guild=? AND session=?',
                               (source.get('game'),guild,session))
            db.executemany('INSERT OR IGNORE INTO outcome_attendance VALUES(?,?,?,?)',
                          [(guild, session, m.id, now) for m in members if not m.bot])
            day = datetime.fromtimestamp(now, HK).date().isoformat()
            db.executemany('INSERT OR IGNORE INTO outcome_visits VALUES(?,?,?,?,?)',
                          [(guild,session,m.id,day,now) for m in members if not m.bot])

    def mark_coplay(self, guild, session, voice, qualified):
        from features.co_participation import RULE
        with connect_sqlite(self.path) as db:
            db.execute('INSERT OR IGNORE INTO outcome_coplay VALUES(?,?,?,?,?)',
                       (guild, session, voice, qualified, RULE))

    def report(self, guild, plans, start, end, *, excluded_channels=(), as_of=None):
        as_of = end if as_of is None else as_of
        excluded = set(excluded_channels)
        with connect_sqlite(self.path) as db:
            observed_tests = {r[0] for r in db.execute(
                'SELECT plan FROM outcome_sessions WHERE guild=? AND test=1', (guild,))}
        all_plans = {p['id']: p for p in plans if p['guild'] == guild}
        clean = [p for p in all_plans.values() if not p.get('analytics_test')
                 and not p.get('test') and not p.get('is_test') and p['channel'] not in excluded
                 and p['id'] not in observed_tests]
        unpublished = sum(p['status'] == 'posting' for p in clean)
        clean = [p for p in clean if p['status'] != 'posting']
        cohort = [p for p in clean if p.get('created_at') is not None
                  and start <= p['created_at'] < end]
        matured = [p for p in cohort if evidence(p, as_of=as_of)['matured']]
        outcome = plan_outcome
        counts = {k: sum(outcome(p) == k for p in matured)
                  for k in ('opened', 'cancelled', 'unopened', 'unknown')}
        ids = {p['id'] for p in cohort}
        with connect_sqlite(self.path) as db:
            since = db.execute("SELECT stamp FROM outcome_meta WHERE key='since'").fetchone()[0]
            natural_since = db.execute("SELECT stamp FROM outcome_meta WHERE key='natural_since'").fetchone()[0]
            origin_filter = 's.source_channel IS NOT NULL AND s.voice_channel IS NOT NULL'
            source_args = []
            if excluded:
                marks = ','.join('?' for _ in excluded)
                origin_filter += f' AND s.source_channel NOT IN ({marks}) AND s.voice_channel NOT IN ({marks})'
                source_args = list(excluded)*2
            plan_marks = ','.join('?' for _ in ids) or 'NULL'
            rows = db.execute(f"""SELECT s.plan,s.session,a.user,a.first_seen,s.first_seen FROM outcome_sessions s
                JOIN outcome_attendance a ON a.guild=s.guild AND a.session=s.session
                WHERE a.guild=? AND a.first_seen<=? AND s.test=0 AND {origin_filter}
                AND (s.plan IN ({plan_marks}) OR (s.plan IS NULL AND s.first_seen>=? AND s.first_seen<?))""",
                (guild,as_of,*source_args,*ids,start,end)).fetchall()
        pairs = {(session, user) for plan, session, user, stamp, _ in rows
                 if plan in ids and stamp <= as_of}
        natural = {(session, user) for plan, session, user, stamp, first in rows
                   if plan is None and start <= first < end and stamp <= as_of}
        with connect_sqlite(self.path) as db:
            coplay_since = db.execute("SELECT stamp FROM outcome_meta WHERE key='coplay_since'").fetchone()[0]
            milestones = db.execute(f"""SELECT s.plan,s.session,s.first_seen,c.qualified FROM outcome_coplay c
                JOIN outcome_sessions s ON s.guild=c.guild AND s.session=c.session
                WHERE s.guild=? AND c.qualified<=? AND s.test=0 AND {origin_filter}
                AND (s.plan IN ({plan_marks}) OR (s.plan IS NULL AND s.first_seen>=? AND s.first_seen<?))""",
                (guild,as_of,*source_args,*ids,start,end)).fetchall()
            unknown_source = db.execute('''SELECT COUNT(*) FROM outcome_attendance a
                JOIN outcome_sessions s ON s.guild=a.guild AND s.session=a.session
                WHERE a.guild=? AND a.first_seen>=? AND a.first_seen<? AND
                (s.source_channel IS NULL OR s.voice_channel IS NULL OR s.origin IS NULL)''',
                (guild,start,end)).fetchone()[0]
            coverage = db.execute("SELECT MAX(last_success), COALESCE(SUM(failures),0) FROM outcome_observer_runs").fetchone()
        users = {user for _, user in pairs}
        per_user = {u: sum(v == u for _, v in pairs) for u in users}
        return dict(start=start, end=end, as_of=as_of, new=len(cohort), matured=len(matured), pending=len(cohort)-len(matured),
                    opened_total=sum(outcome(p) == 'opened' for p in cohort),
                    cancelled_total=sum(outcome(p) == 'cancelled' for p in cohort),
                    unopened_total=sum(outcome(p) == 'unopened' for p in cohort),
                    **counts, rate=(counts['opened']/len(matured)
                        if matured and not counts['unknown'] else None),
                    attendance=len(pairs), unique=len(users),
                    repeat=sum(n > 1 for n in per_user.values()),
                    attendance_sessions=len({s for s, _ in pairs}),
                    per_session=sorted(sum(s == key for s, _ in pairs) for key in {s for s, _ in pairs}),
                    natural_sessions=len({s for s, _ in natural}), natural_attendance=len(natural),
                    natural_unique=len({u for _, u in natural}),
                    coplay=len({plan for plan, _, _, stamp in milestones if plan in ids and stamp <= as_of}),
                    natural_coplay=sum(plan is None and start <= first < end and stamp <= as_of
                                       for plan, _, first, stamp in milestones),
                    unknown_source=unknown_source, coplay_since=coplay_since, last_success=coverage[0], observation_failures=coverage[1], natural_since=natural_since,
                    undated=sum(p.get('created_at') is None for p in clean),
                    excluded=len(all_plans)-len(clean)-unpublished, unpublished=unpublished, since=since,
                    first_created=min((p['created_at'] for p in clean if p.get('created_at') is not None), default=None))


def display(r, code='neutral'):
    rate = f"{r['rate']:.1%}" if r['rate'] is not None else '資料不足／含未知狀態'
    stamp = lambda t: datetime.fromtimestamp(t, HK).strftime('%Y-%m-%d %H:%M')
    attendance = (f"{r['attendance']} 人次｜跨局去重 {r['unique']} 人｜跨局再參與 {r['repeat']} 人"
                  if r['attendance_sessions'] else '出席未知（沒有可用觀測）')
    natural = (f"{r['natural_sessions']} 局／{r['natural_attendance']} 人次／跨局去重 {r['natural_unique']} 人"
               if r['natural_sessions'] else '未觀測／未涵蓋，不能解讀為沒有活動')
    per_session = (f"{min(r['per_session'])}–{max(r['per_session'])} 人" if r['per_session'] else '未知')
    last = stamp(r['last_success']) if r['last_success'] is not None else '尚無記錄'
    result = (f"**社群成效（香港時間）**\n建立區間 [{stamp(r['start'])}, {stamp(r['end'])})；判定截至 {stamp(r['as_of'])}\n"
            f"新約局 {r['new']}｜已到判定期限 {r['matured']}｜未到期限 {r['pending']}\n"
            f"本批全部：已開局 {r['opened_total']}｜未開局 {r['unopened_total']}｜取消 {r['cancelled_total']}\n"
            f"同批到期：約局已開局 {r['opened']}｜未開局 {r['unopened']}｜取消 {r['cancelled']}｜未知 {r['unknown']}\n"
            f"房間開局率 {rate}（分母 {r['matured']}，包括取消；未知時不提供確定比率）\n"
            f"本批約局語音：{attendance}\n有到場觀測 {r['attendance_sessions']} 局；每局去重 {per_session}。其餘出席未知。\n"
            f"自然語音局（首次觀測在期間內）：{natural}；觀測始於 {stamp(r['natural_since'])}，不加入開局率。\n"
            f"無建立日期歷史 {r['undated']} 筆；排除可辨識測試 {r['excluded']} 筆；未發布 {r['unpublished']} 筆。\n"
            f"來源未能核實的歷史到場 {r['unknown_source']} 筆，未納入到場／共同參與統計。\n"
            f"觀測庫始於 {stamp(r['since'])}；最近成功抽樣 {last}；累計記錄的抽樣錯誤 {r['observation_failures']} 次。\n"
            '5 秒抽樣及 Gateway 事件只提供已觀測下限；重啟／漏接未知，開始日期不代表全程覆蓋。\n'
            '開局＝至少一位真人通過既有約 30 秒流程；不等於成功組隊或滿員。\n'
            '報名、稍後到、原有朋友數不是出席；同局重入只計一次，跨局再計人次。\n'
            f"共同參與已觀察達標：約局 {r['coplay']} 局／自然語音 {r['natural_coplay']} 局（始於 {stamp(r['coplay_since'])}）。其餘未知或尚未觀察達標。\n"
            '共同參與＝同一對真人同房有效觀測 120 秒；短斷線不計時、重啟不補算，不代表滿員或完成遊戲。\n'
            '預約到期＝開始後 2 小時；現在玩＝6 小時。')
    if code == 'hk':
        # Only Bot-owned static copy; never translate stored game names/member input.
        result = result.replace('出席未知（沒有可用觀測）', '出席未知（暫時冇可用觀測）')
        result = result.replace('不能解讀為沒有活動', '唔代表冇活動')
        result = result.replace('不等於成功組隊或滿員', '唔等於成功組隊或者滿員')
    return result
