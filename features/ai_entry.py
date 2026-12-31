"""One explicitly installed, read-only entry. No questions, history or AI provider."""
import asyncio
import json

import discord

import config
from core.json_storage import atomic_write_json
from core.permissions import is_server_admin, is_verified_member
from core.private_source import Source, SourceUnavailable, fresh_access, fresh_channel
from core.storage_paths import DATA_DIR
from core.ui import SafeView
from features.language_preferences import language

RECEIPT = DATA_DIR / "ai_entry.json"
SERVICE = 1569957863462543401
NAMES = {"🤖｜ai-助手", "🤖｜ai助手", "🤖｜ai 助手"}
NONE = discord.AllowedMentions.none()
COPY = ("## 🤖 AI 助手\n"
        "AI 問答暫未開放。現在不接受提問，也不會派發或扣除 AI 點。\n"
        "選擇「我的錢包」查看兩種餘額，或查看「Booster 福利」。回覆只有你看得到。")
UNAVAILABLE = "暫時無法核實這張卡或你的查看權限。請重新開啟頻道。"
CHECK = "請先核對原卡及安裝紀錄，勿重複發送。"


def binding():
    try:
        row = json.loads(RECEIPT.read_bytes())
    except (OSError, ValueError):
        return None
    if (type(row) is dict and row.get('guild') == config.GUILD_ID
            and all(type(row.get(k)) is int and 0 < row[k] < 2**64 for k in ('channel', 'message'))):
        return row['channel'], row['message']
    return None


def destination(channel, cid):
    return (isinstance(channel, discord.TextChannel) and channel.type == discord.ChannelType.text
            and channel.guild.id == config.GUILD_ID and channel.id == cid
            and cid not in (config.GUIDE_CHANNEL_ID, config.DAILY_CHECKIN_CHANNEL_ID)
            and channel.category_id == SERVICE and not channel.is_nsfw()
            and channel.name.casefold() in NAMES)


def read_only(channel, bot_id):
    """Require an explicit private, no-post baseline and no competing writers."""
    default = channel.overwrites_for(channel.guild.default_role)
    writes = ('send_messages', 'create_public_threads', 'create_private_threads', 'send_messages_in_threads')
    if default.view_channel is not False or any(getattr(default, key) is not False for key in writes):
        return False
    for target, grant in channel.overwrites.items():
        if target.id == bot_id or (isinstance(target, discord.Role) and target.tags
                                   and target.tags.bot_id == bot_id):
            continue
        if any(getattr(grant, key) is True for key in writes):
            return False
    return True


def audience(channel, checkin, bot_id):
    """Only mirror explicit check-in readers. Never widen access via a member grant."""
    if (not isinstance(checkin, discord.TextChannel) or checkin.id != config.DAILY_CHECKIN_CHANNEL_ID
            or checkin.guild.id != config.GUILD_ID):
        return False
    readers = {t.id for t, p in checkin.overwrites.items()
               if isinstance(t, discord.Role) and p.view_channel is True}
    denied = {t.id for t, p in checkin.overwrites.items()
              if not isinstance(t, discord.Role) and p.view_channel is False}
    visible = set()
    for target, p in channel.overwrites.items():
        if target.id == bot_id or (isinstance(target, discord.Role) and target.tags
                                   and target.tags.bot_id == bot_id):
            continue
        if p.view_channel is True:
            if not isinstance(target, discord.Role) or target.managed:
                return False
            visible.add(target.id)
        elif p.view_channel is False and not isinstance(target, discord.Role):
            denied.discard(target.id)
    return bool(visible) and visible <= readers and not denied


def valid_card(message, bot, cid, mid):
    if (not message or message.id != mid or message.channel.id != cid
            or message.author.id != bot.id or message.webhook_id is not None or message.flags.ephemeral):
        return False
    if len(message.components) != 2 or any(
            not isinstance(row, discord.ActionRow) or len(row.children) != 2
            or not all(isinstance(c, discord.Button) for c in row.children) for row in message.components):
        return False
    controls = [(c.custom_id, c.disabled) for row in message.components for c in row.children]
    return controls == [('ai:new:v1', True), ('ai:list:v1', True),
                        ('ai:wallet:v1', False), ('ai:boost:v1', False)]


def ready_wallet(client):
    daily = client.get_cog('DailyCheckin')
    if getattr(daily, 'wallet', None) is None:
        return None
    from features.member_wallet import current
    wallet = current(client)
    return wallet if wallet is not None and wallet.points is None else None


def guide_hint(i, code):
    pair = binding()
    if (not pair or i.guild_id != config.GUILD_ID or i.user.pending or i.user.bot
            or not is_verified_member(i.user) or ready_wallet(i.client) is None):
        return ""
    channel = i.guild.get_channel(pair[0])
    checkin = i.guild.get_channel(config.DAILY_CHECKIN_CHANNEL_ID)
    if not destination(channel, pair[0]) or not checkin or not checkin.permissions_for(i.user).view_channel:
        return ""
    access = channel.permissions_for(i.user)
    if not access.view_channel or not access.read_message_history:
        return ""
    return (f"\n\n喺 <#{channel.id}> 撳「我的錢包」私下睇餘額。搵唔到卡可以改用「會員中心」。AI 問答暫未開放。"
            if code == "hk" else f"\n\n在 <#{channel.id}> 按「我的錢包」私下查看餘額。找不到卡片可改用「會員中心」。AI 問答暫未開放。")


async def authorized(i, *, private_source=None):
    pair = binding()
    if (not pair or i.guild_id != config.GUILD_ID or i.channel_id != pair[0]
            or i.type != discord.InteractionType.component or i.client.user is None):
        return None
    source = Source(i.user.id, i.guild_id, *pair)
    if private_source is None:
        if not valid_card(i.message, i.client.user, *pair):
            return None
    elif source != private_source or not i.message or not i.message.flags.ephemeral:
        return None
    try:
        # WalletButton owns the private interaction acknowledgement. Leave time for it.
        async with asyncio.timeout(2 if private_source else 7):
            member, channel, message = await source.resolve(i)
            if (member.id != i.user.id or member.pending or not is_verified_member(member)
                    or not destination(channel, pair[0]) or not read_only(channel, i.client.user.id)
                    or not valid_card(message, i.client.user, *pair)):
                return None
            checkin, _ = await fresh_channel(i.guild, config.DAILY_CHECKIN_CHANNEL_ID)
            if (checkin.id != config.DAILY_CHECKIN_CHANNEL_ID
                    or not checkin.permissions_for(member).view_channel or binding() != pair):
                return None
            return member
    except (SourceUnavailable, discord.HTTPException, OSError):
        return None


class PrivateWallet(SafeView):
    def __init__(self, i, wallet):
        super().__init__(timeout=120)
        self.source = Source(i.user.id, i.guild_id, i.channel_id, i.message.id)
        self.wallet = wallet

    @discord.ui.button(label="查看餘額")
    async def balance(self, i, button):
        member = await authorized(i, private_source=self.source)
        if self.is_finished() or member is None or ready_wallet(i.client) is not self.wallet:
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        from features.member_wallet import WalletButton
        await WalletButton(self.wallet, member.id, label=button.label, row=0).callback(i)


class Entry(SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="新對話", disabled=True, custom_id="ai:new:v1", row=0)
    async def new(self, i, button):
        await i.response.send_message("AI 問答暫未開放。", ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label="我的對話", disabled=True, custom_id="ai:list:v1", row=0)
    async def history(self, i, button):
        await i.response.send_message("AI 問答暫未開放。", ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label="我的錢包", style=discord.ButtonStyle.primary, custom_id="ai:wallet:v1", row=1)
    async def wallet(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        member = await authorized(i)
        wallet = ready_wallet(i.client) if member else None
        if wallet is None:
            return await i.edit_original_response(content=UNAVAILABLE, allowed_mentions=NONE)
        private = PrivateWallet(i, wallet)
        text = ("撳「查看餘額」睇你嘅俱樂部幣同 AI 點。唔會簽到或扣點。" if language(member) == 'hk'
                else "按「查看餘額」查看你的俱樂部幣和 AI 點。不會簽到或扣點。")
        await i.edit_original_response(content=text, view=private, allowed_mentions=NONE)

    @discord.ui.button(label="Booster 福利", custom_id="ai:boost:v1", row=1)
    async def boost(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        member = await authorized(i)
        text = UNAVAILABLE
        if member:
            text = ("**Booster 福利**\nAI 問答未開放，暫時未有 AI 點加碼。你唔需要為咗使用 AI 而加成。"
                    if language(member) == 'hk' else
                    "**Booster 福利**\nAI 問答尚未開放，目前沒有 AI 點加碼。你不需要為了使用 AI 而加成。")
        await i.edit_original_response(content=text, allowed_mentions=NONE)


async def install(i, confirm):
    """Called only under MemberEntry's installation lock. Never post on startup."""
    if (i.guild_id != config.GUILD_ID or i.guild is None or i.guild.id != config.GUILD_ID
            or confirm != str(i.channel_id) or i.client.user is None or RECEIPT.exists()
            or ready_wallet(i.client) is None):
        return CHECK
    try:
        admin = await i.guild.fetch_member(i.user.id)
        if admin.id != i.user.id or admin.bot or admin.pending or not is_server_admin(admin):
            return CHECK
        channel, _ = await fresh_channel(i.guild, i.channel_id)
        if not destination(channel, i.channel_id) or not read_only(channel, i.client.user.id):
            return CHECK
        perms = channel.permissions_for(i.guild.me)
        if not (perms.view_channel and perms.read_message_history and perms.send_messages):
            return CHECK
        checkin, _ = await fresh_channel(i.guild, config.DAILY_CHECKIN_CHANNEL_ID)
        admin, latest = await fresh_access(i.guild, i.user.id, i.channel_id)
        perms = latest.permissions_for(i.guild.me)
        if (not destination(latest, channel.id) or not read_only(latest, i.client.user.id)
                or not (perms.view_channel and perms.read_message_history and perms.send_messages)
                or not audience(latest, checkin, i.client.user.id)
                or admin.id != i.user.id or admin.pending
                or not is_server_admin(admin) or ready_wallet(i.client) is None):
            return CHECK
        async for _ in latest.history(limit=1):
            return CHECK
        # Reserve before sending, including when delivery or the final write is uncertain.
        with RECEIPT.open('x', encoding='utf-8') as f:
            json.dump({'guild': i.guild_id, 'channel': channel.id, 'message': None}, f)
        message = await latest.send(COPY, view=Entry(), silent=True,
                                    nonce=f'ai:{latest.id}', allowed_mentions=NONE)
        if not valid_card(message, i.client.user, latest.id, message.id):
            return CHECK
        atomic_write_json(RECEIPT, dict(guild=i.guild_id, channel=latest.id, message=message.id))
        return f"已建立 AI 助手入口。{message.jump_url}"
    except (OSError, discord.HTTPException, SourceUnavailable):
        return CHECK
