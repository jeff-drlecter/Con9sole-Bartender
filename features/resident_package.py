"""Bounded declarative features. Never accept code, destinations or member data."""
import json
import re

PATH = 'releases/search.json'
MODES = {'tonight': 'soonest', 'club': 'mine_first', 'bar': 'tonight_first'}
FILES = {name: f'releases/{name}.json' for name in MODES}
PATHS = {PATH, *FILES.values()}
MAX_BYTES = 4096
TARGETS = ('約局', '公會', '今晚有空', '每日任務', '簽到')
ENDPOINT = '\0con9sole-resident-search-v1'


def sha(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{40}', value) or value == '0' * 40:
        raise ValueError('invalid revision')
    return value


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate field')
    return result


def _decode(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError('oversize')
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)


def package(read):
    # One complete snapshot, assembled from a single immutable checkout/tree.
    obj = unpack(read(PATH))
    obj['schema'] = 2
    for name, path in FILES.items():
        part = _decode(read(path))
        if (not isinstance(part, dict) or set(part) != {'schema', 'mode'}
                or type(part['schema']) is not int or part['schema'] != 1
                or part['mode'] not in ('standard', MODES[name])):
            raise ValueError('unsupported preset')
        obj[name] = part['mode']
    return obj


def unpack(raw, *, envelope=False):
    obj = _decode(raw)
    keys = {'schema', 'aliases'}
    if envelope:
        keys.update(('image', 'before', 'target', *MODES))
    if (not isinstance(obj, dict) or set(obj) != keys or type(obj['schema']) is not int
            or obj['schema'] != (2 if envelope else 1) or not isinstance(obj['aliases'], dict) or len(obj['aliases']) > 16):
        raise ValueError('unsupported format')
    for word, target in obj['aliases'].items():
        if not re.fullmatch(r'[一-鿿]{2,12}', word) or target not in TARGETS:
            raise ValueError('unsupported route')
    if envelope:
        if any(obj[key] not in ('standard', mode) for key, mode in MODES.items()):
            raise ValueError('unsupported mode')
        for field in ('image', 'before', 'target'):
            sha(obj[field])
        if obj['target'] in (obj['image'], obj['before']):
            raise ValueError('replayed revision')
    return obj


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')
