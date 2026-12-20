"""Private preview and single-use confirmation from a selected Welcome message."""
import logging
import sqlite3

import discord

import config
from core.ui import SafeView
from features.welcome_verification import CheckFailed

log = logging.getLogger(__name__)
COMMAND = '幫呢位新人驗證'
NONE = discord.AllowedMentions.none()
UNAVAILABLE = '暫時未能確認驗證狀態，請先核對成員身份及驗證紀錄。'


def verification_service(interaction):
    entry = interaction.client.get_cog('MemberEntry')
    if entry is None:
        raise CheckFailed(UNAVAILABLE)
    return entry.verification


async def preview(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        if (interaction.guild_id != config.GUILD_ID or interaction.channel_id != config.WELCOME_CHANNEL_ID
                or message.channel.id != interaction.channel_id):
            raise CheckFailed('請在新成員頻道選擇助手發給該成員的歡迎訊息。')
        target = await verification_service(interaction).staff_candidate(interaction, message.id)
        display = discord.utils.escape_markdown(discord.utils.escape_mentions(target.display_name))
        username = discord.utils.escape_markdown(discord.utils.escape_mentions(target.name))
        content = (f'將 Verified 身份組派給 **{display}**（帳號 {username}，ID `{target.id}`）？'
                   '\n請在 90 秒內確認。')
        view = ConfirmVerification(interaction.user.id, message.id, target.id)
    except CheckFailed as error:
        content, view = str(error), None
    except (discord.DiscordException, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        log.exception('Could not preview staff Welcome verification')
        content, view = UNAVAILABLE, None
    await interaction.edit_original_response(content=content, view=view, allowed_mentions=NONE)


class ConfirmVerification(SafeView):
    def __init__(self, actor_id, source_id, target_id):
        super().__init__(timeout=90)
        self.actor_id, self.source_id, self.target_id = actor_id, source_id, target_id

    async def interaction_check(self, interaction):
        if (interaction.user.id == self.actor_id and interaction.guild_id == config.GUILD_ID
                and interaction.channel_id == config.WELCOME_CHANNEL_ID and not self.is_finished()):
            return True
        await interaction.response.send_message('請從新人的歡迎訊息重新開啟自己的確認視窗。', ephemeral=True)
        return False

    @discord.ui.button(label='確認派發 Verified', style=discord.ButtonStyle.success)
    async def confirm(self, interaction, button):
        # Tasks for rapid clicks can both be queued before the view is removed.
        if not await self.interaction_check(interaction):
            return
        self.stop()
        await interaction.response.defer()
        notice = None
        try:
            target, notice = await verification_service(interaction).staff_grant(
                interaction, self.source_id, self.target_id)
            content = f'已為成員 `{target.id}` 派發 Verified。'
        except CheckFailed as error:
            content = str(error)
        except (discord.DiscordException, OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            log.exception('Could not confirm staff Welcome verification')
            content = UNAVAILABLE
        await interaction.edit_original_response(content=content, view=None, allowed_mentions=NONE)
        if notice is not None:
            await notice.send_once()

    @discord.ui.button(label='取消')
    async def cancel(self, interaction, button):
        if not await self.interaction_check(interaction):
            return
        self.stop()
        await interaction.response.edit_message(content='已取消代驗。', view=None, allowed_mentions=NONE)
