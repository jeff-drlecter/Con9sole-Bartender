from __future__ import annotations

import asyncio
import logging
import os
import pathlib

import discord
from discord import app_commands
from discord.ext import commands

import config
from core.app_command_errors import handle_app_command_error
from core.command_sync import CommandSync
from core.config_validation import validate_config
from core.logging_config import configure_logging
from core.live_voice import LiveVoice
from core.voice_recovery import VoiceRecovery
from core.storage_paths import DATA_DIR
from features.welcome_verification import VERIFY_BUTTON
from features.qa_gateway import QAGateway
from features.qa_guard import qa_trace

configure_logging()
if config.GAME_DISCOVERY_ENABLED:
    # discord.py DEBUG logs entire Gateway payloads, including bystanders'
    # activities. Keep application debugging separate from transport logs.
    for logger_name in ("discord", "discord.gateway", "discord.http", "discord.webhook.async_"):
        transport = logging.getLogger(logger_name)
        if transport.getEffectiveLevel() < logging.INFO:
            transport.setLevel(logging.INFO)
log = logging.getLogger("con9sole-bartender")

intents = discord.Intents.default()
intents.members = True
intents.presences = config.GAME_DISCOVERY_ENABLED
intents.guilds = True
intents.messages = True
intents.voice_states = True
intents.message_content = True
intents.moderation = True


class Con9soleCommandTree(app_commands.CommandTree):
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        await handle_app_command_error(interaction, error)


class Bot(commands.Bot):
    def __init__(self, *, resident=None) -> None:
        super().__init__(
            command_prefix=commands.when_mentioned_or("/"),
            intents=intents,
            tree_cls=Con9soleCommandTree,
            http_trace=qa_trace(),
        )
        self.resident_search = resident
        self.qa = QAGateway(self, DATA_DIR / "qa-bartender")
        self.command_sync = CommandSync(self.tree, DATA_DIR)
        self._reported_release_ready = False
        self._voice_monitor = None
        self._voice_probe = None
        self._voice_shadow = None
        self._voice_recovery = None

    async def connect(self, *, reconnect: bool = True) -> None:
        if reconnect and self._voice_monitor is not None:
            self._voice_recovery = VoiceRecovery()
        try:
            await super().connect(reconnect=reconnect)
        finally:
            self._voice_recovery = None

    def _stale_ready(self):
        return (self._voice_recovery is not None and self._voice_monitor is not None
                and self._voice_recovery.stale_ready(self, self._voice_monitor))

    def _handle_ready(self):
        # discord.py wakes wait_until_ready before dispatching the cog event.
        if not self._stale_ready():
            super()._handle_ready()

    def dispatch(self, event, /, *args, **kwargs):
        if event == "ready" and self._stale_ready():
            return
        monitor = getattr(self, "_voice_monitor", None)
        if monitor is not None:
            try:
                monitor.dispatch(event, *args)
                recovery = self._voice_recovery
                if recovery is not None and event == "disconnect":
                    recovery.disconnected(self, monitor)
                if recovery is not None and event == "resumed" and recovery.prepare(self, monitor):
                    # Let the next READY run reconciliation once. Do not announce
                    # a usable Gateway to cogs between replay and full sync.
                    return
            except Exception:
                monitor.invalidate()
        if event in ("disconnect", "ready", "resumed"):
            self.qa.lifecycle(event)
        super().dispatch(event, *args, **kwargs)

    async def close(self):
        if self._voice_shadow is not None:
            shadow, self._voice_shadow = self._voice_shadow, None
            try:
                await shadow.close()
            except Exception:
                log.warning("Voice observation shutdown incomplete")
        if self.resident_search is not None:
            await self.resident_search.close()
        if self._voice_probe is not None:
            server, self._voice_probe = self._voice_probe, None
            self._voice_monitor.invalidate()
            self._voice_monitor = None
            try:
                await server.close()
            except Exception:
                log.warning("Voice comparison shutdown incomplete")
        await self.qa.close()
        await super().close()

    async def setup_hook(self) -> None:
        for warning in validate_config():
            log.warning("Configuration issue: %s", warning)

        if os.getenv("REQUIRE_PERSISTENT_DATA") == "1":
            data_path = pathlib.Path("/data")
            if not os.path.ismount(data_path) or not os.access(data_path, os.W_OK):
                raise RuntimeError("Persistent /data mount is unavailable or not writable")
        import cogs

        cogs_dir = pathlib.Path(cogs.__file__).parent
        loaded: list[str] = []

        if not cogs_dir.exists():
            log.warning("cogs directory not found at %s", cogs_dir)
        else:
            for fn in sorted(os.listdir(cogs_dir)):
                if not fn.endswith(".py"):
                    continue
                if fn.startswith("_"):
                    continue

                stem = fn[:-3]
                if "." in stem:
                    continue

                full = f"cogs.{stem}"
                try:
                    await self.load_extension(full)
                    loaded.append(full)
                    log.info("Loaded extension: %s", full)
                except Exception as exc:
                    log.exception("Failed loading %s: %r", full, exc)

        core_modules = {"cogs.audit_monitor", "cogs.community_audit", "cogs.language_preferences", "cogs.member_entry", "cogs.menu", "cogs.drink", "cogs.teams", "cogs.tempvc", "cogs.squad_cards", "cogs.squad_plans", "cogs.community_levels"}
        missing = core_modules.difference(loaded)
        if missing:
            raise RuntimeError(f"Core extensions failed to load: {sorted(missing)}")
        if not loaded:
            log.warning("No cogs loaded from %s", cogs_dir)

        self.tree.clear_commands(guild=None)
        scopes = [None]
        if config.GUILD_ID:
            scopes.append(discord.Object(id=config.GUILD_ID))
        force_sync = os.getenv("FORCE_COMMAND_SYNC") == "1"
        for guild in scopes:
            try:
                await self.command_sync.sync(guild=guild, force=force_sync)
            except Exception:
                log.exception("App command sync failed scope=%s", guild.id if guild else "global")

        if os.getenv("FLY_APP_NAME") == "con9sole-bartender" and self._voice_probe is None:
            try:
                from core.voice_probe_ipc import start_probe
                from features.voice_confirmation import compare_inventory, projected_count
                monitor = LiveVoice(self, config.GUILD_ID)
                self._voice_probe = await start_probe(
                    lambda: compare_inventory(monitor), revision=monitor.current_revision,
                    projection=lambda: projected_count(monitor),
                    running=os.environ["APP_COMMIT"],
                    machine=os.environ["FLY_MACHINE_ID"], guild_id=config.GUILD_ID,
                )
                self._voice_monitor = monitor
                if self.resident_search is not None:
                    self._voice_probe.activation_events = monitor.activation_events
                    self.resident_search.voice_probe = self._voice_probe
            except Exception:
                log.warning("Voice comparison unavailable")
            if self._voice_monitor is not None:
                try:
                    from core.voice_shadow import start
                    self._voice_shadow = await start(self._voice_monitor)
                except Exception:
                    log.warning("Private observation unavailable")

    async def on_ready(self) -> None:
        if self._voice_recovery is not None and (not self.ws or not self.ws.open):
            return
        log.info("✅ Logged in as %s (%s)", self.user, self.user and self.user.id)
        if self._reported_release_ready or not self.is_ready():
            return
        if any(getattr(item, "custom_id", None) == VERIFY_BUTTON and not item.disabled
               for view in self.persistent_views for item in view.children):
            log.info("Release ready commit=%s", os.getenv("APP_COMMIT", "unknown"))
            self._reported_release_ready = True

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        from features.squad_thanks import route_refresh
        await route_refresh(interaction)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return

        if message.guild is None:
            await self.process_commands(message)
            return

        if self.user is None:
            await self.process_commands(message)
            return

        bot_was_mentioned = self.user in message.mentions

        if bot_was_mentioned:
            raw_content = (message.content or "").strip()
            mention_forms = {
                f"<@{self.user.id}>",
                f"<@!{self.user.id}>",
            }

            is_pure_mention = False
            if raw_content in mention_forms:
                is_pure_mention = True
            else:
                cleaned = raw_content
                for mention_text in mention_forms:
                    cleaned = cleaned.replace(mention_text, "")
                if cleaned.strip() == "":
                    is_pure_mention = True

            if is_pure_mention:
                menu_cog = self.get_cog("Menu")

                if menu_cog and hasattr(menu_cog, "send_mention_menu"):
                    try:
                        await menu_cog.send_mention_menu(message)
                        return
                    except Exception:
                        log.exception("Failed to send mention menu via Menu.send_mention_menu")

                try:
                    from features.menu_actions import send_public_entry
                    await send_public_entry(message)
                    return
                except Exception:
                    log.exception("Failed to send mention menu fallback")

        await self.process_commands(message)


def _get_token() -> str:
    return (
        os.getenv("DISCORD_TOKEN")
        or os.getenv("DISCORD_BOT_TOKEN")
        or getattr(config, "DISCORD_TOKEN", "")
        or getattr(config, "DISCORD_BOT_TOKEN", "")
    )


async def main() -> None:
    token = _get_token()
    if not token:
        raise RuntimeError("DISCORD_TOKEN/DISCORD_BOT_TOKEN not set in env or config")

    if os.getenv("FLY_APP_NAME") == "con9sole-bartender" and os.getenv("RESIDENT_SEARCH") == "1":
        from features.resident_search import ResidentSearch
        resident = ResidentSearch.installed()
        async with resident.serve():
            await Bot(resident=resident).start(token)
    else:
        await Bot().start(token)


if __name__ == "__main__":
    asyncio.run(main())
