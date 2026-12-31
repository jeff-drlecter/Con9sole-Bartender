"""Persistent member entry and message Apps. Social sends require explicit confirmation."""
import asyncio
from io import BytesIO
from datetime import datetime, timezone
import discord
from discord import app_commands
from discord.ext import commands

import config
from core.card_navigation import open_card_menu
from core.channel_names import plain_channel_name, is_squad_chat_name
from features.squad_game_chat import game_chat_destination
from core.permissions import is_server_admin
from core.ui import SafeView
from core.json_storage import atomic_write_json
from core.storage_paths import DATA_DIR
from features.welcome_verification import APPROVED_ROLE_ID, VERIFY_BUTTON, WelcomeVerification, remember
from features import message_apps
from features import ai_entry
from features.onboarding_wording import DEVELOPMENT_ENTRY_COPY

ENTRY_COPY = (
    f'🎮 **歡迎加入社群**\n請先閱讀 <#{config.RULES_CHANNEL_ID}>；想選擇遊戲身分組，可到主選單的「偏好與設定」。\n'
    '按 📅 約一局，或按 🎲 開啟俱樂部娛樂。主選單提供會員中心與偏好設定；有問題可按「聯絡 Helper」。\n\n'
    + DEVELOPMENT_ENTRY_COPY
)
PREVIOUS_ENTRY_BUTTONS = (('games', '選擇遊戲'), ('menu', '開啟主選單'), ('help', '向 Helper 求助'))
ENTRY_BUTTONS = (('plan', ''), ('entertainment', ''), ('menu', '開啟主選單'), ('help', '聯絡 Helper'))
LEGACY_BUTTONS = (
    ('games', '🎮 選擇遊戲'), ('menu', '🍸 開啟功能'), ('plan', '📅 約一局'),
    ('language', '🌐 語言設定'), ('help', '求助／建議'), ('observe', '先觀望'),
)
BARTENDER_GUIDE_NAMES = {'bartender使用指南', '俱樂部指南'}
BARTENDER_GUIDE_CHANNEL_ID = config.GUIDE_CHANNEL_ID
BARTENDER_GUIDE_MESSAGE_ID = 1570705017378447401
BARTENDER_GUIDE_CONTROLS = (
    {'entry:plan:v1', 'entry:language:v1', 'entry:menu:v1', 'entry:games:v1'},
    {'entry:menu:v2', 'entry:intro:v2', 'assistant:team:v1', 'assistant:card:v1'},
    {'entry:menu:v2', 'entry:intro:v2', 'assistant:team:v1', 'assistant:card:v1',
     'entry:games:v2', 'entry:language:v1'},
)
GUIDE_NAMES = BARTENDER_GUIDE_NAMES | {'組隊與語音指南', '如何加入不同遊戲分區'}


# Only these two original Discord attachments, in the published reading order.
GAME_GUIDE_MESSAGE = 1279357389455364138
GAME_GUIDE_IMAGES = {1279357383423819817: 'guide-step-1.png', 1279357389333725185: 'guide-step-2.png'}
SERVICE_CATEGORY = 1569957863462543401


def guide_channel(channel, expected):
    return (isinstance(channel, discord.TextChannel) and channel.id == expected
            and channel.guild.id == config.GUILD_ID and channel.category_id == SERVICE_CATEGORY
            and not channel.is_nsfw() and channel.type == discord.ChannelType.text)


async def checked_target(guild):
    target = await guild.fetch_channel(BARTENDER_GUIDE_CHANNEL_ID)
    if (guide_channel(target, BARTENDER_GUIDE_CHANNEL_ID)
            and plain_channel_name(target.name) in BARTENDER_GUIDE_NAMES):
        return target
    return None


async def checked_source(guild):
    source = await guild.fetch_channel(config.LEGACY_GAME_GUIDE_ID)
    target = await checked_target(guild)
    if (target is not None and guide_channel(source, config.LEGACY_GAME_GUIDE_ID)
            and plain_channel_name(source.name) == '如何加入不同遊戲分區'
            and source.overwrites == target.overwrites):
        return source
    return None


async def tutorial_files(guild, message):
    retained = [a for a in message.attachments if a.filename != 'con9sole-assistant.jpg']
    if retained:
        # Further edits keep the original attachments even after the old channel is hidden.
        if [a.filename for a in retained] != list(GAME_GUIDE_IMAGES.values()):
            return None
        return retained if await checked_target(guild) is not None else None
    source = await checked_source(guild)
    if source is None:
        return None
    original = await source.fetch_message(GAME_GUIDE_MESSAGE)
    if (original.id != GAME_GUIDE_MESSAGE or original.channel.id != source.id
            or [a.id for a in original.attachments] != list(GAME_GUIDE_IMAGES)):
        return None
    files = []
    for index, a in enumerate(original.attachments, 1):
        if a.is_spoiler() or a.content_type != 'image/png' or not 0 < a.size <= 4 * 1024 * 1024:
            return None
        data = await a.read()
        if len(data) != a.size or not data.startswith(b'\x89PNG\r\n\x1a\n'):
            return None
        files.append(discord.File(BytesIO(data), filename=GAME_GUIDE_IMAGES[a.id],
                                  description=f'如何加入不同遊戲分區，圖 {index}'))
    # Downloading the images may span a permission change. Discard both on drift.
    return files if await checked_source(guild) is not None else None


def game_entry_moves(guild):
    from features.central_layout import layout_for

    layout = layout_for(guild)
    targets = []
    for category in guild.categories:
        # Never reorder a shared section, even during a one-game pilot.
        if layout and category.id in (layout.chat_category_id, layout.hub_category_id, layout.active_category_id):
            continue
        if category.id == config.TEMPLATE_CATEGORY_ID or plain_channel_name(category.name) in {'封存', 'sample-template'}:
            continue
        # Keep the admin ordering preview conservative when another chat looks similar.
        chats = [c for c in category.text_channels if game_chat_destination(c) or is_squad_chat_name(c.name)]
        if len(chats) != 1 or not game_chat_destination(chats[0]):
            continue
        chat = chats[0]
        bucket = sorted((c for c in category.channels if c._sorting_bucket == chat._sorting_bucket), key=lambda c: (c.position, c.id))
        if bucket and bucket[0].id != chat.id:
            targets.append(chat)
    return targets


class MemberEntryView(SafeView):
    def __init__(self, *, legacy=False, welcome=False, previous=False):
        super().__init__(timeout=None)
        if legacy:
            buttons = LEGACY_BUTTONS
        elif previous:
            # Current v2 controls already register shared IDs; retain only retired ones.
            current = {action for action, _ in ENTRY_BUTTONS}
            buttons = tuple(item for item in PREVIOUS_ENTRY_BUTTONS if item[0] not in current)
        else:
            buttons = ENTRY_BUTTONS
        version = 'v1' if legacy else 'v2'
        for index, (action, label) in enumerate(buttons):
            emoji = None if legacy else {'games': '🎮', 'plan': '📅', 'entertainment': '🎲', 'menu': '🍸', 'help': '🛟'}[action]
            button = discord.ui.Button(label=label, emoji=emoji, custom_id=f'entry:{action}:{version}',
                                       row=index // 2 if legacy else 0)
            async def callback(interaction, action=action):
                await self.open(interaction, action)
            button.callback = callback
            self.add_item(button)

        if welcome:
            from features.welcome_fc_pilot import WelcomeTonightEntry
            self.add_item(WelcomeTonightEntry().children[0])
            intro = discord.ui.Button(label='認識助手', custom_id='entry:intro:v2', row=1)
            intro.callback = self.intro
            self.add_item(intro)
            invite = discord.ui.Button(label='邀請朋友', emoji='🤝', style=discord.ButtonStyle.primary,
                                       custom_id='entry:invite:v2', row=1)
            invite.callback = self.invite
            self.add_item(invite)
            button = discord.ui.Button(label='我是人類', style=discord.ButtonStyle.success,
                                       custom_id=VERIFY_BUTTON, row=1)
            button.callback = self.verify
            self.add_item(button)

    async def intro(self, interaction):
        from features.assistant_intro import open_intro
        await open_intro(interaction)

    async def invite(self, interaction):
        await self.open(interaction, 'invite')

    async def verify(self, interaction):
        cog = interaction.client.get_cog('MemberEntry')
        if cog is None:
            await interaction.response.send_message('驗證暫時未能使用，請搵 Helper。', ephemeral=True)
            return
        await cog.verification.respond(interaction)

    @staticmethod
    async def open(interaction, action):
        if action == 'menu':
            await open_card_menu(interaction)
            return
        if (interaction.guild_id != config.GUILD_ID or interaction.channel is None
                or not interaction.channel.permissions_for(interaction.user).view_channel):
            await interaction.response.send_message('請在可查看的社群頻道使用。', ephemeral=True)
            return
        if action in {'games', 'help', 'observe'}:
            from core.newcomer_routes import show_route
            await show_route(interaction, action)
            return
        name = {'entertainment': 'Menu', 'plan': 'SquadPlans', 'language': 'LanguagePreferences', 'invite': 'Invites'}[action]
        cog = interaction.client.get_cog(name)
        if cog is None:
            await interaction.response.send_message('功能暫時無法使用，請稍後再試或通知 Helper。', ephemeral=True)
            return
        if action == 'entertainment':
            await cog.open_entertainment_menu(interaction)
        else:
            await cog.menu_entry(interaction)


class MemberEntry(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._guide_lock = asyncio.Lock()
        self.verification = WelcomeVerification()
        self.message_menu = app_commands.ContextMenu(name='開主選單', callback=self.menu_from_message)
        self.message_apps = (
            self.message_menu,
            app_commands.ContextMenu(name='查看會員卡', callback=message_apps.inspect_card),
            app_commands.ContextMenu(name='約一局', callback=message_apps.plan),
            app_commands.ContextMenu(name='請喝一杯或加油', callback=message_apps.social),
        )
        self.card_actions = message_apps.CardActions()
        self.ai_actions = ai_entry.Entry()

    async def menu_from_message(self, interaction: discord.Interaction, message: discord.Message):
        if (self.bot.user is not None and message.author.id != self.bot.user.id
                and not getattr(message.author, "bot", True)):
            from features.message_wording import offer
            return await offer(interaction, message)
        if (self.bot.user is None or message.author.id != self.bot.user.id
                or message.channel.id != interaction.channel_id):
            await interaction.response.send_message('請選擇本助手在此頻道的訊息。', ephemeral=True)
            return
        await open_card_menu(interaction)

    async def cog_load(self):
        for command in self.message_apps:
            self.bot.tree.add_command(command, guild=discord.Object(id=config.GUILD_ID))
        self.bot.add_view(self.card_actions)
        self.bot.add_view(self.ai_actions)
        self.bot.add_view(MemberEntryView(previous=True))
        self.bot.add_view(MemberEntryView(welcome=True))
        self.bot.add_view(MemberEntryView(legacy=True))

    async def cog_unload(self):
        self.card_actions.stop()
        self.ai_actions.stop()
        for command in self.message_apps:
            self.bot.tree.remove_command(command.name, guild=discord.Object(id=config.GUILD_ID), type=command.type)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.guild.id == config.GUILD_ID and not after.bot:
            held = any(r.id == APPROVED_ROLE_ID for r in before.roles)
            holds = any(r.id == APPROVED_ROLE_ID for r in after.roles)
            if held != holds:
                await asyncio.to_thread(remember, after.id)

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        # Some member updates have no cached 'before'. The role-update audit
        # event, when available, also identifies exactly which role was changed.
        if entry.guild.id != config.GUILD_ID or entry.action != discord.AuditLogAction.member_role_update:
            return
        for change in (entry.before, entry.after):
            if any(r.id == APPROVED_ROLE_ID for r in getattr(change, 'roles', ())):
                if entry.target is not None:
                    await asyncio.to_thread(remember, entry.target.id)
                return

    @app_commands.command(name='撤回會員驗證', description='Helper 或管理員：撤回一位成員嘅會員驗證，並停用自行驗證')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    async def revoke_verification(self, interaction: discord.Interaction, member: discord.Member):
        await self.verification.respond(interaction, target_id=member.id)

    @app_commands.command(name='遊戲入口排序', description='管理員：將各遊戲組隊文字頻道移到分類最前；不改權限')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(action=[app_commands.Choice(name='預覽', value='preview'), app_commands.Choice(name='套用', value='apply')])
    async def order(self, interaction: discord.Interaction, action: str = 'preview'):
        if interaction.guild_id != config.GUILD_ID or not is_server_admin(await interaction.guild.fetch_member(interaction.user.id)):
            await interaction.response.send_message('只限本社群管理員。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        moves = game_entry_moves(interaction.guild)
        if action == 'preview':
            await interaction.followup.send('待調整：' + ('、'.join(c.name for c in moves) or '無') + '\n只調整分類內的文字／論壇排序；語音、身份組及權限不變。', ephemeral=True)
            return
        if action != 'apply':
            await interaction.followup.send('未知操作。', ephemeral=True)
            return
        snapshot = [dict(category=c.id, channels=[dict(id=x.id, position=x.position, type=str(x.type)) for x in c.channels]) for c in interaction.guild.categories]
        path = DATA_DIR / ('channel-order-before-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f') + '.json')
        atomic_write_json(path, snapshot)
        updated = 0
        for channel in moves:
            try:
                if not is_server_admin(await interaction.guild.fetch_member(interaction.user.id)):
                    break
                fresh = await interaction.guild.fetch_channel(channel.id)
                if (fresh.id != channel.id or fresh.category_id != channel.category_id
                        or fresh.name != channel.name or not game_chat_destination(fresh)):
                    break
                await channel.move(beginning=True, reason='Place game squad entry before reference channels')
                updated += 1
            except discord.HTTPException:
                break
        await interaction.followup.send(f'已調整 {updated}／{len(moves)} 個遊戲入口；原排序已備份。未修改身份組或權限。', ephemeral=True)

    async def _update_bartender_guide(self, interaction):
        channel = interaction.channel
        if channel.id != BARTENDER_GUIDE_CHANNEL_ID or plain_channel_name(channel.name) not in BARTENDER_GUIDE_NAMES:
            return None
        try:
            message = await channel.fetch_message(BARTENDER_GUIDE_MESSAGE_ID)
        except discord.HTTPException:
            return None
        if (message.id != BARTENDER_GUIDE_MESSAGE_ID or self.bot.user is None
                or message.author.id != self.bot.user.id or message.webhook_id
                or message.mentions or message.role_mentions or message.mention_everyone
                or any(not getattr(row, 'children', None) for row in message.components)):
            return None
        ids = [getattr(item, 'custom_id', None) for row in message.components for item in row.children]
        if len(ids) != len(set(ids)) or set(ids) not in BARTENDER_GUIDE_CONTROLS:
            return None
        if not interaction.app_permissions.attach_files:
            return None
        try:
            tutorials = await tutorial_files(interaction.guild, message)
            admin = await interaction.guild.fetch_member(interaction.user.id)
        except (discord.HTTPException, OSError):
            return None
        if not tutorials or not is_server_admin(admin):
            return None
        from features.assistant_intro import guide_payload
        payload = guide_payload(interaction)
        payload['attachments'] = [*tutorials, *payload['attachments']]
        return await message.edit(**payload)

    @app_commands.command(name='社群入口', description='管理員：更新俱樂部指南，或在新 AI 助手頻道安裝常駐卡')
    @app_commands.describe(ai_channel='只限首次安裝 AI 助手卡，請輸入所在頻道 ID。更新指南請留空。')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    async def install(self, interaction: discord.Interaction, ai_channel: str | None = None):
        guild, channel = interaction.guild, interaction.channel
        if ai_channel is not None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            async with self._guide_lock:
                result = await ai_entry.install(interaction, ai_channel)
            await interaction.edit_original_response(content=result, allowed_mentions=discord.AllowedMentions.none())
            return
        if (interaction.guild_id != config.GUILD_ID or not guild
                or not is_server_admin(await guild.fetch_member(interaction.user.id))):
            await interaction.response.send_message('只限本社群管理員。', ephemeral=True)
            return
        if not isinstance(channel, discord.TextChannel) or plain_channel_name(channel.name) not in GUIDE_NAMES:
            await interaction.response.send_message('請到「俱樂部指南」更新原卡。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        if self._guide_lock.locked():
            await interaction.followup.send('指南正在更新，請先核對原卡。', ephemeral=True)
            return
        async with self._guide_lock:
            message = await self._update_bartender_guide(interaction)
        if message is None:
            await interaction.followup.send('無法確認原卡或兩張教學圖，未更新或新增訊息。', ephemeral=True)
        else:
            await interaction.followup.send(f'固定功能入口已就緒：{message.jump_url}', ephemeral=True)


async def setup(bot):
    await bot.add_cog(MemberEntry(bot))
