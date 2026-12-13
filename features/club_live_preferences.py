"""Ranking hints only. Every result still needs fresh source and member checks."""
from collections import Counter
from dataclasses import dataclass

import config
from features.squad_chat_prompt import configured_game


@dataclass(frozen=True)
class Priorities:
    current: int | None
    section: frozenset[int]
    selected: frozenset[int]

    def rank(self, channel_id):
        if channel_id == self.current:
            return 0
        if channel_id in self.section:
            return 1
        return 2 if channel_id in self.selected else 3


ALL_GAMES = Priorities(None, frozenset(), frozenset())


def priorities(cog, member, entry):
    """Use the game role/category pair created by duplicate.py, never role fragments.

    Only an unambiguous game role with explicit access to its private section
    counts. A similar name, generic membership or staff access is insufficient.
    """
    section, selected = set(), set()
    guild = member.guild
    names = Counter(r.name for r in getattr(guild, 'roles', ()))
    excluded = {guild.id, config.VERIFIED_ROLE_ID, config.MOD_ROLE_ID,
                *config.ADMIN_ROLE_IDS, *config.HELPER_ROLE_IDS}
    roles = {r.name: r for r in member.roles
             if r.id not in excluded and not r.managed and not r.permissions.value
             and names[r.name] == 1 and r.name.casefold() not in config.HELPER_ROLE_NAMES}
    for channel in getattr(guild, 'text_channels', ()):
        if entry.category_id and channel.category_id == entry.category_id:
            section.add(channel.id)
        category = channel.category
        if not category or category.name not in roles or channel.id == config.SQUAD_TEST_CHANNEL_ID:
            continue
        role = roles[category.name]
        if (guild.default_role and configured_game(cog, channel)
                and category.overwrites_for(guild.default_role).view_channel is False
                and category.overwrites_for(role).view_channel is True):
            selected.add(channel.id)
    return Priorities(entry.id, frozenset(section), frozenset(selected))
