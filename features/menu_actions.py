from __future__ import annotations

import logging

import discord

from features.card_art import banner_file
from features.language_preferences import localize_menu
from features.member_hints import add_member_hint
from core.safe_send import send_or_followup
from features.invite_tools import (
    create_invite_link_from_button as run_create_invite_link_from_button,
)
from features.menu_embeds import (
    build_admin_tool_embed,
    build_help_embed,
    build_quick_bar_embed,
)
from features.menu_helpers import can_use_admin, get_retry_after, touch_cooldown
from features.menu_stats import record_usage
from features.menu_views import AdminToolView, HelpMenuView, QuickBarView
from features.social_tools import (
    open_instagram_from_button as run_open_instagram_from_button,
)
from features.social_tools import (
    open_threads_from_button as run_open_threads_from_button,
)

log = logging.getLogger("con9sole-bartender.menu.actions")


def is_private_component(interaction: discord.Interaction) -> bool:
    message = getattr(interaction, "message", None)
    return (getattr(interaction, "type", None) == discord.InteractionType.component
            and message is not None and message.flags.ephemeral)


async def show_private_menu(interaction: discord.Interaction, *, embed=None, view=None, content=None, banner=None) -> None:
    """Navigate in place only on private panels. Shared cards always open a private reply."""
    if getattr(view, "layer", None) == "records":
        from features.member_wallet import WalletButton, current
        wallet = current(getattr(interaction, "client", None))
        if wallet is not None:
            view.add_item(WalletButton(wallet, interaction.user.id, row=2))
    artwork = banner_file(embed, banner, interaction) if embed is not None and banner else None
    if is_private_component(interaction):
        attachments = [artwork] if artwork else []
        if not interaction.response.is_done():
            await interaction.response.edit_message(content=content, embed=embed, view=view, attachments=attachments)
            return
        if interaction.response.type == discord.InteractionResponseType.deferred_message_update:
            await interaction.edit_original_response(content=content, embed=embed, view=view, attachments=attachments)
            return
    await send_or_followup(interaction, content=content, embed=embed, view=view, file=artwork, ephemeral=True)


async def open_quick_bar_menu(
    cog: object,
    interaction: discord.Interaction,
    *,
    ephemeral: bool,
    bar=None,
) -> None:
    await record_usage("menu", interaction.user.id, interaction.guild_id)
    if ephemeral and bar is not None and bar.expired():
        return await bar.error(interaction, '選單已過期。', expired=True)
    from features.resident_search import feature_mode
    from features.resident_package import BAR_PRESETS
    preset = await feature_mode(interaction, 'bar') if ephemeral else 'standard'
    order, copy, highlight = BAR_PRESETS.get(preset, BAR_PRESETS['standard'])
    view = QuickBarView(cog, include_admin=ephemeral and can_use_admin(interaction.user),
                        private_home=ephemeral, tonight_first=order == 'tonight_first',
                        room_first=order == 'room_first', highlight=highlight)
    embed = build_quick_bar_embed(interaction.user, copy_preset=copy)
    embed, view = localize_menu(interaction.user, embed, view)
    if ephemeral:
        from features.bar_navigation import BarNavigation, HINT
        from features.bar_topic import add_bar_topic
        embed.set_footer(text=HINT)
        await add_member_hint(cog.bot, interaction, embed, context='menu', private=True)
        # Binding renews the session. Check the old view after the last await.
        if bar is not None and bar.expired():
            return await bar.error(interaction, '選單已過期。', expired=True)
        bar = bar or BarNavigation(interaction)
        bar.bind_home(view)
        add_bar_topic(interaction, embed, view)
        from features.central_voice import maintenance_pairs
        if summary := maintenance_pairs(interaction):
            embed.set_footer(text=f'{embed.footer.text or HINT}\n{summary}')
        await show_private_menu(interaction, embed=embed, view=view, banner="classic")
    else:
        await send_or_followup(interaction, embed=embed, view=view)


async def open_help_menu(cog: object, interaction: discord.Interaction) -> None:
    await record_usage("help", interaction.user.id, interaction.guild_id)
    embed, view = localize_menu(interaction.user, build_help_embed(interaction.user), HelpMenuView(cog, include_admin=can_use_admin(interaction.user)))
    await show_private_menu(interaction, embed=embed, view=view)


async def open_admin_tool_menu(cog: object, interaction: discord.Interaction) -> None:
    await record_usage("admin_tool", interaction.user.id, interaction.guild_id)
    embed, view = localize_menu(interaction.user, build_admin_tool_embed(interaction.user), AdminToolView(cog, member=interaction.user))
    await show_private_menu(interaction, embed=embed, view=view)


async def open_invite_menu(interaction: discord.Interaction) -> None:
    await run_create_invite_link_from_button(interaction, can_use_admin_func=can_use_admin)


async def open_instagram_menu(interaction: discord.Interaction) -> None:
    await run_open_instagram_from_button(interaction)


async def open_threads_menu(interaction: discord.Interaction) -> None:
    await run_open_threads_from_button(interaction)


async def send_public_entry(message: discord.Message) -> None:
    from cogs.member_entry import MemberEntryView
    await message.reply("🍸 按 📅 約一局、按 🎲 開啟俱樂部娛樂，或按「開啟主選單」查看個人選單。", view=MemberEntryView(),
                        mention_author=False, allowed_mentions=discord.AllowedMentions.none())


async def send_mention_quick_bar(cog: object, message: discord.Message) -> None:
    if message.author.bot:
        return

    if not can_use_admin(message.author):
        retry_after = get_retry_after(message.author.id)
        if retry_after > 0:
            return
        touch_cooldown(message.author.id)

    await record_usage("mention_menu", message.author.id, message.guild.id if message.guild else None)

    try:
        await send_public_entry(message)
    except discord.HTTPException:
        log.exception("Failed to send mention quick-bar menu: message=%s", message.id)
