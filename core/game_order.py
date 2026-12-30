"""Pure, ID-bound ordering of existing Discord slots. No Discord client or filesystem."""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import re


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def snowflake(value):
    return type(value) is int and 0 < value < 2**64


@dataclass(frozen=True)
class Binding:
    key: str
    chat: int
    voice: int
    guide: int | None
    updates: int | None


@dataclass(frozen=True)
class Catalog:
    guild: int
    chat: int
    voice: int
    guide: int
    updates: int
    active: int
    lounge: int
    games: tuple[Binding, ...]
    legacy: tuple[int, ...]
    platforms: tuple[int, ...]

    def lanes(self):
        return (("chat", self.chat, "text"), ("voice", self.voice, "voice"),
                ("guide", self.guide, "forum"), ("updates", self.updates, "text"))


@dataclass(frozen=True, order=True)
class Channel:
    id: int
    parent: int | None
    kind: str
    position: int
    # Raw target kind, ID, allow, deny. Parent masks are included in the same snapshot.
    overwrites: tuple[tuple[int, int, int, int], ...]


def english(name):
    require(isinstance(name, str), "missing English name")
    value = re.sub(r"^[^a-z0-9]+", "", name.strip().casefold())
    require(value and value.isascii(), "invalid English sort name")
    return value


def order(policy, known):
    require(set(policy) == {"revision", "games", "promoted", "frequent"} and
            type(policy["revision"]) is int and policy["revision"] > 0, "invalid revision")
    games = policy["games"]
    require(isinstance(games, dict) and games and games.keys() <= known, "unbound game")
    names = {}
    for key, spec in games.items():
        require(isinstance(spec, list) and len(spec) == 2 and
                isinstance(spec[1], str) and spec[1].strip(), "invalid edition")
        names[key] = english(spec[0])
    first = []
    for group in (policy["promoted"], policy["frequent"]):
        require(isinstance(group, list) and all(isinstance(k, str) and k in games for k in group)
                and len(group) == len(set(group)), "unknown or duplicate priority")
        first.extend(k for k in group if k not in first)
    return first + sorted(games.keys() - set(first), key=lambda k: (names[k], k))


def validate_snapshot(catalog, channels):
    parents = {parent for _, parent, _ in catalog.lanes()} | {catalog.active}
    by_id = {c.id: c for c in channels}
    require(len(by_id) == len(channels), "duplicate channel")
    for parent in parents:
        require(parent in by_id and by_id[parent].kind == "category" and
                by_id[parent].parent is None, "missing parent")
    for cid in catalog.platforms:
        require(cid in by_id and by_id[cid].parent == catalog.updates and by_id[cid].kind == "news",
                "missing or misplaced platform")
    for c in channels:
        require(snowflake(c.id) and type(c.position) is int and c.position >= 0
                and type(c.overwrites) is tuple
                and isinstance(c.kind, str) and c.kind, "incomplete channel")
        require(c.id in parents or (snowflake(c.parent) and c.parent in parents
                and c.kind != "category"), "unexpected parent")
        require(c.parent != catalog.active, "active room present")
        seen = set()
        for kind, target, allow, deny in c.overwrites:
            require(type(kind) is int and kind in (0, 1) and snowflake(target)
                    and (kind, target) not in seen and type(allow) is int and type(deny) is int
                    and min(allow, deny) >= 0 and not allow & deny, "invalid overwrite")
            seen.add((kind, target))
    return by_id


@dataclass(frozen=True)
class Plan:
    before: tuple[Channel, ...]
    after: tuple[Channel, ...]
    # Sections list all managed IDs, including unchanged slots, in target order.
    sections: tuple[tuple[str, tuple[int, ...]], ...]
    fingerprint: str

    def changes(self, *, reverse=False):
        return [dict(id=a.id, position=a.position if reverse else b.position)
                for a, b in zip(self.before, self.after, strict=True) if a.position != b.position]


def preview(catalog, policy, channels):
    by_key = {game.key: game for game in catalog.games}
    require(len(by_key) == len(catalog.games), "duplicate game")
    keys = order(policy, by_key.keys())
    rows = validate_snapshot(catalog, channels)
    ids = [catalog.guild, catalog.active, catalog.lounge, *catalog.legacy, *catalog.platforms]
    sections = []
    proposed = dict(rows)
    for lane, parent, kind in catalog.lanes():
        bound = [getattr(game, lane) for game in catalog.games]
        require(lane in ("guide", "updates") or None not in bound, "missing required binding")
        ids.extend([parent, *(cid for cid in bound if cid is not None)])
        expected = {cid for cid in bound if cid is not None}
        if lane == "guide":
            expected.update(catalog.legacy)
        if lane == "voice":
            expected.add(catalog.lounge)
        require(all(cid in rows and rows[cid].parent == parent and rows[cid].kind == kind
                    for cid in expected), "missing or misplaced binding")
        siblings = [c for c in channels if c.parent == parent]
        require(len({c.position for c in siblings}) == len(siblings), "ambiguous slot")
        if lane == "voice":
            require({c.id for c in siblings} == expected and
                    min(siblings, key=lambda c: c.position).id == catalog.lounge,
                    "unexpected voice room or lounge not first")
        target = [getattr(by_key[k], lane) for k in keys if getattr(by_key[k], lane) is not None]
        if lane == "guide":
            target.extend(catalog.legacy)
        slots = sorted(rows[cid].position for cid in target)
        for cid, pos in zip(target, slots, strict=True):
            proposed[cid] = replace(rows[cid], position=pos)
        sections.append((lane, tuple(target)))
    require(all(map(snowflake, ids)) and len(set(ids)) == len(ids), "invalid or shared ID")
    before, after = tuple(sorted(channels)), tuple(sorted(proposed.values()))
    # A changed policy or ACL invalidates approval even if the permutation is identical.
    evidence = json.dumps([asdict(catalog), policy, [vars(c) for c in before], sections], sort_keys=True)
    return Plan(before, after, tuple(sections), sha256(evidence.encode()).hexdigest())
