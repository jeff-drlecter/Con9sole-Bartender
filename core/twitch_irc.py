"""Twitch IRC transport for the existing user-token chat relay."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

import aiohttp
from twitchio import HTTPException
from twitchio.authentication import OAuth

log = logging.getLogger("twitch-relay")

IRC_URL = "wss://irc-ws.chat.twitch.tv:443"
_CAPABILITIES = "twitch.tv/membership twitch.tv/tags twitch.tv/commands"
_CHAT_SCOPES = {"chat:read", "chat:edit"}
_LOGIN = re.compile(r"[a-zA-Z0-9_]{1,25}")
_TAG_ESCAPES = {":": ";", "s": " ", "r": "\r", "n": "\n"}
_QUEUE_LIMIT = 100
_IO_TIMEOUT = 15
_REVALIDATE_INTERVAL = 50 * 60
_MIN_RETRY = 1.0
_MAX_RETRY = 60.0
# A regular account can send at most 20 messages per 30 seconds and join
# at most 20 channels per 10 seconds. Keep the budget across reconnects.
_SEND_INTERVAL = 1.6
_JOIN_INTERVAL = 0.55
_JOIN_WAITS = (10, 20, 40)


class _AuthRejected(Exception):
    pass


class _ProtocolError(Exception):
    pass


def normalize_login(value: str) -> str:
    return value.lower() if _LOGIN.fullmatch(value) else ""


def clean_text(value: str) -> str:
    return value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\x00", "")


@dataclass(frozen=True, slots=True)
class ChatMessage:
    channel: str
    login: str
    display_name: str
    content: str
    message_id: str
    received_at: float = field(default_factory=lambda: time.monotonic(), compare=False)


@dataclass(frozen=True, slots=True)
class _Line:
    tags: dict[str, str]
    user: str
    command: str
    params: tuple[str, ...]
    text: str


def _parse_line(raw: str) -> _Line | None:
    if not raw or any(character in raw for character in ("\r", "\n", "\x00")):
        return None

    tags: dict[str, str] = {}
    if raw.startswith("@"):
        raw_tags, _, raw = raw[1:].partition(" ")
        for tag in raw_tags.split(";"):
            key, _, value = tag.partition("=")
            # A final unmatched escape is discarded per IRCv3.
            tags[key] = re.sub(r"\\(.)|\\$", lambda m: _TAG_ESCAPES.get(m[1], m[1] or ""), value)

    user = ""
    if raw.startswith(":"):
        prefix, _, raw = raw[1:].partition(" ")
        if "!" in prefix:
            user = normalize_login(prefix.partition("!")[0])

    head, _, trailing = raw.partition(" :")
    parts = head.split()
    if not parts:
        return None
    return _Line(tags, user, parts[0], tuple(parts[1:]), trailing)


async def _protect_twitch_request(request, handler):
    # Validation only needs the user token. TwitchIO adds a client ID header
    # by default, so omit it when there is no configured client ID.
    if request.headers.get("Client-ID") == "":
        del request.headers["Client-ID"]
    # Keep OAuth and the WebSocket on their documented Twitch endpoints.
    response = await handler(request)
    if 300 <= response.status < 400:
        response.release()
        raise _ProtocolError("Twitch endpoint redirected")
    return response


class TwitchIRC:
    """Own one Twitch IRC connection and route messages in order."""

    def __init__(
        self,
        token: str,
        channels: Sequence[str],
        on_message: Callable[[ChatMessage], Awaitable[None]],
    ):
        self._token = token.removeprefix("oauth:")
        self._channels = frozenset(filter(None, map(normalize_login, channels)))
        self._on_message = on_message
        self._incoming: asyncio.Queue[ChatMessage] = asyncio.Queue(maxsize=_QUEUE_LIMIT)
        self._task: asyncio.Task | None = None
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._joined: set[str] = set()
        self._refused: set[str] = set()
        self._stopping = False
        self._send_lock = asyncio.Lock()
        self._pending = 0
        self._next_send = 0.0
        self._next_join = 0.0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="twitch-irc")

    async def close(self) -> None:
        # A concurrent TaskGroup child failure can consume cancellation on 3.11.
        self._stopping = True
        self._socket = None
        task = self._task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        if not re.fullmatch(r"[\x21-\x7e]+", self._token):
            log.error("Twitch relay token is missing or malformed")
            return
        if not self._channels:
            return

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=_IO_TIMEOUT),
                cookie_jar=aiohttp.DummyCookieJar(),
                middlewares=(_protect_twitch_request,),
            ) as session:
                # This endpoint identifies the client from the existing user token.
                oauth = OAuth(client_id="", session=session)
                worker = asyncio.create_task(self._deliver_messages(), name="twitch-irc-incoming")
                try:
                    await self._reconnect(session, oauth)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
        except Exception:
            log.error("Twitch relay transport stopped")

    async def _reconnect(self, session: aiohttp.ClientSession, oauth: OAuth) -> None:
        loop = asyncio.get_running_loop()
        delay = _MIN_RETRY
        while not self._stopping:
            start = loop.time()
            rate_limited = False
            try:
                login = await self._validate(oauth)
                if self._stopping:
                    return
                await self._serve(session, oauth, login)
            except _AuthRejected:
                log.error("Twitch relay authentication rejected")
                return
            except (HTTPException, aiohttp.ClientResponseError) as error:
                rate_limited = error.status == 429
                log.warning("Twitch relay request failed (HTTP %s)", error.status)
            except (aiohttp.ClientError, OSError, _ProtocolError):
                log.warning("Twitch relay connection interrupted")
            if self._stopping:
                return
            if loop.time() - start >= 30:
                delay = _MIN_RETRY
            if rate_limited:
                delay = _MAX_RETRY
            await asyncio.sleep(delay)
            delay = min(delay * 2, _MAX_RETRY)

    async def _validate(self, oauth: OAuth) -> str:
        try:
            async with asyncio.timeout(_IO_TIMEOUT):
                validated = await oauth.validate_token(self._token)
            login = normalize_login(validated.login or "")
            scopes = validated.scopes
        except HTTPException as error:
            if error.status in (400, 401, 403):
                raise _AuthRejected from None
            raise
        except (TypeError, KeyError, AttributeError, ValueError):
            raise _ProtocolError from None

        if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
            raise _ProtocolError
        if not login or not _CHAT_SCOPES.issubset(scopes):
            raise _AuthRejected
        return login

    async def _serve(self, session: aiohttp.ClientSession, oauth: OAuth, login: str) -> None:
        async with session.ws_connect(
            IRC_URL,
            heartbeat=30,
            timeout=aiohttp.ClientWSTimeout(ws_close=5),
            max_msg_size=64 * 1024,
        ) as socket:
            authenticated = asyncio.Event()
            try:
                async with asyncio.TaskGroup() as tasks:
                    upkeep = tasks.create_task(self._upkeep(oauth, login, authenticated))
                    joins = tasks.create_task(self._join_channels(socket, authenticated))
                    try:
                        await self._receive(socket, login, authenticated)
                    finally:
                        self._socket = None
                        self._joined.clear()
                        self._refused.clear()
                        upkeep.cancel()
                        joins.cancel()
            except ExceptionGroup as errors:
                # Report one bounded, sanitized connection outcome to the retry loop.
                for error in errors.exceptions:
                    if isinstance(error, (_AuthRejected, HTTPException, aiohttp.ClientResponseError)):
                        raise error from None
                raise _ProtocolError from None

    async def _join_channels(self, socket, authenticated: asyncio.Event) -> None:
        await authenticated.wait()
        loop = asyncio.get_running_loop()
        for wait in _JOIN_WAITS:
            pending = self._channels - self._joined - self._refused
            if not pending:
                return
            for channel in sorted(pending):
                await asyncio.sleep(max(0, self._next_join - loop.time()))
                if self._stopping or self._socket is not socket:
                    return
                if channel in self._joined or channel in self._refused:
                    continue
                self._next_join = loop.time() + _JOIN_INTERVAL
                await self._write(socket, f"JOIN #{channel}")
            await asyncio.sleep(wait)
        if self._channels - self._joined - self._refused:
            log.warning("Twitch relay JOIN unconfirmed after retries")

    async def _upkeep(self, oauth, login: str, authenticated: asyncio.Event) -> None:
        await authenticated.wait()
        while True:
            await asyncio.sleep(_REVALIDATE_INTERVAL)
            if await self._validate(oauth) != login:
                raise _AuthRejected

    async def _receive(self, socket, login: str, authenticated: asyncio.Event) -> None:
        async with asyncio.timeout(_IO_TIMEOUT) as login_timeout:
            await self._write(socket, f"CAP REQ :{_CAPABILITIES}")
            await self._write(socket, f"PASS oauth:{self._token}")
            await self._write(socket, f"NICK {login}")
            while True:
                frame = await socket.receive()
                if frame.type != aiohttp.WSMsgType.TEXT:
                    return
                for raw in frame.data.split("\r\n"):
                    line = _parse_line(raw)
                    if line is None:
                        continue
                    if line.command == "PING":
                        payload = line.text or (line.params[0] if line.params else "")
                        await self._write(socket, f"PONG :{payload}")
                    elif line.command == "RECONNECT":
                        return
                    elif line.command == "CAP" and "NAK" in line.params:
                        raise _ProtocolError
                    elif line.command == "NOTICE" and line.params == ("*",) and (
                        line.text.casefold() in {"login authentication failed", "improperly formatted auth"}
                    ):
                        raise _AuthRejected
                    elif line.command == "001" and line.params[:1] == (login,) and not authenticated.is_set():
                        login_timeout.reschedule(None)
                        self._socket = socket
                        authenticated.set()
                        log.info("Twitch IRC authenticated")
                    elif authenticated.is_set():
                        self._handle_chat_line(line, login)

    def _handle_chat_line(self, line: _Line, login: str) -> None:
        target = line.params[0] if line.params else ""
        if not target and line.command in {"JOIN", "PART"}:
            target = line.text
        if not target.startswith("#"):
            return
        channel = normalize_login(target[1:])
        if channel not in self._channels or channel in self._refused:
            return

        if line.command == "ROOMSTATE" or (line.command == "JOIN" and line.user == login):
            self._joined.add(channel)
        elif (
            (line.command == "PART" and line.user == login)
            or (line.command == "KICK" and line.params[1:] == (login,))
            or (line.command == "NOTICE" and line.tags.get("msg-id") in {
                "msg_banned", "msg_channel_suspended", "msg_room_not_found", "no_permission",
            })
        ):
            self._refused.add(channel)
            self._joined.discard(channel)
            log.warning("Twitch relay route unavailable for this session")
        elif line.command == "PRIVMSG" and channel in self._joined and line.user and line.user != login:
            message = ChatMessage(
                channel=channel,
                login=line.user,
                display_name=clean_text(line.tags.get("display-name", "")) or line.user,
                content=line.text,
                message_id=line.tags.get("id", ""),
            )
            try:
                self._incoming.put_nowait(message)
            except asyncio.QueueFull:
                log.warning("Twitch relay inbound queue full")

    async def _deliver_messages(self) -> None:
        while True:
            message = await self._incoming.get()
            try:
                await self._on_message(message)
            except Exception:
                log.error("Twitch relay inbound delivery failed")

    async def send(self, channel: str, messages: Sequence[str]) -> bool:
        socket = self._socket
        if socket is None or channel not in self._joined or self._pending >= _QUEUE_LIMIT:
            return False

        self._pending += 1
        loop = asyncio.get_running_loop()
        try:
            async with self._send_lock:
                for message in messages:
                    if self._socket is not socket or channel not in self._joined:
                        return False
                    await asyncio.sleep(max(0, self._next_send - loop.time()))
                    if self._socket is not socket or channel not in self._joined:
                        return False
                    self._next_send = loop.time() + _SEND_INTERVAL
                    await self._write(socket, f"PRIVMSG #{channel} :{clean_text(message)}")
        except (aiohttp.ClientError, OSError, _ProtocolError):
            log.warning("Twitch relay outbound delivery interrupted")
            return False
        finally:
            self._pending -= 1
        return True

    @staticmethod
    async def _write(socket, line: str) -> None:
        if clean_text(line) != line or len(line.encode("utf-8")) > 510:
            raise _ProtocolError
        async with asyncio.timeout(_IO_TIMEOUT):
            await socket.send_str(line + "\r\n")
