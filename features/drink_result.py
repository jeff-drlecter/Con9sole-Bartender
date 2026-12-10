from __future__ import annotations

import aiohttp
import discord

from features.menu_helpers import build_menu_file
from features.menu_views import build_full_menu_view


def build_bartender_result_payload(
    interaction: discord.Interaction,
    result_embed: discord.Embed,
    *,
    attachment_name: str,
) -> dict[str, object]:
    """Build a standard bartender result payload.

    This keeps feature cogs from importing cogs.menu just to attach the Quick Bar
    and bartender image.
    """
    payload: dict[str, object] = {"embed": result_embed}

    menu_view = build_full_menu_view(interaction)
    if menu_view is not None:
        payload["view"] = menu_view

    menu_file = build_menu_file()
    if menu_file is not None:
        result_embed.set_thumbnail(url=f"attachment://{attachment_name}")
        payload["file"] = menu_file

    return payload


async def send_social_result(
    interaction: discord.Interaction,
    *,
    embed: discord.Embed,
    view: discord.ui.View,
    recipient: discord.Member | discord.User | None = None,
) -> discord.Message:
    """Create one public result after a private defer; edits cannot set silent.

    Keep the returned public message for later milestone edits. Acknowledge the
    private response separately, after committing the confirmed result.
    """
    return await interaction.channel.send(
        content=recipient.mention if recipient else None,
        embed=embed,
        view=view,
        silent=recipient is None,
        allowed_mentions=discord.AllowedMentions(
            users=[recipient] if recipient else False,
            roles=False,
            everyone=False,
            replied_user=False,
        ),
    )


async def acknowledge_social_result(interaction: discord.Interaction) -> None:
    """Best-effort private receipt; never retry the confirmed public result."""
    try:
        # Resolve the private defer so later private followups remain independent.
        await interaction.edit_original_response(
            content="結果已送出，請查看頻道。",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception:
        # The public result is confirmed; never resend it or lose its progress.
        pass


PUBLIC_DELIVERY_ERRORS = (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientConnectionError)


async def report_social_delivery_failure(
    interaction: discord.Interaction, error: BaseException, *, result: str
) -> None:
    """A definite rejection differs from an unconfirmed send; never retry either."""
    if isinstance(error, discord.Forbidden):
        content = f"Discord 已拒絕助手發送{result}（權限不足）。請聯絡管理員確認頻道權限。"
    else:
        content = f"未能確認{result}結果，訊息可能已送出；請先查看頻道，避免重複送出。"
    try:
        await interaction.edit_original_response(
            content=content, allowed_mentions=discord.AllowedMentions.none()
        )
    except PUBLIC_DELIVERY_ERRORS:
        # Reporting is best-effort and must never lead to another public attempt.
        pass
