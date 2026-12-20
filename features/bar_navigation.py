"""One short-lived, owner-bound navigation session per private quick bar."""
from __future__ import annotations

import time
from functools import partial
from secrets import token_hex

import discord

from features.community_directory import DirectoryError, DirectoryUnavailable

HINT = '私人導航 (Beta) · 閒置 10 分鐘後請用 /menu 重開。'


class BarNavigation:
    def __init__(self, interaction):
        self.owner = interaction.user.id
        self.guild = interaction.guild_id
        self.channel = interaction.channel_id
        message = getattr(interaction, 'message', None)
        self.message_id = (message.id if getattr(interaction, "type", None) == discord.InteractionType.component
                           and message and message.flags.ephemeral else None)
        self.page, self.archived = 1, False
        self.current = None
        self.busy = False

    def bind(self, view, button, callback):
        # Per-render IDs prevent a delayed click dispatching to a newer view
        # or to the persistent public menu after a restart.
        # Keep the handler briefly beyond the advertised expiry to explain how to reopen.
        view.timeout = 660
        self.current = view
        self.expires = time.monotonic() + 600
        button.custom_id = 'bar:private:' + token_hex(12)
        button.callback = partial(self.navigate, view, callback)

    def bind_home(self, view):
        for button in view.children:
            if button.item.id == 'club_hub':
                from features.club_hub import open_hub
                self.bind(view, button, partial(open_hub, bar=self))
            elif button.item.id == 'info':
                self.bind(view, button, partial(view.cog.open_info_menu, bar=self))
            elif button.item.id in ('guild_cards', 'news'):
                self.bind(view, button, partial(self.open_panel, button.item.cog))

    async def open_panel(self, cog_name, interaction):
        cog = interaction.client.get_cog(cog_name)
        if cog is None:
            await self.error(interaction, '功能暫時未能使用。')
            return
        await cog.menu_entry(interaction, bar=self)

    async def home(self, interaction):
        from features.menu_actions import open_quick_bar_menu
        menu = interaction.client.get_cog('Menu')
        if menu is None:
            await self.error(interaction, '主選單暫時無法開啟。')
            return
        await open_quick_bar_menu(menu, interaction, ephemeral=True, bar=self)

    def add_back(self, view, *, row=None):
        button = discord.ui.Button(label='返回主選單', emoji='🍸', row=row)
        self.bind(view, button, self.home)
        view.add_item(button)
        return button.custom_id

    def expired(self):
        return time.monotonic() >= self.expires or self.current is None or self.current.is_finished()

    async def navigate(self, view, callback, interaction):
        msg = interaction.message
        source = getattr(getattr(msg, 'interaction_metadata', None), 'user', None)
        if (interaction.type != discord.InteractionType.component or not msg or not msg.flags.ephemeral
                or not msg.id or self.message_id not in (None, msg.id)
                or interaction.user.id != self.owner or interaction.user.bot
                or (source is not None and source.id != self.owner)
                or interaction.guild_id != self.guild or interaction.channel_id != self.channel
                or not interaction.permissions.view_channel):
            await interaction.response.send_message('請用 /menu 重開自己的私人吧枱。', ephemeral=True)
            return
        if self.busy or view is not self.current:
            await interaction.response.defer()
            return
        self.busy = True
        self.message_id = msg.id
        try:
            await interaction.response.defer()
            if self.expired():
                await self.error(interaction, '選單已過期。', expired=True)
                return
            await callback(interaction)
        except DirectoryError as exc:
            await self.error(interaction, str(exc))
        except DirectoryUnavailable:
            await self.error(interaction, '公會目錄暫時無法讀取。')
        finally:
            self.busy = False

    async def error(self, interaction, text, *, expired=False):
        self.current = None
        view = None
        if not expired:
            view = discord.ui.View(timeout=600)
            self.add_back(view)
        await interaction.edit_original_response(
            content=text + ' 請用 /menu 重開。', embed=None, attachments=[], view=view,
            allowed_mentions=discord.AllowedMentions.none())
