"""Persistent navigation shared by member-facing Discord cards."""
import discord

import config
from core.ui import SafeView


MAIN_MENU_ID = 'entry:menu:v2'


async def open_card_menu(interaction):
    channel = interaction.channel
    if (interaction.guild_id != config.GUILD_ID or getattr(interaction.user, 'bot', False) or channel is None
            or not channel.permissions_for(interaction.user).view_channel):
        await interaction.response.send_message('請在可查看的社群頻道使用。', ephemeral=True)
        return
    menu = interaction.client.get_cog('Menu')
    if menu is None:
        await interaction.response.send_message('主選單暫時無法使用，請稍後再試或通知 Helper。', ephemeral=True)
        return
    await menu.open_main_menu(interaction)


class MainMenuButton(discord.ui.Button):
    def __init__(self, *, row=None):
        super().__init__(label='開主選單', emoji='🍸', custom_id=MAIN_MENU_ID, row=row)

    async def callback(self, interaction):
        await open_card_menu(interaction)


class MainMenuView(SafeView):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(MainMenuButton())

    @classmethod
    def receipt(cls):
        """Serialize the entry button; its callback is already registered at startup."""
        view = cls()
        view.stop()
        return view
