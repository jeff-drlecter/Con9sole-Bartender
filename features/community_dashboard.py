"""Private aggregates over the existing attendance, co-play and referral stores."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import math
import sqlite3

from features import club_growth
from features.co_participation import RULE, THRESHOLD
from features.fc_welcome_metrics import DAY, _read, known_arrival_source
from features.growth_baseline import windows
from features.observed_returns import HK, covered, merge_intervals


def _arrivals(db, guild, start, end, excluded):
    rows = db.execute('''SELECT a.user,a.session,a.first_seen,s.test,s.origin,s.source_channel,
                               s.voice_channel,s.recorded_game
        FROM (
            SELECT guild,user,session,first_seen FROM outcome_attendance
            WHERE guild=? AND (first_seen>=? AND first_seen<? OR first_seen IS NULL
                               OR typeof(first_seen) NOT IN ('integer','real') OR first_seen IN (?,?))
            UNION
            SELECT guild,user,session,first_seen FROM outcome_visits
            WHERE guild=? AND (first_seen>=? AND first_seen<? OR first_seen IS NULL
                               OR typeof(first_seen) NOT IN ('integer','real') OR first_seen IN (?,?))
        ) a LEFT JOIN outcome_sessions s ON s.guild=a.guild AND s.session=a.session''',
        (guild, start, end, math.inf, -math.inf, guild, start, end, math.inf, -math.inf))
    users = set()
    sessions = set()
    unknown_game_sessions = set()
    games = {}
    unknown_source = unknown_date = 0
    for user, session, stamp, test, origin, source, voice, game in rows:
        if test == 1 or source in excluded or voice in excluded:
            continue
        if not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
            unknown_date += 1
            continue
        if type(user) is not int or user <= 0 or not known_arrival_source(test, origin, source, voice):
            unknown_source += 1
            continue
        users.add(user)
        sessions.add(session)
        label = club_growth.game_family(game)
        if label is None:
            unknown_game_sessions.add(session)
            continue
        game_users, game_sessions = games.setdefault(label, (set(), set()))
        game_users.add(user)
        game_sessions.add(session)
    ranking = sorted(
        (dict(game=label, accounts=len(accounts), sessions=len(tagged)) for label, (accounts, tagged) in games.items()),
        key=lambda game: (-game['accounts'], -game['sessions'], game['game']))
    return users, dict(sessions=len(sessions), games=ranking, unknown_game_sessions=len(unknown_game_sessions),
                       unknown_arrival_source=unknown_source, unknown_arrival_date=unknown_date)


def _groups(db, guild, start, end, as_of, excluded, intervals, since):
    # One qualification per session is persisted. A linked plan is counted once
    # across its eligible sessions first observed during the seven-day period.
    rows = db.execute('''SELECT s.plan,s.first_seen,s.test,s.origin,s.source_channel,s.voice_channel,c.qualified
        FROM outcome_sessions s LEFT JOIN outcome_coplay c ON c.guild=s.guild AND c.session=s.session
            AND c.voice=s.voice_channel AND c.rule=?
        WHERE s.guild=? AND (s.first_seen>=? AND s.first_seen<? OR s.first_seen IS NULL
                            OR typeof(s.first_seen) NOT IN ('integer','real') OR s.first_seen IN (?,?))''',
        (RULE, guild, start, end, math.inf, -math.inf))
    test_plans = {plan for plan, test, source, voice in db.execute(
        'SELECT plan,test,source_channel,voice_channel FROM outcome_sessions WHERE guild=? AND plan IS NOT NULL',
        (guild,)) if test == 1 or source in excluded or voice in excluded}
    plans = defaultdict(list)
    unknown_starts = unknown_dates = 0
    for plan, started, test, origin, source, voice, qualified in rows:
        if test == 1 or source in excluded or voice in excluded or plan in test_plans:
            continue
        if origin == 'natural' and plan is None and known_arrival_source(test, origin, source, voice):
            continue
        if not isinstance(started, (int, float)) or not math.isfinite(started):
            unknown_dates += 1
            continue
        if origin != 'linked' or not plan or not known_arrival_source(test, origin, source, voice):
            unknown_starts += 1
            continue
        plans[plan].append((started, qualified))

    qualified_plans = mature = pending = unknown = 0
    for sessions in plans.values():
        if any(as_of < started + DAY for started, _ in sessions):
            pending += 1
            continue
        mature += 1
        if any(stamp is not None and started <= stamp < started + DAY for started, stamp in sessions):
            qualified_plans += 1
        elif since is None or any(started < since or not covered(intervals, started, started + DAY)
                                  for started, _ in sessions):
            unknown += 1
    rate = (qualified_plans / mature if mature and not unknown and not unknown_starts and not unknown_dates
            and since is not None and since <= start and covered(intervals, start, end) else None)
    return dict(qualified=qualified_plans, mature=mature, pending=pending, unknown=unknown,
                unknown_starts=unknown_starts, unknown_dates=unknown_dates, rate=rate, since=since)


def report(outcomes_path, referrals_path, guild, as_of, membership, *, excluded_channels=()):
    """Build aggregates in memory without persisting queries or membership."""
    _, start, end = windows(as_of)[0]
    excluded = set(excluded_channels)
    with closing(_read(outcomes_path)) as db:
        since = db.execute('SELECT MIN(start) FROM outcome_coverage WHERE guild=? AND start<=? AND start<=end',
                           (guild, as_of)).fetchone()[0]
        intervals = merge_intervals(db.execute(
            'SELECT start,end FROM outcome_coverage WHERE guild=? AND start<=? AND end>=? AND start<=end',
            (guild, as_of, start)))
        pair_since = db.execute("SELECT stamp FROM outcome_meta WHERE key='coplay_since'").fetchone()
        observed_users, popularity = _arrivals(db, guild, start, end, excluded)
        groups = _groups(db, guild, start, end, as_of, excluded, intervals, pair_since[0] if pair_since else None)
    retention = None
    if referrals_path is not None:
        try:
            cohort = club_growth.report(outcomes_path, referrals_path, guild, as_of, excluded_channels=excluded)
        except (OSError, sqlite3.Error):
            pass
        else:
            summary = cohort['groups']['all']
            retention = dict(start=cohort['start'], referral_since=cohort['referral_since'], joins=summary['joins'],
                             unknown_anchor=summary['unknown_anchor'], repeat=summary['repeat'])

    coverage = sum(max(0, min(b, end) - max(a, start)) for a, b in intervals)
    complete_members = membership is not None and membership.metadata['enumeration_complete']
    current = membership.ids - membership.bot_ids if complete_members else None
    seen_current = len(observed_users & current) if current is not None else None
    roster_size = len(current) if current is not None else None
    activity_rate = (seen_current / roster_size if roster_size and covered(intervals, start, end)
                     and not popularity['unknown_arrival_source'] and not popularity['unknown_arrival_date'] else None)
    return dict(start=start, end=end, as_of=as_of, since=since, coverage=coverage, groups=groups,
                activity=dict(numerator=seen_current, denominator=roster_size, rate=activity_rate,
                              observed=len(observed_users), snapshot=(
                                  membership.metadata['snapshot_finished_at'] if complete_members else None)),
                popularity=popularity, retention=retention)


def render(result):
    def stamp(value):
        return datetime.fromtimestamp(value, HK).strftime('%Y-%m-%d %H:%M') if value is not None else '未知'

    def rate(value):
        return f'{value:.1%}' if value is not None else '比率未知'

    activity, groups, popularity, retention = (result[key] for key in ('activity', 'groups', 'popularity', 'retention'))
    active_sample = ('無完整會員盤點' if activity['denominator'] is None
                     else f"{activity['numerator']}／{activity['denominator']} 個現有非 Bot 帳戶")
    lines = [
        '**社群儀表板（管理員私人統計）**',
        f"最近七個完整香港日 [{stamp(result['start'])}, {stamp(result['end'])})",
        f"語音取樣自 {stamp(result['since'])}｜期間覆蓋 {result['coverage']:.0f}／{result['end']-result['start']:.0f} 秒",
        f"**觀測活躍率** {active_sample}（{rate(activity['rate'])}）。分子為同次盤點成員中曾在期內到場的人。",
        f"合資格語音共見 {activity['observed']} 個帳戶（含其後離開者）｜盤點截至 {stamp(activity['snapshot'])}",
        f"**觀測組隊成功率** {groups['qualified']}／{groups['mature']} 個到期約局（{rate(groups['rate'])}）"
        f"｜未到期 {groups['pending']}｜到期缺證據 {groups['unknown']}",
        f"按期間內首次觀測的已連接場次，每個約局只計一次。每場有 24 小時觀測窗。"
        f"達標須由固定配對的兩個非 Bot 帳戶在同一語音房累積 {THRESHOLD} 秒有效重疊，"
        f"記錄始於 {stamp(groups['since'])}。報名、滿員及單獨到場均不計為達標，完成遊戲未知。",
        f"組隊場次來源不明 {groups['unknown_starts']} 筆｜未能分派日期 {groups['unknown_dates']} 筆。",
        '**七日留存（首場後回訪）**',
    ]
    if retention is None:
        lines.append('新加入來源無法讀取，留存未知。')
    else:
        lines.extend([
            f"加入批次 [{stamp(retention['start'])}, {stamp(result['as_of'])})"
            f"｜加入紀錄自 {stamp(retention['referral_since'])}｜{retention['joins']} 個新加入帳戶",
            f"首 7 日首次到場能核實後，7×24 小時內到另一場 {club_growth.render_metric(retention['repeat'])}"
            f"｜首次未能核實 {retention['unknown_anchor']} 人。",
            '分母為首場已核實且回訪窗已到期的人。全＝完整覆蓋，待＝未到期，見＝其中已回訪。',
        ])
    lines.extend([
        f"**遊戲人氣（到場觀測）** 合資格 {popularity['sessions']} 場"
        f"｜遊戲不明 {popularity['unknown_game_sessions']} 場",
        '按每款遊戲曾到場的不同帳戶排序，再按場次。跨遊戲帳戶可重疊。',
    ])
    lines.extend(f"・{game['game']} · {game['accounts']} 人／{game['sessions']} 場" for game in popularity['games'])
    if not popularity['games']:
        lines.append('沒有可用遊戲標籤的到場樣本。')
    lines.extend([
        f"來源不明 {popularity['unknown_arrival_source']} 筆｜未能分派日期 {popularity['unknown_arrival_date']} 筆。",
        '只涵蓋已追蹤語音，排除已標記測試及指定測試頻道。未辨識測試帳戶、未追蹤活動及抽樣漏接皆未知。',
    ])
    return '\n'.join(lines)
