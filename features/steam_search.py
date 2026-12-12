"""Private, user-driven Steam search. Never select a result by display name."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import sqlite3
import time
from urllib.parse import quote

import discord

import config
from core.private_source import SourceUnavailable
from core.ui import SafeModal, SafeView
from features import game_ids, game_tag, steam_profiles as steam
from features.menu_stats import run_stats

EXPIRED = '此操作已失效或資料有變，請回到自己的會員卡重新開啟。'
HELP = ('未儲存。請在 Steam 搜尋自己的玩家名稱，開啟正確的個人檔案，'
        '複製網址後回來按「貼上個人檔案」。也可以填數字好友代碼。')
ERRORS = (SourceUnavailable, discord.HTTPException, sqlite3.Error, OSError)
NONE = discord.AllowedMentions.none()


def search_button(name):
    return discord.ui.Button(label='搜尋 Steam 玩家',
                             url='https://steamcommunity.com/search/users/?text=' + quote(name, safe=''))


async def show(i, text, view=None):
    await i.edit_original_response(content=text, view=view, allowed_mentions=NONE)


@dataclass
class Search:
    owner: int
    channel: int
    name: str
    authorize: Callable[[discord.Interaction], Awaitable[None]]
    expires: float
    receipt: tuple[int, int] | None = None
    resume: Callable[[discord.Interaction], Awaitable[None]] | None = None

    def current(self, i):
        if (i.user.bot or i.user.id != self.owner or i.guild_id != config.GUILD_ID
                or i.channel_id != self.channel or time.monotonic() >= self.expires):
            raise SourceUnavailable()

    async def check(self, i):
        self.current(i)
        await self.authorize(i)
        self.current(i)

    async def offer(self, i, text=HELP):
        await self.check(i)
        await show(i, text, SearchView(self))


class SearchView(SafeView):
    def __init__(self, search):
        super().__init__(timeout=300)
        self.search = search
        self.add_item(search_button(search.name))

    @discord.ui.button(label='貼上個人檔案', style=discord.ButtonStyle.primary)
    async def paste(self, i, button):
        try:
            self.search.current(i)
            await i.response.send_modal(Profile(self.search))
        except SourceUnavailable:
            await i.response.send_message(EXPIRED, ephemeral=True, allowed_mentions=NONE)


async def lookup(raw):
    value = steam.parse(raw)
    (_, code), link = await game_tag.resolve(('steam', value))
    if not link or link != steam.profile_url(code):
        raise ValueError(steam.UNRESOLVED)
    return code


class Profile(SafeModal, title='核對 Steam 個人檔案'):
    value = discord.ui.TextInput(label='個人檔案網址、SteamID64 或好友代碼',
                                 placeholder='只會私人預覽，確認後才會儲存。請勿填登入資料。', max_length=150)

    def __init__(self, search):
        super().__init__(timeout=300)
        self.search = search

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await self.search.check(i)
            version = await run_stats(game_ids.steam_version, i.guild_id, i.user.id)
            try:
                raw = self.value.value.strip()
                code = await lookup(raw)
            except ValueError:
                return await self.search.offer(i, '未能核對，未儲存。請貼上 Steam 個人檔案的完整網址，或稍後再試。')
            await self.search.check(i)
            if self.search.resume and version[0]:
                return await show(i, EXPIRED)
            note = ('已有主帳號。取代後，原有的互加同意會撤銷。' if version[0] else '確認後才會存入私人會員卡。')
            await show(i, f'這是你的 Steam 個人檔案嗎？\n好友代碼：`{code}`\n'
                          f'[查看 Steam 個人檔案](<{steam.profile_url(code)}>)\n'
                          + note + '不會公開或自動同意互加。', Confirm(self.search, raw, code, version))
        except ERRORS:
            await show(i, EXPIRED)


class Confirm(SafeView):
    def __init__(self, search, raw, code, version):
        super().__init__(timeout=300)
        self.search, self.raw, self.code, self.version = search, raw, code, version
        if version[0]:
            self.save.label = '取代主帳號'
        else:
            self.remove_item(self.add)

    @discord.ui.button(label='確認儲存', style=discord.ButtonStyle.primary)
    async def save(self, i, button):
        await self.finish(i, 'replace' if self.version[0] else 'save')

    @discord.ui.button(label='新增帳號')
    async def add(self, i, button):
        await self.finish(i, 'add')

    @discord.ui.button(label='重新選擇')
    async def again(self, i, button):
        await i.response.defer()
        try:
            await self.search.offer(i)
        except ERRORS:
            await show(i, EXPIRED)

    async def finish(self, i, choice):
        # Only ever edit this ephemeral preview, never the public reply.
        await i.response.defer()
        try:
            await self.search.check(i)
            try:
                if await lookup(self.raw) != self.code:
                    raise ValueError()
            except ValueError:
                return await self.search.offer(i, '個人檔案已變更或未能核對，未儲存。請重新選擇。')
            await self.search.check(i)
            result = await run_stats(game_ids.confirm_steam, i.guild_id, i.user.id, self.code,
                                     self.version, choice, receipt=self.search.receipt)
            if result == 'saved' and self.search.resume:
                return await self.search.resume(i)
            await show(i, {
                'saved': 'Steam 好友代碼已存入私人會員卡。',
                'added': '已新增 Steam 帳號，原主帳號不變。',
                'same': '這個 Steam 帳號已登記，沒有重複新增。',
                'full': '額外帳號已滿，請到會員卡管理帳號。',
            }.get(result, EXPIRED))
        except ERRORS:
            await show(i, EXPIRED)
