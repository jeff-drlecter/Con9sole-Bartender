from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

import config
from core.safe_send import send_or_followup
from features.admin_actions import (
    admin_game_tools_from_button as run_admin_game_tools_from_button,
    admin_ping_from_button as run_admin_ping_from_button,
    admin_reload_from_button as run_admin_reload_from_button,
    admin_role_tools_from_button as run_admin_role_tools_from_button,
    admin_stats_command as run_admin_stats_command,
    admin_stats_from_button as run_admin_stats_from_button,
    admin_update_publisher_from_button as run_admin_update_publisher_from_button,
    admin_vc_teardown_from_button as run_admin_vc_teardown_from_button,
)
from features.menu_actions import (
    open_admin_tool_menu as run_open_admin_tool_menu,
    open_help_menu as run_open_help_menu,
    is_private_component,
    show_private_menu,
    open_instagram_menu as run_open_instagram_menu,
    open_invite_menu as run_open_invite_menu,
    open_quick_bar_menu as run_open_quick_bar_menu,
    open_threads_menu as run_open_threads_menu,
    send_mention_quick_bar as run_send_mention_quick_bar,
)
from features.menu_helpers import (
    can_use_admin,
    claim_mention_message,
    get_retry_after,
    touch_cooldown,
)
from features.menu_stats import init_stats_db, record_usage
from features.menu_views import AdminToolView, HelpMenuView, HomeMenuView, QuickBarView, LegacyMenuView, SectionMenuView
from features.role_tools import RoleActionState, RoleToolsView
from features.role_tools_actions import (
    execute_role_change_from_select as run_execute_role_change_from_select,
    execute_role_list_for_member as run_execute_role_list_for_member,
)


class Menu(commands.Cog):
    def __init__(self, bot: commands.Bot, *, search_ranker=None):
        self.search_ranker = search_ranker
        self.bot = bot
        self._views_registered = False
        init_stats_db()

    async def _enforce_command_cooldown(self, interaction: discord.Interaction) -> bool:
        if can_use_admin(interaction.user):
            return True

        retry_after = get_retry_after(interaction.user.id)
        if retry_after > 0:
            await send_or_followup(
                interaction,
                content=f"⏳ 請等 {retry_after:.1f} 秒後再用 /menu。",
                ephemeral=True,
            )
            return False

        touch_cooldown(interaction.user.id)
        return True

    async def enforce_menu_button_cooldown(self, interaction: discord.Interaction) -> bool:
        if can_use_admin(interaction.user):
            return True

        retry_after = get_retry_after(interaction.user.id)
        if retry_after > 0:
            await send_or_followup(
                interaction,
                content=f"⏳ 請等 {retry_after:.1f} 秒後再按。",
                ephemeral=True,
            )
            return False

        touch_cooldown(interaction.user.id)
        return True

    async def record_usage(
        self,
        feature: str,
        user_id: int | None = None,
        guild_id: int | None = None,
    ) -> None:
        await record_usage(feature, user_id, guild_id)

    async def execute_role_change_from_select(
        self,
        interaction: discord.Interaction,
        *,
        state: RoleActionState,
    ) -> None:
        await run_execute_role_change_from_select(interaction, state=state)

    async def execute_role_list_for_member(
        self,
        interaction: discord.Interaction,
        *,
        member: discord.Member,
        edit_existing: bool = True,
    ) -> None:
        await run_execute_role_list_for_member(
            interaction,
            member=member,
            edit_existing=edit_existing,
        )

    async def intro_entry(self, interaction: discord.Interaction) -> None:
        from features.assistant_intro import open_intro
        await open_intro(interaction)

    async def club_hub_entry(self, interaction: discord.Interaction) -> None:
        from features.club_hub import open_hub
        await open_hub(interaction)

    async def open_main_menu(self, interaction: discord.Interaction) -> None:
        await run_open_quick_bar_menu(self, interaction, ephemeral=True)

    async def open_home_menu_from_button(self, interaction: discord.Interaction) -> None:
        await self.open_main_menu(interaction)

    async def _open_section(self, interaction: discord.Interaction, section: str, *, bar=None) -> None:
        from features.menu_embeds import build_section_embed
        await self.record_usage(f"menu_{section}", interaction.user.id, interaction.guild_id)
        from features.language_preferences import localize_menu
        embed, view = localize_menu(interaction.user, build_section_embed(section), SectionMenuView(self, section))
        if bar is not None:
            from features.bar_navigation import HINT
            if bar.expired():
                return await bar.error(interaction, '選單已過期。', expired=True)
            # Only navigation shares the session. Leave all settings handlers intact.
            back = next(button for button in view.children if button.item.id == "quick_bar")
            bar.bind(view, back, bar.home)
            embed.set_footer(text=HINT)
        banner = {"entertainment": "arcade", "social": "coast"}.get(section)
        await show_private_menu(interaction, embed=embed, view=view, banner=banner)

    async def open_entertainment_menu(self, interaction: discord.Interaction) -> None:
        await self._open_section(interaction, "entertainment")

    async def anniversary_entry(self, interaction):
        from features.member_keepsake import show_anniversary
        await show_anniversary(interaction)

    async def weekly_recap_entry(self, interaction):
        from features.club_weekly_recap import open_weekly_recap
        await open_weekly_recap(interaction)

    async def open_records_menu(self, interaction: discord.Interaction) -> None:
        await self._open_section(interaction, "records")

    async def open_rankings_menu(self, interaction: discord.Interaction) -> None:
        await self._open_section(interaction, "rankings")

    async def open_social_menu(self, interaction: discord.Interaction) -> None:
        await self._open_section(interaction, "social")

    async def open_info_menu(self, interaction: discord.Interaction, *, bar=None) -> None:
        await self._open_section(interaction, "info", bar=bar)

    async def open_customize_menu(self, interaction: discord.Interaction) -> None:
        from features.language_preferences import language, localize_menu
        _, view = localize_menu(interaction.user, view=SectionMenuView(self, "info"))
        content = "⚙️ 前往 <id:customize>，自行選擇遊戲版本、公海、新聞及直播區內容，可隨時更改。" if language(interaction.user) != "hk" else "⚙️ 前往 <id:customize>，自行揀選遊戲版本、公海、新聞及直播區內容。可隨時再更改。"
        from core.newcomer_routes import add_playtest_link
        await add_playtest_link(interaction, interaction.user, view)
        await show_private_menu(interaction, content=content, view=view)

    async def open_support_menu(self, interaction: discord.Interaction) -> None:
        from core.newcomer_routes import show_route
        await show_route(interaction, "help", return_to=self.open_main_menu,
                         replace=is_private_component(interaction))

    async def open_search_from_button(self, interaction: discord.Interaction) -> None:
        from features.menu_search import MenuSearchModal
        await interaction.response.send_modal(MenuSearchModal(self, ranker=self.search_ranker))

    async def open_help_from_button(self, interaction: discord.Interaction) -> None:
        await run_open_help_menu(self, interaction)

    async def open_admin_tool_from_button(self, interaction: discord.Interaction) -> None:
        await run_open_admin_tool_menu(self, interaction)

    async def create_invite_link_from_button(self, interaction: discord.Interaction) -> None:
        await run_open_invite_menu(interaction)

    async def open_instagram_from_button(self, interaction: discord.Interaction) -> None:
        await run_open_instagram_menu(interaction)

    async def open_threads_from_button(self, interaction: discord.Interaction) -> None:
        await run_open_threads_menu(interaction)

    async def admin_stats_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_stats_from_button(self, interaction)

    async def admin_reload_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_reload_from_button(interaction)

    async def admin_role_tools_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_role_tools_from_button(self, interaction)

    async def admin_game_tools_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_game_tools_from_button(self, interaction)

    async def admin_update_publisher_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_update_publisher_from_button(interaction)

    async def admin_squad_assistant_from_button(self, interaction: discord.Interaction) -> None:
        from features.squad_phrase_rules_ui import open_assistant
        await open_assistant(interaction)

    async def admin_ping_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_ping_from_button(interaction)

    async def admin_vc_teardown_from_button(self, interaction: discord.Interaction) -> None:
        await run_admin_vc_teardown_from_button(interaction)

    async def send_mention_menu(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not claim_mention_message(message.id):
            return
        await run_send_mention_quick_bar(self, message)

    async def cog_load(self) -> None:
        if self._views_registered:
            return
        from features.assistant_intro import GuideActions
        self.bot.add_view(GuideActions())
        self.bot.add_view(QuickBarView(self, include_admin=True))
        for section in ("entertainment", "records", "rankings", "social", "info"):
            self.bot.add_view(SectionMenuView(self, section))
            self.bot.add_view(LegacyMenuView(self, section))
        self.bot.add_view(HomeMenuView(self, include_admin=True))
        self.bot.add_view(LegacyMenuView(self, "quick"))
        self.bot.add_view(LegacyMenuView(self, "home"))
        self.bot.add_view(HelpMenuView(self))
        self.bot.add_view(AdminToolView(self))
        self.bot.add_view(RoleToolsView(self))
        self._views_registered = True

    @commands.Cog.listener("on_message")
    async def on_message_mention_menu(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or self.bot.user is None:
            return
        bot_id = self.bot.user.id
        direct_mention = f"<@{bot_id}>" in message.content or f"<@!{bot_id}>" in message.content
        if not direct_mention:
            return
        cleaned = message.content.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "").strip()
        if cleaned:
            return
        await self.send_mention_menu(message)

    @app_commands.command(name="menu", description="顯示 Con9sole Bartender 快捷吧枱")
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    async def menu(self, interaction: discord.Interaction) -> None:
        if not await self._enforce_command_cooldown(interaction):
            return
        await run_open_quick_bar_menu(self, interaction, ephemeral=True)

    @app_commands.command(name="admin_stats", description="查看 Community Bot 使用數據")
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.describe(scope="查看範圍：today / week / all")
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="今日", value="today"),
            app_commands.Choice(name="本週", value="week"),
            app_commands.Choice(name="全部", value="all"),
        ]
    )
    async def admin_stats(
        self,
        interaction: discord.Interaction,
        scope: app_commands.Choice[str],
    ) -> None:
        await run_admin_stats_command(interaction, scope_value=scope.value)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Menu(bot))
