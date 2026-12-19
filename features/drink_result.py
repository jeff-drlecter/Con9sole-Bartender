from __future__ import annotations

from pathlib import Path

import aiohttp
import discord

from features.card_art import banner_file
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


async def acknowledge_social_result(
    interaction: discord.Interaction, *, content: str | None = None
) -> None:
    """Best-effort private receipt; never retry the confirmed public result."""
    try:
        # Resolve the private defer so later private followups remain independent.
        await interaction.edit_original_response(
            content=content or "結果已送出，請查看頻道。",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except Exception:
        # The public result is confirmed; never resend it or lose its progress.
        pass


PUBLIC_DELIVERY_ERRORS = (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError)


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


async def edit_collection_result(message, embed, style, permissions, *, milestone=False):
    """Keep the glass thumbnail and add a lounge banner only for a new milestone."""
    glasses = {"short": "高腳淺杯", "sparkling": "高身氣泡杯", "whisky": "威士忌杯",
               "tropical": "熱帶飲品杯", "beer": "啤酒杯", "wine": "葡萄酒杯"}
    quiet = discord.AllowedMentions.none()
    if getattr(permissions, "attach_files", False):
        art = embed.copy()
        uploads = []
        try:
            if style in glasses:
                filename = f"{style}.jpg"
                try:
                    glass = discord.File(Path(__file__).resolve().parents[1] / "assets" / "glassware" / filename,
                                         description=glasses[style] + "系列插畫")
                except OSError:
                    pass
                else:
                    uploads.append(glass)
                    art.set_thumbnail(url=f"attachment://{filename}")
            if milestone and not art.image.url:
                banner = banner_file(art, "lounge", permissions)
                if banner:
                    uploads.append(banner)
            if uploads:
                try:
                    await message.edit(embed=art, attachments=uploads, allowed_mentions=quiet)
                    return
                except discord.HTTPException as exc:
                    if exc.status != 413 and exc.code not in (40005, 50013):
                        raise
        finally:
            for upload in uploads:
                upload.close()
    await message.edit(embed=embed, allowed_mentions=quiet)
