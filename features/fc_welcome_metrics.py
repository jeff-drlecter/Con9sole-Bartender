"""Aggregate-only, read-only FC welcome trial outcomes from existing observations.

No member census, new person-level event store, rewards or notifications. Join
attribution uses the referral observer's unambiguous code, never today's invite
name or a member's claimed source. All timestamps are epoch seconds; presentation
uses Hong Kong time. Windows are rolling 7 x 24 hours, not calendar-day cohorts.
"""
from datetime import datetime
import math
from pathlib import Path
import sqlite3

from features.game_routing import voice_destination
from features.observed_returns import HK, covered, merge_intervals

DAY = 86400
FC = 'EA SPORTS FC'
FC_DESTINATION = 1564314780989268048
# Existing public campaign codes, with read-only Discord evidence recorded in
# docs/GROWTH_1000_05_SOURCE_CAMPAIGN_PLAN.md (2026-11-17). These identify the
# published link, not where a click occurred; sharing can contaminate attribution.
THREADS_CAMPAIGN_CODES = frozenset({'mpWqwsJMX3', 'S5nSjRzX9M'})


def observed_game(plan, session, channel, cards):
    """Exact recorded game/route only. Never infer a game from channel names."""
    if plan:
        return plan.get('game') or None
    settings = getattr(cards, 'state', {}).get('settings', {})
    routes = dict(settings.get('routes', {}))
    if settings.get('category') is not None:
        routes.setdefault(str(settings['category']), settings.get('destination'))
    destination = session.get('destination')
    if (destination == FC_DESTINATION
            and voice_destination(channel, routes) == destination
            and session.get('game') in (None, '', FC)
            and session.get('profile') in (None, '', 'fc')):
        return FC
    return None


def _read(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return db


def read_referral_cohort(path, guild, start, end, through, excluded_users):
    """Reuse first-recorded fresh joins and unambiguously matched invite codes."""
    referrals = _read(path)
    try:
        personal_codes = {row[0] for row in referrals.execute(
            'SELECT code FROM referral_links WHERE guild=?', (guild,))}
        joins = referrals.execute('''SELECT j.user,j.joined,j.code FROM referral_joins j
            WHERE j.guild=? AND j.fresh=1 AND j.joined>=? AND j.joined<? AND j.joined<=?
            AND NOT EXISTS (SELECT 1 FROM referral_joins old WHERE old.guild=j.guild
                            AND old.user=j.user AND old.joined<j.joined)
            ORDER BY j.joined,j.user''', (guild,start,end,through)).fetchall()
        since = referrals.execute('SELECT MIN(joined) FROM referral_joins WHERE guild=? AND joined<=?',
                                  (guild,through)).fetchone()[0]
    finally:
        referrals.close()
    joins = [(user,joined,code) for user,joined,code in joins
             if user not in excluded_users and type(user) is int and user > 0]
    return joins, personal_codes, since


def invite_bucket(code, personal_codes):
    if not isinstance(code, str) or not code.strip():
        return 'unknown'
    if code in THREADS_CAMPAIGN_CODES and code not in personal_codes:
        return 'threads_campaign'
    return 'other_verified_invite'


def read_arrival_evidence(path, guild, start, through):
    db = _read(path)
    try:
        intervals = merge_intervals(db.execute('''SELECT start,end FROM outcome_coverage
            WHERE guild=? AND start<=? AND end>=? AND start<=end''', (guild,through,start)).fetchall())
        since = db.execute('''SELECT MIN(start) FROM outcome_coverage
            WHERE guild=? AND start<=? AND start<=end''', (guild,through)).fetchone()[0]
        rows = db.execute('''SELECT a.user,a.session,a.first_seen,s.test,s.origin,
                            s.source_channel,s.voice_channel,s.recorded_game
            FROM outcome_attendance a LEFT JOIN outcome_sessions s
                ON s.guild=a.guild AND s.session=a.session
            WHERE a.guild=? AND a.first_seen>=? AND a.first_seen<=?
            ORDER BY a.first_seen,a.session''', (guild,start,through)).fetchall()
    finally:
        db.close()
    return intervals, rows, since


def known_arrival_source(test, origin, source, voice):
    return (test == 0 and origin in ('linked', 'natural') and type(source) is int and source > 0
            and type(voice) is int and voice > 0)


def report(outcomes_path, referrals_path, guild, start, as_of, *, excluded_channels=(), excluded_users=()):
    """No writes/backfill. Missing schemas raise; the private caller shows unknown.

    Denominators are distinct first-recorded, fresh non-Bot joins, irrespective of
    clicks, RSVP, interests or EXP. Earlier joins/rejoins cannot become newcomers.
    Only complete 7-day windows enter each denominator; successful pending windows
    are shown separately. An unknown earlier attendance or coverage gap from
    joining to first observation cannot anchor a repeat.
    """
    if type(start) is not int or start < 0 or not isinstance(as_of, (int, float)) or not math.isfinite(as_of):
        raise ValueError('Explicit nonnegative epoch start and finite as_of required')
    if not start:
        return dict(status='off')
    end, finish = start + 14*DAY, start + 28*DAY
    result = dict(status='scheduled' if as_of < start else 'active', start=start, end=end,
                  followup_end=finish, as_of=as_of, observed_through=min(as_of, finish))
    if as_of < start:
        return result
    through = result['observed_through']
    excluded_channels, excluded_users = set(excluded_channels), set(excluded_users)
    joins, personal_codes, _ = read_referral_cohort(referrals_path, guild, start, end, through, excluded_users)
    intervals, rows, _ = read_arrival_evidence(outcomes_path, guild, start, through)
    eligible = {user: [] for user,_,_ in joins}
    unknown = {user: [] for user in eligible}
    for user,sid,stamp,test,origin,source,voice,game in rows:
        if user not in eligible or test == 1 or source in excluded_channels or voice in excluded_channels:
            continue
        if not known_arrival_source(test, origin, source, voice) or not game:
            unknown[user].append(stamp)
        elif game == FC:
            eligible[user].append((stamp,sid))
    first = dict(numerator=0, denominator=0, pending=0, pending_success=0, covered=0)
    repeat = dict(numerator=0, denominator=0, pending=0, pending_success=0, covered=0)
    sources = dict(threads_campaign=0, other_verified_invite=0, unknown=0)
    anchors_unknown = unknown_attendance = 0
    for user,joined,code in joins:
        sources[invite_bucket(code, personal_codes)] += 1
        events = [(stamp,sid) for stamp,sid in eligible[user] if joined <= stamp < joined+7*DAY]
        uncertain = [stamp for stamp in unknown[user] if joined <= stamp < joined+14*DAY]
        unknown_attendance += len(uncertain)
        mature = through >= joined+7*DAY
        first['denominator' if mature else 'pending'] += 1
        first['numerator' if mature else 'pending_success'] += bool(events)
        if mature:
            first['covered'] += covered(intervals, joined, joined+7*DAY) and not any(
                stamp < joined+7*DAY for stamp in uncertain)
        if not events:
            continue
        anchor,sid = events[0]
        if not covered(intervals, joined, anchor) or any(stamp <= anchor for stamp in uncertain):
            anchors_unknown += 1
            continue
        mature = through >= anchor+7*DAY
        returned = any(anchor <= stamp < anchor+7*DAY and other != sid for stamp,other in eligible[user])
        repeat['denominator' if mature else 'pending'] += 1
        repeat['numerator' if mature else 'pending_success'] += returned
        if mature:
            repeat['covered'] += covered(intervals, anchor, anchor+7*DAY) and not any(
                anchor <= stamp < anchor+7*DAY for stamp in uncertain)
    for metric in (first, repeat):
        metric['rate'] = (metric['numerator']/metric['denominator']
                          if metric['denominator'] and metric['covered'] == metric['denominator'] else None)
    return dict(result, status='complete' if as_of >= finish else 'active', newcomers=len(joins),
                sources=sources,
                first=first, repeat=repeat,
                unknown_attendance=unknown_attendance, unknown_first_anchor=anchors_unknown,
                excluded_channels=len(excluded_channels), excluded_users=len(excluded_users))


def render(result, code='neutral'):
    if result['status'] == 'off':
        return 'FC 新人試行未設定開始時間；沒有讀取或回填試行資料。'
    stamp = lambda value: datetime.fromtimestamp(value, HK).strftime('%Y-%m-%d %H:%M:%S')
    lines = ['**FC 新人試行私人統計（香港時間）**',
        f"加入批次 [{stamp(result['start'])}, {stamp(result['end'])})；最遲追蹤至 {stamp(result['followup_end'])}",
        f"查閱截至 {stamp(result['as_of'])}；資料截點 {stamp(result['observed_through'])}。"]
    if result['status'] == 'scheduled':
        return '\n'.join(lines + ['試行尚未開始；未讀取歷史資料。'])
    lines += [f"已記錄合資格新加入非 Bot 帳戶：去重 {result['newcomers']}。",
        f"來源連結：已核實 Threads 投放連結 {result['sources']['threads_campaign']}｜其他已核實邀請 {result['sources']['other_verified_invite']}｜未知 {result['sources']['unknown']}。",
        'Threads 分類只代表使用既有已核實投放連結，轉貼可污染來源；不證明點擊平台。Discovery 來源未能核實，不作歸因。']
    for key,label in [('first','加入後 7 日內首次 FC 到場'),('repeat','首次 FC 到場後 7 日內另一 FC 場次')]:
        metric = result[key]
        rate = f"觀測比率 {metric['rate']:.1%}" if metric['rate'] is not None else '覆蓋不足／無成熟樣本，不提供確定比率'
        lines.append(f"{label}：已觀測 {metric['numerator']}／成熟分母 {metric['denominator']}；待到期 {metric['pending']}（已有觀測 {metric['pending_success']}）；完整記錄覆蓋 {metric['covered']}。{rate}。")
    lines += [f"遊戲／來源未知到場 {result['unknown_attendance']} 筆；首次錨點未知 {result['unknown_first_anchor']}（包括加入至首次觀測前的覆蓋缺口），不納入再次到場分母。",
        '14 日只停止收新加入批次，最後一位仍可完成兩段各 7×24 小時觀察；窗口左含右不含，第 7 日同一時刻不計。',
        '只計已記錄、首次加入且 fresh 的非 Bot 帳戶；已知舊成員及重入不重新計。不是獨立真人普查。',
        '到場＝已觀測來源可核實的 FC session 語音出席，不代表完成遊戲、報名、按鈕點擊或 EXP；同場重入不計再次到場。',
        '遊戲標記只在新場次首次觀測時記錄；舊場次、無法核實的自然語音局維持未知，不回填。',
        '觀測／加入事件漏接與測試副帳可能仍未知；無記錄不代表未參與，不推算流失或因果。兩個資料庫分開只讀快照。']
    return '\n'.join(lines)
