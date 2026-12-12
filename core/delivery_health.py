"""Additive observations in existing stores; never delivery reservations or receipts."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3


def record(store, key, result, *, obtained=False, delivered=False, failed=False, pending=None, attempted=True, succeeded=False, now=None):
    import time
    now = time.time() if now is None else now
    with sqlite3.connect(store.path) as db:
        db.execute('CREATE TABLE IF NOT EXISTS delivery_observations (key TEXT PRIMARY KEY, body TEXT NOT NULL)')
        row = db.execute('SELECT body FROM delivery_observations WHERE key=?', (key,)).fetchone()
        data = json.loads(row[0]) if row else {}
        # A scheduler observation is not a delivery attempt or a recovery.
        success = obtained or delivered or succeeded
        data.update(observed=now, result=result,
                    failures=data.get('failures', 0)+1 if failed else 0 if success else data.get('failures', 0))
        if attempted: data['attempt'] = now
        if pending is not None: data['pending'] = pending
        elif success: data['pending'] = False
        if obtained: data['obtained'] = now
        if delivered: data['delivered'] = now
        if failed: data['last_failure'] = now
        db.execute('INSERT OR REPLACE INTO delivery_observations VALUES (?,?)', (key, json.dumps(data)))


def _reader(store):
    uri = Path(store.path).resolve().as_uri() + '?mode=ro'
    return closing(sqlite3.connect(uri, uri=True, timeout=2))


def _valid_row(key, row):
    return (isinstance(key, str) and isinstance(row, dict)
            and type(row.get('failures', 0)) is int and 0 <= row.get('failures', 0) < 10**12
            and isinstance(row.get('pending', False), bool))


def _load_snapshot(store):
    # No table creation, migrations or writes on health-page reads.
    if store is None:
        return {}, False
    rows, bad = {}, False
    with _reader(store) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_observations'").fetchone():
            return {}, False
        for key, body in db.execute('SELECT key,body FROM delivery_observations'):
            try:
                row = json.loads(body)
            except (TypeError, ValueError, RecursionError):
                bad = True
                continue
            if _valid_row(key, row):
                rows[key] = row
            else:
                bad = True
    return rows, bad


def snapshot(store):
    rows, bad = _load_snapshot(store)
    if bad:
        raise ValueError('Invalid delivery observation')
    return rows


def safe_snapshot(store, *, digest=False):
    try:
        rows, bad = _load_snapshot(store)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        rows, bad = {}, True
    if digest and store is not None:
        # A corrupt observation or a full recent history must not hide an
        # unresolved receipt. Do not load article payloads or attempt delivery.
        try:
            with _reader(store) as db:
                if db.execute("SELECT 1 FROM digest_batches WHERE state IN ('sending','uncertain') LIMIT 1").fetchone():
                    rows['receipt_pending'] = dict(result='uncertain', pending=True)
        except (OSError, ValueError, sqlite3.Error):
            bad = True
    return rows, bad


def source_condition(rows, keys, now, ttl):
    values = [rows.get(k, {}) for k in keys]
    failed = sum(v.get('failures', 0) > 0 for v in values)
    stale = sum(v.get('obtained', 0) > 0 and now-v['obtained'] > ttl for v in values)
    unknown = sum(not v.get('obtained') for v in values)
    return 'partial' if failed and failed < len(values) else 'failed' if failed else 'stale' if stale else 'unknown' if unknown else 'ok'


def _observations(data):
    rows = data.get('observations', {})
    incomplete = bool(data.get('read_error'))
    if not isinstance(rows, dict):
        return [], True
    ordered = []
    for key, row in rows.items():
        if not _valid_row(key, row):
            incomplete = True
            continue
        ordered.append((key, row))
    # Uncertain deliveries first, then repeated failures, then ordinary observations.
    ordered.sort(key=lambda pair: (not pair[1].get('pending'), -pair[1].get('failures', 0), pair[0]))
    return ordered, incomplete


def _label(key):
    return key if re.fullmatch(r'[a-zA-Z0-9:._-]{1,96}', key) else '未知來源'


def relative_time(value):
    return f'<t:{int(value)}:R>' if type(value) in (int, float) and 1 <= value < 10**11 else '未知'


_RESULT_LABELS = {
    'obtained': '已取得', 'attempting': '嘗試中', 'source_failed': '來源讀取失敗',
    'outside_window': '未到發送時段', 'empty': '沒有新內容', 'filtered_empty': '篩選後沒有內容',
    'ready': '準備發送', 'sent': '已發送', 'sending': '發送中', 'failed': '失敗',
    'cancelled': '已取消', 'uncertain': '結果不明', 'retry': '等待重試', 'receipt_write_failed': '收據寫入失敗',
    'unchanged': '沒有變化', 'updated': '已更新', 'baseline': '建立基準', 'pending': '待處理',
    'live': '開始直播', 'offline': '直播結束', 'checked_current_batch': '已檢查本批',
    'partial_failure': '部分失敗', 'check_failed': '查詢失敗', 'delivery_failed': '交付失敗',
}


def _source_line(key, row):
    code = row.get('result')
    result = _RESULT_LABELS.get(code, '未知') if isinstance(code, str) else '未知'
    pending = '⚠️ 待核對｜' if row.get('pending') else ''
    failures = f"｜連續失敗 {row['failures']} 次" if row.get('failures') else ''
    return (f"{pending}`{_label(key)}` · {result}{failures}\n"
            f"嘗試 {relative_time(row.get('attempt'))}｜取得 {relative_time(row.get('obtained'))}｜交付 {relative_time(row.get('delivered'))}")


def health_page(data, page):
    rows, incomplete = _observations(data)
    size = 8
    pages = max(1, (len(rows) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    lines = [_source_line(*item) for item in rows[page*size:(page+1)*size]]
    if not lines:
        lines.append('暫時無法取得紀錄。' if incomplete else '尚無觀測紀錄。')
    return page, pages, lines


def format_health(data, *, highlights=True):
    def setting(key):
        value = data.get(key)
        return '開啟' if value is True else '關閉' if value is False else '未知'

    rows, incomplete = _observations(data)
    lines = [f"收集 {setting('collection')}｜私人預覽 {setting('preview')}｜正式推送 {setting('delivery')}"]
    if incomplete:
        lines.append('⚠️ 資料不完整，無法確認總數。')
    elif not rows:
        lines.append('尚無觀測紀錄。')
    else:
        pending = sum(bool(row.get('pending')) for _, row in rows)
        failed = sum(bool(row.get('failures')) for _, row in rows)
        lines.append(f"紀錄 {len(rows)} 項｜待核對 {pending} 項｜連續失敗 {failed} 項")
    if not highlights:
        return '\n'.join(lines)
    for key, row in rows[:2]:
        if row.get('pending') or row.get('failures'):
            lines.append(_source_line(key, row))
    return '\n'.join(lines)
