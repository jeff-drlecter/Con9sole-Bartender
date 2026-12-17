"""Private newcomer cohorts over existing referral and squad attendance evidence."""
from datetime import datetime, timedelta
import math

from core.squad_modes import PLAN_MODES
from features.fc_welcome_metrics import (
    DAY, invite_bucket, known_arrival_source, read_arrival_evidence, read_referral_cohort,
)
from features.observed_returns import HK, MAX_GAP, covered

SOURCES = {
    'all': '全部來源',
    'threads_campaign': '已核實 Threads 投放連結',
    'other_verified_invite': '其他已核實邀請',
    'unknown': '來源未知',
}
FIRST_WINDOWS = {'first_72h': 3 * DAY, 'first': 7 * DAY}


def _metric():
    return dict(numerator=0, denominator=0, pending=0, pending_success=0, covered=0)


def _count(metric, mature, seen, complete):
    metric['denominator' if mature else 'pending'] += 1
    metric['numerator' if mature else 'pending_success'] += bool(seen)
    if mature:
        metric['covered'] += complete


def _record_coverage_gap(gaps, joined, end, first_sample, last_sample, sampled, source_unknown):
    # Count one timeline reason per window. Unknown sources can overlap any reason.
    if last_sample is None:
        gaps['no_samples'] += 1
    elif joined < first_sample:
        gaps['before_start'] += 1
    elif end > last_sample:
        gaps['after_last'] += 1
    elif not sampled:
        gaps['interrupted'] += 1
    gaps['unknown_source'] += source_unknown


def session_game(plan, session):
    """Outside the FC trial accept only a fixed game label, never free text."""
    game = (plan or session).get('game')
    if isinstance(game, str) and game in PLAN_MODES:
        return game
    return None


def game_family(game):
    # Only exact recognized labels count. NBA editions are the same series.
    if game in ('NBA 2K', 'NBA 2K27'):
        return 'NBA 2K'
    return game if isinstance(game, str) and game in PLAN_MODES else None


def report(outcomes_path, referrals_path, guild, as_of, *, excluded_channels=(), excluded_users=()):
    """Read bounded cohorts without introducing new raw observations or stores."""
    if not isinstance(as_of, (float, int)) or not math.isfinite(as_of):
        raise ValueError('A finite report cutoff is required')
    midnight = datetime.fromtimestamp(as_of, HK).replace(hour=0, minute=0, second=0, microsecond=0)
    start = (midnight - timedelta(days=27)).timestamp()
    joins, personal_codes, referral_since = read_referral_cohort(
        referrals_path, guild, start, as_of, as_of, set(excluded_users))
    intervals, rows, attendance_since = read_arrival_evidence(outcomes_path, guild, start, as_of)
    last_sample = min(intervals[-1][1], as_of) if intervals else None
    test_channels = set(excluded_channels)
    arrivals = {user: [] for user, _, _ in joins}
    uncertain = {user: [] for user in arrivals}
    for user, sid, stamp, test, origin, source, voice, game in rows:
        if user not in arrivals or test == 1 or source in test_channels or voice in test_channels:
            continue
        if known_arrival_source(test, origin, source, voice):
            arrivals[user].append((stamp, sid, game_family(game)))
        else:
            uncertain[user].append(stamp)

    groups = {key: dict(joins=0, first_72h=_metric(), first=_metric(), repeat=_metric(), unknown_anchor=0,
                        unknown_arrivals=0, different_game=0, unknown_game=0) for key in SOURCES}
    coverage_gaps = {key: dict(no_samples=0, before_start=0, after_last=0,
                               interrupted=0, unknown_source=0) for key in FIRST_WINDOWS}
    no_arrival = {key: dict(covered=0, unknown=0) for key in FIRST_WINDOWS}
    for user, joined, code in joins:
        metrics = groups['all'], groups[invite_bucket(code, personal_codes)]
        events = [event for event in arrivals[user] if joined <= event[0] < joined + 14 * DAY]
        unknown = [stamp for stamp in uncertain[user] if joined <= stamp < joined + 14 * DAY]
        first = events[0] if events else None
        for group in metrics:
            group['joins'] += 1
            group['unknown_arrivals'] += len(unknown)
        for key, duration in FIRST_WINDOWS.items():
            end = joined + duration
            mature = as_of >= end
            seen = first is not None and first[0] < end
            sampled = mature and covered(intervals, joined, end)
            source_unknown = any(stamp < end for stamp in unknown)
            complete = sampled and not source_unknown
            for group in metrics:
                _count(group[key], mature, seen, complete)
            if mature:
                _record_coverage_gap(coverage_gaps[key], joined, end, attendance_since,
                                     last_sample, sampled, source_unknown)
                if not seen:
                    no_arrival[key]['covered' if complete else 'unknown'] += 1
        if first is None or first[0] >= joined + FIRST_WINDOWS['first']:
            continue
        anchor, sid, initial_game = first
        if not covered(intervals, joined, anchor) or any(stamp <= anchor for stamp in unknown):
            for group in metrics:
                group['unknown_anchor'] += 1
            continue

        repeat_end = anchor + 7 * DAY
        returns = [game for stamp, other, game in events if anchor < stamp < repeat_end and other != sid]
        complete = covered(intervals, anchor, repeat_end) and not any(anchor < s < repeat_end for s in unknown)
        mature = as_of >= repeat_end
        for group in metrics:
            _count(group['repeat'], mature, returns, complete)
            if mature and returns:
                group['different_game'] += bool(initial_game and any(game and game != initial_game for game in returns))
                group['unknown_game'] += initial_game is None or None in returns

    return dict(start=start, as_of=as_of, referral_since=referral_since, attendance_since=attendance_since,
                last_sample=last_sample, groups=groups, coverage_gaps=coverage_gaps, no_arrival=no_arrival)


def _display_count(value):
    # Keep a single Discord response even with very large cohorts.
    return str(value) if value < 1_000_000 else f'約{value:.2e}'


def render_metric(metric):
    n, d = metric['numerator'], metric['denominator']
    rate = f"{n / d:.1%}" if d and metric['covered'] == d else '比率未知'
    c, pending, seen = map(_display_count, (metric['covered'], metric['pending'], metric['pending_success']))
    return f"{_display_count(n)}／{_display_count(d)}（{rate}｜全 {c}｜待 {pending}〔見 {seen}〕）"


def render(result):
    def stamp(value):
        return datetime.fromtimestamp(value, HK).strftime('%Y-%m-%d %H:%M:%S') if value is not None else '無記錄'

    lines = [
        '**新人入群至首場／邀請來源（管理員私人統計）**',
        f"香港時間加入批次 [{stamp(result['start'])}, {stamp(result['as_of'])})",
        f"最早加入記錄 {stamp(result['referral_since'])}｜語音覆蓋起點 {stamp(result['attendance_since'])}｜批次覆蓋截至 {stamp(result['last_sample'])}",
        '已觀測／到期｜全＝完整覆蓋｜待＝未到期（見＝其中已觀測）。',
    ]
    for key, label in SOURCES.items():
        group = result['groups'][key]
        lines += [
            f"**{label}** · 新加入 {_display_count(group['joins'])}",
            f"72 小時首次 {render_metric(group['first_72h'])}",
            f"7 日首次 {render_metric(group['first'])}｜再次 {render_metric(group['repeat'])}",
            f"到場來源不明 {_display_count(group['unknown_arrivals'])} 筆｜首次未能核實 {_display_count(group['unknown_anchor'])} 人"
            f"｜到期再次跨遊戲 {_display_count(group['different_game'])}／{_display_count(group['repeat']['numerator'])}"
            f"（遊戲不明 {_display_count(group['unknown_game'])} 人）",
        ]
    lines.append('**已到期首次到場的觀測缺口（全部來源）**')
    for key, label in [('first_72h', '72 小時'), ('first', '7 日')]:
        gap = result['coverage_gaps'][key]
        counts = {reason: _display_count(value) for reason, value in gap.items()}
        none = result['no_arrival'][key]
        lines.append(f"{label} · 全覆蓋仍未見到場 {_display_count(none['covered'])} 人"
                     f"｜無到場證據且有缺口 {_display_count(none['unknown'])} 人")
        lines.append(f"無取樣 {counts['no_samples']}｜加入早於觀測 {counts['before_start']}"
                     f"｜窗末未覆蓋 {counts['after_last']}｜中途取樣中斷 {counts['interrupted']}"
                     f"｜到場來源不明 {counts['unknown_source']}（可重疊）")
    lines += [
        f'全覆蓋須連續取樣（間距最多 {MAX_GAP} 秒）且來源已知。全覆蓋為 0 仍可能有人到場。',
        '未知是否離群或卡在哪一步。只計首次新加入非 Bot 帳戶。窗口含起點、不含終點。',
        '再次計首場核實後 7×24 小時內到另一場。Threads 分組按投放連結，點擊平台及因果未知。',
        '只涵蓋已追蹤語音到場，完成遊戲或共同參與仍未知。漏接及未辨識的測試帳戶無法補算。',
    ]
    return '\n'.join(lines)
