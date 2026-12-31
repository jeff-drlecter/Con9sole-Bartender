"""Public cards contain static text only. Identity and scope stay on the volume."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial

import discord

from core.sqlite_storage import connect_sqlite
from core.ui import SafeView
from features.central_layout import GAME_CHATS
from features.plan_browse_ui import words
from features.share_access import CHATS, NONE

STREAMS = (("members", "成員台"), ("partners", "合作友台"), ("live", "正在直播"),
           ("lookup", "查詢收錄"), ("promo", "自薦開台"))
TITLES = {slug: label for _, slug, label in GAME_CHATS.values()}
TITLES.update(fc="FC", tft="TFT")
EXPIRED = "這張分享已收起或暫時無法使用。請重新開啟主選單。"


@dataclass(frozen=True)
class Card:
    game: str | None
    kind: str

    def actions(self):
        if self.game is None:
            items = STREAMS
        elif self.game in CHATS:
            from features.share_games import game_actions
            items = game_actions(self.game)
        else:
            return ()
        if self.kind == ("tools" if self.game else "streams"):
            return items
        return tuple(item for item in items if item[0] == self.kind)

    def embed(self):
        if self.kind == "tools":
            title = f"{TITLES[self.game]} 玩家工具"
        elif self.kind == "streams":
            title = "直播名單"
        else:
            prefix = TITLES[self.game] if self.game else "直播"
            title = f"{prefix} · {self.actions()[0][1]}"
        embed = discord.Embed(title=title, colour=0x5865F2,
                              description="選擇下方功能，開啟只有你能看見的私人頁面。")
        if self.game == "fc" and self.kind in ("clubs", "tools"):
            embed.description = "**EA SPORTS FC・FC 27**\n" + embed.description
        embed.set_footer(text="點選時會核對權限，不會自動報名或發送通知。")
        return embed


class Receipts:
    """Only live cards and interrupted withdrawals need a receipt. No panel data."""
    def __init__(self, path):
        self.path = path

    def prepare(self):
        with connect_sqlite(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS shares(
                message INTEGER PRIMARY KEY, channel INTEGER NOT NULL, owner INTEGER NOT NULL,
                game TEXT, kind TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0)""")

    def save(self, mid, channel, owner, card):
        with connect_sqlite(self.path) as db:
            db.execute("INSERT INTO shares(message,channel,owner,game,kind) VALUES(?,?,?,?,?)",
                       (mid, channel, owner, card.game, card.kind))

    def find(self, mid, channel, *, owner=None):
        if not self.path.is_file():
            return None
        with connect_sqlite(self.path) as db:
            row = db.execute("SELECT game,kind,owner,closed FROM shares WHERE message=? AND channel=?",
                             (mid, channel)).fetchone()
        if row and (row[2] == owner if owner is not None else not row[3]):
            return Card(row[0], row[1])
        return None

    def close(self, mid, channel, owner, *, edited=False):
        # Disable dispatch before the Discord edit. An interrupted edit can be retried by its owner.
        query = "DELETE FROM shares" if edited else "UPDATE shares SET closed=1"
        with connect_sqlite(self.path) as db:
            return db.execute(query + " WHERE message=? AND channel=? AND owner=?",
                              (mid, channel, owner)).rowcount == 1


class Buttons(SafeView):
    def __init__(self, actions, *, dispatch=None, preview=False):
        super().__init__(timeout=180 if preview else None)
        for index, (action, label) in enumerate(actions):
            button = discord.ui.Button(label=label, row=index // 3, disabled=preview,
                                       custom_id=f"share:v1:{action}" if not preview else None,
                                       style=discord.ButtonStyle.primary if index == 0
                                       else discord.ButtonStyle.secondary)
            if dispatch:
                button.callback = partial(dispatch, action=action)
            self.add_item(button)
        if not dispatch and not preview:
            # Render only. The single persistent router handles this and all earlier messages.
            self.stop()


class Preview(Buttons):
    def __init__(self, i, cog, card):
        super().__init__(card.actions(), preview=True)
        self.owner, self.channel, self.nonce = i.user.id, i.channel_id, i.id
        self.cog, self.card = cog, card
        self.used = False
        for confirm, label in [(True, "確認靜音分享"), (False, "取消")]:
            button = discord.ui.Button(label=label, row=3,
                                       style=discord.ButtonStyle.success if confirm else discord.ButtonStyle.secondary)
            button.callback = partial(self.decide, confirm=confirm)
            self.add_item(button)

    async def decide(self, i, *, confirm):
        if (self.used or self.is_finished() or self.owner != i.user.id or self.channel != i.channel_id
                or not i.message.flags.ephemeral or i.client.get_cog("Share") is not self.cog):
            await i.response.send_message("請重新開啟自己的分享預覽。", ephemeral=True, allowed_mentions=NONE)
            return
        # Claim before the first await, including cancellation. Never replay an uncertain send.
        self.used = True
        self.stop()
        if not confirm:
            await i.response.edit_message(content=words(i, "已取消，未發出分享。", "已取消，冇發出分享。"), embed=None, view=None)
            return
        await i.response.defer()
        await self.cog.publish(i, self.card, self.nonce)


class Withdrawal(SafeView):
    def __init__(self, owner, channel, mid):
        super().__init__(timeout=600)
        self.owner, self.channel, self.mid = owner, channel, mid

    @discord.ui.button(label="收起分享", style=discord.ButtonStyle.danger)
    async def withdraw(self, i, button):
        cog = i.client.get_cog("Share")
        if (not cog or i.user.id != self.owner or i.channel_id != self.channel
                or not i.message.flags.ephemeral):
            await i.response.send_message(EXPIRED, ephemeral=True, allowed_mentions=NONE)
            return
        await cog.withdraw(i, self.mid)
