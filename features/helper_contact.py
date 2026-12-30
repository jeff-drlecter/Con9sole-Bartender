"""Member-initiated contact. Never copy input into a source-channel reply."""
import asyncio
import time
import unicodedata

import discord

import config
from core.private_source import SourceUnavailable, fresh_channel
from core.ui import SafeModal, SafeView
from features.language_preferences import language

KINDS = ('求助', '舉報', '建議')
DENIED = '目前無法確認權限或收件位置。請勿在公開頻道張貼私人資料。'
UNKNOWN = '暫時無法確認送達。請勿重複提交或公開問題內容。'
NONE = discord.AllowedMentions.none()


def valid_member(member, channel):
    if (member.guild.id != config.GUILD_ID or member.bot or member.pending
            or member.is_timed_out() or channel.guild.id != config.GUILD_ID
            or channel.is_nsfw() or (isinstance(channel, discord.Thread) and channel.is_private())):
        raise SourceUnavailable()
    return any(role.id == config.VERIFIED_ROLE_ID for role in member.roles)


async def receiver(i):
    from cogs.helper_sandbox import ROOM_ID
    cog = i.client.get_cog('HelperSandbox')
    if (i.guild_id != config.GUILD_ID or not i.guild or i.guild.id != config.GUILD_ID
            or not cog or not cog.enabled or getattr(cog.channel, 'id', None) != ROOM_ID
            or len(config.HELPER_ROLE_IDS) != 1):
        raise SourceUnavailable()
    channel, _ = await fresh_channel(i.guild, ROOM_ID)
    if (not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text
            or channel.id != ROOM_ID or channel.is_nsfw()):
        raise SourceUnavailable()
    guild = channel.guild
    role = guild.get_role(config.HELPER_ROLE_IDS[0])
    if (not role or role.id != config.HELPER_ROLE_IDS[0] or role.is_default() or role.managed or not guild.default_role
            or channel.permissions_for(guild.default_role).view_channel):
        raise SourceUnavailable()
    access = channel.permissions_for(role)
    if not (access.view_channel and access.read_message_history):
        raise SourceUnavailable()
    return channel, role


def same_owner(source, i):
    return (i.guild_id == source.guild == config.GUILD_ID and i.channel_id == source.channel
            and i.user.id == source.owner and not i.user.bot)


async def contact_panel(i, source, member, channel, back):
    try:
        if not same_owner(source, i):
            raise SourceUnavailable()
        if member.id != source.owner or channel.id != source.channel:
            raise SourceUnavailable()
        verified = valid_member(member, channel)
        await checked_mailbox(i)
    except (SourceUnavailable, discord.HTTPException, OSError):
        return DENIED, None
    prompt = ('揀一項私下填寫，撳「提交」先會通知 Helper。' if language(member) == 'hk'
              else '請選擇類別，填寫後按「提交」才會通知 Helper。')
    return prompt + '\n' + DISCLOSURE, ContactView(source, verified, back)


class ContactView(SafeView):
    def __init__(self, source, verified, back):
        super().__init__(timeout=180)
        self.source = source
        self.verified = verified
        self.expires = time.monotonic() + 180
        for kind in KINDS:
            button = discord.ui.Button(label=kind, row=0, style=discord.ButtonStyle.primary)

            async def open_form(i, category=kind):
                if (not same_owner(self.source, i) or time.monotonic() >= self.expires
                        or not i.message or not i.message.flags.ephemeral):
                    return await i.response.send_message(DENIED, ephemeral=True)
                await i.response.send_modal(ContactModal(self.source, self.verified, category, i.id))
            button.callback = open_form
            self.add_item(button)
        cancel = discord.ui.Button(label='返回', row=1)
        cancel.callback = back
        self.add_item(cancel)


class ContactModal(SafeModal):
    def __init__(self, source, verified, kind, key):
        super().__init__(title=f'聯絡 Helper · {kind}', timeout=300)
        self.source, self.verified, self.kind, self.key = source, verified, kind, key
        self.expires = time.monotonic() + 300
        self.body = discord.ui.TextInput(label='內容（Helper 可見你的身分）',
                                         placeholder='請勿填寫密碼、驗證碼或其他敏感資料。',
                                         style=discord.TextStyle.paragraph, max_length=600)
        self.add_item(self.body)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        body = self.body.value.strip()
        if (not same_owner(self.source, i) or time.monotonic() >= self.expires
                or self.kind not in KINDS or not 1 <= len(body) <= 600
                or not any(unicodedata.category(c)[0] not in 'CZ' for c in body)):
            result = '表單已失效或內容無效，未送出。請重新開啟「聯絡 Helper」。'
        else:
            try:
                member, channel, _ = await self.source.resolve(i)
                if (member.id != self.source.owner or channel.id != self.source.channel
                        or valid_member(member, channel) != self.verified):
                    raise SourceUnavailable()
                result = await deliver(i, self.key, self.kind, body)
            except (SourceUnavailable, discord.HTTPException, OSError):
                result = DENIED
        await i.edit_original_response(content=result, allowed_mentions=NONE)

    async def on_error(self, interaction, error):
        # Discord errors may contain user input. Never forward a traceback.
        if interaction.response.is_done():
            await interaction.edit_original_response(content=UNKNOWN, allowed_mentions=NONE)
        else:
            await interaction.response.send_message(UNKNOWN, ephemeral=True)


DISCLOSURE = ('Helper 與管理員可在內部頻道看到你的帳戶和內容。這是具名留言，'
              '會保留在 Discord 頻道歷史。請勿提供密碼或驗證碼。')


async def checked_mailbox(i):
    """Only the existing private room. No guessed recipients or privilege grants."""
    from copy import copy
    bot = copy(await i.guild.fetch_member(i.client.user.id))
    board, role = await receiver(i)
    guild = board.guild
    if not bot.bot or bot.id != i.client.user.id or bot.guild.id != config.GUILD_ID:
        raise SourceUnavailable()
    bot.guild = guild
    perms = board.permissions_for(bot)
    if not (perms.view_channel and perms.send_messages and perms.embed_links
            and (role.mentionable or perms.mention_everyone)):
        raise SourceUnavailable()
    # Require an explicit deny, including when server defaults hide the channel.
    # Unknown member/role grants cannot be proven staff-only.
    if board.overwrites_for(guild.default_role).view_channel is not False:
        raise SourceUnavailable()
    for target, override in board.overwrites.items():
        if override.view_channel is not True:
            continue
        if isinstance(target, discord.Role):
            if target.id == role.id or target.permissions.administrator:
                continue
            if target.managed and target.tags and target.tags.bot_id == bot.id:
                continue
        elif target.id == bot.id:
            continue
        raise SourceUnavailable()
    return board, role


def receipt_path():
    from core.storage_paths import DATA_DIR
    return DATA_DIR / 'helper_sandbox.sqlite3'


async def deliver(i, key, kind, body):
    from core.contact_receipts import reserve
    try:
        reserved = await asyncio.to_thread(reserve, receipt_path(), key, i.user.id, int(time.time()))
    except Exception:
        return DENIED
    if not reserved:
        return '這張表單已使用或短時間內提交太多次。未再次通知，請稍後再查看。'
    board, role = await checked_mailbox(i)
    # Only authored text enters the notification. The untrusted body is plain
    # text within an embed, never a ping, unfurled link or interaction identifier.
    plain = discord.utils.escape_mentions(body).replace('`', 'ˋ')
    fence = chr(96) * 3
    card = discord.Embed(title=kind, description=f'{fence}\n{plain}\n{fence}')
    card.add_field(name='提交者', value=f'<@{i.user.id}>', inline=False)
    try:
        sent = await board.send(
            f'{role.mention} 有新的會員留言。', embed=card,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=[role],
                                                     users=False, replied_user=False),
            nonce=f'c9hc:{key}')
    except Exception:
        return UNKNOWN
    if not sent or sent.channel.id != board.id:
        return UNKNOWN
    return '已送到 Helper 內部頻道。請勿重複提交。'
