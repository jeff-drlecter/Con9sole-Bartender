"""Optional community links and private, freshly authorized squad selection."""
from __future__ import annotations

from functools import partial

import discord

from cogs.community_directory import safe_text
from features.community_directory import DirectoryError, DirectoryUnavailable
from features.community_directory_ui import DirectoryView
from features.community_game import canonical_game, same_game

PAGE_SIZE = 25


async def _reply(interaction, content):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def active_community(bot, key, *, strict=False):
    """A missing, archived or unreadable link never prevents an ordinary squad card."""
    if not key:
        return None
    cog = bot.get_cog('CommunityDirectory')
    if cog is None:
        if strict:
            raise DirectoryUnavailable
        return None
    try:
        card = cog.directory.get(key)
    except DirectoryError:
        return None
    except DirectoryUnavailable:
        if strict:
            raise
        return None
    return None if card['archived'] else card


def matching_community(bot, key, game, *, strict=False):
    """Resolve again after any authorization awaits, immediately before use."""
    card = active_community(bot, key, strict=strict)
    return card if card and same_game(game, card['game']) else None


def add_community_field(embed, card):
    if card is not None and not card['archived']:
        embed.add_field(name='公會', value=safe_text(card['name']), inline=False)


def add_community_details(view, bot, key, *, custom_id, row=None):
    if not key:
        return
    button = discord.ui.Button(label='查看公會', custom_id=custom_id, row=row)

    async def details(interaction):
        cog = bot.get_cog('CommunityDirectory')
        if cog is None:
            await _reply(interaction, '公會目錄暫時無法開啟，請稍後再試。')
            return
        try:
            # render_card validates the guild and fetches fresh roles before reading.
            # active_only also closes the archive race during its authorization await.
            await cog.render_card(interaction, key=key, active_only=True)
        except (DirectoryError, DirectoryUnavailable) as error:
            await cog.cog_app_command_error(interaction, error)

    button.callback = details
    view.add_item(button)


def private_source(interaction, owner_id, message_id):
    """Only opt in to updating the same private component, never a public source."""
    message = getattr(interaction, 'message', None)
    origin = getattr(getattr(message, 'interaction_metadata', None), 'user', None)
    return (message_id is not None and getattr(message, 'id', None) == message_id
            and getattr(interaction, 'type', None) == discord.InteractionType.component
            and getattr(getattr(message, 'flags', None), 'ephemeral', None) is True
            and interaction.user.id == owner_id
            and (origin is None or getattr(origin, 'id', None) == owner_id))


class CommunityPicker(DirectoryView):
    def __init__(self, cog, owner_id, on_select, current_key, *, game, is_current=None, message_id=None, on_navigate=None):
        super().__init__(cog, owner_id)
        self.on_select = on_select
        self.current_key = current_key
        self.game, self.is_current = game, is_current
        self.message_id, self.on_navigate = message_id, on_navigate

    async def interaction_check(self, interaction):
        if self.on_navigate and (self.is_finished() or not private_source(interaction, self.owner_id, self.message_id)):
            await _reply(interaction, '請從原召集卡重新開啟招募設定。')
            return False
        if interaction.user.id == self.owner_id:
            return True
        await _reply(interaction, '請從自己的召集卡開啟公會選擇。')
        return False

    async def render(self, interaction, *, page=1, replace=False):
        if not await self.interaction_check(interaction):
            return
        if self.on_navigate and not replace:
            await _reply(interaction, '請重新開啟招募設定。')
            return
        if not await self.cog.authorize(interaction, replace=replace):
            return
        # Directory authorization awaits Discord. Check the original session and
        # room access afterwards on every in-place render, including the first.
        if self.on_navigate and not await self.on_navigate(interaction):
            return
        if self.is_current and not self.is_current():
            await _reply(interaction, '場次或遊戲已變更，請重新開啟公會選擇。')
            return
        game = canonical_game(self.game)
        cards = [card for card in self.cog.directory.cards()
                 if same_game(self.game, card['game'])] if game else []
        pages = max(1, (len(cards) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(max(1, page), pages)
        visible = cards[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
        current = next((card for card in cards if card['key'] == self.current_key), None)
        description = f'本局遊戲：{safe_text(game)}。只列出同遊戲的公會。' if game else '暫時無法辨識本局遊戲。'
        if current:
            description += '\n目前選擇：' + safe_text(current['name'])
        elif self.current_key:
            description += '\n原有公會不在可選清單內，可移除或重新選擇。'
        if not cards:
            description += '\n暫無可選公會，仍可不選公會繼續開局或開房。'
        embed = discord.Embed(title='選擇召集卡公會', description=description)
        embed.set_footer(text=f'第 {page}／{pages} 頁 · 共 {len(cards)} 個 · 只有你看得到')
        view = CommunityPicker(self.cog, self.owner_id, self.on_select, self.current_key,
                               game=self.game, is_current=self.is_current,
                               message_id=self.message_id, on_navigate=self.on_navigate)
        if visible:
            select = discord.ui.Select(placeholder='選擇公會（名稱／遊戲）', row=0, options=[
                discord.SelectOption(label=card['name'].replace('@', '@\u200b')[:100], value=card['key'],
                                     description=card['game'].replace('@', '@\u200b')[:100],
                                     default=card['key'] == self.current_key)
                for card in visible
            ])

            async def selected(component):
                if len(select.values) != 1 or select.values[0] not in {card['key'] for card in visible}:
                    await _reply(component, '請重新開啟公會選擇。')
                    return
                await view.select(component, select.values[0])

            select.callback = selected
            view.add_item(select)
        if pages > 1:
            for label, target in [('上一頁', page - 1), ('下一頁', page + 1)]:
                view.button(label, partial(view.navigate, render=view.render, page=target),
                            disabled=not 1 <= target <= pages)
        view.button('不選公會／移除公會', partial(view.select, key=None))
        if self.on_navigate:
            view.button('返回招募設定', view.back)
        await self.cog.send_panel(interaction, embed=embed, view=view, replace=replace)

    async def back(self, interaction):
        if not await self.interaction_check(interaction):
            return
        if interaction.response.is_done():
            await _reply(interaction, '請重新開啟招募設定。')
            return
        if await self.cog.authorize(interaction, replace=True):
            await self.on_navigate(interaction, back=True)

    async def select(self, interaction, key):
        if not await self.interaction_check(interaction):
            return
        # Only the owner-bound recruitment panel edits its source. Plans keep
        # their separate private response, even for component interactions.
        if self.on_navigate and interaction.response.is_done():
            await _reply(interaction, '請重新開啟招募設定。')
            return
        if not await self.cog.authorize(interaction, replace=self.on_navigate is not None):
            return
        if key is not None:
            card = self.cog.directory.get(key)
            if card['archived']:
                raise DirectoryError('此公會已停用，請重新選擇。')
            if not same_game(self.game, card['game']):
                raise DirectoryError('此公會與本局遊戲不符，請重新選擇。')
        await self.on_select(interaction, key)


async def choose_community(interaction, bot, on_select, *, game, current_key=None, is_current=None, on_navigate=None):
    """Default to a separate private picker unless returning to private recruitment."""
    cog = bot.get_cog('CommunityDirectory')
    if cog is None:
        await _reply(interaction, '公會目錄暫時無法開啟；你仍可使用沒有公會的召集卡。')
        return
    message_id = interaction.message.id if on_navigate else None
    view = CommunityPicker(cog, interaction.user.id, on_select, current_key, game=game, is_current=is_current,
                           message_id=message_id, on_navigate=on_navigate)
    try:
        await view.render(interaction, replace=on_navigate is not None)
    except (DirectoryError, DirectoryUnavailable) as error:
        await cog.cog_app_command_error(interaction, error)
