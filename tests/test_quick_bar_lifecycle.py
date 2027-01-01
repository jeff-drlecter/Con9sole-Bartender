"""Offline integration: real extension load/reload and command/view registration.

Discord sync is mocked; all tokens are removed in a fresh subprocess. No bot login.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class OfflineLifecycleTests(unittest.TestCase):
    def test_all_extensions_routes_and_ready_reload(self):
        script = """
import asyncio, json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord
import config
from bot import Bot
from data.menu_registry import MENU_ITEMS_BY_LAYER

async def run():
    bot = Bot()
    async with bot:
        bot._connection.application_id = 101
        bot.http.bulk_upsert_global_commands = AsyncMock(return_value=[])
        bot.http.bulk_upsert_guild_commands = AsyncMock(return_value=[])
        await bot.setup_hook()
        tags = bot.get_cog("GameTag")
        assert tags is not None and tags.process.is_running()
        assert tags.actions in bot.persistent_views
        await bot.reload_extension("cogs.game_tag")
        assert tags.actions.is_finished()
        assert tags.process.is_being_cancelled() or tags.process.get_task().cancelling()
        assert bot.get_cog("GameTag").actions in bot.persistent_views
        # Global refresh routing survives startup without retaining private Views.
        # Even with no View registered, public/wrong-context clicks fail privately.
        refresh = SimpleNamespace(
            type=discord.InteractionType.component,
            data={"component_type": 2,
                  "custom_id": f"sqt:r:10:{config.GUILD_ID}:100:500"},
            user=SimpleNamespace(id=10, roles=[]), guild_id=config.GUILD_ID,
            channel_id=100, message=SimpleNamespace(flags=discord.MessageFlags()),
            response=SimpleNamespace(send_message=AsyncMock()))
        await bot.on_interaction(refresh)
        refresh.response.send_message.assert_awaited_once()
        assert refresh.response.send_message.await_args.kwargs["ephemeral"]
        assert "cogs.activity_reminder" not in bot.extensions
        assert bot.get_cog("ActivityReminder") is None
        for scope in (None, discord.Object(config.GUILD_ID)):
            assert not any(command.name.startswith("activity_") for command in bot.tree.get_commands(guild=scope))
        assert "cogs.gta_translation" in bot.extensions and bot.get_cog("GTATranslation") is None
        bot.http.bulk_upsert_global_commands.assert_awaited_once_with(101, payload=[])
        bot.http.bulk_upsert_guild_commands.assert_awaited_once()
        guild = discord.Object(config.GUILD_ID)
        assert len(bot.http.bulk_upsert_guild_commands.await_args.kwargs["payload"]) == len(bot.tree.get_commands(guild=guild))
        await bot.command_sync.sync(guild=guild)
        bot.http.bulk_upsert_guild_commands.assert_awaited_once()
        assert (await bot.get_cog("Reload")._sync_guild_commands()) == (True, "")
        assert bot.http.bulk_upsert_guild_commands.await_count == 2
        missing = []
        for items in MENU_ITEMS_BY_LAYER.values():
            for item in items:
                cog = bot.get_cog(item.cog)
                if cog is None or not callable(getattr(cog, item.method, None)):
                    missing.append(item.id)
        bot._ready.set()
        await asyncio.sleep(0)
        previous_alerts = bot.get_cog("StreamAlerts")
        previous_poll = previous_alerts.poll.get_task()
        # Discord retains a separate view for each posted /stream_panel message.
        from cogs.stream_alerts import StreamPanel
        posted_panel = StreamPanel()
        bot.add_view(posted_panel, message_id=202)
        await bot.reload_extension("cogs.stream_alerts")
        alerts = bot.get_cog("StreamAlerts")
        assert previous_poll.cancelled(), "old Twitch alerts poll survived reload"
        assert previous_alerts.session.closed, "old Twitch HTTP session survived reload"
        assert previous_alerts.panel_view.is_finished()
        assert alerts.poll.is_running() and not alerts.session.closed
        assert alerts.panel_view in bot.persistent_views
        alerts.menu_entry = AsyncMock()
        inter = SimpleNamespace(client=bot)
        await posted_panel.open.callback(inter)
        alerts.menu_entry.assert_awaited_once_with(inter)
        maintenance_before = bot.get_cog("Maintenance").poll.get_task()
        await bot.reload_extension("cogs.maintenance")
        maintenance_after = bot.get_cog("Maintenance").poll.get_task()
        before = bot.get_cog("TempVC")._sweeper_task
        await bot.reload_extension("cogs.tempvc")
        await asyncio.sleep(0)
        after = bot.get_cog("TempVC")._sweeper_task
        await bot.reload_extension("cogs.menu")
        await bot.reload_extension("cogs.teams")
        await bot.on_interaction(refresh)
        assert refresh.response.send_message.await_count == 2
        directory = bot.tree.get_command("公會", guild=guild)
        share = bot.get_cog("Share")
        assert share.router in bot.persistent_views
        assert bot.tree.get_command("分享") is None
        assert bot.tree.get_command("分享", guild=guild).binding is share
        await bot.reload_extension("cogs.share")
        assert share.router.is_finished()
        assert bot.tree.get_command("分享", guild=guild).binding is bot.get_cog("Share")
        assert sum(any(item.custom_id == "share:v1:clubs" for item in view.children)
                   for view in bot.persistent_views) == 1
        directory_before = directory
        await bot.reload_extension("cogs.community_directory")
        directory = bot.tree.get_command("公會", guild=guild)
        old_works = bot.get_cog("WorkLikes")
        assert old_works is not None
        await bot.reload_extension("cogs.work_likes")
        works = bot.get_cog("WorkLikes")
        assert works is not None and works is not old_works and bot.intents.guild_reactions
        for event, listener in old_works.get_listeners():
            assert listener not in bot.extra_events[event]
        for event, listener in works.get_listeners():
            handlers = bot.extra_events[event]
            assert handlers.count(listener) == 1
        checkin_before = bot.get_cog("DailyCheckin")
        await bot.reload_extension("cogs.daily_checkin")
        checkin = bot.get_cog("DailyCheckin")
        checkin_command = bot.tree.get_command("簽到", guild=guild)
        print(json.dumps({"extensions": sorted(bot.extensions), "missing": missing,\n            "community_commands": sorted(c.name for c in directory.commands),
            "revoke_verified": bot.tree.get_command("撤回會員驗證", guild=discord.Object(config.GUILD_ID)) is not None,
            "removed_aliases": [name for name in ("community", "community_hub", "daily_bar") if bot.tree.get_command(name, guild=guild)],
            "community_reloaded": directory is not directory_before,
            "community_global": bot.tree.get_command("公會") is not None,
            "plans_loaded": bot.get_cog("SquadPlans") is not None,
            "daily_checkin_loaded": "cogs.daily_checkin" in bot.extensions and checkin is not None,
            "daily_checkin_reloaded": checkin_before is not None and checkin is not checkin_before,
            "daily_checkin_registered": checkin_command is not None and checkin_command.binding is checkin,
            "daily_checkin_global": bot.tree.get_command("簽到") is not None,
            "sweeper_restarted": before is not None and after is not None and before is not after,
            "maintenance_restarted": maintenance_before is not maintenance_after and maintenance_before.cancelling() > 0,
            "message_commands": [cmd.name for cmd in bot.tree.get_commands(guild=guild, type=discord.AppCommandType.message)],
            "command_count": len(bot.tree.get_commands(guild=guild, type=discord.AppCommandType.chat_input)) }))
        for name in list(bot.extensions):
            await bot.unload_extension(name)
asyncio.run(run())
"""
        with tempfile.TemporaryDirectory() as folder:
            # A retired store may remain, even malformed; startup must not load,
            # migrate, quarantine, recreate or delete it.
            legacy_path = Path(folder) / "activity.json"
            legacy_bytes = b'{archival legacy store, deliberately not JSON'
            legacy_path.write_bytes(legacy_bytes)
            env = dict(os.environ)
            for name in (
                "DISCORD_TOKEN",
                "AI_PILOT_ENABLED", "AI_PILOT_CHANNELS", "AI_PILOT_MEMBERS", "OPENAI_API_KEY",
                "DISCORD_BOT_TOKEN",
                "TWITCH_BOT_OAUTH",
                "TWITCH_BOT_USERNAME",
                "GTA_TRANSLATION_SCRIPT_URL",
                "GTA_TRANSLATION_TOKEN",
            ):
                env.pop(name, None)
            env.update(
                {
                    "DRINK_DATA_DIR": folder,
                    "STATS_DB_PATH": str(Path(folder) / "stats.sqlite3"),
                    "DRINK_STATE_PATH": str(Path(folder) / "drinks.json"),
                    "ACTIVITY_REMINDER_PATH": str(Path(folder) / "activity.json"),
                    "GAME_ANNOUNCEMENTS_PATH": str(Path(folder) / "games.json"),
                    "SQUAD_CARDS_PATH": str(Path(folder) / "squads.json"),
                    "TWITCH_RELAY_CONFIG": "[]",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "RSS_TRIAL_STOP": "1",
                    "HELPER_SANDBOX": "",
                    "RSS_DELIVERY_SOURCES": "",
                    "RSS_DIGEST_CONFIG": "",
                }
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=Path(__file__).resolve().parents[1],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(legacy_path.read_bytes(), legacy_bytes)
            self.assertEqual(list(Path(folder).glob("activity.json*")), [legacy_path])
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.strip().splitlines()[-1])
        expected = """
            ai_questions audit_monitor bot_health cheers community_audit community_directory community_levels
            community_outcomes confession daily_bar daily_checkin drink duplicate game_tag gta_translation
            helper_sandbox invites language_preferences maintenance member_entry menu news_permissions
            permission_audit ping reload repeated_message_monitor role role_channel_factory rss_delivery
            rss_trial service_access share squad_cards squad_plans stream_alerts teams tempvc title_roles
            twitch_relay update_publisher welcome_log work_likes
        """.split()
        self.assertCountEqual(report["extensions"], [f"cogs.{name}" for name in expected], result.stderr)
        self.assertEqual(report["missing"], [])
        self.assertTrue(report["plans_loaded"])
        self.assertTrue(report["sweeper_restarted"])
        self.assertTrue(report["maintenance_restarted"])
        self.assertEqual(report["command_count"], 61)
        self.assertTrue(report["daily_checkin_loaded"])
        self.assertTrue(report["daily_checkin_reloaded"])
        self.assertTrue(report["daily_checkin_registered"])
        self.assertFalse(report["daily_checkin_global"])
        self.assertCountEqual(report["message_commands"], ["開主選單", "幫呢位新人驗證", "查看會員卡", "約一局", "請喝一杯或加油"])
        self.assertTrue(report["revoke_verified"])

        self.assertEqual(report["community_commands"], sorted(["列表", "查看", "建立", "編輯", "封存", "還原"]))
        self.assertTrue(report["community_reloaded"])
        self.assertEqual(report["removed_aliases"], [])
        self.assertFalse(report["community_global"])
