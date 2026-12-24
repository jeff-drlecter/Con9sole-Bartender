"""One self-grant per member, including across rejoins and process restarts."""
import asyncio
from contextlib import closing
from datetime import datetime
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple
from weakref import WeakValueDictionary

import discord

import config
from core.card_navigation import open_card_menu
from core.sqlite_storage import connect_sqlite
from core.ui import SafeView
from features.first_72h import FIRST_GAME_LABEL, first_game_steps, in_first_72h
from features.helper_notice import HelperNotice
from features.language_preferences import language
from features.notification_words import text
from features.welcome_game_id import offer_riot_id
from core.storage_paths import STATS_DB
from features.role_audit_reason import encode_role_audit_reason

VERIFY_BUTTON = 'entry:verify:v1'
APPROVED_ROLE_ID = 1279040517451022419
REVIEW = '請找 Helper 覆核你的會員驗證。'
STAFF_REVIEW = '這位成員已有驗證紀錄，請交由管理員覆核。'
UNAVAILABLE = '暫時無法確認驗證設定或權限，請找 Helper。'
RULES = '請先完成 Discord 入群守則確認，再按「我是人類」。'
WELCOME_ONLY = '請在新人頻道的歡迎卡按「我是人類」。'
NO_SCREENING = '社群的入群守則確認暫時無法使用，請找 Helper。'
NO_CHANNEL = '請在可查看的社群文字頻道使用。'
GRANTED = '已完成會員驗證，你可以使用完整會員功能。'
ALREADY = '你已經有會員驗證，可以使用完整會員功能。'
HK_COPY = {
    REVIEW: '請搵 Helper 覆核你嘅會員驗證。',
    UNAVAILABLE: '暫時確認唔到驗證設定或權限，請搵 Helper。',
    RULES: '請先確認 Discord 入群守則，再撳「我是人類」。',
    WELCOME_ONLY: '請喺新人頻道嘅歡迎卡撳「我是人類」。',
    NO_SCREENING: '社群嘅入群守則確認暫時未能使用，請搵 Helper。',
    NO_CHANNEL: '請喺你睇到嘅社群文字頻道使用。',
    GRANTED: '已完成會員驗證，可以用齊會員功能。',
    ALREADY: '你已經有會員驗證，可以用齊會員功能。',
}
# Treat future/unknown bits as unsafe by default, including channel overwrites.
MEMBER_PERMISSIONS = discord.Permissions(
    view_channel=True, read_message_history=True, send_messages=True,
    add_reactions=True, embed_links=True, attach_files=True, external_emojis=True, send_tts_messages=True,
    external_stickers=True, send_messages_in_threads=True, create_public_threads=True,
    create_private_threads=True, use_application_commands=True, use_embedded_activities=True,
    connect=True, speak=True, stream=True, use_voice_activation=True, request_to_speak=True,
    use_soundboard=True, use_external_sounds=True, send_voice_messages=True, send_polls=True,
    use_external_apps=True, change_nickname=True, create_instant_invite=True, bypass_slowmode=True,
)


class CheckFailed(Exception):
    """A private, member-facing outcome without operational details."""


def remember(member_id):
    """Commit before any role write. A crash or uncertain result requires staff review."""
    with connect_sqlite(STATS_DB) as db:
        db.execute('CREATE TABLE IF NOT EXISTS welcome_verification_used '
                   '(member_id INTEGER PRIMARY KEY)')
        return db.execute('INSERT OR IGNORE INTO welcome_verification_used VALUES (?)',
                          (member_id,)).rowcount == 1


def remembered(member_id):
    """Inspect the durable hold without creating a database or changing its schema."""
    path = Path(STATS_DB)
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                          "AND name='welcome_verification_used'").fetchone():
            return False
        return db.execute('SELECT 1 FROM welcome_verification_used WHERE member_id=?',
                          (member_id,)).fetchone() is not None


async def safe_grant_channels(guild, channel, role):
    # Raw overwrites retain permissions on channel types unknown to discord.py.
    channels = await guild._state.http.get_all_guild_channels(guild.id)
    if not any(int(row['id']) == channel.id for row in channels):
        raise CheckFailed(UNAVAILABLE)
    for row in channels:
        if int(row.get('guild_id', guild.id)) != guild.id:
            raise CheckFailed(UNAVAILABLE)
        for overwrite in row.get('permission_overwrites', []):
            if (int(overwrite['id']) == role.id and
                    (overwrite['type'] != 0 or int(overwrite['allow']) & ~MEMBER_PERMISSIONS.value)):
                raise CheckFailed(UNAVAILABLE)


def staff_role(role):
    return (role.id in {*config.HELPER_ROLE_IDS, *config.ADMIN_ROLE_IDS, config.MOD_ROLE_ID}
            or role.name.strip().casefold() in {n.strip().casefold() for n in config.HELPER_ROLE_NAMES})


def staff_member(member):
    p = member.guild_permissions
    return (p.administrator or p.manage_guild or p.manage_roles or p.moderate_members
            or p.ban_members or p.kick_members or p.manage_channels or p.manage_messages
            or any(staff_role(role) for role in member.roles))


async def screening_member(guild, member_id):
    # discord.py Member.pending defaults to False when Discord omits the field.
    # Only an explicit REST value can authorize this role grant.
    data = await guild._state.http.get_member(guild.id, member_id)
    if data.get('pending') is not False or type(data.get('flags')) is not int:
        raise CheckFailed(RULES)
    member = discord.Member(data=data, guild=guild, state=guild._state)
    if member.id != member_id or member.bot or member.flags.bypasses_verification:
        raise CheckFailed(RULES)
    return member


def safe_role(guild):
    role = guild.get_role(config.VERIFIED_ROLE_ID)
    if (not role or role.id != APPROVED_ROLE_ID or role.guild.id != config.GUILD_ID
            or role.is_default() or role.managed or staff_role(role)
            or role.permissions.value & ~MEMBER_PERMISSIONS.value):
        raise CheckFailed(UNAVAILABLE)
    return role


def require_resolved_roles(member):
    # Member.roles silently skips IDs absent from its guild snapshot. A role
    # created between REST requests must not disappear from a hierarchy check.
    if not member.guild.default_role or any(member.guild.get_role(r) is None for r in member._roles):
        raise CheckFailed(UNAVAILABLE)


class SelfVerification(NamedTuple):
    message: str
    joined_at: datetime


class _StaffCheck(NamedTuple):
    target: discord.Member
    role: discord.Role
    actor_id: int
    actor_kind: str
    destination: discord.TextChannel | None


class StaffGrant(NamedTuple):
    target: discord.Member
    notice: HelperNotice | None


class VerifiedSteps(SafeView):
    """Private shortcuts only. The destination still checks the current interaction."""
    def __init__(self, owner, hk, *, newcomer=False):
        super().__init__(timeout=180)
        self.owner = owner
        if hk:
            self.play.label = '搵隊友'
        if newcomer:
            self.play.style = discord.ButtonStyle.secondary
            self.first_game.style = discord.ButtonStyle.primary

    async def interaction_check(self, i):
        if (i.user.id == self.owner and not i.user.bot and i.guild_id == config.GUILD_ID
                and i.channel_id == config.WELCOME_CHANNEL_ID and i.channel is not None):
            permissions = i.channel.permissions_for(i.user)
            if permissions.view_channel and permissions.read_message_history:
                return True
        await i.response.send_message(text(i.user, 'denied'), ephemeral=True)
        return False

    @discord.ui.button(label='找隊友', emoji='🎮', style=discord.ButtonStyle.primary)
    async def play(self, i, button):
        plans = i.client.get_cog('SquadPlans')
        if plans is None:
            await i.response.send_message(text(i.user, 'unavailable'), ephemeral=True)
            return
        await plans.menu_entry(i)

    @discord.ui.button(label='今晚有空', emoji='🌙')
    async def tonight(self, i, button):
        plans = i.client.get_cog('SquadPlans')
        if plans is None:
            await i.response.send_message(text(i.user, 'unavailable'), ephemeral=True)
            return
        await plans.tonight_entry(i)

    @discord.ui.button(label=FIRST_GAME_LABEL, emoji='🌱', row=1)
    async def first_game(self, i, button):
        from features.club_hub import with_plans
        from features.club_live import open_live
        await with_plans(i, open_live, beginner=True, verified_guide=True)

    @discord.ui.button(label='主選單', emoji='🍸')
    async def menu(self, i, button):
        await open_card_menu(i)


class WelcomeVerification:
    def __init__(self):
        self.locks = WeakValueDictionary()

    async def staff_candidate(self, interaction, message_id: int) -> discord.Member:
        """Read-only preview of the exact newcomer named by a genuine welcome."""
        check = await self._staff_check(interaction, message_id)
        return check.target

    async def staff_grant(self, interaction, message_id: int, expected_target_id: int) -> StaffGrant:
        """Fresh confirmation, serialized with self-grants and revocations."""
        if type(expected_target_id) is not int or expected_target_id <= 0:
            raise CheckFailed(WELCOME_ONLY)
        async with self.locks.setdefault(expected_target_id, asyncio.Lock()):
            check = await self._staff_check(interaction, message_id)
            target = check.target
            if target.id != expected_target_id:
                raise CheckFailed(WELCOME_ONLY)
            reason = encode_role_audit_reason(check.actor_id, check.actor_kind, 'verification_grant')
            if not await asyncio.to_thread(remember, target.id):
                raise CheckFailed(STAFF_REVIEW)
            await target.add_roles(check.role, reason=reason, atomic=True)
            notice = None
            if check.actor_kind == 'helper' and check.destination is not None:
                notice = HelperNotice(STATS_DB, check.destination, check.actor_id, target.id)
            return StaffGrant(target, notice)

    async def _staff_check(self, interaction, message_id) -> _StaffCheck:
        if (interaction.guild_id != config.GUILD_ID or not interaction.guild
                or interaction.guild.id != config.GUILD_ID or interaction.user.bot):
            raise CheckFailed(UNAVAILABLE)
        if (interaction.channel_id != config.WELCOME_CHANNEL_ID
                or type(message_id) is not int or message_id <= 0):
            raise CheckFailed(WELCOME_ONLY)
        guild = await interaction.client.fetch_guild(config.GUILD_ID, with_counts=False)
        if (guild.id != config.GUILD_ID or not guild.owner_id or guild.unavailable
                or 'MEMBER_VERIFICATION_GATE_ENABLED' not in guild.features):
            raise CheckFailed(UNAVAILABLE)
        role = safe_role(guild)
        channel = await guild.fetch_channel(config.WELCOME_CHANNEL_ID)
        if (not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id
                or channel.id != config.WELCOME_CHANNEL_ID):
            raise CheckFailed(WELCOME_ONLY)
        actor = await guild.fetch_member(interaction.user.id)
        require_resolved_roles(actor)
        if actor.id != interaction.user.id or actor.bot or actor.pending or actor.is_timed_out():
            raise CheckFailed(UNAVAILABLE)
        p = channel.permissions_for(actor)
        helper_roles = [r for r in actor.roles if r.id in config.HELPER_ROLE_IDS]
        admin = actor.guild_permissions.administrator or actor.guild_permissions.manage_guild
        if not (admin or helper_roles) or not p.view_channel or not p.read_message_history:
            raise CheckFailed('只限可以查看歡迎訊息的社群 Helper 或管理員確認會員驗證。')
        message = await channel.fetch_message(message_id)
        header = re.match(r'🎉 歡迎 <@([1-9][0-9]*)> 加入 \*\*', message.content)
        has_button = any(
            isinstance(item, discord.Button) and item.custom_id == VERIFY_BUTTON and not item.disabled
            for row in message.components for item in getattr(row, 'children', ())
        )
        if (message.id != message_id or message.author.id != interaction.client.user.id
                or message.webhook_id is not None or not header or not has_button):
            raise CheckFailed(WELCOME_ONLY)
        target = await screening_member(guild, int(header[1]))
        require_resolved_roles(target)
        authority = actor.top_role if admin else max(helper_roles)
        if (target.id in {guild.owner_id, actor.id} or staff_member(target)
                or target.is_timed_out() or (actor.id != guild.owner_id and
                    any(r >= authority for r in target.roles if r != role))):
            raise CheckFailed('這位成員不適用於 Helper 歡迎驗證。')
        if (target.joined_at is None or not isinstance(message.created_at, datetime)
                or message.created_at.tzinfo is None or message.created_at < target.joined_at):
            raise CheckFailed('請使用這位成員今次加入社群的歡迎訊息。')
        bot = await guild.fetch_member(interaction.client.user.id)
        require_resolved_roles(bot)
        if (bot.id != interaction.client.user.id or not bot.bot or not bot.guild_permissions.manage_roles
                or role >= bot.top_role or target.top_role >= bot.top_role):
            raise CheckFailed(UNAVAILABLE)
        await safe_grant_channels(guild, channel, role)
        if role in target.roles:
            raise CheckFailed('這位成員已經有會員驗證。')
        if await asyncio.to_thread(remembered, target.id):
            raise CheckFailed(STAFF_REVIEW)
        # Missing permission to post must not prevent an otherwise valid grant.
        posting = channel.permissions_for(bot)
        destination = channel if posting.view_channel and posting.send_messages else None
        return _StaffCheck(target, role, actor.id, 'admin' if admin else 'helper', destination)

    async def respond(self, interaction, target_id=None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        view = None
        newcomer = False
        hk = language(interaction.user) == "hk"
        try:
            if (interaction.guild_id != config.GUILD_ID or not interaction.guild
                    or interaction.guild.id != config.GUILD_ID or interaction.user.bot):
                raise CheckFailed(UNAVAILABLE)
            member_id = interaction.user.id if target_id is None else target_id
            async with self.locks.setdefault(member_id, asyncio.Lock()):
                result = await self.change(interaction, target_id)
        except CheckFailed as exc:
            content = str(exc)
        except (discord.DiscordException, OSError, sqlite3.Error, KeyError, ValueError, TypeError):
            content = UNAVAILABLE
        else:
            if isinstance(result, SelfVerification):
                content = result.message
                newcomer = in_first_72h(result.joined_at)
            else:
                content = result
            if target_id is None:
                view = VerifiedSteps(interaction.user.id, hk, newcomer=newcomer)
        if hk:
            content = HK_COPY.get(content, content)
        if view is not None:
            if newcomer:
                content += '\n' + first_game_steps(hk=hk, verified_guide=True)
            else:
                content += ('\n去 <id:customize> 揀遊戲，再撳「今晚有空」私下睇有位嘅局。唔會自動報名或通知人。' if hk else
                            '\n到 <id:customize> 選擇遊戲，再按「今晚有空」私下查看有名額的約局。不會自動報名或通知其他人。')
            content = await offer_riot_id(interaction, view, content, hk)
        await interaction.edit_original_response(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())

    async def change(self, interaction, target_id):
        grant = target_id is None
        if grant and (interaction.channel_id != config.WELCOME_CHANNEL_ID or not interaction.message):
            raise CheckFailed(WELCOME_ONLY)
        guild = await interaction.client.fetch_guild(config.GUILD_ID, with_counts=False)
        if guild.id != config.GUILD_ID or not guild.owner_id or guild.unavailable:
            raise CheckFailed(UNAVAILABLE)
        if grant and 'MEMBER_VERIFICATION_GATE_ENABLED' not in guild.features:
            raise CheckFailed(NO_SCREENING)

        # The REST guild already contains fresh roles. Channels and members fetched
        # from this object therefore also resolve permissions against those roles.
        role = safe_role(guild)
        channel = await guild.fetch_channel(interaction.channel_id)
        if (not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id
                or channel.id != interaction.channel_id):
            raise CheckFailed(NO_CHANNEL)

        if grant:
            message = await channel.fetch_message(interaction.message.id)
            has_button = any(
                isinstance(item, discord.Button) and item.custom_id == VERIFY_BUTTON and not item.disabled
                for row in message.components for item in getattr(row, 'children', ())
            )
            if (message.author.id != interaction.client.user.id or message.webhook_id is not None
                    or not has_button or not re.match(r'🎉 歡迎 <@[0-9]+> 加入 \*\*', message.content)):
                raise CheckFailed(WELCOME_ONLY)
            await safe_grant_channels(guild, channel, role)

        bot = await guild.fetch_member(interaction.client.user.id)
        require_resolved_roles(bot)
        if (bot.id != interaction.client.user.id or not bot.bot or not bot.guild_permissions.manage_roles
                or role >= bot.top_role):
            raise CheckFailed(UNAVAILABLE)
        if grant:
            actor = await screening_member(guild, interaction.user.id)
        else:
            actor = await guild.fetch_member(interaction.user.id)
        require_resolved_roles(actor)
        if actor.id != interaction.user.id or actor.bot or actor.pending or actor.is_timed_out():
            raise CheckFailed(UNAVAILABLE)
        p = channel.permissions_for(actor)
        if not p.view_channel or not p.read_message_history:
            raise CheckFailed(UNAVAILABLE)

        if grant:
            target = actor
            if target.joined_at is None:
                raise CheckFailed(UNAVAILABLE)
            if role in target.roles:
                await asyncio.to_thread(remember, target.id)
                return SelfVerification(ALREADY, target.joined_at)
        else:
            helper_roles = [r for r in actor.roles if r.id in config.HELPER_ROLE_IDS]
            admin = actor.guild_permissions.administrator or actor.guild_permissions.manage_guild
            if not (admin or helper_roles):
                raise CheckFailed('只限社群 Helper 或管理員撤回會員驗證。')
            target = await guild.fetch_member(target_id)
            require_resolved_roles(target)
            authority = actor.top_role if admin else max(helper_roles)
            if (target.id != target_id or target.bot or target.id in {guild.owner_id, actor.id}
                    or staff_member(target) or (actor.id != guild.owner_id and
                        any(r >= authority for r in target.roles if r != role))):
                raise CheckFailed('呢個成員唔適用於 Helper 撤回驗證。')

        if target.id == guild.owner_id or target.top_role >= bot.top_role:
            raise CheckFailed(UNAVAILABLE)
        if grant:
            if not await asyncio.to_thread(remember, target.id):
                raise CheckFailed(REVIEW)
            reason = encode_role_audit_reason(actor.id, 'self', 'verification_grant')
            await target.add_roles(role, reason=reason, atomic=True)
            return SelfVerification(GRANTED, target.joined_at)

        # Persist the hold even if the role was already manually removed or the
        # subsequent Discord response is lost. Staff can still restore it natively.
        await asyncio.to_thread(remember, target.id)
        if role in target.roles:
            reason = encode_role_audit_reason(actor.id, 'admin' if admin else 'helper', 'verification_revoke')
            await target.remove_roles(role, reason=reason, atomic=True)
        return '已停用呢位成員嘅自行驗證，並已撤回會員驗證身份組。'
