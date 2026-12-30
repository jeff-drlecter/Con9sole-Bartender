"""Private, short-lived controls for the guild directory."""
from __future__ import annotations

from functools import partial

import discord

from core.card_navigation import MainMenuButton
from core.permissions import is_admin_or_helper, is_server_admin
from features.community_details import EDITIONS, EMPTY, game_label
from features.community_directory import DirectoryError, STATUSES


class DirectoryView(discord.ui.View):
    def __init__(self, cog, owner_id, *, bar=None, fc_source=None):
        self.fc_source = fc_source
        self.bar = bar
        super().__init__(timeout=600)
        self.cog = cog
        self.owner_id = owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await self.cog.reply(interaction, '請從 /公會 列表 開啟自己的私人目錄。')
        return False

    async def on_error(self, interaction, error, item):
        await self.cog.cog_app_command_error(interaction, error)

    async def navigate(self, interaction, render, **params):
        if self.bar:
            return await render(interaction, replace=True, bar=self.bar, **params)
        # Only this owner-bound View may request edits to its ephemeral component source.
        message = getattr(interaction, 'message', None)
        metadata = getattr(message, 'interaction_metadata', None)
        source_user = getattr(metadata, 'user', None)
        replace = (interaction.user.id == self.owner_id
                   and getattr(interaction, 'type', None) == discord.InteractionType.component
                   and getattr(getattr(message, 'flags', None), 'ephemeral', None) is True
                   and (source_user is None or getattr(source_user, 'id', None) == self.owner_id)
                   and not interaction.response.is_done())
        if self.fc_source is not None:
            if not replace or interaction.channel_id != self.fc_source:
                raise DirectoryError('請從分享卡重新開啟自己的 FC 公會目錄。')
            params['shared_fc'] = True
        await render(interaction, replace=replace, **params)

    async def back_to_menu(self, interaction):
        menu = self.cog.bot.get_cog('Menu')
        if menu is None:
            await self.cog.reply(interaction, '主選單暫時無法開啟，請稍後再試。')
            return
        await menu.open_main_menu(interaction)

    def button(self, label, callback, *, disabled=False, style=discord.ButtonStyle.secondary, navigation=False):
        button = discord.ui.Button(label=label, disabled=disabled, style=style)
        button.callback = callback
        if self.bar and navigation:
            self.bar.bind(self, button, callback)
        self.add_item(button)

    def list_controls(self, cards, page, pages, archived, member, *, allow_create, details):
        if cards:
            select = discord.ui.Select(placeholder='選擇公會查看聯絡卡', row=0, options=[
                discord.SelectOption(label=card['name'], value=card['key'],
                                     description=f"{game_label(card, details.get(card['key'], EMPTY))} · {STATUSES[card['status']]}")
                for card in cards
            ])

            async def open_card(interaction):
                if len(select.values) != 1 or select.values[0] not in {c['key'] for c in cards}:
                    raise DirectoryError('請重新選擇本頁公會。')
                await self.navigate(interaction, self.cog.render_card, key=select.values[0],
                                    from_directory=True, page=page)

            select.callback = open_card
            if self.bar:
                self.bar.bind(self, select, open_card)
            self.add_item(select)
        if pages > 1:
            for label, target in [('上一頁', page - 1), ('下一頁', page + 1)]:
                callback = partial(self.navigate, render=self.cog.render_directory, page=target, archived=archived)
                self.button(label, callback, navigation=True, disabled=not 1 <= target <= pages)
        if self.fc_source is None and allow_create and is_admin_or_helper(member):
            self.button('建立公會卡', self.cog.open_form, style=discord.ButtonStyle.primary)
        if self.fc_source is None and is_server_admin(member):
            self.button('有效公會' if archived else '已封存公會',
                        partial(self.navigate, render=self.cog.render_directory, archived=not archived), navigation=True)
        if self.bar:
            self.bar.add_back(self)
        else:
            self.button('返回主選單', self.back_to_menu)

    def card_controls(self, card, member, *, page=1):
        key = card['key']
        if self.bar:
            self.bar.add_back(self)
        else:
            self.add_item(MainMenuButton())
        self.button('返回目錄', partial(self.navigate, render=self.cog.render_directory, archived=card['archived'], page=page), navigation=True)
        if self.fc_source is not None:
            return
        if is_admin_or_helper(member):
            self.button('編輯公會／交接 PIC', partial(self.cog.open_form, card=card),
                        style=discord.ButtonStyle.primary)
        if is_server_admin(member):
            if card['archived']:
                self.button('還原公會', partial(self.cog.restore_card, key=key))
            else:
                self.button('封存公會', partial(self.cog.archive_card, key=key))


class DirectoryForm(discord.ui.Modal):
    def __init__(self, cog, owner_id, card=None, *, games=(), shared=False):
        super().__init__(title='編輯公會卡' if card else '建立公會卡', timeout=600)
        self.cog, self.owner_id, self.card = cog, owner_id, card
        self.games = games
        self.shared = shared
        self.name = self.text_field('公會名稱', 80, default=card and card['name'])
        if card:
            self.game = self.text_field('遊戲', 80, default=card['game'])
        elif shared:
            self.game = discord.ui.Select(placeholder='選擇所屬遊戲', required=True, options=[
                discord.SelectOption(label=game, value=game) for game in games
            ])
            self.add_item(discord.ui.Label(text='遊戲', component=self.game))
        else:
            self.title = f'建立公會卡 · {games[0]}'
        self.notes = self.text_field('公開簡介', 700, default=card and card['notes'], required=False,
                                     style=discord.TextStyle.paragraph, placeholder='供會員查閱，請勿填寫私人資料')
        self.pic = discord.ui.UserSelect(required=card is None, min_values=0 if card else 1, max_values=1,
                                         placeholder='搜尋本伺服器的聯絡人')
        self.add_item(discord.ui.Label(text='新聯絡 PIC（留空保留原有 PIC）' if card else '聯絡 PIC', component=self.pic))
        self.status = discord.ui.Select(options=[
            discord.SelectOption(label=label, value=value, default=value == (card['status'] if card else 'open'))
            for value, label in STATUSES.items()
        ])
        self.add_item(discord.ui.Label(text='招募狀態', component=self.status))

    def text_field(self, label, limit, **kwargs):
        field = discord.ui.TextInput(max_length=limit, **kwargs)
        self.add_item(discord.ui.Label(text=label, component=field))
        return field

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await self.cog.reply(interaction, '請重新開啟自己的私人表單。')
        return False

    async def on_submit(self, interaction):
        pic = self.pic.values[0] if self.pic.values else None
        if pic is not None and not hasattr(pic, 'id'):
            raise DirectoryError('暫時無法確認所選聯絡人，請重新開啟表單。')
        if len(self.status.values) != 1 or self.status.values[0] not in STATUSES:
            raise DirectoryError('請重新選擇招募狀態。')
        if self.card is None:
            if pic is None or len(self.pic.values) != 1:
                raise DirectoryError('請選擇公會聯絡 PIC。')
            selected = self.game.values if self.shared else self.games
            if len(selected) != 1 or selected[0] not in self.games:
                raise DirectoryError('請先揀所屬遊戲。')
            await self.cog.preview_card(interaction, name=self.name.value, game=selected[0],
                                        notes=self.notes.value, pic=pic, status=self.status.values[0],
                                        edition=EDITIONS.get(selected[0], (None,))[0])
        else:
            await self.cog.update_card(interaction, key=self.card['key'], name=self.name.value,
                                       game=self.game.value, notes=self.notes.value, pic=pic,
                                       status=self.status.values[0], expected=self.card)

    async def on_error(self, interaction, error):
        await self.cog.cog_app_command_error(interaction, error)
