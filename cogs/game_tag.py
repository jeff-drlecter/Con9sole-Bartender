"""Five-minute intake from the single dedicated game-tag channel."""
import logging
import sqlite3
import time

import discord
from discord.ext import commands, tasks

import config
from features.member_keepsake import shareable_card
from features.message_apps import CardActions
from core.private_source import SourceUnavailable, fresh_access
from core.ui import SafeView
from features import game_ids as store, game_tag, steam_search
from features.menu_stats import run_stats

log = logging.getLogger(__name__)
NONE = discord.AllowedMentions.none()
EXPIRED = '這次登記已失效或無法核對，請本人重新發送。'


def destination(guild):
    if guild and guild.id == config.GUILD_ID:
        matches = [c for c in guild.text_channels if c.name == config.GAME_ID_REGISTRATION_CHANNEL
                   and c.id != config.SQUAD_TEST_CHANNEL_ID]
        if len(matches) == 1 and matches[0].type == discord.ChannelType.text:
            return matches[0].id
    return None


def eligible(msg):
    return (msg.type == discord.MessageType.default and not msg.author.bot
            and not msg.webhook_id and not msg.reference and not msg.attachments
            and not msg.stickers)


async def reply(msg, **kwargs):
    # The URL is only an inline field of our own embed. No separate link unfurl.
    await msg.reply(silent=True, mention_author=False, allowed_mentions=NONE, **kwargs)


async def registration_card(bot, msg, member, registration, link):
    me = msg.guild.me
    permissions = msg.channel.permissions_for(me) if me is not None else discord.Permissions.none()
    embed, files = await shareable_card(bot.get_cog("CommunityLevels"), msg.guild.id, member, permissions)
    game_tag.add_registration(embed, *registration, link)
    return embed, files


async def search_preview(msg, name):
    view = SafeView()
    view.add_item(steam_search.search_button(name))
    await reply(msg, content='測試預覽 · 未儲存。可前往 Steam 搜尋玩家，或改用數字好友代碼。', view=view, suppress_embeds=True)


async def preview(bot, msg):
    # No queue or member writes. Use the same read-only presentation as registration.
    registration = game_tag.parse(msg.content.removeprefix('試填 '))
    if not registration and (name := game_tag.search_term(msg.content.removeprefix('試填 '))):
        return await search_preview(msg, name)
    if not registration:
        await reply(msg, content='測試預覽 · ' + game_tag.FORMAT, suppress_embeds=True)
        return
    try:
        registration, link = await game_tag.resolve(registration)
    except ValueError:
        registration = None
    current = await msg.channel.fetch_message(msg.id)
    if current.author.id == msg.author.id and current.content == msg.content and eligible(current):
        if not registration:
            if name := game_tag.search_term(current.content.removeprefix('試填 ')):
                return await search_preview(current, name)
            return await reply(current, content=game_tag.steam.UNRESOLVED, suppress_embeds=True)
        embed, files = await registration_card(bot, current, msg.author, registration, link)
        embed.set_footer(text='測試預覽 · 未寫入會員卡')
        await reply(current, embed=embed, files=files, view=CardActions.receipt())


async def source(guild, channel_id, owner, post):
    if destination(guild) != channel_id:
        raise SourceUnavailable()
    member, channel = await fresh_access(guild, owner, channel_id)
    if (channel.id != channel_id or channel.name != config.GAME_ID_REGISTRATION_CHANNEL
            or not channel.permissions_for(member).send_messages):
        raise SourceUnavailable()
    msg = await channel.fetch_message(post)
    if (msg.id != post or msg.author.id != owner or msg.channel.id != channel_id
            or not eligible(msg) or (msg.edited_at and
            (msg.edited_at - msg.created_at).total_seconds() > store.EDIT_WINDOW)):
        raise SourceUnavailable()
    return member, msg


async def confirmed_source(guild, channel_id, owner, post):
    member, msg = await source(guild, channel_id, owner, post)
    registration = game_tag.parse(msg.content)
    original = msg.content
    try:
        registration, link = await game_tag.resolve(registration)
    except ValueError:
        registration, link = None, None
    if not registration or registration[0] in ('steam', 'psn'):
        member, msg = await source(guild, channel_id, owner, post)
        if msg.content != original:
            raise SourceUnavailable()
    return member, msg, registration, link


def steam_target(registration):
    # Bind a decision to the account shown by our own message, even after restart.
    return f'\nSteam 好友代碼：{registration[1]}' if registration[0] == 'steam' else ''


class AccountChoice(SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label='取代主帳號', custom_id='tag:replace:1')
    async def replace(self, i, button):
        await self.choose(i, 'replace')

    @discord.ui.button(label='新增帳號', style=discord.ButtonStyle.primary, custom_id='tag:add:1')
    async def add(self, i, button):
        await self.choose(i, 'add')

    @discord.ui.button(label='取消', custom_id='tag:cancel:1')
    async def cancel(self, i, button):
        await self.choose(i, 'cancel')

    async def choose(self, i, choice):
        await i.response.defer(ephemeral=True, thinking=True)
        ref = i.message.reference
        if (i.user.bot or not ref or not ref.message_id or ref.channel_id != i.channel_id
                or i.message.author.id != i.client.user.id or destination(i.guild) != i.channel_id):
            return await i.edit_original_response(content=EXPIRED)
        try:
            post = ref.message_id
            keys = (post, i.guild_id, i.channel_id, i.user.id)
            if not await run_stats(store.waiting, *keys):
                return await i.edit_original_response(content='僅限原作者在有效時間內選擇。')
            link = None
            if choice == 'cancel':
                registration = None
            else:
                member, msg, registration, link = await confirmed_source(i.guild, i.channel_id, i.user.id, post)
                if not registration:
                    raise SourceUnavailable()
                if registration[0] == 'steam' and not i.message.content.endswith(steam_target(registration)):
                    return await i.edit_original_response(content=EXPIRED)
            result = await run_stats(store.finish_post, *keys, registration, choice, checked=bool(link))
        except (SourceUnavailable, discord.HTTPException, sqlite3.Error, OSError):
            return await i.edit_original_response(content=EXPIRED)
        if not result:
            return await i.edit_original_response(content=EXPIRED)
        if result in ('added', 'saved'):
            embed, files = await registration_card(i.client, msg, member, registration, link)
            update = dict(content=None, embed=embed, attachments=files, view=CardActions.receipt())
            note = '已新增帳號，原主帳號不變。' if result == 'added' else '已取代主帳號。'
        else:
            update = dict(content='這次登記已結束。', view=None)
            note = {'cancel': '已取消。', 'full': '額外帳號已滿，請先到會員卡移除一個。',
                    'same': '這個 ID 已經登記。'}.get(result, EXPIRED)
        try:
            await i.message.edit(**update, allowed_mentions=NONE)
        except (discord.HTTPException, OSError):
            note += ' 公開訊息未能更新，請在私人會員卡核對。'
        await i.edit_original_response(content=note)


class SteamRecovery(SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label='搜尋 Steam 玩家及登記', custom_id='tag:steam-search:1', style=discord.ButtonStyle.primary)
    async def search(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        ref = i.message.reference
        if (i.user.bot or not ref or not ref.message_id or ref.channel_id != i.channel_id
                or i.message.author.id != i.client.user.id or destination(i.guild) != i.channel_id):
            return await steam_search.show(i, EXPIRED)
        post, guild, channel, owner = ref.message_id, i.guild_id, i.channel_id, i.user.id

        async def original(click):
            if not await run_stats(store.steam_search_post, post, guild, channel, owner):
                raise SourceUnavailable()
            _, msg = await source(click.guild, channel, owner, post)
            return msg.content

        try:
            text = await original(i)
            name = game_tag.search_term(text)
            if not name:
                raise SourceUnavailable()

            async def authorize(click):
                if await original(click) != text:
                    raise SourceUnavailable()

            search = steam_search.Search(owner, channel, name, authorize, time.monotonic() + 300,
                                         receipt=(post, channel))
            await steam_search.show(i, steam_search.HELP, steam_search.SearchView(search))
        except steam_search.ERRORS:
            await steam_search.show(i, EXPIRED)


class GameTag(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.actions = AccountChoice()
        self.recovery = SteamRecovery()

    async def cog_load(self):
        self.bot.add_view(self.actions)
        self.bot.add_view(self.recovery)
        self.process.start()

    async def cog_unload(self):
        self.process.cancel()
        self.actions.stop()
        self.recovery.stop()

    @commands.Cog.listener()
    async def on_message(self, msg):
        if (not msg.guild or msg.guild.id != config.GUILD_ID
                or not eligible(msg) or not msg.content):
            return
        if game_tag.is_preview(msg):
            try:
                await preview(self.bot, msg)
            except (discord.HTTPException, OSError):
                log.warning('Game tag preview unavailable')
            return
        if msg.channel.name != config.GAME_ID_REGISTRATION_CHANNEL or destination(msg.guild) != msg.channel.id:
            return
        invalid = game_tag.parse(msg.content) is None and not game_tag.search_term(msg.content)
        try:
            queued = await run_stats(store.queue_post, msg.id, msg.guild.id, msg.channel.id,
                                     msg.author.id, msg.created_at.timestamp(), invalid)
            if queued and invalid:
                await reply(msg, content=game_tag.HINT, suppress_embeds=True)
        except (discord.HTTPException, OSError, sqlite3.Error):
            log.warning('Game tag intake or hint unavailable')

    async def deliver(self, guild, channel_id, post, owner, created, hinted):
        keys = (post, guild.id, channel_id, owner)
        try:
            member, msg, registration, link = await confirmed_source(guild, channel_id, owner, post)
        except (SourceUnavailable, discord.NotFound, discord.Forbidden):
            await run_stats(store.finish_post, *keys, None)
            return
        if not registration and game_tag.search_term(msg.content):
            if await run_stats(store.steam_search_post, *keys, start=True):
                view = SteamRecovery()
                view.stop()
                await reply(msg, content='未能核對 Steam 個人檔案，未儲存。原作者可按下方按鈕私人搜尋及確認。'
                            f'<t:{int(created + store.POST_TTL)}:R>失效。', view=view, suppress_embeds=True)
            return
        result = await run_stats(store.finish_post, *keys, registration, checked=bool(link))
        if result == 'cancel' and game_tag.parse(msg.content):
            await reply(msg, content=game_tag.steam.UNRESOLVED, suppress_embeds=True)
        elif result == 'cancel' and not hinted:
            await reply(msg, content=game_tag.FORMAT + ' 請重新發送。', suppress_embeds=True)
        elif result == 'choose':
            buttons = AccountChoice()
            buttons.stop()  # Only the persistent handler registered in cog_load owns callbacks.
            await reply(msg, content='請原作者選擇要取代主帳號，或保留主帳號並新增一個。'
                        f'僅本次提交的 ID 會顯示在公開會員卡。<t:{int(created + store.POST_TTL)}:R>失效。' + steam_target(registration),
                        view=buttons)
        elif result == 'saved':
            embed, files = await registration_card(self.bot, msg, member, registration, link)
            await reply(msg, embed=embed, files=files, view=CardActions.receipt())
        elif result in ('same', 'stale'):
            await reply(msg, content='會員卡沒有變動，請在私人會員卡查看。', suppress_embeds=True)

    @tasks.loop(seconds=5)
    async def process(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        channel_id = destination(guild)
        try:
            for row in await run_stats(store.due_posts, config.GUILD_ID, channel_id):
                try:
                    await self.deliver(guild, channel_id, *row)
                except (discord.HTTPException, OSError, sqlite3.Error):
                    log.warning('Game tag source or response unavailable')
        except sqlite3.Error:
            log.warning('Game tag queue unavailable')

    @process.before_loop
    async def ready(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(GameTag(bot))
