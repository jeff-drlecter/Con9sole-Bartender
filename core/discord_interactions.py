from __future__ import annotations

import discord

from core.safe_send import send_or_followup


async def require_public_send(interaction: discord.Interaction) -> bool:
    """Do not use the bot to post into channels the requesting member cannot use."""
    if interaction.guild is None or interaction.channel is None:
        await send_or_followup(
            interaction, content="請喺伺服器文字頻道內使用。", ephemeral=True
        )
        return False
    permissions = interaction.permissions
    can_send = (
        permissions.send_messages_in_threads
        if isinstance(interaction.channel, discord.Thread)
        else permissions.send_messages
    )
    if not permissions.view_channel or not can_send:
        await send_or_followup(
            interaction,
            content="你未有喺呢度發言嘅權限，請換一個可以聊天嘅頻道。",
            ephemeral=True,
        )
        return False
    return True


async def require_bot_embed_send(
    interaction: discord.Interaction,
    *,
    channel: discord.abc.Messageable | None = None,
) -> bool:
    """Check the bot's own public-embed permissions, including redirected posts."""
    channel = channel or interaction.channel
    if channel is interaction.channel:
        permissions = getattr(interaction, "app_permissions", None)
    else:
        bot_member = getattr(interaction.guild, "me", None)
        permissions = channel.permissions_for(bot_member) if bot_member is not None else None
    if not isinstance(permissions, discord.Permissions):
        permissions = discord.Permissions.none()
    send_permission = (
        "send_messages_in_threads" if isinstance(channel, discord.Thread) else "send_messages"
    )
    missing = [label for flag, label in (
        ("view_channel", "檢視頻道"),
        (send_permission, "在討論串傳送訊息" if isinstance(channel, discord.Thread) else "傳送訊息"),
        ("embed_links", "嵌入連結"),
    ) if not getattr(permissions, flag)]
    if missing:
        await send_or_followup(
            interaction,
            content="助手未有目標頻道所需權限：" + "、".join(missing) + "。未有發送結果，請聯絡管理員。",
            ephemeral=True,
        )
        return False
    return True
