"""Private, config-only Lv10 cutover. Discord role preparation is operator-owned."""
import json

from core.sqlite_storage import connect_sqlite
from features.community_levels import LEGACY_REWARD_LEVELS, level_for, settings_defaults, threshold
from features.level_baseline import role_mapping
from features.level_migration import digest


def plan(ledger, guild, roles, members, role_id):
    cfg = ledger.settings(guild)
    if cfg['mode'] not in ('off','preview','active'):
        raise ValueError('未知計分模式，暫不接管 Lv10。')
    old = {int(level): int(rid) for level, rid in cfg['rewards'].items()}
    if set(old) not in (set(LEGACY_REWARD_LEVELS), set(LEGACY_REWARD_LEVELS) | {10}):
        raise ValueError('需先核對原有完整等級角色 ID。')
    mapping = role_mapping(roles)
    if mapping.get(10) != role_id or any(mapping.get(level) != rid for level, rid in old.items()):
        raise ValueError('既有角色 ID 不可變更；Lv10 必須是獨立的俱樂部熟客角色。')
    previous = cfg.get('club_rank_migration')
    if previous and previous['mapping'] != {str(k): v for k, v in mapping.items()}:
        raise ValueError('已有其他 Lv10 遷移對應，需先人工核對。')
    current_ids = [row['user'] for row in members]
    if len(current_ids) != len(set(current_ids)):
        raise ValueError('成員快照有重複 ID。')
    if 10 not in old and any(role_id in row['roles'] for row in members):
        raise ValueError('新 Lv10 角色已有持有人，不能當作新角色接管。')
    with connect_sqlite(ledger.path) as db:
        profiles = dict(db.execute('SELECT user,total FROM xp WHERE guild=?', (guild,)))
    inverse = {rid: level for level, rid in mapping.items()}
    queue = []; held = []; scope = []
    for row in members:
        uid = row['user']; total = profiles.get(uid)
        current = [inverse[rid] for rid in row['roles'] if rid in inverse]
        if total is None:
            if role_id in row['roles']:
                held.append(uid)
            continue
        if threshold(10) <= total < threshold(15):
            scope.append(dict(user=uid,total=total,roles=sorted(rid for rid in row['roles'] if rid in inverse),
                              joined=row.get('joined')))
            if max(current, default=0) > level_for(total):
                held.append(uid)
            else:
                queue.append([uid, total])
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
        if previous and previous['mapping'] == reviewed['mapping']:
            return dict(already_applied=True, queued=0)
        if reviewed['rename_required']:
            raise ValueError('請先把既有 Lv5 原角色改名為「Lv 5 俱樂部新秀」，保留相同 ID，再重新預覽。')
        cfg['rewards'] = reviewed['mapping']
        cfg['club_rank_migration'] = dict(actor=actor, digest=preview_digest, mapping=reviewed['mapping'])
        queued = 0
        for uid, total in reviewed['queue']:
            inserted = db.execute('INSERT OR IGNORE INTO role_jobs VALUES(?,?,?,?)',
                                  (guild, uid, total, total)).rowcount
            # Existing pending announcements retain their original old_total and watermark.
            if inserted:
                db.execute('INSERT INTO notice_state VALUES(?,?,?) ON CONFLICT(guild,user) DO UPDATE SET level=max(level,excluded.level)',
                           (guild, uid, level_for(total)))
                queued += 1
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (guild, json.dumps(cfg)))
    return dict(already_applied=False, queued=queued)
