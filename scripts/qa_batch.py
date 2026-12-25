"""QA layout plans. No client, credential, production settings or network required."""
import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from features.qa_layout import (ACTIVE_CATEGORY_ID, CHAT_CATEGORY_ID, CHAT_HUBS,
                                GUILD_ID, HUB_CATEGORY_ID, HUBS, SAMPLE_IDS)

QA = str(GUILD_ID)
PAIRS = {str(chat): str(hub) for chat, hub in CHAT_HUBS.items()}
BLOCKED = {str(i) for i in SAMPLE_IDS} | {str(ACTIVE_CATEGORY_ID)}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def index_by_id(items):
    by_id = {}
    for item in items:
        key = item['id']
        require(isinstance(key, str) and key.isascii() and key.isdecimal()
                and 0 < int(key) < 2**64 and str(int(key)) == key and key not in by_id, 'ID 重複或格式錯誤')
        by_id[key] = item
    return by_id


def catalog(snapshot):
    require(snapshot['guild_id'] == QA, '只限 Con9sole QA (Beta)')
    channels = index_by_id(snapshot['channels'])
    for row in channels.values():
        require(row['guild_id'] == QA and type(row['position']) is int and row['position'] >= 0
                and type(row['type']) is int, '頻道公會或位置不符')
    for category in (CHAT_CATEGORY_ID, HUB_CATEGORY_ID):
        require(channels.get(str(category), {}).get('type') == 4, '缺少集中分類')
    return channels


def groups(channels, order, games):
    """Only permute listed slots. Unspecified versions keep their own positions."""
    require(isinstance(order, list) and 1 <= len(order) <= len(PAIRS)
            and len(set(order)) == len(order) and set(order) <= PAIRS.keys(), '排序需要唯一的 QA 聊天 ID')
    extra = {game['chat']: game for game in games}
    require(len(extra) == len(games) and extra.keys() <= set(order), '角色表與排序不符')
    lanes = {}
    seen = set()
    for chat in order:
        hub = PAIRS[chat]
        game = extra.get(chat, {})
        targets = [(chat, 'chat', (0,), str(CHAT_CATEGORY_ID)),
                   (hub, 'hub', (2,), str(HUB_CATEGORY_ID))]
        if 'updates' in game:
            require(game['updates'] not in PAIRS and game['updates'] not in PAIRS.values(), '更新目標重複')
            targets.append((game['updates'], 'updates', (0, 5), None))
        for version in game.get('versions', []):
            if 'guide' in version:
                require(version['guide'] not in PAIRS and version['guide'] not in PAIRS.values(), '攻略目標重複')
                targets.append((version['guide'], 'guide', (0, 15), None))
        for key, lane, types, parent in targets:
            row = channels.get(key)
            require(row and key not in seen and key not in BLOCKED and row['type'] in types,
                    '缺少或重複的遊戲目標')
            actual = row['parent_id']
            require(actual not in BLOCKED and channels.get(actual, {}).get('type') == 4
                    and (actual == parent if parent else actual not in {str(HUB_CATEGORY_ID), str(CHAT_CATEGORY_ID)}),
                    '分類不符，請先核對映射')
            if lane == 'hub':
                require(row['name'] == HUBS[int(hub)] + ' 開房', '開房入口名稱不符')
            seen.add(key)
            lanes.setdefault((lane, actual), []).append(key)
    return lanes


def _relocations(channels, spec):
    # A move never syncs permissions. Only repair known chat/hub parents,
    # never take a channel out of the active room area.
    moves = []
    targets = {key: str(CHAT_CATEGORY_ID) for key in spec['order']}
    targets.update({PAIRS[key]: str(HUB_CATEGORY_ID) for key in spec['order'] if key in PAIRS})
    for key, parent in spec.get('parents', {}).items():
        row = channels.get(key)
        require(row and parent == targets.get(key) and parent is not None
                and row['parent_id'] not in BLOCKED and key not in BLOCKED
                and channels.get(row['parent_id'], {}).get('type') == 4, '不可移動此頻道')
        if row['parent_id'] != parent:
            moves.append(dict(kind='parent', channel=key, before=row['parent_id'], after=parent))
            row['parent_id'] = parent
    return moves


def plan(snapshot, spec):
    """Rebuild from source for every approval. Never consume untrusted operations."""
    require(spec['guild_id'] == QA and set(spec) <= {'guild_id', 'order', 'games', 'names', 'permissions', 'parents'},
            '範圍不符')
    channels = catalog(deepcopy(snapshot))
    actions = _relocations(channels, spec)
    games = spec.get('games', [])
    lanes = groups(channels, spec['order'], games)
    positions = {}
    for (lane, parent), ids in lanes.items():
        slots = sorted(channels[key]['position'] for key in ids)
        require(len(set(slots)) == len(ids), '位置有重疊，請先核對')
        if len(ids) > 1:
            for row in channels.values():
                if row['parent_id'] == parent and row['id'] not in ids and row['position'] in slots:
                    require((row['type'] in (2, 13)) != (lane == 'hub'), '有其他頻道佔用排序位置')
        for key, pos in zip(ids, slots):
            if channels[key]['position'] != pos:
                positions[key] = pos
    if positions:
        actions.append(dict(kind='positions', before={k: channels[k]['position'] for k in positions},
                            after=positions))
    names = spec.get('names', {})
    editable = {key for (lane, _), ids in lanes.items() if lane != 'hub' for key in ids}
    require(names.keys() <= editable, '不可更改固定開房入口或範圍外名稱')
    for key, name in names.items():
        require(isinstance(name, str) and 1 <= len(name) <= 100 and name.isprintable()
                and name == name.strip() and not any(c in name for c in '<>@/'), '名稱不適用')
        old = channels[key]['name']
        if name != old:
            require(not any(other != key and row['parent_id'] == channels[key]['parent_id']
                            and names.get(other, row['name']) == name for other, row in channels.items()), '名稱重複')
            actions.append(dict(kind='name', channel=key, before=old, after=name))
    require(type(spec.get('permissions', False)) is bool, '權限開關不符')
    if spec.get('permissions'):
        from scripts.qa_game_access import access_changes
        require(games, '未提供角色對照')
        actions.extend(access_changes(GUILD_ID, list(channels.values()), snapshot['roles'],
                                      snapshot.get('onboarding'), games))
    return {'guild_id': QA, 'base': digest(snapshot), 'spec': deepcopy(spec), 'actions': actions}


def _stage(snapshot, actions):
    out = deepcopy(snapshot)
    channels = catalog(out)
    for op in actions:
        target = op.get('channel')
        after = deepcopy(op['after'])
        if op['kind'] == 'positions':
            for key, position in after.items():
                channels[key]['position'] = position
        elif op['kind'] == 'parent':
            channels[target]['parent_id'] = after
        elif op['kind'] == 'name':
            channels[target]['name'] = after
        elif op['kind'] == 'permission':
            overrides = channels[target]['permission_overwrites']
            current = next((item for item in overrides if item['id'] == op['role'] and item['type'] == 0), None)
            if current is None:
                overrides.append({'type': 0, 'id': op['role'], **after})
            else:
                current.update(after)
        elif op['kind'] == 'option':
            matches = [opt for p in out['onboarding']['prompts'] for opt in p['options'] if opt['id'] == op['option']]
            require(len(matches) == 1, '自選選項不唯一')
            matches[0]['role_ids'] = after
        else:
            raise ValueError('未知操作')
    return out


def simulate(snapshot, spec, approved):
    preview = plan(snapshot, spec)
    require(digest(preview) == approved, '預覽已變更，請重新核對')
    after = _stage(snapshot, preview['actions'])
    require(not plan(after, spec)['actions'], '重讀未一致')
    return after


def restore(current, original, spec, approved):
    expected = simulate(original, spec, approved)
    require(digest(expected) == digest(current), '發現額外變更，停止回復')
    return deepcopy(original)


def example():
    rows = []
    for parent in (CHAT_CATEGORY_ID, HUB_CATEGORY_ID):
        rows.append(dict(guild_id=QA, id=str(parent), type=4, parent_id=None, position=len(rows), name='QA'))
    for i, (chat, hub) in enumerate(PAIRS.items()):
        for key, parent, kind, name in [(chat, CHAT_CATEGORY_ID, 0, HUBS[int(hub)] + ' 聊天組隊'),
                                        (hub, HUB_CATEGORY_ID, 2, HUBS[int(hub)] + ' 開房')]:
            rows.append(dict(guild_id=QA, id=key, parent_id=str(parent), type=kind,
                             name=name, position=i, permission_overwrites=[]))
    return dict(guild_id=QA, channels=rows, sample=True)


def desk():
    labels = dict(guild=QA, games=[dict(id=k, name=HUBS[int(v)]) for k, v in PAIRS.items()])
    template = Path(__file__).with_name('qa_layout_preview.html').read_text(encoding='utf-8')
    return template.replace('/*QA_DATA*/null', json.dumps(labels, ensure_ascii=False).replace('<', r'\u003c'))


def main():
    cli = argparse.ArgumentParser(description='QA 結構管理 · 本機檔案演練，無 Discord 寫入')
    cli.add_argument('action', choices=('desk', 'sample', 'preview', 'simulate', 'restore'))
    cli.add_argument('--snapshot', type=Path)
    cli.add_argument('--spec', type=Path)
    cli.add_argument('--original', type=Path)
    cli.add_argument('--approve')
    args = cli.parse_args()
    try:
        if args.action == 'desk':
            print(desk())
            return
        if args.action == 'sample':
            output = example()
        else:
            require(args.snapshot and args.spec, '需要 --snapshot 及 --spec')
            snapshot, spec = (json.loads(file.read_text(encoding='utf-8')) for file in (args.snapshot, args.spec))
            if args.action == 'preview':
                output = plan(snapshot, spec)
                output['approval'] = digest(output)
            elif args.action == 'simulate':
                output = simulate(snapshot, spec, args.approve)
            else:
                require(args.original, '需要 --original')
                output = restore(snapshot, json.loads(args.original.read_text(encoding='utf-8')), spec, args.approve)
        print(json.dumps(output, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, OSError, TypeError, AttributeError) as error:
        cli.error(str(error) if type(error) is ValueError else '請檢查輸入檔案及欄位')


if __name__ == '__main__':
    main()
