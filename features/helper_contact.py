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
            or not cog or not cog.enabled or not getattr(cog, 'inbox', None)
            or getattr(cog.channel, 'id', None) != ROOM_ID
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
                result = await deliver(i, self, body)
            except (SourceUnavailable, discord.HTTPException, OSError):
                result = DENIED
        await i.edit_original_response(content=result, allowed_mentions=NONE)

    async def on_error(self, interaction, error):
        # Discord errors may contain user input. Never forward a traceback.
        if interaction.response.is_done():
            await interaction.edit_original_response(content=UNKNOWN, allowed_mentions=NONE)
        else:
            await interaction.response.send_message(UNKNOWN, ephemeral=True)


DISCLOSURE = ('提交後只會通知 Helper。有權限的 Helper 或管理員按「查看」才可私下看到你的帳戶和內容。'
              '未結案的留言保留七天，更新或重啟不會延長期限。結案即從 Bot 清除。平台備份可能額外保留五天。'
              '已開啟的私人畫面可能仍然可見。請勿提供密碼或驗證碼。')


async def checked_mailbox(i):
    """Only the existing private room. No guessed recipients or privilege grants."""
    from copy import copy
    board, role = await receiver(i)
    bot = copy(await i.guild.fetch_member(i.client.user.id))
    guild = board.guild
    if not bot.bot or bot.id != i.client.user.id or bot.guild.id != config.GUILD_ID:
        raise SourceUnavailable()
    bot.guild = guild
    perms = board.permissions_for(bot)
    if not (perms.view_channel and perms.send_messages and perms.read_message_history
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


async def deliver(i, form, body):
    from core.contact_receipts import reserve
    from core.contact_inbox import MAX_OPEN
    inbox = getattr(i.client.get_cog('HelperSandbox'), 'inbox', None)
    if not inbox:
        return DENIED
    async with inbox.lock:
        if len(inbox.timers) >= MAX_OPEN:
            return '目前收件已滿，未送出。請稍後再試。'
        if inbox.throttled(i.user.id):
            return '每分鐘可提交一次，請勿重複提交。'
        board, role = await checked_mailbox(i)
        member, channel, _ = await form.source.resolve(i)
        if (member.id != form.source.owner or channel.id != form.source.channel
                or valid_member(member, channel) != form.verified
                or time.monotonic() >= form.expires):
            raise SourceUnavailable()
        try:
            reserved = await asyncio.to_thread(reserve, receipt_path(), form.key, int(time.time()))
        except Exception:
            return DENIED
        if not reserved:
            return '這張表單已使用或短時間內提交太多次。未再次通知，請稍後再查看。'
        if (inbox is not getattr(i.client.get_cog('HelperSandbox'), 'inbox', None)
                or time.monotonic() >= form.expires or not inbox.reserve_sender(i.user.id)):
            return DENIED
        return await notify(board, role, inbox, form.key, i.user.id, form.kind, body)


async def notify(board, role, inbox, key, uid, kind, body):
    submitted = time.time()
    try:
        sent = await board.send(
            f'{role.mention} 有新的私人留言。', view=Notice(timeout=120),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=[role],
                                                     users=False, replied_user=False),
            nonce=f'c9hc:{key}')
    except Exception:
        return UNKNOWN
    if not sent or sent.channel.id != board.id:
        return UNKNOWN
    if inbox.closed or sent.id in inbox.timers:
        return UNKNOWN
    try:
        await inbox.put(sent.id, uid, kind, body, submitted)
    except Exception:
        return UNKNOWN
    return '已通知 Helper。未結案的留言保留七天，結案即從 Bot 清除。'


GONE = '個案已處理、到期或無法讀取。'


async def authorize_staff(i, inbox):
    """Check fresh staff identity and current channel grants for every action."""
    from core.private_source import fresh_access
    from cogs.helper_sandbox import ROOM_ID
    if (i.guild_id != config.GUILD_ID or not i.guild or i.guild.id != config.GUILD_ID
            or i.channel_id != ROOM_ID or i.user.bot):
        raise SourceUnavailable()
    await receiver(i)
    member, channel = await fresh_access(i.guild, i.user.id, ROOM_ID)
    if member.id != i.user.id or channel.id != ROOM_ID or not isinstance(channel, discord.TextChannel):
        raise SourceUnavailable()
    valid_member(member, channel)
    if not (member.guild_permissions.administrator or
            any(role.id in config.HELPER_ROLE_IDS for role in member.roles)):
        raise SourceUnavailable()
    if inbox is not getattr(i.client.get_cog('HelperSandbox'), 'inbox', None):
        raise SourceUnavailable()


class StaffView(SafeView):
    async def on_error(self, interaction, error, item):
        # Never log exception details, which may include a private response.
        if interaction.response.is_done():
            await interaction.edit_original_response(content=DENIED, embed=None, view=None)
        else:
            await interaction.response.send_message(DENIED, ephemeral=True)


class Notice(StaffView):
    @discord.ui.button(label='查看', custom_id='helper:private:view:v1', style=discord.ButtonStyle.primary)
    async def inspect_case(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        if (not i.message or i.message.author.id != i.client.user.id or i.message.webhook_id
                or i.message.channel.id != i.channel_id):
            return await i.edit_original_response(content=DENIED)
        inbox = getattr(i.client.get_cog('HelperSandbox'), 'inbox', None)
        if not inbox:
            return await i.edit_original_response(content=DENIED)
        key = i.message.id
        async with inbox.lock:
            try:
                await authorize_staff(i, inbox)
            except (SourceUnavailable, discord.HTTPException, OSError):
                return await i.edit_original_response(content=DENIED)
            case = await inbox.read(key)
            if not case:
                return await i.edit_original_response(content=GONE)
            uid, kind, body = case
            plain = discord.utils.escape_mentions(body).replace(chr(96), 'ˋ')
            fence = chr(96) * 3
            card = discord.Embed(title=kind, description=f'{fence}\n{plain}\n{fence}')
            card.add_field(name='提交者', value=f'<@{uid}>', inline=False)
            card.set_footer(text='只限你查看 · 閱後請關閉此卡，完成跟進後請結案')
            view = CaseActions(inbox, key, i)
            # SQLite may have waited on another transaction. Authorize again
            # after the read, immediately before disclosing the private data.
            try:
                await authorize_staff(i, inbox)
            except (SourceUnavailable, discord.HTTPException, OSError):
                return await i.edit_original_response(content=DENIED)
            if not inbox.current(key):
                return await i.edit_original_response(content=GONE)
            await i.edit_original_response(embed=card, allowed_mentions=NONE, view=view)
            if not inbox.current(key):
                await view.erase()
            else:
                inbox.readers.setdefault(key, set()).add(view)


class CaseActions(StaffView):
    def __init__(self, inbox, key, reader):
        super().__init__(timeout=120)
        self.inbox, self.key, self.reader = inbox, key, reader

    async def erase(self):
        self.stop()
        reader, self.reader = self.reader, None
        if reader is None:
            return
        try:
            await reader.edit_original_response(content=GONE, embed=None, view=None)
        except (discord.HTTPException, OSError):
            pass

    async def on_timeout(self):
        group = self.inbox.readers.get(self.key, set())
        group.discard(self)
        if not group:
            self.inbox.readers.pop(self.key, None)
        await self.erase()

    @discord.ui.button(label='已處理，清除內容', style=discord.ButtonStyle.danger)
    async def finish(self, i, button):
        if (self.is_finished() or i.user.id != self.reader.user.id
                or not i.message or not i.message.flags.ephemeral):
            return await i.response.send_message(DENIED, ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        inbox = self.inbox
        async with inbox.lock:
            try:
                await authorize_staff(i, inbox)
            except (SourceUnavailable, discord.HTTPException, OSError):
                await self.on_timeout()
                return await i.edit_original_response(content=DENIED)
            if self.is_finished():
                return await i.edit_original_response(content=GONE)
            deleted = await inbox.clear(self.key)
            views = inbox.readers.pop(self.key, set())
        await asyncio.gather(*(view.erase() for view in views))
        await i.edit_original_response(content='已結案，Bot 已清除暫存。請關閉仍顯示的私人卡。' if deleted else GONE)
