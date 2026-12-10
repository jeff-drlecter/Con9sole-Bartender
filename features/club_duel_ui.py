"""Private, mutually accepted club-coin duels; optional public invites and silent results."""
from __future__ import annotations

from copy import copy

import asyncio
import logging
import time

import discord

from features.club_table import deliver, dice_file

import config
from core.card_navigation import MAIN_MENU_ID, MainMenuButton, MainMenuView, open_card_menu
from core.private_source import SourceUnavailable, fresh_channel
from core.permissions import is_verified_member
from core.ui import SafeModal, SafeView
from features.daily_checkin import MAX_COIN_VALUE, CoinBalanceOverflow, InsufficientCoins
from features.language_preferences import language

log = logging.getLogger(__name__)
NO_PINGS = discord.AllowedMentions.none()
INBOX = "俱樂部娛樂 → 鬥大點數 → 收到的邀請"
DENIED = "無法查看或操作這場邀請。雙方須為已驗證會員，並仍可在原開局頻道使用指令。"


def create_store(wallet):
    from features.club_duels import DuelStore
    return DuelStore(wallet)


def name(member):
    value = discord.utils.escape_markdown(str(member.display_name)).replace("@", "＠")
    return " ".join(value.split())[:80]


def basic(inter, owner=None):
    return (inter.guild_id == config.GUILD_ID and inter.guild is not None
            and inter.guild.id == config.GUILD_ID and (owner is None or inter.user.id == owner)
            and inter.permissions.view_channel and inter.permissions.use_application_commands)


async def private(inter, owner=None):
    await inter.response.defer(ephemeral=True, thinking=True)
    if not basic(inter, owner):
        await inter.edit_original_response(content=DENIED, allowed_mentions=NO_PINGS)
        return False
    return True


async def authorised(inter, players, origin):
    """Fetch both members and original channel each time, never trust stale UI roles."""
    if not basic(inter) or inter.user.id not in players or not origin:
        return None
    try:
        channel, parent = await fresh_channel(inter.guild, origin)
        members = []
        for player in players:
            member = copy(await inter.guild.fetch_member(player))
            if (member.id != player or member.guild.id != config.GUILD_ID or member.bot or member.pending):
                return None
            member.guild = channel.guild
            if not is_verified_member(member):
                return None
            if parent is not None:
                parent_perms = parent.permissions_for(member)
                if not (parent_perms.view_channel and parent_perms.use_application_commands):
                    return None
            perms = channel.permissions_for(member)
            if not (perms.view_channel and perms.use_application_commands):
                return None
            if isinstance(channel, discord.Thread) and channel.is_private():
                # Parent permission overwrites do not prove private-thread access.
                membership = await channel.fetch_member(player)
                if membership.id != player:
                    return None
            members.append(member)
        return channel, members
    except (discord.HTTPException, discord.InvalidData, SourceUnavailable, OSError, AttributeError):
        return None


async def reject(inter):
    await inter.edit_original_response(content=DENIED, view=None, allowed_mentions=NO_PINGS)


def public_origin(channel):
    return (isinstance(channel, discord.TextChannel) and channel.guild.id == config.GUILD_ID
            and channel.id == config.DAILY_CHECKIN_CHANNEL_ID)


def publicity(origin):
    if origin == config.DAILY_CHECKIN_CHANNEL_ID:
        return "\n本頻道會公開邀請並提及受邀玩家。結果會靜音公開，顯示雙方名稱、注碼及骰子。"
    return "\n本局私人進行，只放入對方遊戲入口的邀請收件匣，不會發送私訊。"


def result_text(duel, members):
    left, right = map(name, members)
    if duel.status == "pending":
        return (f"🎲 **鬥大點數｜等候對方確認**\n{left} 邀請 {right}\n每人 {duel.stake:,} 俱樂部幣。"
                f"尚未扣幣；邀請於 <t:{int(duel.expires_at)}:R> 到期。\n對方可到「{INBOX}」接受或拒絕。" + publicity(duel.origin))
    if duel.status == "settled":
        rolls = f"{left}：{duel.challenger_roll} 點｜{right}：{duel.opponent_roll} 點"
        if duel.challenger_roll == duel.opponent_roll:
            outcome = "和局，雙方俱樂部幣不變。"
        else:
            winner = left if duel.challenger_roll > duel.opponent_roll else right
            loser = right if duel.challenger_roll > duel.opponent_roll else left
            outcome = f"{winner} 贏得 {duel.stake:,} 幣；{loser} 扣除 {duel.stake:,} 幣。"
        return f"🎲 **鬥大點數｜結果**\n{outcome}\n{rolls}\n每人注碼：{duel.stake:,} 俱樂部幣"
    return "邀請已拒絕，沒有扣幣。" if duel.status == "declined" else "邀請已到期，沒有扣幣。"


async def duel_picture(duel, permissions):
    if duel.status != "settled":
        return None
    return await dice_file(permissions, (duel.challenger_roll, duel.opponent_roll))


async def publish(inter, store, duel, *, invitation=False):
    """Optional delivery never controls settlement; uncertain sends are not retried."""
    if duel.origin != config.DAILY_CHECKIN_CHANNEL_ID:
        return
    try:
        verified = await authorised(inter, (duel.challenger, duel.opponent), duel.origin)
        if not verified:
            return
        channel, members = verified
        if not public_origin(channel):
            return
        perms = channel.permissions_for(inter.guild.me)
        if not (perms.view_channel and perms.send_messages):
            return
        claim = store.claim_invite_once if invitation else store.claim_once
        if not await asyncio.to_thread(claim, duel.guild, duel.round_id):
            return
        view = Reply(store, duel.opponent, duel.round_id) if invitation else MainMenuView.receipt()
        content = result_text(duel, members)
        mentions = NO_PINGS
        if invitation:
            mentions = discord.AllowedMentions(everyone=False, roles=False, users=[members[1]], replied_user=False)
            content += f"\n<@{duel.opponent}>，有人邀請你鬥大點數！按鈕失效時請使用私人邀請收件匣。"
        picture = await duel_picture(duel, perms)
        await asyncio.wait_for(deliver(channel.send, picture, content, edit=False, view=view, silent=not invitation, allowed_mentions=mentions,
                                             nonce=f"{duel.round_id}{'i' if invitation else 'r'}"), timeout=8)
    except Exception:
        log.warning("Duel public delivery unconfirmed; private record retained", exc_info=True)


class Navigation(SafeView):
    def __init__(self, store, owner, *, timeout=180):
        super().__init__(timeout=timeout)
        self.store, self.owner = store, owner

    @discord.ui.button(label="返回遊戲入口", row=3)
    async def entry(self, inter, button):
        if await private(inter, self.owner):
            await show_entry(inter, self.store)

    @discord.ui.button(label="返回主選單", emoji="🍸", row=3, custom_id=MAIN_MENU_ID)
    async def home(self, inter, button):
        if not basic(inter, self.owner):
            await inter.response.send_message(DENIED, ephemeral=True, allowed_mentions=NO_PINGS)
            return
        await open_card_menu(inter)


class OpponentSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(placeholder="選擇一位已驗證的真人會員", min_values=1, max_values=1, row=0)

    async def callback(self, inter):
        view = self.view
        if not basic(inter, view.owner):
            await inter.response.send_message(DENIED, ephemeral=True, allowed_mentions=NO_PINGS)
            return
        opponent = self.values[0]
        if opponent.id == view.owner or opponent.bot:
            await inter.response.send_message("請選擇另一位真人會員。", ephemeral=True)
            return
        await inter.response.send_modal(Stake(view.store, view.owner, opponent.id, inter.id, view.origin))


class Entry(Navigation):
    def __init__(self, store, owner, origin):
        super().__init__(store, owner)
        self.origin = origin
        self.add_item(OpponentSelect())

    @discord.ui.button(label="收到的邀請", row=1, style=discord.ButtonStyle.primary)
    async def inbox(self, inter, button):
        await self.list_rounds(inter, recent=False)

    @discord.ui.button(label="最近對局", row=1)
    async def recent(self, inter, button):
        await self.list_rounds(inter, recent=True)

    async def list_rounds(self, inter, *, recent):
        if not await private(inter, self.owner):
            return
        if not await authorised(inter, (self.owner,), inter.channel_id):
            await reject(inter)
            return
        rows = await asyncio.to_thread(self.store.recent if recent else self.store.incoming,
                                       inter.guild_id, self.owner, time.time())
        choices = []
        for duel in rows:
            if self.owner not in (duel.challenger, duel.opponent):
                continue
            verified = await authorised(inter, (duel.challenger, duel.opponent), duel.origin)
            if verified:
                choices.append((duel, verified[1]))
        title = "最近對局" if recent else "收到的邀請"
        view = Navigation(self.store, self.owner)
        if choices:
            view.add_item(RoundSelect(self.store, self.owner, choices[:25]))
        await inter.edit_original_response(content=f"**{title}**\n" + ("選擇一局查看。" if choices else "目前沒有可查看的對局。"),
                                           view=view, allowed_mentions=NO_PINGS)


class Stake(SafeModal, title="鬥大點數 · 邀請對手"):
    amount = discord.ui.TextInput(label="每人同額注碼（俱樂部幣）", placeholder="例如 5", max_length=19)

    def __init__(self, store, owner, opponent, round_id, origin):
        super().__init__(timeout=120)
        self.store, self.owner, self.opponent = store, owner, opponent
        self.round_id, self.origin = round_id, origin

    async def on_submit(self, inter):
        if not await private(inter, self.owner):
            return
        raw = self.amount.value.strip()
        if not (raw.isascii() and raw.isdecimal() and 0 < len(raw) <= 19 and 0 < int(raw) <= MAX_COIN_VALUE):
            await inter.edit_original_response(content="請輸入至少 1 幣、未超出帳本上限的正整數。")
            return
        verified = await authorised(inter, (self.owner, self.opponent), self.origin)
        if self.owner == self.opponent or not verified:
            await reject(inter)
            return
        try:
            duel = await asyncio.to_thread(self.store.invite, inter.guild_id, self.owner, self.opponent,
                                           self.round_id, int(raw), self.origin, time.time())
        except (ValueError, InsufficientCoins, CoinBalanceOverflow):
            await inter.edit_original_response(content="未能建立邀請，沒有扣幣。請核對可用俱樂部幣、未完成邀請，或稍後再試。")
            return
        try:
            await inter.edit_original_response(content=result_text(duel, verified[1]),
                                               view=Waiting(self.store, self.owner, duel.round_id), allowed_mentions=NO_PINGS)
        finally:
            if duel.status == "pending":
                await publish(inter, self.store, duel, invitation=True)


class RoundSelect(discord.ui.Select):
    def __init__(self, store, owner, choices):
        self.store, self.owner = store, owner
        options = []
        for duel, members in choices:
            opponent = members[1] if duel.challenger == owner else members[0]
            status = {"pending": "等候確認", "settled": "已結算", "declined": "已拒絕", "expired": "已到期"}[duel.status]
            options.append(discord.SelectOption(label=f"{name(opponent)} · {duel.stake:,} 幣 · {status}"[:100], value=str(duel.round_id)))
        super().__init__(placeholder="選擇對局", options=options, row=0)

    async def callback(self, inter):
        if await private(inter, self.owner):
            await show_round(inter, self.store, int(self.values[0]))


class Waiting(Navigation):
    def __init__(self, store, owner, round_id):
        super().__init__(store, owner)
        self.round_id = round_id

    @discord.ui.button(label="查看最新結果", row=0)
    async def refresh(self, inter, button):
        if await private(inter, self.owner):
            await show_round(inter, self.store, self.round_id)


class Finished(Navigation):
    @discord.ui.button(label="再玩一局", row=0, style=discord.ButtonStyle.primary)
    async def again(self, inter, button):
        if await private(inter, self.owner):
            await show_entry(inter, self.store)


class Reply(SafeView):
    def __init__(self, store, owner, round_id):
        super().__init__(timeout=120)
        self.store, self.owner, self.round_id = store, owner, round_id
        self.add_item(MainMenuButton(row=1))

    @discord.ui.button(label="接受邀請", style=discord.ButtonStyle.success)
    async def accept(self, inter, button):
        await self.answer(inter, True)

    @discord.ui.button(label="拒絕邀請", style=discord.ButtonStyle.secondary)
    async def decline(self, inter, button):
        await self.answer(inter, False)

    async def answer(self, inter, accept):
        if not await private(inter, self.owner):
            return
        duel = await asyncio.to_thread(self.store.get, inter.guild_id, self.round_id)
        if not duel or duel.guild != inter.guild_id or duel.opponent != inter.user.id:
            await reject(inter)
            return
        verified = await authorised(inter, (duel.challenger, duel.opponent), duel.origin)
        if not verified:
            await reject(inter)
            return
        try:
            duel = await asyncio.to_thread(self.store.respond, inter.guild_id, inter.user.id, self.round_id, accept, time.time())
        except (ValueError, InsufficientCoins, CoinBalanceOverflow):
            await inter.edit_original_response(content="本次未能結算，沒有新增扣幣。請核對雙方可用俱樂部幣或稍後再試。")
            return
        try:
            picture = await duel_picture(duel, getattr(inter, "app_permissions", None))
            await deliver(inter.edit_original_response, picture, edit=True, content=result_text(duel, verified[1]),
                                               view=Finished(self.store, inter.user.id), allowed_mentions=NO_PINGS)
        finally:
            if duel.status == "settled":
                await publish(inter, self.store, duel)


async def show_round(inter, store, round_id):
    duel = await asyncio.to_thread(store.get, inter.guild_id, round_id)
    if not duel or duel.guild != inter.guild_id or inter.user.id not in (duel.challenger, duel.opponent):
        await reject(inter)
        return
    verified = await authorised(inter, (duel.challenger, duel.opponent), duel.origin)
    if not verified:
        await reject(inter)
        return
    # get is read-only. Never expose accept controls for an already expired row.
    pending = duel.status == "pending" and duel.expires_at > time.time()
    if pending:
        view = Reply(store, inter.user.id, round_id) if inter.user.id == duel.opponent else Waiting(store, inter.user.id, round_id)
        content = result_text(duel, verified[1])
    else:
        view = Finished(store, inter.user.id)
        content = "邀請已到期，沒有扣幣。" if duel.status == "pending" else result_text(duel, verified[1])
    picture = await duel_picture(duel, getattr(inter, "app_permissions", None))
    await deliver(inter.edit_original_response, picture, edit=True, content=content, view=view, allowed_mentions=NO_PINGS)
    if duel.status == "settled":
        await publish(inter, store, duel)


async def show_entry(inter, store):
    verified = await authorised(inter, (inter.user.id,), inter.channel_id)
    if not verified:
        await reject(inter)
        return
    hk = language(verified[1][0]) == "hk"
    instruction = "揀一位對手，再填每人同額注碼。" if hk else "選擇一位對手，再填寫每人同額注碼。"
    text = ("🎲 **鬥大點數**\n雙方各擲一顆六面骰，點數較大者淨贏對方注碼；同點數不扣幣。\n"
            + instruction + " 對方須在 120 秒內接受，接受時才同時結算；發出邀請不扣幣。\n"
            f"對方可到「{INBOX}」應邀。你可在「最近對局」查看結果。" + publicity(verified[0].id))
    await inter.edit_original_response(content=text, view=Entry(store, inter.user.id, verified[0].id), allowed_mentions=NO_PINGS)


async def open_duels(inter: discord.Interaction, wallet):
    if await private(inter):
        store = await asyncio.to_thread(create_store, wallet)
        await show_entry(inter, store)
