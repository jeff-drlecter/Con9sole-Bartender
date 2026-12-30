"""Bound one welcome POST without changing the SDK's other requests or rate limiter."""
from contextvars import ContextVar
import asyncio
import errno
import math
import re

import aiohttp
import discord

_active = ContextVar('welcome_post', default=None)


class Attempt:
    def __init__(self, channel, current, defer, confirm):
        self.url = f'{discord.http.Route.BASE}/channels/{channel}/messages'
        self.current = current
        self.defer = defer
        self.confirm = confirm
        self.started = False
        self.headers = False
        self.confirmed = False
        self.journal = None
        self.global_wait = False

    async def send(self, operation):
        # discord.py 2.7.1 clears its shared event before a global 429 sleep
        # and only reopens it after that sleep. Never cancel it in between.
        token = _active.set(self)
        try:
            task = asyncio.create_task(operation)
        finally:
            _active.reset(token)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not self.global_wait:
                task.cancel()
            await _drain(task)
            raise

    async def finish(self):
        if self.journal is not None:
            try:
                await asyncio.shield(self.journal)
            except asyncio.CancelledError:
                # Do not let cog unload abandon a pending database write.
                await _drain(self.journal)
                raise

    def refused(self, exc):
        # A connection reset after writing is not a refusal. Require a traced
        # first connection and no header write, not just an exception string.
        return (self.started and not self.headers and type(exc) is aiohttp.ClientConnectorError
                and exc.os_error.errno == errno.ECONNREFUSED)


async def _drain(task):
    # Keep ownership even if a second unload arrives. Consume any blocked
    # SDK replay error, then let the original cancellation propagate.
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if not task.cancelled():
        task.exception()


def _check(item, params):
    if params.method != 'POST' or str(params.url) != item.url or not item.current():
        raise RuntimeError('welcome target unavailable')


async def _start(session, context, params):
    item = _active.get()
    if item is not None:
        if item.started:
            raise RuntimeError('blocked automatic welcome replay')
        _check(item, params)
        item.started = True


async def _headers(session, context, params):
    item = _active.get()
    if item is not None:
        if not item.started or item.headers:
            raise RuntimeError('blocked repeated welcome headers')
        _check(item, params)
        item.headers = True


async def _redirect(session, context, params):
    if _active.get() is not None:
        raise RuntimeError('blocked welcome redirect')


def global_delay(headers, data):
    """Only a complete Discord global rejection can positively authorize a retry."""
    try:
        # aiohttp exposes every occurrence via items(). A first-value lookup
        # can silently ignore a longer delay or a contradictory global scope.
        def single(name):
            value, = (v for k, v in headers.items() if k.lower() == name)
            return value

        retry = single('retry-after')
        if (not headers.get('Via') or single('x-ratelimit-global') != 'true'
                or single('x-ratelimit-scope') != 'global'
                or not re.fullmatch(r'[0-9]+(?:[.][0-9]+)?', retry)
                or data.get('global') is not True or type(data['retry_after']) not in (int, float)):
            return None
        delays = (float(retry), float(data['retry_after']))
        if all(math.isfinite(value) and 0 < value <= 86400 for value in delays):
            return max(delays)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        pass
    return None


async def _response(session, context, params):
    item = _active.get()
    if item is None or not item.headers:
        return
    # The SDK owns bucket updates and its global gate. Read the cached body
    # without making those operations depend on our receipt or database.
    status = params.response.status
    if status != 429 and not 200 <= status < 300:
        return
    try:
        data = await params.response.json()
        if status != 429:
            item.confirmed = item.confirm(data)
            return
        # Protect SDK cleanup even if evidence is insufficient for a retry.
        item.global_wait = bool(data.get('global'))
        delay = global_delay(params.response.headers, data)
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, AttributeError,
            KeyError, OverflowError):
        return
    if delay is not None:
        item.journal = asyncio.create_task(item.defer(delay, True))


def reminder_trace(trace):
    trace.on_request_start.append(_start)
    trace.on_request_headers_sent.append(_headers)
    trace.on_request_redirect.append(_redirect)
    trace.on_request_end.append(_response)
    return trace
