"""Private rank-mapping cutovers. Discord role preparation is operator-owned."""
import json

from core.sqlite_storage import connect_sqlite
from features.community_levels import REWARD_LEVEL_SETS, STAR_REWARD_LEVELS, effective_rewards, preserve_retired_rewards, level_for, settings_defaults, threshold
from features.level_baseline import role_mapping
from features.level_migration import digest


def _repair_scope(profiles, mapping, members, role_id, lower, upper):
    """Shared cutover scope; missing XP never becomes zero or a downgrade."""
    inverse = {rid:level for level,rid in mapping.items()}
    queue = []; held = []; scope = []
    for row in members:
        uid = row['user']; total = profiles.get(uid)
        if total is None:
            if role_id in row['roles']:held.append(uid)
            continue
        if lower <= total < upper:
            current = sorted(rid for rid in row['roles'] if rid in inverse)
            scope.append(dict(user=uid,total=total,roles=current,joined=row.get('joined')))
            if any(inverse[rid] > level_for(total) for rid in current):held.append(uid)
            else:queue.append([uid,total])
    return scope,queue,held


def _queue_silent_repairs(db, guild, rows):
    """Preserve pre-existing pending announcements and repair watermarks."""
    queued = 0
    for uid,total in rows:
        inserted = db.execute('INSERT OR IGNORE INTO role_jobs VALUES(?,?,?,?)',
                              (guild,uid,total,total)).rowcount
        if inserted:
            db.execute('INSERT INTO notice_state VALUES(?,?,?) ON CONFLICT(guild,user) DO UPDATE SET level=max(level,excluded.level)',
                       (guild,uid,level_for(total)))
            queued += 1
    return queued


def entry_plan(ledger, guild, roles, members, role_id):
    """Review an additive Lv1 mapping and silent repairs, never infer XP."""
    cfg = ledger.settings(guild)
    old = effective_rewards(cfg['rewards'])
    if cfg['mode'] not in ('off','preview','active') or set(old) not in REWARD_LEVEL_SETS:
        raise ValueError('需先核對原有完整等級角色 ID 及計分模式。')
    mapping = role_mapping(roles, levels=set(old) | {1})
    if mapping[1] != role_id or any(mapping.get(level) != rid for level, rid in old.items()):
        raise ValueError('既有角色 ID 不可變更；Lv1 必須是獨立的俱樂部新朋友角色。')
    previous = cfg.get('entry_rank_migration')
    if previous and any(mapping.get(int(k)) != v for k,v in effective_rewards(previous['mapping']).items()):
        raise ValueError('已有其他 Lv1 遷移對應，需先人工核對。')
    if previous and old.get(1) != role_id:
        raise ValueError('已確認的 Lv1 設定已改變，需先人工核對。')
    ids = [row['user'] for row in members]
    if len(ids) != len(set(ids)):
        raise ValueError('成員快照有重複 ID。')
    if 1 not in old and any(role_id in row['roles'] for row in members):
        raise ValueError('新 Lv1 角色已有持有人，不能當作新角色接管。')
    with connect_sqlite(ledger.path) as db:
        profiles = dict(db.execute('SELECT user,total FROM xp WHERE guild=?', (guild,)))
    inverse = {rid: level for level, rid in mapping.items()}
    scope,queue,held = _repair_scope(profiles,mapping,members,role_id,threshold(1),threshold(5))
    body = dict(mapping={str(k):v for k,v in mapping.items()},mode=cfg['mode'],
                roles=sorted((dict(id=r['id'],name=r['name'],position=r.get('position'))
                              for r in roles if r['id'] in inverse),key=lambda r:r['id']),
                members=sorted(scope,key=lambda row:row['user']),queue=sorted(queue),held=sorted(held))
    return {**body,'digest':digest(body)}


def apply_entry(ledger, guild, actor, roles, members, role_id, preview_digest):
    """Caller holds both locks and has freshly revalidated the decorative role."""
    with connect_sqlite(ledger.path) as db:
        db.execute('BEGIN IMMEDIATE')
        raw = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
        cfg = settings_defaults(json.loads(raw[0]) if raw else {})
        previous = cfg.get('entry_rank_migration')
        if (previous and previous['digest'] == preview_digest and
                previous['mapping'].get('1') == role_id and
                all(cfg['rewards'].get(str(k))==v for k,v in effective_rewards(previous['mapping']).items())):
            return dict(already_applied=True,queued=0)
        reviewed = entry_plan(ledger,guild,roles,members,role_id)
        if not preview_digest or reviewed['digest'] != preview_digest:
            raise ValueError('預覽摘要已改變，請重新預覽再確認。')
        if previous:
            return dict(already_applied=True,queued=0)
        cfg['rewards'] = preserve_retired_rewards(cfg['rewards'],reviewed['mapping'])
        cfg['entry_rank_migration'] = dict(actor=actor,digest=preview_digest,mapping=reviewed['mapping'])
        queued = _queue_silent_repairs(db,guild,reviewed['queue'])
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(guild,json.dumps(cfg)))
    return dict(already_applied=False,queued=queued)


def plan(ledger, guild, roles, members, role_id):
    cfg = ledger.settings(guild)
    if cfg['mode'] not in ('off','preview','active'):
        raise ValueError('未知計分模式，暫不接管 Lv10。')
    old = effective_rewards(cfg['rewards'])
    if set(old) not in REWARD_LEVEL_SETS:
        raise ValueError('需先核對原有完整等級角色 ID。')
    mapping = role_mapping(roles, levels=set(old) | {10})
    if mapping.get(10) != role_id or any(mapping.get(level) != rid for level, rid in old.items()):
        raise ValueError('既有角色 ID 不可變更；Lv10 必須是獨立的俱樂部熟客角色。')
    previous = cfg.get('club_rank_migration')
    if previous and any(mapping.get(int(k)) != v for k,v in effective_rewards(previous['mapping']).items()):
        raise ValueError('已有其他 Lv10 遷移對應，需先人工核對。')
    current_ids = [row['user'] for row in members]
    if len(current_ids) != len(set(current_ids)):
        raise ValueError('成員快照有重複 ID。')
    if 10 not in old and any(role_id in row['roles'] for row in members):
        raise ValueError('新 Lv10 角色已有持有人，不能當作新角色接管。')
    with connect_sqlite(ledger.path) as db:
        profiles = dict(db.execute('SELECT user,total FROM xp WHERE guild=?', (guild,)))
    inverse = {rid: level for level, rid in mapping.items()}
    scope,queue,held = _repair_scope(profiles,mapping,members,role_id,threshold(10),threshold(15))
    role5 = next(role for role in roles if role['id'] == mapping[5])
    body = dict(mapping={str(k): v for k, v in mapping.items()},
                rename_required=role5['name'] != 'Lv 5 俱樂部新秀',
                mode=cfg['mode'],
                roles=sorted((dict(id=role['id'],name=role['name']) for role in roles if role['id'] in inverse),
                             key=lambda role: role['id']),
                members=sorted(scope, key=lambda row: row['user']),
                queue=sorted(queue), held=sorted(held))
    return {**body, 'digest': digest(body)}


def apply(ledger, guild, actor, roles, members, role_id, preview_digest):
    """Caller holds role+ledger locks and has revalidated role safety and roster."""
    with connect_sqlite(ledger.path) as db:
        db.execute('BEGIN IMMEDIATE')
        raw = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
        cfg = settings_defaults(json.loads(raw[0]) if raw else {})
        previous = cfg.get('club_rank_migration')
        # A confirmed retry changes neither notices nor the existing repair queue.
        if previous and previous['digest'] == preview_digest and previous['mapping'].get('10') == role_id:
            return dict(already_applied=True, queued=0)
        reviewed = plan(ledger, guild, roles, members, role_id)
        if not preview_digest or reviewed['digest'] != preview_digest:
            raise ValueError('預覽摘要已改變，請重新預覽再確認。')
        if previous and all(reviewed['mapping'].get(str(k)) == v for k,v in effective_rewards(previous['mapping']).items()):
            return dict(already_applied=True, queued=0)
        if reviewed['rename_required']:
            raise ValueError('請先把既有 Lv5 原角色改名為「Lv 5 俱樂部新秀」，保留相同 ID，再重新預覽。')
        cfg['rewards'] = preserve_retired_rewards(cfg['rewards'],reviewed['mapping'])
        cfg['club_rank_migration'] = dict(actor=actor, digest=preview_digest, mapping=reviewed['mapping'])
        queued = _queue_silent_repairs(db,guild,reviewed['queue'])
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (guild, json.dumps(cfg)))
    return dict(already_applied=False, queued=queued)


def star_plan(ledger, guild, roles, members, expected_additions):
    """Add only reviewed Lv250/350 IDs; never repair/replay historical members."""
    cfg = ledger.settings(guild)
    old = effective_rewards(cfg['rewards'])
    if cfg['mode'] not in ('off','preview','active') or set(old) not in REWARD_LEVEL_SETS:
        raise ValueError('需先核對原有完整等級角色 ID 及計分模式。')
    additions = {int(level): int(rid) for level, rid in expected_additions.items()}
    if set(additions) != {250,350} or len(set(additions.values())) != 2:
        raise ValueError('新增星階角色 ID 尚未獨立核實。')
    levels = STAR_REWARD_LEVELS | (set(old) & {1,10})
    mapping = role_mapping(roles, levels=levels)
    if any(mapping.get(level) != rid for level, rid in old.items()):
        raise ValueError('既有角色 ID 不可變更。')
    if any(mapping.get(level) != rid for level, rid in additions.items()):
        raise ValueError('新增星階角色 ID 與獨立核實紀錄不符。')
    ids = [row['user'] for row in members]
    if len(ids) != len(set(ids)):
        raise ValueError('成員快照有重複 ID。')
    new_ids = {mapping[level] for level in {250,350} - set(old)}
    if any(new_ids.intersection(row['roles']) for row in members):
        raise ValueError('新增星階角色已有持有人，需先人工核對。')
    with connect_sqlite(ledger.path) as db:
        profiles = dict(db.execute('SELECT user,total FROM xp WHERE guild=?', (guild,)))
    # No automatic reconciliation is authorized: reject any current member who
    # would need a newly introduced role, rather than silently missing a repair.
    for uid in ids:
        level = level_for(profiles[uid]) if uid in profiles else 0
        if any(start <= level < start+50 for start in {250,350} - set(old)):
            raise ValueError('有會員需要 Lv250／Lv350 角色核對；本次不支援歷史補派。')
    body = dict(mapping={str(k): v for k,v in mapping.items()},
                previous={str(k): v for k,v in old.items()}, mode=cfg['mode'],
                roles=sorted((dict(id=r['id'],name=r['name']) for r in roles
                              if r['id'] in mapping.values()),key=lambda r:r['id']))
    return {**body, 'digest': digest(body)}


def apply_stars(ledger, guild, actor, roles, members, expected_additions, preview_digest):
    """Caller holds both locks and has freshly checked Discord IDs/safety/roster."""
    with connect_sqlite(ledger.path) as db:
        db.execute('BEGIN IMMEDIATE')
        raw = db.execute('SELECT value FROM settings WHERE guild=?', (guild,)).fetchone()
        cfg = settings_defaults(json.loads(raw[0]) if raw else {})
        previous = cfg.get('member_stars_migration')
        if (previous and previous['digest'] == preview_digest and
                effective_rewards(previous['mapping']) == effective_rewards(cfg['rewards'])):
            return dict(already_applied=True)
        reviewed = star_plan(ledger,guild,roles,members,expected_additions)
        if not preview_digest or reviewed['digest'] != preview_digest:
            raise ValueError('預覽摘要已改變，請重新預覽再確認。')
        cfg['rewards'] = preserve_retired_rewards(cfg['rewards'],reviewed['mapping'])
        cfg['member_stars_migration'] = dict(actor=actor,digest=preview_digest,mapping=reviewed['mapping'])
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (guild,json.dumps(cfg)))
    return dict(already_applied=False)
