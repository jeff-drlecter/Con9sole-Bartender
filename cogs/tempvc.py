from __future__ import annotations
from features.wording import text as wording_text, view_copy as wording_view, modal_copy as wording_modal

import asyncio
import logging
import re
import sqlite3
import time
from uuid import uuid4
from typing import Dict, Optional, Union

import discord
from discord import app_commands
from discord.ext import commands

import config
import utils
from core.action_guard import claim_action, shared_async_lock
from core.permissions import is_admin_or_helper, is_server_admin, is_moderator
from core.safe_send import send_or_followup
from core.ui import SafeModal, SafeView
from features import central_voice, lounge_voice, tempvc_storage, music_overlay, room_music
from features.central_layout import Game, layout_for
from features.menu_stats import record_usage
from features.tempvc_settings import (
    community_room_name,
    format_seconds,
    get_auto_vc_user_limit,
    get_hub_channel_name,
    get_name_prefixes,
    get_sweep_interval_seconds,
    get_temp_channel_base_name,
    get_timeout_seconds,
    get_vc_limit_channel_cooldown_seconds,
    get_vc_limit_max,
    get_vc_limit_min,
    get_vc_limit_user_cooldown_seconds,
    next_temp_channel_name,
    temp_channel_number,
    normalize_limit,
    parse_manual_limit,
)
from utils import (
    bootstrap_track_temp_vcs,
    cancel_all_delete_tasks,
    cancel_delete_task,
    clear_delete_task,
    emb,
    has_delete_task,
    is_temp_vc_id,
    send_log,
    set_delete_task,
    track_temp_vc,
    untrack_temp_vc,
    voice_arrow,
)

log = logging.getLogger("con9sole-bartender.tempvc")

VC_LIMIT_USER_COOLDOWNS: dict[int, float] = {}
VC_LIMIT_CHANNEL_COOLDOWNS: dict[int, float] = {}

TEMP_VC_LIMIT_CHOICES: tuple[int, ...] = (2, 5, 8, 11, 12, 16, 24, 32)
MAX_ADMIN_SELECT_OPTIONS = 25
MODE_NAME_DEBOUNCE_SECONDS = 1
ROOM_MENU_DELAY_SECONDS = 5
JOCKIE_MUSIC_ID = music_overlay.JOCKIE


async def mention_or_id(
    guild: discord.Guild,
    user_or_id: Union[int, discord.abc.User, discord.Member, None],
) -> str:
    if user_or_id is None:
        return "（未知成員）"

    if isinstance(user_or_id, discord.Member):
        return user_or_id.mention

    if isinstance(user_or_id, discord.User):
        uid = user_or_id.id
    elif isinstance(user_or_id, int):
        uid = user_or_id
    else:
        return f"User ID: {getattr(user_or_id, 'id', '未知')}"

    member = guild.get_member(uid)
    if member is None:
        try:
            member = await guild.fetch_member(uid)
        except (discord.NotFound, discord.HTTPException):
            member = None

    return member.mention if member else f"User ID: {uid}"


def _interaction_response_done(interaction: discord.Interaction) -> bool:
    try:
        return interaction.response.is_done()
    except Exception:
        return False


async def _send_interaction_message(
    interaction: discord.Interaction,
    content: str,
    *,
    ephemeral: bool = True,
    view: discord.ui.View | None = None,
) -> None:
    await send_or_followup(
        interaction, content=content, ephemeral=ephemeral, view=view,
    )


def user_can_run_tempvc(inter: discord.Interaction) -> bool:
    if not inter.guild or inter.guild_id != config.GUILD_ID:
        return False
    member = inter.guild.get_member(inter.user.id) if inter.user else None
    if not isinstance(member, discord.Member):
        return False
    if member.bot is True or member.pending is True or member.is_timed_out() is True:
        return False
    source = inter.channel.parent if isinstance(inter.channel, discord.Thread) else inter.channel
    if lounge := lounge_voice.for_channel(source):
        return (source.category_id == lounge.category or lounge.chat_matches(source)) and lounge.allows(source, member)
    if central_voice.requires_binding(inter.channel):
        return central_voice.entry_game(inter.channel, member) is not None
    perms = member.guild_permissions
    if perms.administrator or perms.manage_channels:
        return True
    category = _category_from_ctx_channel(inter.channel)
    if category is None:
        return False
    if source is None or not source.permissions_for(member).view_channel:
        return False
    inherited = category.permissions_for(member)
    if not (inherited.view_channel and inherited.connect and inherited.speak):
        return False
    for hub in category.voice_channels:
        if _is_hub_channel(hub):
            effective = hub.permissions_for(member)
            if effective.view_channel and effective.connect and effective.speak:
                return True
    return False


def user_can_admin_teardown(member: discord.Member | discord.User) -> bool:
    if not isinstance(member, discord.Member):
        return False

    perms = member.guild_permissions
    return bool(is_server_admin(member) or perms.manage_channels or is_moderator(member))


def user_can_change_vc_limit(member: discord.Member) -> bool:
    perms = member.guild_permissions
    if perms.administrator or perms.manage_channels:
        return True

    if is_admin_or_helper(member):
        return True

    allowed_role_ids = set(getattr(config, "VC_LIMIT_LEVEL_ROLE_IDS", set()))
    if not allowed_role_ids:
        return False

    return any(role.id in allowed_role_ids for role in member.roles)


def user_bypasses_vc_limit_cooldown(member: discord.Member) -> bool:
    perms = member.guild_permissions
    return bool(is_server_admin(member) or perms.manage_channels or is_moderator(member))


def _category_from_ctx_channel(
    ch: Optional[discord.abc.GuildChannel],
) -> Optional[discord.CategoryChannel]:
    if ch is None:
        return None

    if isinstance(ch, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.ForumChannel)):
        return ch.category

    if isinstance(ch, discord.Thread):
        parent = ch.parent
        if isinstance(parent, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel, discord.StageChannel)):
            return parent.category

    return None


def _is_hub_channel(channel: Optional[discord.abc.GuildChannel]) -> bool:
    if not isinstance(channel, discord.VoiceChannel):
        return False
    if lounge := lounge_voice.for_channel(channel):
        pair = lounge.endpoints(channel.guild)
        return bool(pair and channel.id == lounge.hub and channel.category_id == pair[1].category_id)
    if central_voice.requires_binding(channel):
        return central_voice.hub_game(channel) is not None
    return channel.name.strip() == get_hub_channel_name()


def _requested_game(interaction, member=None) -> Game | None:
    source = interaction.channel.parent if isinstance(interaction.channel, discord.Thread) else interaction.channel
    if lounge := lounge_voice.for_channel(source):
        member = member or interaction.guild.get_member(interaction.user.id)
        if ((source.category_id != lounge.category and not lounge.chat_matches(source))
                or not lounge.allows(source, member)):
            raise ValueError("暫時無法核對閒聊語音權限。")
        return None
    if not central_voice.requires_binding(interaction.channel):
        return None
    member = member or interaction.guild.get_member(interaction.user.id)
    game = central_voice.entry_game(interaction.channel, member)
    if game is None:
        raise ValueError("請先選擇遊戲身份，並在對應的遊戲區開房。")
    return game


def _check_request(interaction, game: Game | None, room) -> None:
    """Repeat after waiting for the guild lock, ownership lookup or channel creation."""
    if _requested_game(interaction) != game:
        raise ValueError("遊戲區設定已變更，請重新開房。")
    source = interaction.channel.parent if isinstance(interaction.channel, discord.Thread) else interaction.channel
    lounge = lounge_voice.for_channel(source)
    if room is None:
        if (game or lounge) and tempvc_storage.owned_ids(interaction.guild_id, interaction.user.id):
            raise ValueError("暫時無法核對原本的小隊房。")
        return
    if lounge:
        if (not lounge.room_matches(room) or tempvc_storage.creator_id(room.id) != interaction.user.id
                or not central_voice.can_join(room, interaction.guild.get_member(interaction.user.id))):
            raise ValueError("無法核對你原本的閒聊語音房。")
        return
    if game is None:
        if not central_voice.requires_binding(room):
            return
    elif (central_voice.room_game(room) == game and tempvc_storage.creator_id(room.id) == interaction.user.id
          and central_voice.can_join(room, interaction.guild.get_member(interaction.user.id))):
        return
    raise ValueError("無法確認你的小隊房屬於本遊戲或仍可加入，請先檢查原本的房間。")


def _creation_options(guild, category, game: Game | None, name=None):
    kwargs: Dict[str, object] = {"bitrate": guild.bitrate_limit}
    chat_id = game.chat_id if game else None
    base = get_temp_channel_base_name()
    if game:
        category, kwargs["overwrites"] = room_music.game_creation_target(guild, game)
        base = f"{game.label} •"
    elif (lounge := lounge_voice.binding(guild)) and getattr(category, 'id', None) == lounge.category:
        category, kwargs["overwrites"], chat_id = lounge.destination(guild)
        if chat_id:
            base = "閒聊 •"
    if name and name.strip():
        vc_name = f"{base} {name.strip()}"
    else:
        channels = category.channels if category else guild.channels
        names = [channel.name for channel in channels if isinstance(channel, discord.VoiceChannel)]
        vc_name = next_temp_channel_name(names, base=base)
    return category, vc_name, kwargs, chat_id


def _request_category(interaction):
    channel = interaction.channel
    source = channel.parent if isinstance(channel, discord.Thread) else channel
    lounge = lounge_voice.for_channel(source)
    if lounge and lounge.chat_matches(source):
        return interaction.guild.get_channel(lounge.category)
    return _category_from_ctx_channel(channel)


async def _order_temp_channels(guild: discord.Guild, category_id: int | None) -> None:
    """Keep numbered rooms immediately above their hub in numeric order.

    Fetch the server state so newly created rooms and a recent reorder are included.
    Submit one atomic reorder, retaining all unrelated voice channels' relative order.
    """
    layout = layout_for(guild)
    lounge = lounge_voice.binding(guild)
    if lounge and category_id == layout.hub_category_id:
        await lounge.pin(guild)
        return
    if lounge and category_id == lounge.category:
        # The fixed doorway can be in another category. Never sort against a namesake.
        return
    if layout and category_id in (layout.chat_category_id, layout.hub_category_id, layout.active_category_id):
        return  # Hubs and active rooms are deliberately in different categories.
    # Guild.fetch_channels() rejects the entire response for an unknown channel
    # type, even outside this category. Use the same authenticated/rate-limited
    # REST inventory, constructing only exact voice types in this category.
    # Unknown types are left untouched; the cache is not a complete fresh inventory.
    rows = await guild._state.http.get_all_guild_channels(guild.id)
    # REST snowflakes are strings; a null/absent parent means uncategorized.
    parent_id = str(category_id) if category_id is not None else None
    channels = [
        discord.VoiceChannel(state=guild._state, guild=guild, data=row)
        for row in rows
        if row['type'] == discord.ChannelType.voice.value
        and row.get('parent_id') == parent_id
    ]
    voices = sorted(channels, key=lambda ch: (ch.position, ch.id))
    hub = next((ch for ch in voices if _is_hub_channel(ch)), None)
    if hub is None:
        return
    rooms = [ch for ch in voices if is_temp_vc_id(ch.id)]
    def room_key(ch: discord.VoiceChannel) -> tuple[int, int, int]:
        number = temp_channel_number(ch.name)
        return (0, number, ch.id) if number is not None else (1, ch.position, ch.id)
    rooms.sort(key=room_key)
    room_ids = {ch.id for ch in rooms}
    ordered = [ch for ch in voices if ch.id not in room_ids and ch.id != hub.id]
    ordered.extend([*rooms, hub])
    if ordered == voices:
        return
    positions = [ch.position for ch in voices]
    # discord.py exposes bulk channel positioning through its HTTP client.
    await guild._state.http.bulk_channel_update(
        guild.id,
        [{"id": ch.id, "position": pos} for ch, pos in zip(ordered, positions)],
        reason="Sort small-team calls above their creation hub",
    )


async def _try_order_temp_channels(guild: discord.Guild, category_id: int | None) -> None:
    try:
        await _order_temp_channels(guild, category_id)
    except (discord.HTTPException, discord.InvalidData):
        # Cosmetic ordering must not prevent the creation reply/cleanup setup.
        # Ordering failure must not strand the creator in the hub or orphan a room.
        log.exception("Could not sort temp VCs: guild=%s category=%s", guild.id, category_id)


def _tracked_music_room(channel) -> bool:
    if not isinstance(channel, discord.VoiceChannel) or not is_temp_vc_id(channel.id):
        return False
    layout = layout_for(channel.guild)
    chat = utils.TEMP_VC_CHATS.get(channel.id)
    return bool(layout and channel.category_id == layout.active_category_id
                and (chat == config.PUBLIC_CHAT_CHANNEL_ID or any(g.chat_id == chat for g in layout.games)))


def _music_identity(channel) -> Game | lounge_voice.Lounge | None:
    if not _tracked_music_room(channel):
        return None
    if utils.TEMP_VC_CHATS.get(channel.id) == config.PUBLIC_CHAT_CHANNEL_ID:
        lounge = lounge_voice.binding(channel.guild)
        return lounge if lounge and lounge.room_matches(channel) else None
    return central_voice.room_game(channel)


def _music_exception(channel: discord.VoiceChannel) -> bool:
    # An original lounge grant is not a temporary exception. Compare raw
    # rows including denies, duplicates and targets missing from the cache.
    if not _tracked_music_room(channel):
        return False
    if utils.TEMP_VC_CHATS.get(channel.id) == config.PUBLIC_CHAT_CHANNEL_ID:
        lounge = lounge_voice.binding(channel.guild)
        pair = lounge.endpoints(channel.guild) if lounge else None

        def rows(source):
            return [row for row in lounge_voice.raw_grants(source) if row[:2] == (1, JOCKIE_MUSIC_ID)]

        if not pair:
            return bool(rows(channel))
        return rows(channel) != rows(pair[0])
    return any(row.id == JOCKIE_MUSIC_ID and row.is_member() for row in channel._overwrites)


def _empty_for_cleanup(channel: discord.VoiceChannel) -> bool:
    return (not channel.guild.unavailable and not channel.voice_states and not channel.members
            and not _music_exception(channel))


async def schedule_delete_if_empty(
    channel: discord.VoiceChannel, *, force: bool = False, expected_room: Game | lounge_voice.Lounge | None = None,
    empty_since: float | None = None, interrupted: asyncio.Event | None = None,
    deleting: set[int] | None = None,
) -> None:
    timeout = get_timeout_seconds()
    ch_id = channel.id

    if not is_temp_vc_id(ch_id):
        return

    if not _empty_for_cleanup(channel):
        cancel_delete_task(ch_id)
        return
    # Only the chat binding survives a restart. Pin the verified identity for
    # cold sweeps too, and never fall back to a generic timer on a mismatch.
    if ch_id in utils.TEMP_VC_CHATS:
        identity = _music_identity(channel)
        if identity is None or (expected_room is not None and identity != expected_room):
            return
        expected_room = identity
    if has_delete_task(ch_id):
        return

    async def _task() -> None:
        try:
            log.debug("Temp VC deletion countdown started: channel=%s timeout=%s", ch_id, timeout)
            remaining = timeout if empty_since is None else max(0, empty_since + timeout - time.monotonic())
            await asyncio.sleep(remaining)

            guild = channel.guild
            fresh = guild.get_channel(ch_id)
            if fresh is None:
                try:
                    fresh = await guild.fetch_channel(ch_id)
                except discord.NotFound:
                    log.info("Temp VC already deleted before countdown completed: channel=%s", ch_id)
                    untrack_temp_vc(ch_id)
                    return
                except Exception:
                    log.exception("Failed to fetch temp VC during deletion: channel=%s", ch_id)
                    return

            if (not (interrupted and interrupted.is_set())
                    and isinstance(fresh, discord.VoiceChannel) and _empty_for_cleanup(fresh)
                    and is_temp_vc_id(ch_id)
                    and (ch_id not in utils.TEMP_VC_CHATS if expected_room is None
                         else _music_identity(fresh) == expected_room)):
                log.info("Deleting empty temp VC: channel=%s name=%s", ch_id, fresh.name)
                if deleting is not None:
                    deleting.add(ch_id)
                try:
                    await fresh.delete(reason="Temp VC idle timeout")
                    untrack_temp_vc(ch_id)
                except discord.Forbidden:
                    log.error("Missing permission to delete temp VC: channel=%s", ch_id)
                except Exception:
                    log.exception("Failed to delete temp VC: channel=%s", ch_id)
                finally:
                    if deleting is not None:
                        deleting.discard(ch_id)
            else:
                log.debug("Skipped temp VC deletion because it is occupied or untracked: channel=%s", ch_id)

        except asyncio.CancelledError:
            log.debug("Temp VC deletion countdown cancelled: channel=%s", ch_id)
            raise
        except Exception:
            log.exception("Temp VC deletion countdown failed: channel=%s", ch_id)
        finally:
            clear_delete_task(ch_id, asyncio.current_task())

    cancel_delete_task(ch_id)
    set_delete_task(ch_id, asyncio.create_task(_task()))


def _build_created_message(ch: discord.VoiceChannel, limit: int, wording_member=None) -> str:
    heading = wording_text(wording_member, "✅ **Temp VC 已建立**：")
    closing = wording_text(wording_member, "✨ 祝你哋傾得開心。")
    return f"{heading}{ch.mention}\n📝 **名稱**：`{ch.name}`\n👥 **人數上限**：`{ch.user_limit or limit}`\n{closing}"


def _build_control_panel_message(ch: discord.VoiceChannel, wording_member=None) -> str:
    heading = wording_text(wording_member, "🎛️ **小隊 call 控制**\n\n")
    actions = wording_text(wording_member, "`\n\n可用操作：\n👥 **改人數上限** — Lv 15+ / Helper / Admin\n🧹 **刪除小隊 call** — 只可喺房內得返自己一個時使用")
    return (f"{heading.rstrip()}\n目前房間：{ch.mention} · `{ch.name}`\n"
            f"👥 目前人數：`{len(ch.members)}` · 上限：`{ch.user_limit or '無限制'}{actions}")


def _build_admin_teardown_panel_message(channels: list[discord.VoiceChannel], wording_member=None) -> str:
    if not channels:
        return wording_text(wording_member, "🧹 **Admin VC Teardown**\n\n目前無可刪除嘅 Bot Temp VC。")
    shown = min(len(channels), MAX_ADMIN_SELECT_OPTIONS)
    intro = wording_text(wording_member, "🧹 **Admin VC Teardown**\n\n請先喺 dropdown 選擇要刪除嘅小隊 call。\n選完之後，系統會再要求你按 **確認刪除**。")
    extra = f"\n\n⚠️ 目前共有 `{len(channels)}` 間語音房，選單最多顯示 `{shown}` 間。" if len(channels) > shown else ""
    return intro + extra


def _build_admin_confirm_message(ch: discord.VoiceChannel, wording_member=None) -> str:
    heading = wording_text(wording_member, "🧹 **確認刪除小隊 call？**\n\n")
    return (f"{heading}房間：{ch.mention}\n📝 名稱：`{ch.name}`\n"
            f"👥 目前人數：`{len(ch.members)}`\n🔢 人數上限：`{ch.user_limit or '無限制'}`\n\n"
            "⚠️ 此操作會即時刪除語音房，不能復原。")


def _channel_sort_key(ch: discord.VoiceChannel) -> tuple[str, str, int]:
    category_name = ch.category.name if ch.category else ""
    return (category_name.lower(), ch.name.lower(), ch.id)


class ChangeLimitModal(SafeModal, title="修改小隊 call 人數上限"):
    new_limit = discord.ui.TextInput(
        label="新的人數上限",
        placeholder="請輸入 1-99，例如：11",
        required=True,
        max_length=2,
    )

    def __init__(self, cog: "TempVC", channel_id: int):
        super().__init__()
        self.cog = cog
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        limit = parse_manual_limit(str(self.new_limit.value))
        await self.cog.apply_vc_limit_from_modal(interaction, self.channel_id, limit)


class RenameRoomModal(SafeModal, title="改小隊房名"):
    name = discord.ui.TextInput(label="房名", max_length=50)

    def __init__(self, cog: "TempVC", channel_id: int) -> None:
        super().__init__(timeout=180)
        self.cog, self.channel_id = cog, channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        member, channel, error = self.cog._get_control_channel(interaction, self.channel_id)
        if error or channel is None or member is None:
            await send_or_followup(interaction, content=error or wording_text(interaction.user, "搵唔到房間。"), ephemeral=True)
            return
        if member.id != tempvc_storage.creator_id(channel.id) and not user_can_admin_teardown(member):
            await send_or_followup(interaction, content="改名只限開房者或管理員。", ephemeral=True)
            return
        if channel.id in getattr(self.cog, '_community_names', {}):
            await send_or_followup(interaction, content="此房正在使用公會名稱，請先從召集設定清除公會。", ephemeral=True)
            return
        name = self.name.value.strip()
        if not name:
            await send_or_followup(interaction, content="請填一個房名。", ephemeral=True)
            return
        with claim_action("vc-edit", channel.id) as claimed:
            if not claimed:
                await send_or_followup(interaction, content="房間設定正在更新，請稍候。", ephemeral=True)
                return
            if not user_bypasses_vc_limit_cooldown(member):
                retry = get_vc_limit_channel_cooldown_seconds() - (time.time() - VC_LIMIT_CHANNEL_COOLDOWNS.get(channel.id, 0.0))
                if retry > 0:
                    await send_or_followup(interaction, content=f"請等 {format_seconds(retry)} 再改房間設定。", ephemeral=True)
                    return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await channel.edit(name=f"{get_temp_channel_base_name()} {name}", reason=f"Room renamed by {member.id}")
            except discord.HTTPException:
                await interaction.edit_original_response(content="改名失敗，請稍後再試。")
                return
            if not user_bypasses_vc_limit_cooldown(member):
                VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = time.time()
            await interaction.edit_original_response(content="✅ 房名已更新。")


class RoomMenuEntry(SafeView):
    """A shared doorway only. Never attach the private control view to room chat."""

    def __init__(self, cog: "TempVC"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="房控選單", emoji="🎛️", style=discord.ButtonStyle.primary,
                       custom_id="tempvc:room-menu:v1")
    async def open_menu(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        guild, message = interaction.guild, interaction.message
        room = guild.get_channel(interaction.channel_id) if guild else None
        if (not guild or not guild.me or not message or not isinstance(room, discord.VoiceChannel)
                or message.author.id != guild.me.id or message.channel.id != room.id
                or interaction.channel.id != room.id
                or not self.cog._room_menu_owner(room, interaction.user.id)):
            await interaction.response.send_message("只有仍在這間語音房的開房人可以開啟房控。", ephemeral=True)
            return
        await self.cog.open_control_panel_from_menu(interaction)


class MusicButton(discord.ui.Button):
    def __init__(self, service, cid, owner, operation):
        super().__init__(label='停止授權' if operation else '允許 Jockie', row=1,
                         style=discord.ButtonStyle.danger if operation else discord.ButtonStyle.secondary)
        self.service = service
        self.cid, self.owner, self.operation = cid, owner, operation
        self.used = False

    async def callback(self, interaction):
        if (interaction.user.id != self.owner or interaction.guild_id != config.GUILD_ID
                or self.used or not interaction.message or not interaction.guild or not interaction.guild.me
                or interaction.message.author.id != interaction.guild.me.id
                or not interaction.message.flags.ephemeral):
            await interaction.response.send_message('請由開房人重新開啟私人房控。', ephemeral=True)
            return
        self.used = True
        if not self.operation:
            await interaction.response.send_message(
                '只開放本房，房內隊友也可召用。Jockie 可接收房內新訊息及回覆，不能讀取歷史。'
                '30 秒內未加入或最長 30 分鐘後撤權。撤權不會中斷現有連線，請先用 leave。', ephemeral=True,
                view=MusicConfirm(self.service, self.cid, self.owner))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.service.change(interaction, self.cid, self.owner, self.operation)
        await interaction.edit_original_response(content=result)


class MusicConfirm(SafeView):
    def __init__(self, service, cid, owner):
        super().__init__(timeout=30)
        self.service, self.cid, self.owner = service, cid, owner
        self.used = False

    @discord.ui.button(label='確認開放本房', style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        if (interaction.user.id != self.owner or interaction.guild_id != config.GUILD_ID
                or self.used or self.is_finished() or not interaction.message or not interaction.guild or not interaction.guild.me
                or interaction.message.author.id != interaction.guild.me.id
                or not interaction.message.flags.ephemeral):
            await interaction.response.send_message('請由開房人重新開啟私人房控。', ephemeral=True)
            return
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.service.change(interaction, self.cid, self.owner, 0)
        view = None
        if result == room_music.GUIDE:
            view = SafeView(timeout=room_music.MAX_SECONDS)
            view.add_item(MusicButton(self.service, self.cid, self.owner, interaction.id))
        await interaction.edit_original_response(content=result, view=view,
                                                 allowed_mentions=discord.AllowedMentions.none())


class RestoreRoomPanel(discord.ui.DynamicItem[discord.ui.Button],
                       template=r"tempvc:panel:v1:(?P<boot>[0-9a-f]{16}):(?P<room>[1-9][0-9]{0,19}):[0-9a-f]{32}"):
    """Old private buttons can only redraw the originating panel, never replay an action."""

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        button = cls(item)
        button.boot = match['boot']
        button.room_id = int(match['room'])
        return button

    async def callback(self, interaction):
        cog = interaction.client.get_cog("TempVC")
        # discord.py also dispatches a live message's normal per-view callback.
        if not cog or cog._unloading or self.boot == cog.panel_boot:
            return
        message, guild = interaction.message, interaction.guild
        if (not message or not message.flags.ephemeral or not guild or guild.id != config.GUILD_ID
                or not guild.me or message.author.id != guild.me.id
                or message.channel.id != interaction.channel_id):
            return
        original = getattr(message.interaction_metadata, "user", None)
        room = guild.get_channel(self.room_id)
        if (not original or original.id != interaction.user.id or not cog._bootstrapped
                or cog._gateway_offline or not cog.bot.is_ready()
                or not 0 <= (interaction.created_at - message.created_at).total_seconds() < 600
                or not isinstance(room, discord.VoiceChannel)
                or not cog._room_menu_owner(room, original.id)
                or cog._get_control_channel(interaction, room.id)[1] is not room):
            await interaction.response.send_message("請喺原本語音房重新開啟「房控選單」。", ephemeral=True)
            return
        view = TempVCControlView(cog, channel_id=room.id, guild_id=guild.id, user_id=original.id)
        await interaction.response.edit_message(
            content=wording_text(interaction.user, "房控已還原，請重新選擇操作。") + "\n"
                    + _build_control_panel_message(room, wording_member=interaction.user),
            view=wording_view(interaction.user, view), allowed_mentions=discord.AllowedMentions.none())


class TempVCControlView(SafeView):
    def __init__(self, cog: "TempVC", *, channel_id: int, guild_id: int | None = None, user_id: int | None = None):
        super().__init__(timeout=600)
        self.cog = cog
        self.channel_id = channel_id
        room = cog.bot.get_channel(channel_id)
        service = getattr(cog, '_access', None)
        if isinstance(service, room_music.MusicAccess):
            action = service.action(room, user_id)
            if action is not None:
                self.add_item(MusicButton(service, channel_id, user_id, action))
        from features import voice_invite_trial
        if (lounge_voice.for_channel(room)
                or not voice_invite_trial.visible(getattr(cog.bot, 'get_cog', lambda _: None)('SquadCards'), room, user_id)):
            self.remove_item(self.recruit_button)
        guild_id = guild_id or (room.guild.id if room is not None else None)
        if guild_id is not None:
            self.add_item(discord.ui.Button(label="加入語音房", emoji="🎧", url=f"https://discord.com/channels/{guild_id}/{channel_id}", row=0))
        if isinstance(cog, TempVC):
            for item in self.children:
                if isinstance(item, discord.ui.Button) and not item.url:
                    item.custom_id = f"tempvc:panel:v1:{cog.panel_boot}:{channel_id}:{uuid4().hex}"

    async def interaction_check(self, interaction):
        return not getattr(self.cog, '_unloading', False)

    @discord.ui.button(label="改名", emoji="✏️", style=discord.ButtonStyle.secondary, row=1)
    async def rename_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(wording_modal(interaction.user, RenameRoomModal(self.cog, self.channel_id)))

    @discord.ui.button(label="改人數上限", emoji="👥", style=discord.ButtonStyle.secondary, row=1)
    async def change_limit_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(wording_modal(interaction.user, ChangeLimitModal(self.cog, self.channel_id)))

    @discord.ui.button(label="招人入隊 (Beta)", emoji="📣", style=discord.ButtonStyle.primary, row=0)
    async def recruit_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        member, channel, error = self.cog._get_control_channel(interaction, self.channel_id)
        if error or channel is None or member is None:
            await send_or_followup(interaction, content=error or "搵唔到房間。", ephemeral=True)
            return
        from features import voice_invite_trial
        if (lounge_voice.for_channel(channel)
                or not voice_invite_trial.visible(self.cog.bot.get_cog('SquadCards'), channel, member.id)):
            await send_or_followup(interaction, content='呢個招人入隊入口唔屬於目前已核准的試行範圍。', ephemeral=True)
            return
        if member.id != tempvc_storage.creator_id(channel.id) and not user_can_admin_teardown(member):
            await send_or_followup(interaction, content="招人入隊只限開房者或管理員。", ephemeral=True)
            return
        cards = self.cog.bot.get_cog("SquadCards")
        if cards is None:
            await send_or_followup(interaction, content="招募功能暫時未載入，請稍後再試。", ephemeral=True)
            return
        await cards.share_voice(interaction, channel.id)

    @discord.ui.button(label="刪除小隊 call", emoji="🧹", style=discord.ButtonStyle.danger, row=2)
    async def delete_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.delete_temp_vc_from_control(interaction, self.channel_id)

    @discord.ui.button(label="返回吧枱", emoji="🍸", style=discord.ButtonStyle.secondary, row=2)
    async def menu_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        menu_cog = interaction.client.get_cog("Menu")
        if menu_cog and hasattr(menu_cog, "open_home_menu_from_button"):
            await menu_cog.open_main_menu(interaction)  # type: ignore[attr-defined]
            return
        await interaction.response.send_message("❌ Menu 功能未載入。", ephemeral=True)


class AdminTempVCSelect(discord.ui.Select):
    def __init__(self, cog: "TempVC", channels: list[discord.VoiceChannel]):
        self.cog = cog
        self.channel_ids = [ch.id for ch in channels[:MAX_ADMIN_SELECT_OPTIONS]]

        options: list[discord.SelectOption] = []
        for ch in channels[:MAX_ADMIN_SELECT_OPTIONS]:
            limit = ch.user_limit or "∞"
            category = ch.category.name if ch.category else "無分類"
            label = ch.name[:100]
            description = f"{len(ch.members)}人｜limit {limit}｜{category}"
            options.append(
                discord.SelectOption(
                    label=label,
                    value=str(ch.id),
                    description=description[:100],
                    emoji="🎧",
                )
            )

        super().__init__(
            placeholder="選擇要刪除嘅 Temp VC",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not isinstance(self.view, AdminTempVCSelectView):
            await interaction.response.send_message("❌ Admin teardown view 狀態異常，請重新開啟。", ephemeral=True)
            return

        await self.view.select_channel(interaction, int(self.values[0]))


class AdminTempVCSelectView(SafeView):
    def __init__(self, cog: "TempVC", *, owner_id: int, channels: list[discord.VoiceChannel]):
        super().__init__(timeout=180)
        self.cog = cog
        self.owner_id = owner_id
        self.add_item(AdminTempVCSelect(cog, channels))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(wording_text(interaction.user, "呢個 Admin Teardown 面板只限發起者使用。"), ephemeral=True)
            return False

        if not isinstance(interaction.user, discord.Member) or not user_can_admin_teardown(interaction.user):
            await interaction.response.send_message("❌ 你需要 Admin / Mod / Manage Channels 權限先可以使用。", ephemeral=True)
            return False

        return True

    async def select_channel(self, interaction: discord.Interaction, channel_id: int) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ 只可在伺服器使用。", ephemeral=True)
            return

        channel = interaction.guild.get_channel(channel_id)
        if channel is None:
            try:
                fetched = await interaction.guild.fetch_channel(channel_id)
                channel = fetched if isinstance(fetched, discord.VoiceChannel) else None
            except discord.NotFound:
                channel = None
            except discord.HTTPException:
                channel = None

        if not isinstance(channel, discord.VoiceChannel) or not is_temp_vc_id(channel.id):
            await interaction.response.edit_message(
                content=wording_text(interaction.user, "❌ 呢間 Temp VC 已不存在，或者已不再係 Bot 建立嘅 Temp VC。"),
                view=None,
            )
            self.stop()
            return

        await interaction.response.edit_message(
            content=_build_admin_confirm_message(channel, wording_member=interaction.user),
            view=wording_view(interaction.user, AdminTempVCConfirmView(self.cog, owner_id=interaction.user.id, channel_id=channel.id)),
        )
        self.stop()

    @discord.ui.button(label="取消", emoji="❌", style=discord.ButtonStyle.secondary, row=1)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="已取消 Admin VC Teardown。", view=None)
        self.stop()


class AdminTempVCConfirmView(SafeView):
    def __init__(self, cog: "TempVC", *, owner_id: int, channel_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.owner_id = owner_id
        self.channel_id = channel_id
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(wording_text(interaction.user, "呢個確認面板只限發起者使用。"), ephemeral=True)
            return False

        if not isinstance(interaction.user, discord.Member) or not user_can_admin_teardown(interaction.user):
            await interaction.response.send_message("❌ 你需要 Admin / Mod / Manage Channels 權限先可以使用。", ephemeral=True)
            return False

        return True

    @discord.ui.button(label="確認刪除", emoji="✅", style=discord.ButtonStyle.danger, row=0)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.done:
            await interaction.response.send_message(wording_text(interaction.user, "呢個操作已經完成。"), ephemeral=True)
            return

        if not interaction.guild:
            await interaction.response.send_message("❌ 只可在伺服器使用。", ephemeral=True)
            return

        self.done = True
        await interaction.response.defer()
        channel = interaction.guild.get_channel(self.channel_id)
        if channel is None:
            try:
                fetched = await interaction.guild.fetch_channel(self.channel_id)
                channel = fetched if isinstance(fetched, discord.VoiceChannel) else None
            except discord.NotFound:
                channel = None
            except discord.HTTPException:
                channel = None

        if not isinstance(channel, discord.VoiceChannel) or not is_temp_vc_id(channel.id):
            await interaction.edit_original_response(
                content=wording_text(interaction.user, "❌ 呢間 Temp VC 已不存在，或者已不再係 Bot 建立嘅 Temp VC。"),
                view=None,
            )
            self.stop()
            return

        channel_name = channel.name
        member_count = len(channel.members)

        try:
            await self.cog._teardown_temp_vc(channel)
        except discord.Forbidden:
            await interaction.edit_original_response(
                content="❌ 刪除失敗：Bot 缺少 `Manage Channels` 權限。",
                view=None,
            )
            self.stop()
            return
        except discord.HTTPException as exc:
            await interaction.edit_original_response(
                content=f"❌ 刪除失敗：Discord API 錯誤 `{type(exc).__name__}`。",
                view=None,
            )
            self.stop()
            return

        self.done = True
        await interaction.edit_original_response(
            content=f"✅ Admin Teardown 已刪除：`{channel_name}`（刪除前 `{member_count}` 人）",
            view=None,
        )
        self.stop()

    @discord.ui.button(label="取消", emoji="❌", style=discord.ButtonStyle.secondary, row=0)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="已取消 Admin VC Teardown。", view=None)
        self.stop()


class TempVC(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._bootstrapped = False
        self._sweeper_task: Optional[asyncio.Task] = None
        self._creating_for_members: set[int] = set()
        # (guild, member) -> (hub, event snapshot), only while in a central hub.
        self._hub_visits: dict[tuple[int, int], tuple[int, discord.VoiceState]] = {}
        self._creation_lock = asyncio.Lock()
        self._unloading = False
        self._mode_names: dict[int, str] = {}
        self._mode_tasks: dict[int, asyncio.Task] = {}
        self._community_names: dict[int, dict] = {}
        self._room_menu_tasks: dict[int, tuple[int, asyncio.Task, discord.VoiceState | None]] = {}
        self._pending_room_menus: dict[int, tuple[int, Game]] = {}
        self._music_idle_since: dict[int, float] = {}
        self._music_rooms: set[int] = set()
        self._music_deleting: set[int] = set()
        self._gateway_offline = False
        self._voice_gap = asyncio.Event()
        self._room_entry: RoomMenuEntry | None = None
        self.panel_boot = uuid4().hex[:16]
        self._access = room_music.MusicAccess(self)

    async def set_community_name(self, channel, name, *, owner_id, source, mode='') -> bool:
        """True means the durable rename intent was accepted, not that REST finished.

        Callers authorize the actor/source before calling. The actual room owner is
        checked here and again by the delayed worker; None restores the original name.
        """
        if (self._unloading or not isinstance(channel, discord.VoiceChannel)
                or channel.guild.id != config.GUILD_ID or not is_temp_vc_id(channel.id)
                or type(owner_id) is not int or owner_id <= 0 or _is_hub_channel(channel)):
            return False
        if name is not None:
            from features.community_directory import public_text
            name = public_text(name, '公會名稱', 80)
            name = community_room_name(name, mode)
        if not isinstance(source, str) or not re.fullmatch(r'(plan|session):[A-Za-z0-9_-]{1,100}', source):
            raise ValueError('Invalid community naming source')
        lock = shared_async_lock('tempvc-name', channel.id)
        if lock.locked():
            return False  # Do not let caller authorization go stale behind a REST edit.
        async with lock:
            if tempvc_storage.creator_id(channel.id) != owner_id:
                return False
            previous = self._community_names.get(channel.id)
            if name is None and (not previous or previous['source'] != source):
                return True  # A stale source must never clear another round's name.
            if (previous and previous['owner_id'] == owner_id and previous['source'] == source
                    and previous['community_name'] == name):
                return True  # Already applied or durably queued by this worker.
            intent = tempvc_storage.set_community_name(channel.id, channel.guild.id, owner_id, channel.name, name, source)
            if intent is None:
                return False
            self._community_names[channel.id] = intent
            self._mode_names[channel.id] = name if name is not None else intent['original_name']
            if channel.id not in self._mode_tasks:
                self._mode_tasks[channel.id] = asyncio.create_task(self._apply_mode_name(channel))
        return True

    def queue_mode_name(self, channel: discord.VoiceChannel, mode: str) -> None:
        """Coalesce mode changes outside the squad lock and interaction lifetime."""
        if self._unloading or not is_temp_vc_id(channel.id) or channel.id in self._community_names:
            return
        number = temp_channel_number(channel.name)
        if number is None:
            return  # Preserve manually named rooms and the creation hub.
        mode = " ".join(mode.split())[:90]
        existing = {ch.name for ch in channel.guild.voice_channels if ch.id != channel.id}
        existing.update(name for cid, name in self._mode_names.items() if cid != channel.id)
        if mode:
            prefix = f"{mode} • "
            current_name = self._mode_names.get(channel.id, channel.name)
            match = re.fullmatch(rf"{re.escape(prefix)}(\d+)", current_name)
            number = int(match.group(1)) if match else 1
            while f"{prefix}{number}" in existing:
                number += 1
            name = f"{prefix}{number}"
        else:
            name = next_temp_channel_name(existing)
        self._mode_names[channel.id] = name
        if channel.id not in self._mode_tasks:
            self._mode_tasks[channel.id] = asyncio.create_task(self._apply_mode_name(channel))

    async def _apply_mode_name(self, channel: discord.VoiceChannel) -> None:
        try:
            while channel.id in self._mode_names:
                await asyncio.sleep(MODE_NAME_DEBOUNCE_SECONDS)
                async with shared_async_lock('tempvc-name', channel.id):
                    name = self._mode_names.get(channel.id)
                    if name is None:
                        return
                    intent = self._community_names.get(channel.id)
                    current = channel.guild.get_channel(channel.id)
                    if intent:
                        retry = get_vc_limit_channel_cooldown_seconds() - (time.time() - VC_LIMIT_CHANNEL_COOLDOWNS.get(channel.id, 0.0))
                        if retry > 0:
                            # Leave the lock between retries so newer selections can replace this one.
                            continue
                        try:
                            current = await channel.guild.fetch_channel(channel.id)
                        except discord.NotFound:
                            return
                        except (discord.HTTPException, OSError, TimeoutError):
                            VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = time.time()
                            continue
                        try:
                            owner = tempvc_storage.creator_id(channel.id)
                        except sqlite3.Error:
                            VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = time.time()
                            continue
                        if (not isinstance(current, discord.VoiceChannel) or current.guild.id != config.GUILD_ID
                                or not is_temp_vc_id(channel.id) or _is_hub_channel(current)
                                or owner != intent['owner_id']):
                            return
                    elif current is None or not is_temp_vc_id(channel.id) or temp_channel_number(current.name) is None:
                        return
                    with claim_action('vc-edit', channel.id) as claimed:
                        if not claimed:
                            continue
                        if current.name != name:
                            try:
                                channel = await current.edit(name=name, reason='Sync small-team call community' if intent else 'Sync small-team call game mode')
                            except (discord.HTTPException, OSError, TimeoutError):
                                if not intent:
                                    raise
                                VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = time.time()
                                continue
                            if intent:
                                VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = time.time()
                        if self._mode_names.get(channel.id) == name:
                            if intent and intent['community_name'] is None:
                                try:
                                    tempvc_storage.finish_community_clear(channel.id, intent['owner_id'], intent['source'])
                                except sqlite3.Error:
                                    VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = time.time()
                                    continue
                                self._community_names.pop(channel.id, None)
                            self._mode_names.pop(channel.id, None)
        except (discord.HTTPException, OSError, TimeoutError):
            log.exception("Could not sync temp VC mode: channel=%s", channel.id)
        finally:
            self._mode_names.pop(channel.id, None)
            self._mode_tasks.pop(channel.id, None)

    async def cog_load(self) -> None:
        tempvc_storage.init_tempvc_db()
        self._community_names = tempvc_storage.community_names(config.GUILD_ID)
        self._room_entry = RoomMenuEntry(self)
        self.bot.add_view(self._room_entry)
        self.bot.add_dynamic_items(RestoreRoomPanel)
        self._startup_task = asyncio.create_task(self._start_after_ready())

    async def _start_after_ready(self) -> None:
        await self.bot.wait_until_ready()
        await self.on_ready()

    async def cog_unload(self) -> None:
        self._unloading = True
        self.bot.remove_dynamic_items(RestoreRoomPanel)
        self._access.interrupted = True
        if self._access.live or self._access.granting or self._access.cleanup:
            await self._access.recover(self.bot.get_guild(config.GUILD_ID))
        self._hub_visits.clear()
        self._music_rooms.clear()
        self._music_idle_since.clear()
        self._pending_room_menus.clear()
        if self._room_entry:
            self._room_entry.stop()
        tasks = [task for task in (getattr(self, "_startup_task", None), self._sweeper_task) if task is not None]
        if self._access.cleanup:
            tasks.append(self._access.cleanup)
        tasks.extend(self._mode_tasks.values())
        tasks.extend(task for _, task, _ in self._room_menu_tasks.values())
        self._room_menu_tasks.clear()
        for task in tasks:
            task.cancel()
        cancel_all_delete_tasks()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def menu_entry(self, interaction: discord.Interaction) -> None:
        """Unified entrypoint for data/menu_registry.py."""
        await self.create_temp_vc_from_menu(interaction)

    def _get_current_member_temp_vc(self, interaction: discord.Interaction) -> tuple[discord.Member | None, discord.VoiceChannel | None, str | None]:
        if not interaction.guild:
            return None, None, "只可在伺服器使用。"

        if not isinstance(interaction.user, discord.Member):
            return None, None, "只可由伺服器成員使用。"

        member = interaction.user
        if not member.voice or not member.voice.channel:
            return member, None, "你而家未身處任何語音房。"

        channel = member.voice.channel
        if not isinstance(channel, discord.VoiceChannel):
            return member, None, wording_text(interaction.user, "你目前身處嘅唔係語音房。")

        if not is_temp_vc_id(channel.id):
            return member, None, wording_text(interaction.user, "你目前身處嘅唔係由 Bartender 建立嘅小隊 call。")

        if lounge := lounge_voice.for_channel(channel):
            current = interaction.guild.get_member(member.id)
            if (not lounge.room_matches(channel) or not lounge.allows(channel, current)
                    or not central_voice.can_join(channel, current)
                    or getattr(getattr(current.voice, 'channel', None), 'id', None) != channel.id):
                return member, None, "暫時無法核對閒聊語音權限。"

            source = interaction.channel
            if (central_voice.requires_binding(source) and source.id != channel.id
                    and not (lounge.chat_matches(source) and lounge.allows(source, current))):
                return member, None, "請在原本的閒聊房使用房控。"
        elif central_voice.requires_binding(channel) or central_voice.requires_binding(interaction.channel):
            game = central_voice.room_game(channel)
            current = interaction.guild.get_member(member.id)
            source = interaction.channel
            if (not game or current is None or not any(r.id == game.role_id for r in current.roles)
                    or not central_voice.can_join(channel, current)
                    or (central_voice.requires_binding(source) and source.id != channel.id
                        and central_voice.entry_game(source, current) != game)):
                return member, None, "無法確認目前遊戲語音房或你的權限，請重新開啟。"

        return member, channel, None

    def _get_control_channel(self, interaction: discord.Interaction, channel_id: int) -> tuple[discord.Member | None, discord.VoiceChannel | None, str | None]:
        member, current_channel, error = self._get_current_member_temp_vc(interaction)
        if error or current_channel is None:
            return member, None, error

        if current_channel.id != channel_id:
            return member, None, wording_text(interaction.user, "你已經離開原本嗰間小隊 call。請喺目前房間重新打開控制面板。")

        return member, current_channel, None

    def _room_menu_owner(self, room: discord.VoiceChannel, user_id: int) -> discord.Member | None:
        guild = room.guild
        if self._unloading or guild.id != config.GUILD_ID or guild.unavailable:
            return None
        owner = guild.get_member(user_id)
        if not owner or not owner.voice or getattr(owner.voice.channel, "id", None) != room.id:
            return None
        game = central_voice.room_game(room)
        if (not game or tempvc_storage.creator_id(room.id) != user_id
                or not central_voice.can_join(room, owner)
                or central_voice.entry_game(guild.get_channel(game.hub_id), owner) != game):
            return None
        return owner

    def _arm_room_menu(self, room, creator_id: int | None, game: Game | None) -> None:
        # Never arm on bootstrap or reuse. A missed delete event must not leak entries.
        if not game or not creator_id or self._unloading or room.guild.id != config.GUILD_ID:
            return
        for cid in list(self._pending_room_menus):
            if not is_temp_vc_id(cid):
                self._pending_room_menus.pop(cid, None)
        self._pending_room_menus[room.id] = (creator_id, game)
        # A manual join can beat the channel creation HTTP response.
        member = room.guild.get_member(creator_id)
        if member and member.voice and getattr(member.voice.channel, "id", None) == room.id:
            self._queue_room_menu(member, room.id)

    def _queue_room_menu(self, member: discord.Member, channel_id: int,
                         before: discord.VoiceState | None = None) -> None:
        pending = self._pending_room_menus.get(channel_id)
        if not pending or pending[0] != member.id or member.guild.id != config.GUILD_ID:
            return
        running = self._room_menu_tasks.get(channel_id)
        if running:
            if before is running[2]:
                return
            # A different arrival resets the full delay, even if batched
            # Gateway callbacks shared the same mutable destination.
            self._cancel_room_menu(channel_id, member.id)
        task = asyncio.create_task(self._post_room_menu(member.guild, channel_id, *pending))
        self._room_menu_tasks[channel_id] = (member.id, task, before)

    def _cancel_room_menu(self, channel_id: int, user_id: int | None = None) -> None:
        # Leaving cancels the current countdown, not an unsent room's eligibility.
        running = self._room_menu_tasks.get(channel_id)
        if running and user_id in (None, running[0]) and channel_id in self._pending_room_menus:
            del self._room_menu_tasks[channel_id]
            running[1].cancel()

    async def _post_room_menu(self, guild: discord.Guild, channel_id: int,
                              owner_id: int, game: Game) -> None:
        try:
            # Never wait inside the guild creation lock or the voice listener.
            await asyncio.sleep(ROOM_MENU_DELAY_SECONDS)
            room = guild.get_channel(channel_id)
            if not isinstance(room, discord.VoiceChannel) or central_voice.room_game(room) != game:
                return
            owner = self._room_menu_owner(room, owner_id)
            if not owner or not room.guild.me:
                return
            perms = room.permissions_for(room.guild.me)
            if not (perms.view_channel and perms.send_messages):
                return
            # The persistent handler registered at cog load serves every room.
            # Only serialize the button here, without retaining a view per message.
            entry = RoomMenuEntry(self)
            entry.stop()
            # Consume immediately before sending. Never retry uncertain delivery.
            if self._pending_room_menus.pop(channel_id, None) != (owner_id, game):
                return
            await room.send(
                f"{owner.mention} 你的語音房已開好。按下方按鈕管理房間。",
                allowed_mentions=discord.AllowedMentions(
                    users=[owner], roles=False, everyone=False, replied_user=False),
                view=entry, nonce=f"vc:{room.id}",
            )
        except Exception as exc:
            # Never interrupt the room lifecycle or log a Discord payload.
            log.warning("Voice room menu unavailable (%s)", type(exc).__name__)
        finally:
            # A recently cancelled timer must not remove a new visit's timer.
            current = self._room_menu_tasks.get(channel_id)
            if current and current[1] is asyncio.current_task():
                del self._room_menu_tasks[channel_id]

    @commands.Cog.listener()
    async def on_disconnect(self) -> None:
        self._music_idle_since.clear()
        self._access.interrupted = True
        self._gateway_offline = True
        self._voice_gap.set()
        # A Gateway gap cannot establish five continuous seconds in the room.
        for cid in list(self._room_menu_tasks):
            self._cancel_room_menu(cid)

    @commands.Cog.listener()
    async def on_guild_unavailable(self, guild: discord.Guild) -> None:
        if layout_for(guild):
            self._access.interrupted = True
            self._music_idle_since.clear()
            self._voice_gap.set()

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild) -> None:
        if layout_for(guild) and not self._gateway_offline and not guild.unavailable:
            await self._resume_music_cleanup(guild)
            await self._access.recover(guild)

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        self._gateway_offline = False
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild and not guild.unavailable:
            await self._resume_music_cleanup(guild)
            await self._access.recover(guild)

    async def _resume_music_cleanup(self, guild: discord.Guild) -> None:
        if self._unloading or not self._voice_gap.is_set():
            return
        self._voice_gap = asyncio.Event()
        for cid in tuple(self._music_rooms):
            if not is_temp_vc_id(cid):
                self._music_rooms.discard(cid)
                continue
            # Retire the old timer, never cancel an already submitted deletion.
            if cid in self._music_deleting:
                continue
            cancel_delete_task(cid)
            await self._after_music_change(guild, cid)

    async def _schedule_cleanup(self, room: discord.VoiceChannel, *, force: bool) -> None:
        # Bootstrap, sweeps and human departures must honour the same checks.
        if room.id in self._music_rooms or _music_exception(room) or (
                _tracked_music_room(room) and JOCKIE_MUSIC_ID in room.voice_states):
            await self._after_music_change(room.guild, room.id)
        else:
            await schedule_delete_if_empty(room, force=force)

    async def _recover_cleanup(self, room: discord.VoiceChannel) -> None:
        # Recovered rooms have no reliable pre-restart music history. Include
        # every persisted binding in disconnect invalidation and resume.
        if room.id in utils.TEMP_VC_CHATS:
            self._music_rooms.add(room.id)
        await self._schedule_cleanup(room, force=True)

    async def _after_music_change(self, guild: discord.Guild, cid: int) -> None:
        # Revocation and disconnection can arrive in either order. Count the
        # last human's absence only while voice state has been uninterrupted.
        self._music_rooms.add(cid)
        room = guild.get_channel(cid)
        if (not isinstance(room, discord.VoiceChannel) or guild.unavailable
                or self._voice_gap.is_set() or self._unloading):
            self._music_idle_since.pop(cid, None)
            return
        if set(room.voice_states) - {JOCKIE_MUSIC_ID}:
            self._music_idle_since.pop(cid, None)
        if not _empty_for_cleanup(room):
            return
        since = self._music_idle_since.pop(cid, None)
        identity = _music_identity(room)
        if identity:
            await schedule_delete_if_empty(room, expected_room=identity, empty_since=since,
                                           interrupted=self._voice_gap, deleting=self._music_deleting)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        """Handle a room override change without polling or reordering ordinary rooms."""
        if self._unloading or not isinstance(after, discord.VoiceChannel):
            return
        guild = after.guild
        self._access.observe_update(before, after)
        if is_temp_vc_id(after.id) and layout_for(guild):
            if _music_exception(after):
                self._music_rooms.add(after.id)
                cancel_delete_task(after.id)
            elif _music_exception(before) or after.id in self._music_rooms:
                await self._after_music_change(guild, after.id)
            return
        lounge = lounge_voice.binding(guild)
        if (not lounge or after.category_id != layout_for(guild).hub_category_id
                or (before.category_id, before.position) == (after.category_id, after.position)):
            return
        async with shared_async_lock("voice-create", guild.id):
            if not self._unloading:
                await _try_order_temp_channels(guild, after.category_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        self._music_idle_since.pop(channel.id, None)
        self._music_rooms.discard(channel.id)
        self._cancel_room_menu(channel.id)
        self._pending_room_menus.pop(channel.id, None)

    async def _create_manual_temp_vc(
        self,
        guild: discord.Guild,
        category: Optional[discord.CategoryChannel],
        *,
        name: Optional[str] = None,
        limit: Optional[int] = None,
        creator_id: int | None = None,
        game: Game | None = None,
    ) -> discord.VoiceChannel:
        category, vc_name, kwargs, chat_id = _creation_options(guild, category, game, name)
        kwargs["user_limit"] = normalize_limit(limit, default=32)

        ch = await guild.create_voice_channel(
            vc_name,
            category=category,
            reason="Create temp VC (bartender)",
            **kwargs,
        )
        try:
            track_temp_vc(ch.id, guild_id=guild.id, creator_id=creator_id, chat_id=chat_id)
        except Exception:
            await ch.delete(reason="Could not persist temp VC ownership")
            raise
        self._arm_room_menu(ch, creator_id, game)
        log.info("Created temp VC: channel=%s name=%s category=%s", ch.id, ch.name, category.id if category else None)
        await _try_order_temp_channels(guild, category.id if category else None)
        await self._schedule_cleanup(ch, force=False)
        return ch

    async def _teardown_temp_vc(self, target: discord.VoiceChannel) -> None:
        log.info("Deleting temp VC manually: channel=%s name=%s", target.id, target.name)
        await target.delete(reason="Manual teardown temp VC")
        untrack_temp_vc(target.id)
        cancel_delete_task(target.id)

    async def get_all_temp_vcs(self, guild: discord.Guild) -> list[discord.VoiceChannel]:
        try:
            await bootstrap_track_temp_vcs(guild, name_prefixes=get_name_prefixes())
        except Exception:
            log.exception("Failed to bootstrap temp VC admin list")

        channels = [
            ch
            for ch in guild.voice_channels
            if isinstance(ch, discord.VoiceChannel) and is_temp_vc_id(ch.id)
        ]
        return sorted(channels, key=_channel_sort_key)

    async def create_temp_vc_from_menu(self, interaction: discord.Interaction) -> None:
        member, current, _ = self._get_current_member_temp_vc(interaction)
        if current is not None:
            await self.open_control_panel_from_menu(interaction)
            return
        await self._create_default_room(interaction)

    async def _find_owned_room(self, guild: discord.Guild, user_id: int) -> discord.VoiceChannel | None:
        for channel_id in tempvc_storage.owned_ids(guild.id, user_id):
            room = guild.get_channel(channel_id)
            if room is None:
                try:
                    room = await guild.fetch_channel(channel_id)
                except discord.NotFound:
                    untrack_temp_vc(channel_id)
                    continue
            if isinstance(room, discord.VoiceChannel):
                return room
        return None

    async def room_for_plan(self, interaction: discord.Interaction, *, before_create=None) -> discord.VoiceChannel:
        """Prepare one owned room for this game, without moving or notifying members."""
        from core.permissions import is_verified_member, is_server_admin
        game = _requested_game(interaction)
        member = await interaction.guild.fetch_member(interaction.user.id)
        category = _request_category(interaction)
        if (not category or not (is_verified_member(member) or is_server_admin(member)) or member.pending or member.bot
                or member.is_timed_out() or not user_can_run_tempvc(interaction)):
            raise ValueError('請先選擇遊戲身份，並在有權加入語音的遊戲區開局。')
        if _requested_game(interaction, member) != game or (not game and not central_voice.can_join(category, member)):
            raise ValueError('目前無權加入此遊戲區語音，約局紀錄仍保留。')
        async with shared_async_lock('voice-create', interaction.guild_id):
            room = await self._find_owned_room(interaction.guild, member.id)
            _check_request(interaction, game, room)
            if room and not game and room.category_id != category.id and not lounge_voice.for_channel(interaction.channel):
                raise ValueError('你在另一個遊戲區已有小隊房；請先處理該房，這裡不會自動重用。')
            if room is None:
                if before_create:
                    lounge = lounge_voice.for_channel(interaction.channel)
                    if lounge:
                        lounge.destination(interaction.guild)
                    before_create()
                room = await self._create_manual_temp_vc(interaction.guild, category, creator_id=member.id, game=game)
                _check_request(interaction, game, room)
            if not central_voice.can_join(room, member):
                raise ValueError('目前無權加入此語音房，約局紀錄仍保留。')
            return room

    async def _create_default_room(self, interaction: discord.Interaction, *, name: str | None = None, limit: int | None = None) -> None:
        if not interaction.guild or not user_can_run_tempvc(interaction):
            hint = "請喺有權加入嘅遊戲區或綜合閒聊使用，並確認你可以加入語音入口。"
            lounge = lounge_voice.binding(interaction.guild)
            if lounge and (pair := lounge.endpoints(interaction.guild)) and pair[1].category_id != lounge.category:
                hint = "請喺有權加入嘅遊戲區或綜合閒聊使用。閒聊語音請揀「閒聊開房」。"
            await send_or_followup(interaction, content=wording_text(interaction.user, hint), ephemeral=True)
            return
        game = _requested_game(interaction)
        with claim_action("vc-create", interaction.guild_id, interaction.user.id) as claimed:
            if not claimed:
                await send_or_followup(interaction, content="正在開房，請稍候。", ephemeral=True)
                return
            await interaction.response.defer(thinking=True, ephemeral=True)
            guild = interaction.guild
            room, error, created = None, None, False
            async with shared_async_lock("voice-create", guild.id):
                # Plan and hub creation persist ownership under this same lock.
                # Look it up after waiting, before deciding to create another room.
                try:
                    room = await self._find_owned_room(guild, interaction.user.id)
                    _check_request(interaction, game, room)
                except ValueError as exc:
                    error = str(exc)
                except discord.HTTPException:
                    error = wording_text(interaction.user, "暫時確認唔到你原本間房，請稍後再試。")
                if error is None and room is None:
                    if self._unloading:
                        error = "功能正在重載，請重新開啟。"
                    elif not user_can_run_tempvc(interaction):
                        error = wording_text(interaction.user, "存取權限已改變，請喺有權加入嘅區域重新開房。")
                    else:
                        try:
                            room = await self._create_manual_temp_vc(
                                guild, _request_category(interaction), name=name, game=game,
                                limit=normalize_limit(limit, default=get_auto_vc_user_limit() or 32), creator_id=interaction.user.id,
                            )
                            _check_request(interaction, game, room)
                            created = True
                        except ValueError as exc:
                            error = str(exc)
                        except discord.HTTPException:
                            log.exception("Failed to create manual VC: user=%s", interaction.user.id)
                            error = wording_text(interaction.user, "暫時開唔到房，請稍後再試；如持續出現，請通知管理員。")
            if error is not None:
                await interaction.edit_original_response(content=error)
                return
            if not created:
                current_member = guild.get_member(interaction.user.id)
                if current_member is None or not (room.permissions_for(current_member).view_channel and room.permissions_for(current_member).connect):
                    await interaction.edit_original_response(content=wording_text(interaction.user, "你之前間小隊房目前無法存取，請聯絡管理員。"))
                    return
                await interaction.edit_original_response(content=wording_text(interaction.user, "🎧 你間小隊 call：{room}").format(room=room.mention), view=wording_view(interaction.user, TempVCControlView(self, channel_id=room.id, guild_id=guild.id, user_id=interaction.user.id)))
                return
            await record_usage("tempvc", interaction.user.id, guild.id)
            await interaction.edit_original_response(content=_build_created_message(room, room.user_limit or 32, wording_member=interaction.user), view=wording_view(interaction.user, TempVCControlView(self, channel_id=room.id, guild_id=room.guild.id, user_id=interaction.user.id)))

    async def open_control_panel_from_menu(self, interaction: discord.Interaction) -> None:
        member, channel, error = self._get_current_member_temp_vc(interaction)

        if error or member is None or channel is None:
            await _send_interaction_message(
                interaction,
                '❌ {0}'.format(error or wording_text(interaction.user, '搵唔到你目前嘅小隊 call。')),
                ephemeral=True,
            )
            return

        await _send_interaction_message(
            interaction,
            _build_control_panel_message(channel, wording_member=interaction.user),
            view=TempVCControlView(self, channel_id=channel.id, guild_id=channel.guild.id, user_id=interaction.user.id),
            ephemeral=True,
        )

    async def apply_vc_limit_from_modal(
        self,
        interaction: discord.Interaction,
        channel_id: int,
        new_limit: int | None,
    ) -> None:
        member, channel, error = self._get_control_channel(interaction, channel_id)
        if error or member is None or channel is None:
            await send_or_followup(interaction, content='❌ {0}'.format(error or wording_text(interaction.user, '搵唔到你目前嘅小隊 call。')), ephemeral=True)
            return

        if not user_can_change_vc_limit(member):
            await send_or_followup(interaction, content=wording_text(interaction.user, "❌ 呢個功能只限 **Lv 15 或以上會員** 使用。\n\n"
                "你目前未擁有 Lv 15+ 會員身份。\n"
                "可以參與聊天、語音及 Bot 活動提升會員等級；用「我的會員卡」查看進度，升到 Lv 15 後再使用呢個功能。"),
                ephemeral=True,
            )
            return

        min_limit = get_vc_limit_min()
        max_limit = get_vc_limit_max()
        if new_limit is None or new_limit < min_limit or new_limit > max_limit:
            await send_or_followup(interaction, content='❌ 請輸入 `{0}` 至 `{1}{2}'.format(min_limit, max_limit, wording_text(interaction.user, '` 之間嘅人數上限。')),
                ephemeral=True,
            )
            return

        current_members = len(channel.members)
        if new_limit < current_members:
            await send_or_followup(interaction, content=f"❌ 目前房內已有 `{current_members}` 人，不能把上限改成 `{new_limit}`。",
                ephemeral=True,
            )
            return

        old_limit = channel.user_limit or 0
        if old_limit == new_limit:
            await send_or_followup(interaction, content='{0}{1}` 人上限。'.format(wording_text(interaction.user, 'ℹ️ 呢間小隊 call 目前已經係 `'), new_limit),
                ephemeral=True,
            )
            return

        if not user_bypasses_vc_limit_cooldown(member):
            now = time.time()
            user_last = VC_LIMIT_USER_COOLDOWNS.get(member.id, 0.0)
            channel_last = VC_LIMIT_CHANNEL_COOLDOWNS.get(channel.id, 0.0)

            user_retry = get_vc_limit_user_cooldown_seconds() - (now - user_last)
            channel_retry = get_vc_limit_channel_cooldown_seconds() - (now - channel_last)
            retry = max(user_retry, channel_retry)

            if retry > 0:
                await send_or_followup(interaction, content='{0}{1}` 後再試。'.format(wording_text(interaction.user, '⏳ 呢個功能剛剛使用過，請等 `'), format_seconds(retry)),
                    ephemeral=True,
                )
                return

        with claim_action("vc-edit", channel.id) as claimed:
            if not claimed:
                await send_or_followup(interaction, content="房間設定正在更新，請稍候。", ephemeral=True)
                return
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await channel.edit(user_limit=new_limit, reason=f"Temp VC limit changed by {member} ({member.id})")
            except discord.Forbidden:
                await send_or_followup(interaction, content="❌ 修改失敗：Bot 缺少 `Manage Channels` 權限。", ephemeral=True)
                return
            except discord.HTTPException as exc:
                await send_or_followup(interaction, content=f"❌ 修改失敗：Discord API 錯誤 `{type(exc).__name__}`。", ephemeral=True)
                return

            if not user_bypasses_vc_limit_cooldown(member):
                now = time.time()
                VC_LIMIT_USER_COOLDOWNS[member.id] = now
                VC_LIMIT_CHANNEL_COOLDOWNS[channel.id] = now

            await send_or_followup(interaction,
                content=f"✅ 已更新小隊 call 人數上限：`{old_limit or '無限制'}` → `{new_limit}`",
                ephemeral=True,
            )

    async def delete_temp_vc_from_control(self, interaction: discord.Interaction, channel_id: int) -> None:
        member, channel, error = self._get_control_channel(interaction, channel_id)
        if error or member is None or channel is None:
            await interaction.response.send_message('❌ {0}'.format(error or wording_text(interaction.user, '搵唔到你目前嘅小隊 call。')), ephemeral=True)
            return

        if len(channel.members) != 1 or channel.members[0].id != member.id:
            await interaction.response.send_message(
                '{0}{1}`'.format(wording_text(interaction.user, '❌ 呢間小隊 call 仲有其他成員。\n\n請等到房內只剩你一個人，或者先叫其他成員離開後再刪除。\n目前房內人數：`'), len(channel.members)),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self._teardown_temp_vc(channel)
        except discord.HTTPException:
            await interaction.edit_original_response(content="刪除失敗，房間仍保留，請稍後再試。")
            return
        await interaction.edit_original_response(content=wording_text(interaction.user, "✅ 已刪除你目前嘅小隊 call。"))

    async def open_admin_teardown_panel(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await _send_interaction_message(interaction, "❌ 只可在伺服器使用。", ephemeral=True)
            return

        if not isinstance(interaction.user, discord.Member) or not user_can_admin_teardown(interaction.user):
            await _send_interaction_message(
                interaction,
                "❌ 你需要 Admin / Mod / Manage Channels 權限先可以使用 VC Teardown。",
                ephemeral=True,
            )
            return

        channels = await self.get_all_temp_vcs(interaction.guild)
        if not channels:
            await _send_interaction_message(interaction, _build_admin_teardown_panel_message(channels, wording_member=interaction.user), ephemeral=True)
            return

        await _send_interaction_message(
            interaction,
            _build_admin_teardown_panel_message(channels, wording_member=interaction.user),
            view=AdminTempVCSelectView(self, owner_id=interaction.user.id, channels=channels),
            ephemeral=True,
        )

    async def teardown_temp_vc_from_menu(self, interaction: discord.Interaction) -> None:
        """Admin Tool entrypoint. Opens dropdown + confirm flow instead of direct deletion."""
        await self.open_admin_teardown_panel(interaction)

    def _current_hub(self, member: discord.Member, hub_id: int, category_id: int) -> discord.VoiceChannel | None:
        # VoiceState is mutable. Compare against the entry IDs captured before waiting.
        voice = member.voice
        if self._unloading or not voice or not voice.channel or voice.channel.id != hub_id:
            return None
        hub = member.guild.get_channel(hub_id)
        if (not _is_hub_channel(hub) or is_temp_vc_id(hub_id) or hub.category_id != category_id
                or hub.category is None or hub.category.id != category_id):
            return None
        if lounge := lounge_voice.for_channel(hub):
            current = member.guild.get_member(member.id)
            if (not lounge.allows(hub, current) or not current.voice
                    or getattr(current.voice.channel, 'id', None) != hub_id):
                return None
        elif central_voice.requires_binding(hub):
            current = member.guild.get_member(member.id)
            if (not central_voice.entry_game(hub, current) or not current.voice
                    or getattr(current.voice.channel, 'id', None) != hub_id):
                return None
        return hub

    def _can_move_from_hub(
        self, member: discord.Member, hub_id: int, category_id: int, room: discord.VoiceChannel | None,
    ) -> bool:
        hub = self._current_hub(member, hub_id, category_id)
        if (not hub or not isinstance(room, discord.VoiceChannel) or room.guild.id != member.guild.id
                or _is_hub_channel(room) or not is_temp_vc_id(room.id)
                or tempvc_storage.creator_id(room.id) != member.id):
            return False
        if lounge := lounge_voice.for_channel(hub):
            return (lounge.room_matches(room)
                    and central_voice.can_join(room, member.guild.get_member(member.id)))
        if central_voice.requires_binding(hub):
            return (central_voice.room_game(room) == central_voice.hub_game(hub)
                    and central_voice.can_join(room, member.guild.get_member(member.id)))
        if room.category_id != category_id or central_voice.requires_binding(room):
            return False
        perms = room.permissions_for(member)
        return perms.view_channel and perms.connect

    async def _create_temp_vc_for_member(
        self,
        member: discord.Member,
        source_channel: discord.VoiceChannel,
        *,
        visit: tuple[int, discord.VoiceState] | None = None,
    ) -> Optional[discord.VoiceChannel]:
        guild = member.guild
        hub_id = source_channel.id
        category = source_channel.category
        if category is None:
            return None
        hub_category_id = category.id
        game = central_voice.hub_game(source_channel)
        if lounge := lounge_voice.for_channel(source_channel):
            if source_channel.id != lounge.hub or not self._current_hub(member, hub_id, hub_category_id):
                return None
            # Keep the original public category inheritance, never the shared game ACL.
            category = guild.get_channel(lounge.category)
        elif not game and central_voice.requires_binding(source_channel):
            return None
        try:
            category, vc_name, kwargs, chat_id = _creation_options(guild, category, game)
        except ValueError:
            return None

        default_limit = get_auto_vc_user_limit()
        if default_limit is not None:
            kwargs["user_limit"] = default_limit

        try:
            ch = await guild.create_voice_channel(
                vc_name,
                category=category,
                reason=f"Auto create temp VC for {member} via hub channel",
                **kwargs,
            )
        except discord.Forbidden:
            log.error("Missing permission to create automatic temp VC: member=%s", member.id)
            return None
        except Exception:
            log.exception("Failed to create automatic temp VC: member=%s", member.id)
            return None

        try:
            track_temp_vc(ch.id, guild_id=guild.id, creator_id=member.id, chat_id=chat_id)
        except Exception:
            await ch.delete(reason="Could not persist temp VC ownership")
            raise
        self._arm_room_menu(ch, member.id, game)
        log.info("Created automatic temp VC: channel=%s member=%s hub=%s", ch.id, member.id, source_channel.id)
        await _try_order_temp_channels(guild, category.id if category else None)

        if visit is not None:
            # The HTTP response may resume before already dispatched leave /
            # return callbacks. Let those invalidate this visit before moving.
            await asyncio.sleep(0)
        # Creation and ordering both yield. Use the current destination, not a
        # potentially stale object from the create response.
        current_room = guild.get_channel(ch.id)
        if ((visit is not None and self._hub_visits.get((guild.id, member.id)) is not visit)
                or not self._can_move_from_hub(member, hub_id, hub_category_id, current_room)):
            await self._schedule_cleanup(ch, force=False)
            return ch
        try:
            await member.move_to(current_room, reason="Moved to newly auto-created temp VC")
        except discord.Forbidden:
            log.error("Missing permission to move member into temp VC: member=%s channel=%s", member.id, ch.id)
            await self._schedule_cleanup(ch, force=False)
            return ch
        except Exception:
            log.exception("Failed to move member into temp VC: member=%s channel=%s", member.id, ch.id)
            await self._schedule_cleanup(ch, force=False)
            return ch

        cancel_delete_task(ch.id)
        return ch

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        await self.on_resumed()
        if self._bootstrapped:
            return

        self._bootstrapped = True

        for guild in self.bot.guilds:
            try:
                for channel_id in getattr(config, "TEMP_VC_LEGACY_CHANNEL_IDS", []):
                    channel = guild.get_channel(channel_id)
                    if isinstance(channel, discord.VoiceChannel) and not _is_hub_channel(channel):
                        track_temp_vc(channel.id, guild_id=guild.id)
                ids = await bootstrap_track_temp_vcs(guild, name_prefixes=get_name_prefixes())
                async with shared_async_lock("voice-create", guild.id):
                    for category_id in {ch.category_id for ch in guild.voice_channels if _is_hub_channel(ch)}:
                        await _try_order_temp_channels(guild, category_id)
                for cid in ids:
                    ch = guild.get_channel(cid)
                    if ch is None:
                        try:
                            ch = await guild.fetch_channel(cid)
                        except discord.NotFound:
                            untrack_temp_vc(cid)
                            continue
                        except Exception:
                            log.exception("Failed to fetch temp VC during bootstrap: channel=%s", cid)
                            continue

                    if isinstance(ch, discord.VoiceChannel) and is_temp_vc_id(ch.id):
                        intent = self._community_names.get(ch.id)
                        if intent and ch.id not in self._mode_tasks:
                            self._mode_names[ch.id] = intent['community_name'] if intent['community_name'] is not None else intent['original_name']
                            self._mode_tasks[ch.id] = asyncio.create_task(self._apply_mode_name(ch))
                        await self._recover_cleanup(ch)
            except Exception:
                log.exception("Temp VC bootstrap failed: guild=%s", guild.id)

        interval = get_sweep_interval_seconds()
        if interval > 0:
            self._sweeper_task = asyncio.create_task(self._sweeper_loop(interval))
            log.info("Temp VC safety sweeper started: interval=%s", interval)
        else:
            log.info("Temp VC safety sweeper disabled")

    async def _sweeper_loop(self, interval: float) -> None:
        await self.bot.wait_until_ready()

        while not self.bot.is_closed():
            try:
                await asyncio.sleep(interval)
                for guild in self.bot.guilds:
                    try:
                        ids = await bootstrap_track_temp_vcs(guild, name_prefixes=get_name_prefixes())
                        for cid in ids:
                            ch = guild.get_channel(cid)
                            if ch is None:
                                try:
                                    ch = await guild.fetch_channel(cid)
                                except discord.NotFound:
                                    untrack_temp_vc(cid)
                                    continue
                                except Exception:
                                    continue

                            if isinstance(ch, discord.VoiceChannel) and is_temp_vc_id(ch.id) and len(ch.members) == 0:
                                await self._recover_cleanup(ch)
                    except Exception:
                        log.exception("Temp VC sweep failed: guild=%s", guild.id)
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("Temp VC sweeper loop failed")

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if after.channel and getattr(before.channel, "id", None) != after.channel.id:
            self._music_idle_since.pop(after.channel.id, None)
        lease = self._access.live or self._access.granting
        if (lease and member.guild.id == config.GUILD_ID
                and member.id in (lease.owner, JOCKIE_MUSIC_ID)):
            # discord.py reuses "after" across queued moves. The independent
            # "before" snapshot reveals a round trip even if both end here.
            origin = getattr(before.channel, 'id', None)
            here = getattr(after.channel, 'id', None) == lease.room_id
            # The watchdog may see the first join in cache before dispatch.
            deadline = room_music.MAX_SECONDS if lease.joined else room_music.JOIN_SECONDS
            if (member.id == JOCKIE_MUSIC_ID and not lease.join_event_seen and origin is None
                    and here and time.monotonic() - lease.started < deadline):
                lease.join_event_seen = True
                lease.joined = True
            elif origin != lease.room_id or not here:
                self._access.interrupted = True
                if self._access.live is lease:
                    await self._access.check(member.guild, lease)
        if member.bot:
            if (not self._unloading and member.id == JOCKIE_MUSIC_ID and layout_for(member.guild)
                    and getattr(before.channel, "id", None) != getattr(after.channel, "id", None)):
                if _tracked_music_room(after.channel):
                    self._music_rooms.add(after.channel.id)
                    cancel_delete_task(after.channel.id)
                if _tracked_music_room(before.channel):
                    await self._after_music_change(member.guild, before.channel.id)
            return

        channel = after.channel
        category_id = channel.category_id if _is_hub_channel(channel) else None
        changed = getattr(before.channel, "id", None) != getattr(channel, "id", None)
        hub_id = channel.id if category_id is not None and changed else None
        key = (member.guild.id, member.id)
        if changed and before.channel and key in self._hub_visits:
            if self._hub_visits[key][0] == before.channel.id:
                del self._hub_visits[key]

        if before.channel and is_temp_vc_id(before.channel.id):
            if changed:
                self._cancel_room_menu(before.channel.id, member.id)
                room = member.guild.get_channel(before.channel.id)
                if (_tracked_music_room(room) and not member.guild.unavailable
                        and not self._voice_gap.is_set()
                        and (set(room.voice_states) == {JOCKIE_MUSIC_ID}
                             or (not room.voice_states and _music_exception(room)))):
                    self._music_rooms.add(room.id)
                    self._music_idle_since[room.id] = time.monotonic()
            await self._schedule_cleanup(before.channel, force=True)

        if channel and is_temp_vc_id(channel.id):
            cancel_delete_task(channel.id)
            if changed:
                self._queue_room_menu(member, channel.id, before)

        if hub_id is None or category_id is None:
            return

        if central_voice.requires_binding(channel):
            # discord.py snapshots before per event but mutates after in place.
            # A room -> hub return can arrive before the previous move is handled.
            previous = self._hub_visits.get(key)
            if previous and previous[0] == hub_id and previous[1] is before:
                return
            if not self._current_hub(member, hub_id, category_id):
                return
            visit = (hub_id, before)
            self._hub_visits[key] = visit
            # Several queued callbacks may see the same final destination. Let
            # the latest one claim this visit before starting a Discord request.
            await asyncio.sleep(0)
            async with shared_async_lock("voice-create", member.guild.id):
                hub = self._current_hub(member, hub_id, category_id)
                if self._hub_visits.get(key) is not visit or not hub:
                    return
                created = await self._create_temp_vc_for_member(member, hub, visit=visit)
            if created is None and self._hub_visits.get(key) is visit:
                await self._notify_create_failure(member)
            return

        if member.id not in self._creating_for_members:
            with claim_action("vc-create", member.guild.id, member.id) as claimed:
                if not claimed:
                    return
                self._creating_for_members.add(member.id)
                try:
                    async with shared_async_lock("voice-create", member.guild.id):
                        if not self._current_hub(member, hub_id, category_id):
                            return
                        try:
                            room = await self._find_owned_room(member.guild, member.id)
                        except discord.HTTPException:
                            # An inconclusive lookup is not evidence that the old room is gone.
                            log.warning("Could not verify existing temp VC for hub=%s", hub_id)
                            return
                        if room is not None:
                            # Ownership is guild-wide. An existing room in another
                            # game must neither move the member nor cause a second room.
                            room = member.guild.get_channel(room.id) or room
                            if self._can_move_from_hub(member, hub_id, category_id, room):
                                await member.move_to(room, reason="Reuse existing small-team room")
                            return
                        hub = self._current_hub(member, hub_id, category_id)
                        # Only a confirmed 404 clears an old mapping. A channel
                        # of another type still occupies the owner's room slot.
                        if hub is None or tempvc_storage.owned_ids(member.guild.id, member.id):
                            return
                        created = await self._create_temp_vc_for_member(member, hub)
                    if created is None:
                        await self._notify_create_failure(member)
                finally:
                    self._creating_for_members.discard(member.id)

    @staticmethod
    async def _notify_create_failure(member: discord.Member) -> None:
        try:
            await member.send("暫時開唔到語音房，請通知管理員檢查權限。")
        except discord.HTTPException:
            log.debug("Could not DM member after temp VC creation failure")

    @app_commands.command(name="vc_new", description="建立一個臨時語音房（空房 120 秒自動刪除）")
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.describe(name="語音房名稱（可選）", limit="人數上限（可選；不填＝32）")
    async def vc_new(self, inter: discord.Interaction, name: Optional[str] = None, limit: Optional[int] = None) -> None:
        await self._create_default_room(inter, name=name, limit=limit)

    @app_commands.command(name="vc_teardown", description="Admin/Helper：選擇並刪除由 Bot 建立的臨時語音房")
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    async def vc_teardown(self, inter: discord.Interaction) -> None:
        await self.open_admin_teardown_panel(inter)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TempVC(bot))
