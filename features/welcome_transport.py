"""Bound one welcome POST without changing the SDK's other requests or rate limiter."""
from contextlib import contextmanager
from contextvars import ContextVar
import errno
import math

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

    def refused(self, exc):
        # A connection reset after writing is not a refusal. Require a traced
        # first connection and no header write, not just an exception string.
        return (self.started and not self.headers and type(exc) is aiohttp.ClientConnectorError
                and exc.os_error.errno == errno.ECONNREFUSED)


@contextmanager
def sending(attempt):
    token = _active.set(attempt)
    try:
        yield
    finally:
        _active.reset(token)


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
        if (not headers.get('Via') or headers.get('X-RateLimit-Global') != 'true'
                or headers.get('X-RateLimit-Scope') != 'global'
                or data.get('global') is not True or type(data['retry_after']) not in (int, float)):
            return None
        delays = (float(headers['Retry-After']), float(data['retry_after']))
        if all(math.isfinite(value) and 0 < value <= 86400 for value in delays):
            return max(delays)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        pass
    return None


async def _response(session, context, params):
    item = _active.get()
    if item is None or not item.headers:
        return
    if 200 <= params.response.status < 300:
        if not item.confirm(await params.response.json()):
            raise RuntimeError('welcome receipt mismatch')
    elif params.response.status == 429:
        # aiohttp caches the body. Leave the same response and global wait to
        # discord.py, but journal the refusal before it starts sleeping.
        delay = global_delay(params.response.headers, await params.response.json())
        if delay is not None:
            await item.defer(delay, True)


def reminder_trace(trace):
    trace.on_request_start.append(_start)
    trace.on_request_headers_sent.append(_headers)
    trace.on_request_redirect.append(_redirect)
    trace.on_request_end.append(_response)
    return trace
