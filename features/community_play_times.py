"""Anonymous arrival-time suggestions from existing voice evidence; no new tracking.

The stored evidence is the first observation per session/person/day, not a voice
occupancy timeline. Never infer attendance from plans, registrations or XP.
"""
from collections import defaultdict
from datetime import datetime, timedelta
import math
from pathlib import Path
import sqlite3

from core.sqlite_storage import ClosingConnection, SQLITE_TIMEOUT_SECONDS
from features.observed_returns import HK, merge_intervals

DAYS = 28
WEEKDAYS = ('星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日')


# Separate ordinary time ranges from malformed/undated history, so attendance's
# (guild, first_seen, ...) index can bound the normal 28-day leg. Visits only has
# (guild, user, first_seen, ...): its range leg still scans this guild's history.
# Invalid dates cannot be assigned to a window, so those legs also require a
# guild-history scan. This occasional admin query never creates a new index.
_EVENT_ROWS_SQL = """SELECT a.session,a.user,a.first_seen,s.test,s.source_channel,s.voice_channel,s.origin
    FROM (SELECT guild,session,user,first_seen FROM outcome_attendance
          WHERE guild=? AND first_seen>=? AND first_seen<?
          UNION SELECT guild,session,user,first_seen FROM outcome_visits
          WHERE guild=? AND first_seen>=? AND first_seen<?
          UNION SELECT guild,session,user,first_seen FROM outcome_attendance
          WHERE guild=? AND (first_seen IS NULL OR typeof(first_seen) NOT IN ('integer','real')
                           OR first_seen IN (?,?))
          UNION SELECT guild,session,user,first_seen FROM outcome_visits
          WHERE guild=? AND (first_seen IS NULL OR typeof(first_seen) NOT IN ('integer','real')
                           OR first_seen IN (?,?))) a
    LEFT JOIN outcome_sessions s ON s.guild=a.guild AND s.session=a.session"""


def report(path, guild, now, *, excluded_channels=()):
    """Rank weekday/hour arrival bins for the last 28 complete Hong Kong days.

    A person contributes at most once per local date/hour across all sessions.
    Multiple dates (not repeated joins or a large one-off) support suggestions.
    Nothing is persisted, scheduled, sent or awarded by this query.
    """
    end_day = datetime.fromtimestamp(now, HK).replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = end_day - timedelta(days=DAYS)
    start, end = start_day.timestamp(), end_day.timestamp()
    excluded = set(excluded_channels)
    bins = defaultdict(lambda: dict(samples=set(), dates=set(), users=set()))
    users, sessions, dates = set(), set(), set()
    excluded_rows = unknown = date_unknown = 0
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True,
                         timeout=SQLITE_TIMEOUT_SECONDS, factory=ClosingConnection) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        # UNION also deduplicates the same undated/non-finite event across tables.
        rows = db.execute(_EVENT_ROWS_SQL,
            (guild,start,end,guild,start,end,guild,math.inf,-math.inf,guild,math.inf,-math.inf))
        for session, user, stamp, test, source, voice, origin in rows:
            if test or source in excluded or voice in excluded:
                excluded_rows += 1
                continue
            if not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
                date_unknown += 1
                continue
            if source is None or voice is None or origin not in ('linked', 'natural'):
                unknown += 1
                continue
            local = datetime.fromtimestamp(stamp, HK)
            day = local.date().isoformat()
            bucket = bins[(local.weekday(), local.hour)]
            bucket['samples'].add((user, day))
            bucket['dates'].add(day)
            bucket['users'].add(user)
            users.add(user)
            sessions.add(session)
            dates.add(day)
        since = db.execute("SELECT stamp FROM outcome_meta WHERE key='since'").fetchone()[0]
        intervals = merge_intervals(db.execute(
            'SELECT start,end FROM outcome_coverage WHERE guild=? AND start<? AND end>?',
            (guild,end,start)).fetchall())
    slots = [dict(weekday=weekday, hour=hour, samples=len(values['samples']),
                  dates=len(values['dates']), people=len(values['users']))
             for (weekday,hour), values in bins.items()]
    slots.sort(key=lambda s: (-s['samples'], -s['dates'], s['weekday'], s['hour']))
    # Deterministic and deliberately conservative: one busy date cannot qualify.
    suggestions = sorted((s for s in slots if s['dates'] >= 2),
                         key=lambda s: (-s['dates'], -s['samples'], s['weekday'], s['hour']))[:3]
    return dict(start=start, end=end, as_of=now, since=since, days=DAYS,
                samples=sum(s['samples'] for s in slots), people=len(users),
                sessions=len(sessions), observed_days=len(dates), slots=slots,
                suggestions=suggestions, unknown_rows=unknown, excluded_rows=excluded_rows, date_unknown=date_unknown,
                weekday_dates=[sum((start_day+timedelta(days=i)).weekday() == weekday
                                   for i in range(DAYS)) for weekday in range(7)],
                coverage_seconds=sum(max(0,min(b,end)-max(a,start)) for a,b in intervals))


def render(r, code='neutral'):
    stamp = lambda t: datetime.fromtimestamp(t, HK).strftime('%Y-%m-%d %H:%M')
    def slot(s):
        return (f"{WEEKDAYS[s['weekday']]} {s['hour']:02d}:00–{s['hour']+1:02d}:00："
                f"{s['samples']} 人日小時／{s['people']} 位不同真人；"
                f"支持 {s['dates']}／{r['weekday_dates'][s['weekday']]} 個該星期日期")
    lines = ['**語音到場時段（香港時間）**',
             f"過去 {r['days']} 個完整日 [{stamp(r['start'])}, {stamp(r['end'])})；不含今日。",
             f"樣本 {r['samples']} 人日小時／{r['people']} 位真人／{r['sessions']} 局／{r['observed_days']} 個有到場日期。",
             '同一人同一日期同一小時跨局只計一次；人日小時總數為時段樣本分母。',
             '**較常觀測到場的時段（最多 8 個）**']
    lines.extend(slot(s) for s in r['slots'][:8])
    if not r['slots']:
        lines.append('沒有可用到場觀測；不能解讀為沒有活動。')
    lines.append('**可優先考慮的約局時段（最多 3 個）**')
    lines.extend(slot(s) for s in r['suggestions'])
    if not r['suggestions']:
        lines.append('資料不足：未有時段獲至少兩個不同日期支持，暫不建議。')
    lines.extend([
        '建議按支持日期、再按樣本排序；只供管理員安排時段參考，不保證有人到場或成功配對。',
        f"觀測庫始於 {stamp(r['since'])}；期間已記錄成功抽樣覆蓋 {r['coverage_seconds']:.0f}／{r['end']-r['start']:.0f} 秒。",
        f"排除可辨識測試／指定頻道觀測 {r['excluded_rows']} 筆；來源未知 {r['unknown_rows']} 筆未納入；全庫日期未知 {r['date_unknown']} 筆無法分派期間。",
        '只用已核實約局／自然語音的每日每局首次到場觀測；不是完整在線時數、同時人數或完成遊戲。',
        '未納入 SquadCards 的房間不涵蓋；抽樣漏接、重啟及停機未知，起點及抽樣覆蓋不代表完整紀錄。',
        '未出現的時段不能當作零人；沒有使用報名推論出席，沒有個人配對或自動通知。',
        '再次到場指標可返回「首次觀察／再次到場」查看。'])
    if code == 'hk':
        lines = [line.replace('不能解讀為沒有活動', '唔代表冇活動') for line in lines]
    return '\n'.join(lines)
