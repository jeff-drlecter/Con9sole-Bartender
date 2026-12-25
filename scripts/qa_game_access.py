"""Offline permission and Onboarding diffs for explicitly mapped QA games."""

from __future__ import annotations

import discord

from features.qa_guard import _PRIVILEGED
from features.qa_layout import (
    ACTIVE_CATEGORY_ID, CHAT_CATEGORY_ID, CHAT_HUBS, GAME_ROLES, GUILD_ID,
    HUB_CATEGORY_ID, HUBS, SAMPLE_IDS,
)

_EVERYONE = str(GUILD_ID)
_VIEW = discord.Permissions(view_channel=True).value
_CALL = _VIEW | discord.Permissions(connect=True).value
_UNSAFE = _PRIVILEGED.value | ~discord.Permissions.all().value
_UNSAFE_GUILD = _UNSAFE | discord.Permissions(connect=True).value
_RESERVED = {*CHAT_HUBS, *HUBS, *SAMPLE_IDS, ACTIVE_CATEGORY_ID, CHAT_CATEGORY_ID, HUB_CATEGORY_ID}
_GAME_IDS = {str(role) for role in GAME_ROLES.values()}


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _number(value):
    _check(isinstance(value, str) and 0 < len(value) <= 20 and value.isascii()
           and value.isdecimal() and str(int(value)) == value and int(value) < 2**64,
           "expected a canonical Discord integer string")
    return int(value)


def _id(value):
    _check(_number(value), "zero Discord ID")
    return value


def _records(values):
    _check(isinstance(values, list) and all(isinstance(row, dict) for row in values),
           "expected a list of objects")
    return values


def _index(values):
    result = {}
    for row in _records(values):
        key = _id(row.get("id"))
        _check(key not in result and row.get("guild_id", _EVERYONE) == _EVERYONE,
               "duplicate ID or wrong guild")
        result[key] = row
    return result


def _ordinary(roles, role_id):
    role = roles.get(_id(role_id))
    _check(role and role.get("managed") is False, "missing or managed role")
    bits = _number(role.get("permissions"))
    _check(not bits & _UNSAFE_GUILD,
           "privileged, guild-wide connect or unknown role permissions")


def _permissions(channel, role, game_roles, roles):
    """Restrict first, clear stale in-game grants, then grant the intended role."""
    mask = _CALL if channel["type"] == 2 else _VIEW
    old = _index(channel.get("permission_overwrites"))
    changes = []
    for target in dict.fromkeys((_EVERYONE, *old, role)):
        entry = old.get(target)
        before = None
        allow = deny = 0
        if entry is not None:
            kind = entry.get("type")
            _check(type(kind) is int and kind in (0, 1), "unknown overwrite type")
            allow, deny = _number(entry.get("allow")), _number(entry.get("deny"))
            _check(not allow & deny, "conflicting overwrite")
            if kind == 1:
                _check(target not in roles, "member and role ID collision")
                continue  # Includes the bot exception. Never synthesize member changes.
            _check(target in roles, "unresolved role overwrite")
            before = {"allow": str(allow), "deny": str(deny)}

        if target in (_EVERYONE, role):
            _check(not allow & _UNSAFE, "privileged or unknown game overwrite")
        if target == _EVERYONE:
            allow, deny = allow & ~mask, deny | mask
        elif target == role:
            allow, deny = allow | mask, deny & ~mask
        elif target in game_roles:
            allow &= ~mask
        else:
            _check(not allow & mask, "another role grants access")
            continue
        after = {"allow": str(allow), "deny": str(deny)}
        if before != after:
            changes.append({"kind": "permission", "channel": channel["id"],
                            "role": target, "before": before, "after": after})
    return sorted(changes, key=lambda change: change["role"] == role)


def _options(onboarding, assignments, roles, game_ids):
    if not assignments:
        return []
    _check(isinstance(onboarding, dict) and onboarding.get("guild_id") == _EVERYONE,
           "missing or wrong QA Onboarding")
    options = _index([option for prompt in _records(onboarding.get("prompts"))
                      for option in _records(prompt.get("options"))])
    changes = []
    for option_id, wanted in assignments.items():
        old = options.get(option_id, {}).get("role_ids")
        _check(isinstance(old, list), "unknown option or missing option roles")
        for role in old:
            _ordinary(roles, role)
            _check(role != _EVERYONE and (role in wanted or role not in game_ids),
                   "option grants a conflicting game role")
        _check(len(set(old)) == len(old), "duplicate option role")
        after = list(dict.fromkeys([*old, *wanted]))
        if after != old:
            changes.append({"kind": "option", "option": option_id, "before": old.copy(), "after": after})
    return changes


def access_changes(guild_id: int, channels: list[dict], roles: list[dict],
                   onboarding: dict | None, games: list[dict]) -> list[dict]:
    """Plan a QA-only diff without mutating inputs. Raise on ambiguous targets."""
    _check(type(guild_id) is int and guild_id == GUILD_ID, "expected the QA guild")
    channel_map, role_map = _index(channels), _index(roles)
    _ordinary(role_map, _EVERYONE)
    used_roles = set()
    used_channels = set()
    assignments = {}
    changes = []

    def plan(channel_id, types, target, game_roles, parent=None):
        channel = channel_map.get(_id(channel_id))
        _check(channel and channel.get("guild_id") == _EVERYONE
               and type(channel.get("type")) is int and channel["type"] in types
               and channel_id not in used_channels, "missing, duplicated or invalid QA channel")
        if parent is None:
            _check(int(channel_id) not in _RESERVED, "reserved QA channel")
        else:
            _check(channel.get("parent_id") == str(parent), "wrong QA category")
        used_channels.add(channel_id)
        changes.extend(_permissions(channel, target, game_roles, role_map))

    for game in _records(games):
        _check(game.keys() <= {"chat", "updates", "role", "versions"}, "unknown game field")
        chat = _id(game.get("chat"))
        hub = CHAT_HUBS.get(int(chat))
        _check(hub in GAME_ROLES, "unrecognised QA game")
        original = str(GAME_ROLES[hub])
        series = _id(game.get("role"))
        versions = _records(game.get("versions"))
        version_roles = {_id(version.get("role")) for version in versions}
        _check(original in version_roles and len(versions) == len(version_roles)
               and (len(versions) == 1 or series not in version_roles),
               "missing original or conflicting version roles")
        game_roles = version_roles | {series}
        _check(game_roles & _GAME_IDS == {original} and _EVERYONE not in game_roles
               and not game_roles & used_roles, "role outside this game")
        for role in game_roles:
            _ordinary(role_map, role)
        used_roles.update(game_roles)

        plan(chat, (0,), series, game_roles, CHAT_CATEGORY_ID)
        if "updates" in game:
            plan(game["updates"], (0, 5), series, game_roles)
        for version in versions:
            _check(version.keys() <= {"role", "hub", "guide", "option"}, "unknown version field")
            role = version["role"]
            if "guide" in version:
                plan(version["guide"], (0, 15), role, game_roles)
            if "hub" in version:
                _check(version["hub"] == str(hub) and role == original, "wrong fixed QA hub or role")
                plan(version["hub"], (2,), role, game_roles, HUB_CATEGORY_ID)
            if "option" in version:
                option = _id(version["option"])
                _check(option not in assignments, "duplicate option mapping")
                assignments[option] = (series, role)
    return changes + _options(onboarding, assignments, role_map, _GAME_IDS | used_roles)
