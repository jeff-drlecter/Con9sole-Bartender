"""Private, cache-only Twitch roster actions for the feature share card."""
from __future__ import annotations

import sqlite3

import discord

from core.twitch_alerts import normalize_login
from core.ui import SafeModal, SafeView
from features import stream_center as center
from features.plan_browse_ui import words

NO_RECORD = "暫時查不到可顯示的記錄"
UNAVAILABLE = "暫時無法查詢直播名單，請稍後再試。"
PAUSED = "直播檢查暫停中，請稍後再試。"
DENIED = "請用自己的帳號在俱樂部重新開啟。"
PAGE_SIZE = 12
DIRECTORIES = {
    "members": "成員台",
    "partners": "合作友台",
    "live": "正在直播 · 依最近一次檢查",
}
READ_ERRORS = (AttributeError, LookupError, TypeError, ValueError, RuntimeError,
               OSError, sqlite3.Error, discord.DiscordException)


def visible_stream_channel(guild, user, state, entry):
    # Reclassification leaves any active card or reserved send in its original channel.
    if entry.get("message_id") or entry.get("message_channel"):
        source = entry.get("message_channel")
    elif entry.get("pending"):
        source = entry["pending"].get("channel")
    else:
        source = state[entry["group"] + "_channel"]
    channel = guild.get_channel(source) if source else None
    if channel and channel.permissions_for(user).view_channel:
        return channel
    return None


def _visible(i, state, entry):
    if not entry["enabled"] or entry.get("identity_issue"):
        return False
    channel = visible_stream_channel(i.guild, i.user, state, entry)
    if channel is None:
        return False
    # The interaction and member cache can briefly disagree during a role change.
    current = i.guild.get_member(i.user.id)
    return (current is not None and current.id == i.user.id
            and current.bot is False and current.guild is i.guild
            and (current is i.user or channel.permissions_for(current).view_channel is True))


def _listing(state, login, entry):
    if normalize_login(login) != login or entry["group"] not in ("member", "partner"):
        raise ValueError("Invalid roster entry")
    minutes = state["partner_minutes"] if entry["group"] == "partner" else 5
    if type(minutes) is not int or minutes <= 0:
        raise ValueError("Invalid inspection interval")
    return f"{center.link(login)} · {center.group_text(state, entry['group'])}"


def _rows(i, state, action):
    groups = {"members": "member", "partners": "partner"}
    for login, entry in sorted(state["entries"].items()):
        if action in groups and entry["group"] != groups[action]:
            continue
        if _visible(i, state, entry) and (action != "live" or center.live(entry)):
            yield _listing(state, login, entry)


def _state(i):
    state = center.current(i).store.state
    if type(state["enabled"]) is not bool or not isinstance(state["entries"], dict):
        raise ValueError("Invalid roster state")
    return state


async def _private_access(i, owner):
    from features.share_access import viewer

    if i.user.id == owner and viewer(i, None):
        return True
    await center.private(i, DENIED)
    return False


class PrivateActions(SafeView):
    def __init__(self, owner):
        super().__init__(timeout=840)
        self.owner = owner
        self.add("我的宣傳", _mine)

    def add(self, label, action):
        button = discord.ui.Button(label=label)

        async def callback(i):
            if await _private_access(i, self.owner):
                await action(i)

        button.callback = callback
        self.add_item(button)


async def _mine(i):
    try:
        cog = center.current(i)
    except READ_ERRORS:
        await center.private(i, UNAVAILABLE)
        return
    await center.mine(i, cog)


class RosterLookup(SafeModal, title="查詢直播收錄"):
    login = discord.ui.TextInput(label="Twitch 帳號或頻道網址", max_length=80)

    def __init__(self, owner):
        super().__init__(timeout=300)
        self.owner = owner

    async def on_submit(self, i):
        if not await _private_access(i, self.owner):
            return
        try:
            login = normalize_login(self.login.value)
        except ValueError as exc:
            await center.private(i, str(exc), view=PrivateActions(self.owner))
            return
        try:
            state = _state(i)
            if state["enabled"]:
                text = words(i, NO_RECORD, "暫時查唔到可顯示嘅記錄")
                if login in state["entries"]:
                    entry = state["entries"][login]
                    if _visible(i, state, entry):
                        text = _listing(state, login, entry)
            else:
                text = PAUSED
        except READ_ERRORS:
            text = UNAVAILABLE
        await center.private(i, text, view=PrivateActions(self.owner))


async def _directory(i, action, page=0):
    view = PrivateActions(i.user.id)
    try:
        state = _state(i)
        rows = list(_rows(i, state, action)) if state["enabled"] else []
    except READ_ERRORS:
        await center.private(i, UNAVAILABLE, view=view)
        return
    page = min(page, max(0, (len(rows) - 1) // PAGE_SIZE))
    for label, offset in (("上一頁", -1), ("下一頁", 1)):
        dest = page + offset
        if 0 <= dest * PAGE_SIZE < len(rows):
            async def navigate(event, current=dest):
                await _directory(event, action, current)

            view.add(label, navigate)
    start = page * PAGE_SIZE
    lines = rows[start:start + PAGE_SIZE] or [words(i, NO_RECORD, "暫時查唔到可顯示嘅記錄") if state["enabled"] else PAUSED]
    embed = discord.Embed(title=DIRECTORIES[action], description="\n".join(lines), colour=center.PURPLE)
    await center.private(i, None, embed=embed, view=view)


async def open_stream(i, action: str):
    """Open a private action after validation of the originating share card."""
    if action in DIRECTORIES:
        await _directory(i, action)
        return
    if action not in ("lookup", "promo"):
        await center.private(i, UNAVAILABLE)
        return
    try:
        cog = center.current(i)
    except READ_ERRORS:
        await center.private(i, UNAVAILABLE)
        return
    if action == "lookup":
        await i.response.send_modal(RosterLookup(i.user.id))
    else:
        await center.start(i, cog)
