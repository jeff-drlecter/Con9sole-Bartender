"""Bound QA mutations after Discord's rate limiter, before transport."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

import aiohttp
import discord

from features.qa_layout import ACTIVE_CATEGORY_ID, GUILD_ID, HUB_CATEGORY_ID


def limited_bot(guild):
    if not guild or guild.id != GUILD_ID or guild.unavailable or not guild.me or not guild.me.bot:
        return False
    perms = guild.me.guild_permissions
    return not (perms.administrator or perms.manage_channels or perms.move_members
                or perms.manage_roles or perms.manage_guild)


def designated(guild, member):
    """Two explicit member grants, never role grants or an administrator bypass."""
    if (not limited_bot(guild) or not member or member.bot or member.guild is not guild
            or guild.get_member(member.id) is not member or member.guild_permissions.administrator
            or member.guild_permissions.connect):
        return False
    for cid in (HUB_CATEGORY_ID, ACTIVE_CATEGORY_ID):
        category = guild.get_channel(cid)
        if not isinstance(category, discord.CategoryChannel) or category.guild is not guild:
            return False
        grants = [target for target, ow in category.overwrites.items()
                  if ow.connect is True and target.id != guild.me.id]
        if len(grants) != 1 or grants[0] is not member:
            return False
        perms = category.permissions_for(member)
        if not perms.view_channel or not perms.connect:
            return False
    return True


class UnsafeWrite(Exception):
    pass


_pending = ContextVar("qa_voice_write", default=None)


@contextmanager
def single_write(method, path, current):
    # SDK retries 5xx and some transport errors within the same task. A
    # context-local guard leaves its bucket logic and all other tasks intact.
    seen = set()

    def before_send(stage, params):
        if stage in seen or params.method != method or not params.url.path.endswith(path) or not current():
            raise UnsafeWrite()
        seen.add(stage)

    token = _pending.set(before_send)
    try:
        yield
    finally:
        _pending.reset(token)


async def _request_start(session, context, params):
    check = _pending.get()
    if check is not None:
        check("request", params)


async def _before_headers(session, context, params):
    # aiohttp 3.14.5 invokes this before serialising headers, also on its
    # internal reconnect on a reused socket (which has no new request start).
    check = _pending.get()
    if check is not None:
        check("headers", params)


def qa_trace():
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(_request_start)
    trace.on_request_headers_sent.append(_before_headers)
    return trace
