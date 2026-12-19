"""Recover a lost comparison baseline after Discord finishes event replay."""
import asyncio
from collections import deque
import logging
import time

import discord
from discord.gateway import DiscordWebSocket, ReconnectWebSocket

log = logging.getLogger(__name__)


class VoiceRecovery:
    def __init__(self):
        self.attempted_sync = None
        self.attempts = deque(maxlen=4)

    def _eligible(self, bot, monitor):
        ws = bot.ws
        if (discord.__version__ != "2.7.1" or type(ws) is not DiscordWebSocket
                or bot.is_closed() or "poll_event" in vars(ws)
                or monitor.full_syncs == self.attempted_sync):
            return False
        return len(self.attempts) < self.attempts.maxlen or time.monotonic() - self.attempts[0] >= 900

    def stale_ready(self, bot, monitor):
        # The SDK can still be awaiting the close handshake and not have
        # dispatched disconnect when its delayed READY timer expires.
        return self._eligible(bot, monitor) and not bot.ws.open

    def disconnected(self, bot, monitor):
        # A slow reconnect can outlast _delay_ready before RESUMED arrives.
        # Only retire the task when this client can request a fresh session.
        if self._eligible(bot, monitor):
            pending = bot._connection._ready_task
            if pending is not None and not pending.done():
                pending.cancel()

    def prepare(self, bot, monitor):
        """Called synchronously by the pinned parser, never by a read-only probe."""
        ws = bot.ws
        if (not self._eligible(bot, monitor) or not ws.open
                or monitor.gap != "resumed_without_full_sync"):
            return False

        # Client.connect owns the socket. Run once at its next poll boundary,
        # after replay and RESUMED parsing, without racing receive() in a task
        # or replacing the SDK's backoff, identify hooks or error handling.
        async def fresh_session():
            del ws.poll_event
            if (bot.ws is not ws or bot.is_closed() or not ws.open
                    or bot._voice_monitor is not monitor or bot._voice_recovery is not self):
                return await ws.poll_event()
            self.attempted_sync = monitor.full_syncs
            self.attempts.append(time.monotonic())
            # A fast resume can beat the old READY's delayed guild queue.
            # Retire it before closing, as parse_ready would do on replacement.
            pending = bot._connection._ready_task
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                if bot.is_closed() or bot.ws is not ws or not ws.open:
                    return
            log.info("Requesting fresh Gateway sync after replay")
            await ws.close(code=1000)
            if bot.is_closed():
                return
            if ws.open:
                log.warning("Gateway close incomplete; coverage remains unknown")
                return
            # Same re-identification signal as Discord's non-resumable
            # INVALID_SESSION. No locally synthesized READY or guild state.
            ws.session_id = ws.sequence = None
            ws.gateway = ws.DEFAULT_GATEWAY
            raise ReconnectWebSocket(ws.shard_id, resume=False)

        ws.poll_event = fresh_session
        return True
