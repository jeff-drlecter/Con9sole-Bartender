"""Bounded declarative features. Never accept code, destinations or member data."""
from itertools import permutations
import json
import re

PATH = 'releases/search.json'
MODES = {'tonight': 'soonest', 'club': 'mine_first', 'bar': 'tonight_first'}
FILES = {name: f'releases/{name}.json' for name in MODES}
PATHS = {PATH, *FILES.values()}
MAX_BYTES = 4096
TARGETS = ('約局', '公會', '今晚有空', '每日任務', '簽到')
ENDPOINT = '\0con9sole-resident-search-v1'


# Keep slot 1 and the original wire values 0/1. A layout can only reorder
# complete, locally rendered blocks. Neither free text nor the link is configurable.
TONIGHT_BLOCKS = ('time', 'places', 'mode', 'tags')
TONIGHT_LAYOUTS = {
    order if layout == TONIGHT_BLOCKS else order + ':' + ','.join(layout): (order, layout)
    for layout in permutations(TONIGHT_BLOCKS)
    for order in ('standard', 'soonest')
}
# Preserve all existing numeric slots. New sizes follow the original 48.
TONIGHT_PRESETS = {
    key if size == 10 else key + ':5': (order, layout, size)
    for size in (10, 5)
    for key, (order, layout) in TONIGHT_LAYOUTS.items()
}
TONIGHT_MODES = tuple(TONIGHT_PRESETS)

# One lookup per card, so a release cannot mix new labels with old controls.
BAR_ORDERS = ('standard', 'tonight_first', 'room_first')
BAR_COPY = ('standard', 'compact', 'guide')
BAR_HIGHLIGHTS = ('standard', 'squad_plans', 'tempvc', 'tonight')


def _bar_key(order, copy, highlight):
    return order if copy == highlight == 'standard' else f'{order}:{copy}:{highlight}'


BAR_PRESETS = {
    _bar_key(order, copy, highlight): (order, copy, highlight)
    for copy in BAR_COPY for highlight in BAR_HIGHLIGHTS for order in BAR_ORDERS
}
CHOICES = {'tonight': TONIGHT_MODES, 'club': ('standard', 'mine_first'), 'bar': tuple(BAR_PRESETS)}


def mode_index(feature, value):
    choices = CHOICES[feature]
    if not isinstance(value, str) or value not in choices:
        raise ValueError('unsupported mode')
    return choices.index(value)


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


def _preset(name, part):
    if not isinstance(part, dict) or type(part.get('schema')) is not int or part['schema'] != 1:
        raise ValueError('unsupported preset')
    extra = set(part) - {'schema', 'mode'}
    order = part.get('mode')
    if name == 'bar':
        copy = part.get('copy', 'standard')
        highlight = part.get('highlight', 'standard')
        if (extra - {'copy', 'highlight'} or order not in BAR_ORDERS
                or copy not in BAR_COPY or highlight not in BAR_HIGHLIGHTS):
            raise ValueError('unsupported bar preset')
        return _bar_key(order, copy, highlight)
    if order not in ('standard', MODES[name]):
        raise ValueError('unsupported preset')
    if name == 'tonight':
        size = part.get('page_size', 10)
        if extra - {'layout', 'page_size'} or type(size) is not int or size not in (5, 10):
            raise ValueError('unsupported page settings')
        if 'layout' in part:
            layout = part['layout']
            if (not isinstance(layout, list) or len(layout) != len(TONIGHT_BLOCKS)
                    or not all(isinstance(k, str) for k in layout) or set(layout) != set(TONIGHT_BLOCKS)):
                raise ValueError('unsupported layout')
            if tuple(layout) != TONIGHT_BLOCKS:
                order += ':' + ','.join(layout)
        return order if size == 10 else order + ':5'
    if extra:
        raise ValueError('unknown preset field')
    return order


def package(read):
    # One complete snapshot, assembled from a single immutable checkout/tree.
    obj = unpack(read(PATH))
    obj['schema'] = 2
    for name, path in FILES.items():
        obj[name] = _preset(name, _decode(read(path)))
        mode_index(name, obj[name])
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
        for key in MODES:
            mode_index(key, obj[key])
        for field in ('image', 'before', 'target'):
            sha(obj[field])
        if obj['target'] in (obj['image'], obj['before']):
            raise ValueError('replayed revision')
    return obj


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')
