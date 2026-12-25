"""Ranking hints only. Every result still needs fresh source and member checks."""
from collections import Counter
from dataclasses import dataclass

import config
from features.squad_chat_prompt import configured_game
from features.squad_game_chat import central_chat, reserved_channel
from features.welcome_verification import MEMBER_PERMISSIONS


# Category titles include emoji, and several differ from their opt-in role.
# Verified destination -> game access role pairs. These NEVER grant access.
GAME_ACCESS = {
    1205604775089938483: 1205603859725291590,  # Helldivers 2
    1279062114429833218: 1279061780097925173,  # The First Descendant
    1345409820802547794: 1464936601825316878,  # Monster Hunter
    1460576849741611116: 1460932913343496192,  # GTA
    1464858702065696882: 1464858658876690495,  # Apex
    1564314696855724033: 1460917071549435978,  # NBA 2K
    1564314780989268048: 1460889317604986880,  # EA FC
    1564316427341664306: 1440622020063662152,  # WWM
    1564316495046246490: 1433362441005436938,  # Battlefield 6
    1564316531129589810: 1409812209273667679,  # Delta Force
    1580883346966183936: 1580883274400665730,  # TFT
}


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
    # Some game roles also carry ordinary chat permissions (e.g. EA FC can
    # read history). Only the audited ID pairs may use this exception.
    roles = {r.name: r for r in member.roles
             if r.id not in excluded and not r.managed
             and not (r.permissions.value & ~MEMBER_PERMISSIONS.value)
             and names[r.name] == 1 and r.name.casefold() not in config.HELPER_ROLE_NAMES}
    # Compare logical game sections, never a shared chat or voice category.
    section_id = entry.category_id
    if reserved_channel(entry):
        current = central_chat(entry)
        section_id = current.route_id if current else None
    for channel in getattr(guild, 'text_channels', ()):
        moved = central_chat(channel)
        if not moved and reserved_channel(channel):
            continue
        if section_id and (moved.route_id if moved else channel.category_id) == section_id:
            section.add(channel.id)
        category = channel.category
        if not category or channel.id == config.SQUAD_TEST_CHANNEL_ID:
            continue
        expected = GAME_ACCESS.get(channel.id)
        # GAME_ACCESS is the series role. The voice version role may differ.
        if moved and (not expected or not channel.permissions_for(member).view_channel):
            continue
        role = (next((r for r in roles.values() if r.id == expected), None)
                if expected else roles.get(category.name))
        if role is None or (not expected and role.permissions.value):
            continue
        # A verified section can have plans even if automated recruiting is off.
        # This affects ordering only. Posting still requires configured_game.
        access = channel if moved else category
        if (guild.default_role and (expected or configured_game(cog, channel))
                and access.overwrites_for(guild.default_role).view_channel is False
                and access.overwrites_for(role).view_channel is True):
            selected.add(channel.id)
    return Priorities(entry.id, frozenset(section), frozenset(selected))
