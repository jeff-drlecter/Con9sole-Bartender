"""Render-only QA relay buttons. Only the isolated QA gateway handles clicks."""
from __future__ import annotations

import discord

from features.qa_layout import CHAT_HUBS, GUILD_ID

_LABELS = {
    "open": "開 Call",
    "take": "接棒開 Call",
    "confirm": "確認接棒開房",
    "follow": "查看下一場",
    "join": "查看入房連結",
}
_PRIVATE = {"open", "confirm"}


class DisplayView(discord.ui.View):
    # SDK 2.7.1 checks this before storing a sent view. stop() alone is a
    # no-op for views constructed outside a running loop.
    def is_finished(self) -> bool:
        return True


def _id(value) -> int:
    if isinstance(value, str) and 0 < len(value) <= 20 and value.isascii() and value.isdecimal():
        if not value.startswith("0"):
            value = int(value)
    if type(value) is not int or not 0 < value < 2**64:
        raise ValueError("Invalid QA identifier")
    return value


def button_id(action: str, key: int, user: int) -> str:
    if not isinstance(action, str) or action not in _LABELS or type(key) is not int or type(user) is not int:
        raise ValueError("Invalid QA button")
    _id(key)
    if action == "open" and key not in CHAT_HUBS:
        raise ValueError("Invalid QA chat")
    if action in _PRIVATE:
        _id(user)
    elif user != 0:
        raise ValueError("Public QA buttons cannot include a user")
    return f"qa:relay:{action}:{key}:{user}"


def view(action: str, key: int, user: int = 0) -> discord.ui.View:
    custom_id = button_id(action, key, user)
    result = DisplayView()
    result.add_item(discord.ui.Button(
        style=discord.ButtonStyle.primary, label=_LABELS[action], custom_id=custom_id))
    result.stop()
    return result


def component(data: dict, bot_id: int):
    """Validate the QA source, actor and one enabled button row before routing."""
    try:
        channel, click, message = data["channel"], data["data"], data["message"]
        author, actor = message["author"], data["member"]["user"]
        cid, uid = _id(channel["id"]), _id(actor["id"])
        _id(data["id"])
        _id(message["id"])
        if (type(data["type"]) is not int or data["type"] != 3
                or type(click["component_type"]) is not int or click["component_type"] != 2
                or type(channel["type"]) is not int or channel["type"] != 0
                or _id(data["guild_id"]) != GUILD_ID or cid not in CHAT_HUBS
                or _id(channel.get("guild_id", GUILD_ID)) != GUILD_ID
                or _id(message.get("guild_id", GUILD_ID)) != GUILD_ID
                or _id(data.get("channel_id", cid)) != cid or _id(message["channel_id"]) != cid
                or _id(data["application_id"]) != _id(bot_id)
                or _id(message.get("application_id", bot_id)) != bot_id
                or _id(author["id"]) != bot_id or author.get("bot") is not True
                or uid == bot_id or actor.get("bot", False) is not False):
            return None

        raw = click["custom_id"]
        if not isinstance(raw, str) or len(raw) > 100:
            return None
        flags = message["flags"]
        if type(flags) is not int or flags < 0:
            return None
        private = bool(flags & 64)
        if "webhook_id" in message and (not private or _id(message["webhook_id"]) != bot_id):
            return None
        for field in ("interaction_metadata", "interaction"):
            if private and field in message and _id(message[field]["user"]["id"]) != uid:
                return None

        [row] = message["components"]
        buttons = row["components"]
        if (type(row["type"]) is not int or row["type"] != 1
                or not isinstance(buttons, list) or not 1 <= len(buttons) <= 2
                or any(type(b["type"]) is not int or b["type"] != 2
                       or b.get("disabled", False) is not False for b in buttons)):
            return None
        return cid, uid, raw, private, buttons
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def parse(data: dict, bot_id: int) -> tuple[str, int] | None:
    """Legacy single-button view. The gateway rechecks access and live receipts."""
    try:
        source = component(data, bot_id)
        if source is None:
            return None
        cid, uid, raw, private, [button] = source
        _, _, action, target, _ = raw.split(":")
        key = _id(target)
        if (private != (action in _PRIVATE) or (action == "open" and key != cid)
                or raw != button_id(action, key, uid if private else 0)
                or button["custom_id"] != raw or button["label"] != _LABELS[action]):
            return None
        return action, key
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
