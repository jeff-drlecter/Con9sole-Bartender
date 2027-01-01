import asyncio
import hashlib
import json
import logging
from pathlib import Path

import discord
from discord import app_commands

from core.json_storage import atomic_write_json, load_json_object
from core.slash_localization import SlashTranslator, check_registry

log = logging.getLogger("con9sole-bartender.command-sync")


class CommandSync:
    """Track successful Discord bulk overwrites for this single-writer bot."""

    def __init__(self, tree: app_commands.CommandTree, data_dir: Path):
        self.tree = tree
        self.data_dir = data_dir
        self.lock = asyncio.Lock()

    async def sync(self, *, guild: discord.Object | None = None, force: bool = False) -> None:
        async with self.lock:
            translator = self.tree.translator
            # Only this exact, static translator is safe to fingerprint.
            static = type(translator) is SlashTranslator
            commands = self.tree.get_commands(guild=guild)
            if static and guild is not None:
                check_registry(commands)
            app_id = self.tree.client.application_id
            if app_id is None:
                await self.tree.sync(guild=guild)
                return

            scope = guild.id if guild else "global"
            receipt = self.data_dir / f"command-sync-v1-{app_id}-{scope}.json"
            digest = None
            if translator is None or static:
                if static:
                    payload = [await cmd.get_translated_payload(self.tree, translator) for cmd in commands]
                else:
                    payload = [cmd.to_dict(self.tree) for cmd in commands]
                payload.sort(key=lambda cmd: (cmd["type"], cmd["name"]))
                encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
                digest = hashlib.sha256(encoded).hexdigest()

            if digest is not None and not force:
                try:
                    previous = load_json_object(receipt, dict)
                except OSError:
                    previous = {}
                if previous.get("sha256") == digest:
                    log.info("App commands unchanged; skipped sync scope=%s", scope)
                    return

            # Discord may apply a request even if the response never arrives.
            # Invalidate first so retries and rollbacks cannot trust the old receipt.
            receipt.unlink(missing_ok=True)
            await self.tree.sync(guild=guild)
            log.info("App commands synced scope=%s", scope)
            if digest is not None:
                try:
                    atomic_write_json(receipt, {"sha256": digest})
                except OSError:
                    log.exception("Could not save command sync receipt scope=%s; will retry", scope)
