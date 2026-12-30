"""Opt-in, silent, scope-bound launchers for existing private tools."""
from __future__ import annotations

import asyncio
import re
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

import config
from core.private_source import SourceUnavailable
from core.storage_paths import DATA_DIR
from features.central_layout import GAME_CHATS
from features.plan_browse_ui import words
from features.share_access import DENIED, NONE, destination, viewer
from features.share_cards import Buttons, Card, EXPIRED, Preview, Receipts, STREAMS, TITLES, Withdrawal
from features.share_games import game_actions, open_game
from features.share_streams import open_stream

FAILURES = (SourceUnavailable, discord.DiscordException, sqlite3.Error, OSError, RuntimeError,
            ValueError, KeyError, AttributeError, TypeError)
GAME_ACTIONS = {key: name for game in TITLES for key, name in game_actions(game)}
GAME_ACTIONS.update(find="找隊友／雙人搭檔", id="登記遊戲 ID", live="即時看板")
CHOICES = [("tools", "遊戲工具卡"), ("streams", "直播名單"), *GAME_ACTIONS.items(),
           *(("stream_" + key, "直播 · " + label) for key, label in STREAMS)]


async def private(i, text, **kwargs):
    await i.response.send_message(text, ephemeral=True, allowed_mentions=NONE, **kwargs)


def own_message(i, message):
    return (message is not None and message.channel.id == i.channel_id
            and message.author.id == i.client.user.id and message.webhook_id is None
            and not message.flags.ephemeral)


class Share(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.receipts = Receipts(DATA_DIR / "share_cards.sqlite3")
        self.writes = asyncio.Lock()
        actions = {**GAME_ACTIONS, **dict(STREAMS)}
        self.router = Buttons(actions.items(), dispatch=self.open)

    async def cog_load(self):
        self.bot.add_view(self.router)

    def cog_unload(self):
        self.router.stop()

    @app_commands.command(name="分享", description="私人預覽後靜音分享到目前頻道，或收起自己分享的卡")
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.rename(kind="功能", game="遊戲", withdraw="收起")
    @app_commands.describe(kind="分享一項功能或整張工具卡", game="遊戲區會自動選擇本區遊戲",
                           withdraw="貼上本頻道原分享訊息連結以收起，毋須再選功能或遊戲")
    @app_commands.choices(kind=[app_commands.Choice(name=label, value=key) for key, label in CHOICES],
                          game=[app_commands.Choice(name=title, value=slug) for slug, title in TITLES.items()])
    async def share(self, i: discord.Interaction, kind: str | None = None,
                    game: str | None = None, withdraw: str | None = None):
        if not viewer(i, None, publish=True):
            return await private(i, DENIED)
        if withdraw is not None:
            match = re.fullmatch(rf"https://discord\.com/channels/{i.guild_id}/{i.channel_id}/([0-9]{{1,19}})",
                                 withdraw.strip())
            if kind or game or not match or not 0 < int(match[1]) < 2**63:
                return await private(i, "請只填「收起」，貼上本頻道原分享訊息連結。")
            return await self.withdraw(i, int(match[1]))
        kind = kind or "tools"
        if kind == "streams" or kind.startswith("stream_"):
            if game:
                return await private(i, "直播名單不需要選擇遊戲，請移除遊戲選項。")
            return await self.preview(i, None, kind.removeprefix("stream_"))
        if game is None:
            if i.channel_id in GAME_CHATS:
                game = GAME_CHATS[i.channel_id][1]
            elif kind == "clubs":
                game = "fc"
            else:
                return await self.choose(i, kind)
        await self.preview(i, game, kind)

    async def choose(self, i, kind):
        options = [discord.SelectOption(label=title, value=slug) for slug, title in TITLES.items()
                   if Card(slug, kind).actions() and viewer(i, slug, publish=True)]
        if not options:
            return await private(i, DENIED)
        select = discord.ui.Select(placeholder=words(i, "選擇遊戲", "揀遊戲"), options=options)
        view = discord.ui.View(timeout=180)
        owner, channel = i.user.id, i.channel_id

        async def picked(event):
            if (event.user.id != owner or event.channel_id != channel or not event.message.flags.ephemeral
                    or event.client.get_cog("Share") is not self):
                return await private(event, DENIED)
            await self.preview(event, select.values[0], kind)

        select.callback = picked
        view.add_item(select)
        await private(i, words(i, "你想分享哪款遊戲的功能？", "你想分享邊隻遊戲嘅功能？"), view=view)

    async def preview(self, i, game, kind):
        card = Card(game, kind)
        if not viewer(i, game, publish=True):
            return await private(i, DENIED)
        if not card.actions():
            return await private(i, "這款遊戲尚未支援所選功能，請選擇遊戲工具卡。")
        notice = words(i, "只會靜音發出下方入口，不會公開私人資料。",
                       "只會靜音發出下方入口，唔會公開私人資料。")
        await private(i, f"**私人預覽** · 分享到 <#{i.channel_id}>\n{notice}",
                      embed=card.embed(), view=Preview(i, self, card))

    async def publish(self, i, card, nonce):
        text, view = DENIED, None
        async with self.writes:
            try:
                self.receipts.prepare()
                channel = await destination(i, card.game)
                if i.client.get_cog("Share") is not self or not card.actions():
                    raise SourceUnavailable()
                text = "未能確認分享結果，請先檢查頻道，請勿重發。"
                message = await channel.send(embed=card.embed(), view=Buttons(card.actions()),
                                             silent=True, allowed_mentions=NONE, nonce=nonce)
                if not own_message(i, message):
                    raise SourceUnavailable()
                try:
                    self.receipts.save(message.id, channel.id, i.user.id, card)
                except (sqlite3.Error, OSError):
                    text = "未能儲存分享紀錄，入口未啟用，請檢查原訊息。"
                    await message.edit(content="分享已失效。", embed=None, view=None, allowed_mentions=NONE)
                else:
                    text = (f"已靜音分享至 <#{channel.id}>。亦可在 /分享 的「收起」欄貼上原訊息連結。"
                            "\n收起只會停用入口，已查看或複製的內容無法收回。")
                    view = Withdrawal(i.user.id, channel.id, message.id)
            except FAILURES:
                pass  # Never retry sends or echo private errors.
        await i.edit_original_response(content=text, embed=None, view=view, allowed_mentions=NONE)

    async def withdraw(self, i, mid):
        await i.response.defer(ephemeral=True, thinking=True)
        text = "只限仍有發布權限的原分享者在原頻道收起有效分享。"
        async with self.writes:
            try:
                card = self.receipts.find(mid, i.channel_id, owner=i.user.id)
                if card:
                    channel = await destination(i, None)
                    message = await channel.fetch_message(mid)
                    if (message.id == mid and own_message(i, message) and viewer(i, None, publish=True)
                            and i.client.get_cog("Share") is self
                            and self.receipts.close(mid, channel.id, i.user.id)):
                        text = "已停用入口，但未確認訊息已收起。請檢查原卡。"
                        await message.edit(content="分享已收起。", embed=None, view=None, allowed_mentions=NONE)
                        text = "已收起分享。"
                        self.receipts.close(mid, channel.id, i.user.id, edited=True)
            except FAILURES:
                pass
        await i.edit_original_response(content=text, allowed_mentions=NONE)

    async def open(self, i, *, action):
        if (i.client.get_cog("Share") is not self or not viewer(i, None)
                or not own_message(i, i.message)):
            return await private(i, DENIED)
        try:
            card = self.receipts.find(i.message.id, i.channel_id)
        except (sqlite3.Error, OSError):
            card = None
        if not card or action not in dict(card.actions()):
            return await private(i, EXPIRED)
        if not viewer(i, card.game):
            return await private(i, DENIED)
        if card.game:
            await open_game(i, card.game, action)
        else:
            await open_stream(i, action)


async def setup(bot):
    await bot.add_cog(Share(bot))
