"""Silent, read-only round cards pinned to the original betting channel.

Receipts contain IDs and revision/state only. An uncertain create is never
replayed, including after restart. Known message IDs can be updated to the latest
committed revision on the next callback; a failed edit never creates a new card.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import sqlite3
from weakref import WeakValueDictionary

import discord

import config
from core.card_navigation import MainMenuView
from core.sqlite_storage import connect_sqlite
from features.club_table import deliver, dice_file, table_file

log = logging.getLogger(__name__)
_locks = WeakValueDictionary()
TIMEOUT = 8


def origin_channel(inter) -> int:
    """No name matching, threads, or other guilds; missing context is private."""
    channel = getattr(inter, "channel", None)
    target = getattr(config, "DAILY_CHECKIN_CHANNEL_ID", 0)
    if (type(target) is int and target > 0 and inter.guild_id == config.GUILD_ID
            and isinstance(channel, discord.TextChannel) and channel.id == target
            and channel.guild.id == inter.guild_id
            and channel.permissions_for(inter.user).view_channel):
        return target
    return 0


def notice(origin: int) -> str:
    return ("\n本頻道開局會有一張靜音公開旁觀卡，顯示玩家、注碼、牌面／骰子及結果；"
            "不顯示完整餘額或未揭開的暗牌，操作按鈕仍只有你可用。") if origin else ""


class SpectatorStore:
    def __init__(self, path):
        self.path = Path(path)

    @staticmethod
    def schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS club_game_spectators (
            guild INTEGER NOT NULL, user INTEGER NOT NULL, game TEXT NOT NULL,
            round_id INTEGER NOT NULL, origin INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'ready', message INTEGER,
            revision INTEGER NOT NULL DEFAULT -1,
            PRIMARY KEY(guild,user,game,round_id),
            CHECK(game IN ('dice','blackjack')),
            CHECK(state IN ('ready','sending','sent','updating')))
            """)

    @staticmethod
    def pin(db, guild, user, game, round_id, origin):
        if (guild != config.GUILD_ID or type(origin) is not int
                or origin != getattr(config, "DAILY_CHECKIN_CHANNEL_ID", 0)):
            origin = 0
        db.execute("""INSERT OR IGNORE INTO club_game_spectators
            (guild,user,game,round_id,origin) VALUES(?,?,?,?,?)""",
            (guild, user, game, round_id, origin))

    def get(self, guild, user, game, round_id):
        with connect_sqlite(self.path) as db:
            db.row_factory = sqlite3.Row
            return db.execute("""SELECT * FROM club_game_spectators
                WHERE guild=? AND user=? AND game=? AND round_id=?""",
                (guild, user, game, round_id)).fetchone()

    def claim(self, guild, user, game, round_id, revision):
        with connect_sqlite(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            db.row_factory = sqlite3.Row
            row = db.execute("""SELECT * FROM club_game_spectators
                WHERE guild=? AND user=? AND game=? AND round_id=?""",
                (guild, user, game, round_id)).fetchone()
            if (row is None or not row["origin"] or row["revision"] >= revision
                    or row["state"] not in ("ready", "sent", "updating")):
                return None
            if row["state"] == "updating" and row["message"] is None:
                return None
            # Commit before invoking transport. An interrupted write is uncertain.
            db.execute("""UPDATE club_game_spectators SET state=?
                WHERE guild=? AND user=? AND game=? AND round_id=?""",
                ("updating" if row["message"] else "sending", guild, user, game, round_id))
            return row

    def delivered(self, guild, user, game, round_id, message, revision):
        with connect_sqlite(self.path) as db:
            db.execute("""UPDATE club_game_spectators SET state='sent',message=?,revision=?
                WHERE guild=? AND user=? AND game=? AND round_id=?""",
                (message, revision, guild, user, game, round_id))


def player_name(member):
    raw = str(getattr(member, "display_name", "會員"))
    raw = " ".join(raw.split())[:80]
    return discord.utils.escape_markdown(raw.replace("@", "@\u200b"))


def dice_content(member, result):
    pick = {"big": "大", "small": "小", "triple": "圍骰"}[result.side]
    return (f"🎲 **俱樂部旁觀 · 猜大小／圍骰**\n玩家：{player_name(member)}｜注碼：{result.stake:,} 幣\n"
            f"選擇：{pick}｜{' + '.join(map(str, result.dice))} ＝ {sum(result.dice)}\n"
            f"{'猜中' if result.delta > 0 else '未猜中'}｜本局 {result.delta:+,} 幣")


def blackjack_content(member, hand):
    dealer = ' '.join(hand.dealer) + (' ＋ 暗牌' if hand.dealer_hidden else '')
    text = (f"🃏 **俱樂部旁觀 · 21 點**\n玩家：{player_name(member)}｜注碼：{hand.stake:,} 幣\n"
            f"玩家手牌：{' '.join(hand.player)}（{hand.player_total} 點）\n"
            f"莊家：{dealer}（{hand.dealer_total} 點{'可見' if hand.dealer_hidden else ''}）")
    if hand.status == 'open':
        return text + "\n進行中"
    outcome = {"win": "玩家勝出", "loss": "玩家落敗", "push": "和局"}[hand.status]
    return text + f"\n{outcome}｜本局 {hand.delta:+,} 幣"


async def _publish(inter, path, game, round_id, snapshot):
    key = (str(Path(path).resolve()), inter.guild_id, inter.user.id, game, round_id)
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        receipts = SpectatorStore(path)
        pinned = await asyncio.to_thread(receipts.get, inter.guild_id, inter.user.id, game, round_id)
        if (pinned is None or not pinned['origin'] or inter.guild_id != config.GUILD_ID
                or pinned['origin'] != getattr(config, 'DAILY_CHECKIN_CHANNEL_ID', 0)):
            return
        # Read the current committed revision after serialization, never a stale callback snapshot.
        revision, content, outcome = await snapshot()
        if pinned["state"] == "sending" or pinned["revision"] >= revision:
            return
        async with asyncio.timeout(TIMEOUT):
            channel = await inter.guild.fetch_channel(pinned['origin'])
            if (not isinstance(channel, discord.TextChannel) or channel.id != pinned['origin']
                    or channel.guild.id != inter.guild_id):
                return
            perms = channel.permissions_for(inter.guild.me)
            if not (perms.view_channel and perms.send_messages):
                return
            picture = await dice_file(perms, outcome.dice) if game == "dice" else await table_file(outcome, perms)
            row = await asyncio.to_thread(receipts.claim, inter.guild_id, inter.user.id, game, round_id, revision)
            if row is None:
                return
            if row['message']:
                message = channel.get_partial_message(row['message'])
                await deliver(message.edit, picture, edit=True, content=content,
                              allowed_mentions=discord.AllowedMentions.none(), view=MainMenuView.receipt())
            else:
                message = await deliver(channel.send, picture, content, edit=False, silent=True, nonce=round_id,
                                        allowed_mentions=discord.AllowedMentions.none(), view=MainMenuView.receipt())
            await asyncio.to_thread(receipts.delivered, inter.guild_id, inter.user.id, game, round_id,
                                    message.id, revision)


async def publish_dice(inter, store, round_id, result):
    async def snapshot():
        return 0, dice_content(inter.user, result), result
    try:
        await _publish(inter, store.path, 'dice', round_id, snapshot)
    except Exception:
        log.warning("Dice spectator delivery unconfirmed; private settlement retained", exc_info=True)


async def publish_blackjack(inter, store, round_id):
    async def snapshot():
        hand = await asyncio.to_thread(store.get, inter.guild_id, inter.user.id, round_id)
        return hand.revision, blackjack_content(inter.user, hand), hand
    try:
        await _publish(inter, store.path, 'blackjack', round_id, snapshot)
    except Exception:
        log.warning("Blackjack spectator delivery unconfirmed; private hand retained", exc_info=True)
