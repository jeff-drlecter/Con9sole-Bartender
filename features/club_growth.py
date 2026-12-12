"""Private newcomer cohorts over existing referral and squad attendance evidence."""
from datetime import datetime, timedelta
import math

from core.squad_modes import PLAN_MODES
from features.fc_welcome_metrics import (
    DAY, invite_bucket, known_arrival_source, read_arrival_evidence, read_referral_cohort,
)
from features.observed_returns import HK, covered

SOURCES = {
    'all': '全部來源',
    'threads_campaign': '已核實 Threads 投放連結',
    'other_verified_invite': '其他已核實邀請',
    'unknown': '來源未知',
}


def _metric():
    return dict(numerator=0, denominator=0, pending=0, pending_success=0, covered=0)


def _count(metric, mature, seen, complete):
    metric['denominator' if mature else 'pending'] += 1
    metric['numerator' if mature else 'pending_success'] += bool(seen)
    if mature:
        metric['covered'] += complete


def session_game(plan, session):
    """Outside the FC trial accept only a fixed game label, never free text."""
    game = (plan or session).get('game')
    if isinstance(game, str) and game in PLAN_MODES:
        return game
    return None


def _game_family(game):
    # Only exact recognized labels count. NBA editions are the same series.
    if game in ('NBA 2K', 'NBA 2K27'):
        return 'NBA 2K'
    return game if game in PLAN_MODES else None


def report(outcomes_path, referrals_path, guild, as_of, *, excluded_channels=(), excluded_users=()):
    """Read bounded cohorts without introducing new raw observations or stores."""
    if not isinstance(as_of, (float, int)) or not math.isfinite(as_of):
        raise ValueError('A finite report cutoff is required')
    midnight = datetime.fromtimestamp(as_of, HK).replace(hour=0, minute=0, second=0, microsecond=0)
    start = (midnight - timedelta(days=27)).timestamp()
    joins, personal_codes, referral_since = read_referral_cohort(
        referrals_path, guild, start, as_of, as_of, set(excluded_users))
    intervals, rows, attendance_since = read_arrival_evidence(outcomes_path, guild, start, as_of)
    test_channels = set(excluded_channels)
    arrivals = {user: [] for user, _, _ in joins}
    uncertain = {user: [] for user in arrivals}
    for user, sid, stamp, test, origin, source, voice, game in rows:
        if user not in arrivals or test == 1 or source in test_channels or voice in test_channels:
            continue
        if known_arrival_source(test, origin, source, voice):
            arrivals[user].append((stamp, sid, _game_family(game)))
        else:
            uncertain[user].append(stamp)

    groups = {key: dict(joins=0, first=_metric(), repeat=_metric(), unknown_anchor=0,
                        unknown_arrivals=0, different_game=0, unknown_game=0) for key in SOURCES}
    for user, joined, code in joins:
        metrics = groups['all'], groups[invite_bucket(code, personal_codes)]
        first_end = joined + 7 * DAY
        events = [event for event in arrivals[user] if joined <= event[0] < joined + 14 * DAY]
        unknown = [stamp for stamp in uncertain[user] if joined <= stamp < joined + 14 * DAY]
        first = next((event for event in events if event[0] < first_end), None)
        first_complete = covered(intervals, joined, first_end) and not any(stamp < first_end for stamp in unknown)
        for group in metrics:
            group['joins'] += 1
            group['unknown_arrivals'] += len(unknown)
            _count(group['first'], as_of >= first_end, first, first_complete)
        if first is None:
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
                groups=groups)


def _render_metric(metric):
    n, d = metric['numerator'], metric['denominator']
    rate = f"{n / d:.1%}" if d and metric['covered'] == d else '比率未知'
    return (f"{n}／{d}（{rate}；完整覆蓋 {metric['covered']}；"
            f"未到期 {metric['pending']}，其中已觀測 {metric['pending_success']}）")


def render(result):
    def stamp(value):
        return datetime.fromtimestamp(value, HK).strftime('%Y-%m-%d %H:%M:%S') if value is not None else '無記錄'

    lines = [
        '**新人跨遊戲到場與邀請來源（管理員私人統計）**',
        f"香港時間加入批次 [{stamp(result['start'])}, {stamp(result['as_of'])})",
        f"最早可見加入記錄 {stamp(result['referral_since'])}｜最早語音觀測覆蓋 {stamp(result['attendance_since'])}。",
        '只計首次記錄的新加入非 Bot 帳戶，跨遊戲合計並按帳戶去重。加入後 7 日內首次到場；首次到場後 7 日內到另一場才算再次到場。同場重入不計。',
    ]
    for key, label in SOURCES.items():
        group = result['groups'][key]
        lines += [
            f"**{label}** · 新加入 {group['joins']}",
            f"首次 {_render_metric(group['first'])}｜再次 {_render_metric(group['repeat'])}",
            f"到場來源不明 {group['unknown_arrivals']} 筆｜首次觀測缺口或來源不明，未納入再次分母 {group['unknown_anchor']} 人",
            f"成熟再次到場中，觀測到不同遊戲 {group['different_game']}／{group['repeat']['numerator']}（遊戲標記有缺 {group['unknown_game']} 人）",
        ]
    lines += [
        '分母只含時間窗已結束的樣本，覆蓋缺漏時僅列已觀測下限。窗口為 7×24 小時，含起點與排除結束時刻。',
        'Threads 分類依已核實投放連結；轉貼仍可能使用同一連結。無法核實點擊平台或計算點擊轉換率，分組差異不證明因果。',
        '只使用既有約局及自然語音到場記錄；到場無法證明完成遊戲或共同參與。漏接、未辨識的測試帳戶與未知遊戲無法補算。',
    ]
    return '\n'.join(lines)
