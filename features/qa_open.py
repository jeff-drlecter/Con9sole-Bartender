"""The private QA menu. Routing is by pinned IDs, never by name or position."""
from __future__ import annotations

import discord

from features import qa_relay, qa_relay_ui
from features.qa_layout import CHAT_HUBS, GAME_ROLES, HUBS


def target(chat: int) -> tuple[int, int] | None:
    hub = CHAT_HUBS.get(chat)
    role = GAME_ROLES.get(hub)
    if (hub not in HUBS or not role or list(CHAT_HUBS.values()).count(hub) != 1
            or list(GAME_ROLES.values()).count(role) != 1):
        return None
    return hub, role


def button_id(chat: int, user: int, session: str) -> str | None:
    pair = target(chat)
    if pair is None or type(user) is not int or not 0 < user < 2**64:
        return None
    hub, role = pair
    return f"qa:room:{session}:{chat}:{hub}:{role}:{user}"


def view(chat: int, user: int, session: str, *, relay: bool) -> discord.ui.View:
    raw = button_id(chat, user, session)
    if not raw or (relay and chat != qa_relay.CHAT):
        raise ValueError("Invalid QA menu route")
    result = qa_relay_ui.DisplayView()
    result.add_item(discord.ui.Button(
        style=discord.ButtonStyle.primary, label="開房", custom_id=raw))
    if relay:
        result.add_item(discord.ui.Button(
            style=discord.ButtonStyle.secondary, label="接棒示範", custom_id=qa_relay_ui.button_id("open", chat, user)))
    result.stop()
    return result


def parse(data: dict, bot_id: int, session: str) -> tuple[str, int] | None:
    """Accept only the exact current private layout, including its TFT companion."""
    try:
        source = qa_relay_ui.component(data, bot_id)
        if source is None:
            return None
        chat, user, raw, private, buttons = source
        room = button_id(chat, user, session)
        if not private or not room:
            return None
        for field in ("interaction_metadata", "interaction"):
            meta = data["message"].get(field, {})
            if meta.get("type", 2) != 2 or meta.get("name", "menu") != "menu":
                return None
        expected = [(room, "開房")]
        if len(buttons) == 2 and chat == qa_relay.CHAT:
            expected.append((qa_relay_ui.button_id("open", chat, user), "接棒示範"))
        if [(b["custom_id"], b["label"]) for b in buttons] != expected:
            return None
        if raw == room:
            return "room", chat
        if len(expected) == 2 and raw == expected[1][0]:
            return "open", chat
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return None
