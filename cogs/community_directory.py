"""Private, guild-scoped directory cards; PIC is a contact, never an authority."""
from __future__ import annotations

from functools import partial
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands

import config
from core.permissions import is_admin_or_helper, is_server_admin, is_verified_member
from core.storage_paths import DATA_DIR
from core.card_navigation import MainMenuButton
from features.community_directory import Directory, DirectoryError, DirectoryUnavailable, STATUSES, public_text
from features.community_game import canonical_game
from features.community_details import EDITIONS, EMPTY, game_label
from features.community_management import Management, assignments, edition_options, eligible, select
from features import community_scope, share_directory, community_application_ui as applications, game_ids
from features.community_directory_ui import DirectoryForm, DirectoryView

PAGE_SIZE = 10
STATUS_CHOICES = [app_commands.Choice(name=label, value=value) for value, label in STATUSES.items()]


def safe_text(value: str) -> str:
    return discord.utils.escape_markdown(value.replace('@', '@\u200b'))


class CommunityDirectory(commands.Cog):
    guild_cards = app_commands.Group(name='公會', description='公會目錄及聯絡卡', guild_ids=[config.GUILD_ID])

    def __init__(self, bot):
        self.bot = bot
        self.application_drafts = WeakValueDictionary()
        self.grant_versions = {}
        self.directory = Directory(DATA_DIR / 'community_directory.json', config.GUILD_ID)
        from features.community_demo import PairDemo
        self.demo = PairDemo(bot)

    def cog_unload(self):
        self.demo.close()

    async def reply(self, interaction, content=None, *, embed=None, view=None):
        kwargs = dict(ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if embed is not None:
            kwargs['embed'] = embed
        if view is not None:
            kwargs['view'] = view
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(content, **kwargs)

    async def send_panel(self, interaction, *, embed, view, replace):
        if view.bar:
            from features.bar_navigation import HINT
            embed.set_footer(text=f'{embed.footer.text} · {HINT}')
            await interaction.edit_original_response(content=None, embed=embed, view=view, attachments=[],
                                                     allowed_mentions=discord.AllowedMentions.none())
            return
        if replace:
            await interaction.edit_original_response(content=None, embed=embed, view=view,
                                                     allowed_mentions=discord.AllowedMentions.none())
        else:
            await self.reply(interaction, embed=embed, view=view)

    async def authorize(self, interaction, *, admin=False, editor=False, replace=False, bar=None):
        reject = bar.error if bar else self.reply
        if interaction.guild_id != config.GUILD_ID or interaction.guild is None:
            await reject(interaction, '請在本社群伺服器使用公會目錄。')
            return False
        if not interaction.response.is_done():
            if replace:
                await interaction.response.defer()
            else:
                await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            guild = await self.bot.fetch_guild(config.GUILD_ID)
            member = await guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            await reject(interaction, '暫時無法確認你的會員權限，請稍後再試。')
            return False
        allowed = (is_server_admin(member) if admin else is_admin_or_helper(member)
                   or (not editor and is_verified_member(member)))
        if member.bot or not allowed:
            message = ('此操作只限本社群管理員。' if admin else
                       '只限本社群管理員或 Helper 建立及修改有效公會。' if editor else
                       '公會目錄只供本社群已驗證會員、Helper 及管理員查閱。')
            await reject(interaction, message)
            return False
        return member

    async def pic(self, interaction, user):
        try:
            member = await interaction.guild.fetch_member(user.id)
        except discord.NotFound:
            raise DirectoryError('聯絡 PIC 必須是本伺服器目前的非 Bot 成員。') from None
        except discord.HTTPException:
            raise DirectoryError('暫時無法確認聯絡 PIC，請稍後再試；資料未有更改。') from None
        if member.id != user.id:
            raise DirectoryError('請重新確認聯絡人。')
        if member.bot:
            raise DirectoryError('聯絡 PIC 不可是 Bot。')
        return member.id

    async def cog_app_command_error(self, interaction, error):
        cause = getattr(error, 'original', error)
        if isinstance(cause, DirectoryError):
            await self.reply(interaction, str(cause))
        elif isinstance(cause, DirectoryUnavailable):
            await self.reply(interaction, '公會目錄暫時無法讀寫；原有資料已保留，請通知管理員檢查儲存檔案。')
        else:
            await self.reply(interaction, '公會目錄暫時無法完成操作，請稍後再試。')
            raise error

    async def menu_entry(self, interaction, *, bar=None):
        if bar:
            return await self.render_directory(interaction, page=bar.page, archived=bar.archived,
                                               replace=True, bar=bar)
        try:
            await self.list_directory(interaction)
        except (DirectoryError, DirectoryUnavailable) as error:
            await self.cog_app_command_error(interaction, error)

    async def open_form(self, interaction, *, card=None):
        # The modal is the initial response. Only prefill what this viewer already saw.
        # Submission fetches fresh roles and checks the stored card before any write.
        member = interaction.user
        if interaction.guild_id != config.GUILD_ID or interaction.guild is None:
            await self.reply(interaction, '請在本社群伺服器使用公會目錄。')
            return
        if member.bot or not is_admin_or_helper(member):
            await self.reply(interaction, '只限本社群管理員或 Helper 建立及修改有效公會。')
            return
        if card and card['archived'] and not is_server_admin(member):
            await self.reply(interaction, '此操作只限本社群管理員。')
            return
        games = () if card else community_scope.directory_games(self, interaction, member)
        if not card and not games:
            await self.reply(interaction, '請在可查看的遊戲專區或每日簽到頻道建立公會。')
            return
        shared = getattr(interaction, 'channel_id', None) in config.COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS
        await interaction.response.send_modal(DirectoryForm(self, member.id, card, games=games, shared=shared))

    async def saved_reply(self, interaction, key, content):
        view = DirectoryView(self, interaction.user.id)
        view.add_item(MainMenuButton())
        view.button('查看公會卡', partial(view.navigate, render=self.render_card, key=key))
        view.button('返回目錄', partial(view.navigate, render=self.render_directory))
        await self.reply(interaction, content, view=view)

    @app_commands.rename(page='頁數', archived='已封存')
    @app_commands.describe(page='頁數，預設第 1 頁', archived='查看已封存公會（只限管理員）')
    async def list_directory(self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 50] = 1, archived: bool = False):
        await self.render_directory(interaction, page=page, archived=archived)

    async def render_directory(self, interaction, *, page=1, archived=False, replace=False, bar=None, shared_fc=False):
        member = await self.authorize(interaction, admin=archived, replace=replace, bar=bar)
        if not member:
            return
        if shared_fc:
            await share_directory.require_fc(self, interaction, member)
            games = (share_directory.FC,)
            archived = False
        else:
            games = community_scope.directory_games(self, interaction, member)
        cards = [card for card in self.directory.cards(archived=archived)
                 if canonical_game(card['game']) in games]
        cards.sort(key=lambda c: canonical_game(c['game']))
        pages = max(1, (len(cards) + PAGE_SIZE - 1) // PAGE_SIZE)
        if bar:
            page = min(page, pages)
            bar.page, bar.archived = page, archived
        if page > pages:
            raise DirectoryError(f'目前只有 {pages} 頁，請重新選擇頁數。')
        title = '已封存公會' if archived else '公會目錄'
        if len(games) == 1:
            title += f' · {games[0]}'
        embed = discord.Embed(title=title, colour=0x268878,
                              description='先看遊戲與招募狀態，再選擇公會查看聯絡 PIC。\n也可用 /公會 查看 輸入代碼；PIC 是聯絡人，不代表管理權限。')
        visible = cards[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
        details = self.directory.display_details()
        for card in visible:
            info = details.get(card['key'], EMPTY)
            code = info['alias'] or card['key']
            marker = '🟢' if card['status'] == 'open' else '⏸️'
            embed.add_field(name=f"{marker} {safe_text(card['name'])}", value=f"🎮 {safe_text(game_label(card, info))} · **{STATUSES[card['status']]}**\nPIC：<@{card['pic_id']}>\n代碼：`{code}`", inline=False)
        if not cards:
            embed.description = ('本區目前沒有公會。' if games else
                                 '請在可查看的遊戲專區或每日簽到頻道開啟公會目錄。')
        embed.set_footer(text=f'第 {page}／{pages} 頁 · 共 {len(cards)} 個')
        view = DirectoryView(self, interaction.user.id, bar=bar,
                             fc_source=interaction.channel_id if shared_fc else None)
        view.list_controls(visible, page, pages, archived, member, allow_create=bool(games), details=details)
        joined = game_ids.membership_key(member)
        if not archived and not shared_fc and joined:
            view.button('我的申請 (Beta)', partial(applications.mine, cog=self, owner=member.id, joined=joined))
        if not archived and share_directory.FC in games:
            from features.share_access import add_share
            add_share(view, interaction, 'fc', 'clubs')
        await self.send_panel(interaction, embed=embed, view=view, replace=replace)

    @app_commands.rename(key='代碼')
    @app_commands.describe(key='公會固定代碼，可從 /公會 列表 查看')
    async def show_card(self, interaction: discord.Interaction, key: str):
        # Outside the alphabet of real directory keys. Never look up a live card here.
        if key == '雙人驗收':
            return await self.demo.enter(interaction)
        await self.render_card(interaction, key=key, manual_lookup=True)

    async def render_card(self, interaction, *, key, replace=False, active_only=False,
                          from_directory=False, page=1, manual_lookup=False, bar=None, shared_fc=False):
        viewer = await self.authorize(interaction, replace=replace, bar=bar)
        if not viewer:
            return
        if manual_lookup:
            key = self.directory.lookup_key(key)
        card = self.directory.get(key)
        if shared_fc:
            await share_directory.require_fc(self, interaction, viewer)
            if card['archived'] or canonical_game(card['game']) != share_directory.FC:
                raise DirectoryError('請重新開啟 FC 公會目錄。')
        elif (from_directory and canonical_game(card['game']) not in
              community_scope.directory_games(self, interaction, viewer)):
            raise DirectoryError('請返回所屬遊戲專區重新開啟目錄。')
        if active_only and card['archived']:
            raise DirectoryError('此公會已停用，請重新選擇。')
        if card['archived'] and not await self.authorize(interaction, admin=True, bar=bar):
            return
        pic = f"<@{card['pic_id']}>"
        try:
            member = await interaction.guild.fetch_member(card['pic_id'])
            if member.bot:
                pic += '\n此聯絡人為 Bot，請管理員或 Helper 協助交接。'
            elif not card['archived'] and card['status'] == 'open' and member.id == card['pic_id']:
                pic += '\n可向上方聯絡人詢問入會條件和適合新手的場次，報名約局只限該場，不等於入會。'
        except discord.NotFound:
            pic += '\n此聯絡人已離開伺服器，請管理員或 Helper 協助交接。'
        except discord.HTTPException:
            pic += '\n暫時無法確認在服狀態，請稍後再試。'
        # PIC lookup is an external await: recheck the viewer before exposing data.
        viewer = await self.authorize(interaction, admin=card['archived'], bar=bar)
        if not viewer:
            return
        if shared_fc:
            await share_directory.require_fc(self, interaction, viewer)
        elif (from_directory and canonical_game(card['game']) not in
              community_scope.directory_games(self, interaction, viewer)):
            raise DirectoryError('請返回所屬遊戲專區重新開啟目錄。')
        if self.directory.get(key) != card:
            raise DirectoryError('公會資料剛有更新，請重新開啟公會卡。')
        info = self.directory.details.read().get(key, EMPTY)
        display = self.directory.display_details().get(key, EMPTY)
        notes = safe_text(card['notes']) or '尚未填寫公開簡介。'
        # Escaped 700-character notes fit the embed description, but can exceed a field.
        embed = discord.Embed(title=safe_text(card['name']), description=(
            f"🎮 {safe_text(game_label(card, display))} · **{STATUSES[card['status']]}**\n"
            f"**聯絡 PIC**　{pic}\n\n**公開簡介**\n{notes}"
        ))
        embed.add_field(name='公會代碼', value=display['alias'] or card['key'], inline=False)
        lookup = getattr(interaction.guild, 'get_member', None)
        cached = lookup(viewer.id) if lookup else None
        current = (viewer.id == interaction.user.id and eligible(cached) and cached.id == viewer.id)
        game = canonical_game(card['game'])
        scoped = current and game in community_scope.directory_games(self, interaction, viewer)
        if scoped and not card['archived']:
            lines = assignments(self, interaction.guild, info, game)
            if lines:
                embed.add_field(name='公會分工 · 只供聯絡', value='\n'.join(lines), inline=False)
        footer = '公開公會資料 · PIC 標示不授予管理權限 · 本回覆只有你看得到'
        if scoped and info['jobs'] and is_admin_or_helper(viewer):
            footer += '。改會名、遊戲、主聯絡人或封存會清除分工。'
        embed.set_footer(text=('已封存 · ' if card['archived'] else '') + footer)
        view = DirectoryView(self, interaction.user.id, bar=bar,
                             fc_source=interaction.channel_id if shared_fc else None)
        view.card_controls(card, viewer, page=page)
        if not shared_fc and scoped and is_admin_or_helper(viewer) and is_admin_or_helper(cached):
            async def manage(click):
                await Management(self, viewer.id, card, info).open(click)

            if not card['archived']:
                view.button('版本與分工' if not is_server_admin(viewer) else '版本、分工與代碼', manage)
            elif is_server_admin(viewer) and not display['alias']:
                view.button('預覽代碼', manage)
        # A direct lookup by code must still let the nominee withdraw after
        # losing a game section. No acceptance or other assignments outside it.
        if (not shared_fc and current and not card['archived']
                and any(seat['uid'] == viewer.id for seat in info['jobs'].values())):
            async def mine(click):
                await Management(self, viewer.id, card, info).mine(click)

            view.button('我的分工', mine)
        if not shared_fc:
            self.application_drafts.pop(viewer.id, None)
        if scoped:
            applications.add_actions(view, self, card, info, viewer)
        await self.send_panel(interaction, embed=embed, view=view, replace=replace)

    async def create_card(self, interaction: discord.Interaction):
        await self.open_form(interaction)

    async def checked_draft(self, interaction, game, pic):
        if not await self.authorize(interaction, editor=True):
            return None
        pic_id = await self.pic(interaction, pic)
        member = await self.authorize(interaction, editor=True)
        if not member:
            return None
        if game not in community_scope.directory_games(self, interaction, member):
            raise DirectoryError('遊戲專區或權限已變更，請重新建立公會卡。')
        # A Gateway removal can arrive while the final REST request is in flight.
        # No further awaits before preview or persistence. Missing cache is not consent.
        editor = interaction.guild.get_member(interaction.user.id)
        contact = interaction.guild.get_member(pic_id)
        if (editor is None or editor.bot or editor.id != member.id or not is_admin_or_helper(editor)
                or contact is None or contact.bot or contact.id != pic_id):
            raise DirectoryError('未能確認建立權限或聯絡人，請重新開啟公會目錄。')
        return pic_id

    async def preview_card(self, interaction, *, name, game, pic, notes, status, edition=None):
        name = public_text(name, '公會名稱', 80)
        notes = public_text(notes, '公開簡介', 700, empty=True)
        if edition is not None and edition not in EDITIONS.get(game, ()):
            raise DirectoryError('請重新選擇遊戲版本。')
        if status not in STATUSES:
            raise DirectoryError('請重新選擇招募狀態。')
        contact = await self.checked_draft(interaction, game, pic)
        if contact is None:
            return
        for existing in self.directory.cards():
            if existing['name'].casefold() == name.casefold() and canonical_game(existing['game']) == game:
                view = DirectoryView(self, interaction.user.id)
                view.button('查看原卡', partial(view.navigate, render=self.render_card,
                                              key=existing['key'], from_directory=True, active_only=True))
                await self.reply(interaction, '本區已有同名公會。可查看原卡，或加上分隊名稱再建立。', view=view)
                return
        view = DirectoryView(self, interaction.user.id)
        label = f' · {edition}' if edition else ''
        embed = discord.Embed(title=safe_text(name), colour=0x268878, description=(
            f"🎮 {safe_text(game)}{label} · **{STATUSES[status]}**\n**聯絡 PIC**　<@{contact}>\n\n"
            f"**公開簡介**\n{safe_text(notes) or '尚未填寫公開簡介。'}"))
        embed.set_footer(text='私人預覽 · 確認後自動編號，已驗證會員可查閱。不會通知聯絡人。')
        finished = False

        if game in EDITIONS:
            async def revise(click, value):
                nonlocal finished
                if finished:
                    raise DirectoryError('這張預覽已處理。')
                finished = True
                view.stop()
                await self.preview_card(click, name=name, game=game, pic=discord.Object(id=contact),
                                        notes=notes, status=status, edition=None if value == 'none' else value)

            select(view, '更改版本並重新預覽', edition_options(game, edition), revise)

        async def confirm(click):
            nonlocal finished
            if finished:
                await self.reply(click, '這張預覽已處理。')
                return
            checked = await self.checked_draft(click, game, discord.Object(id=contact))
            if checked is None:
                return
            if finished or checked != contact:
                raise DirectoryError('預覽已失效，請重新開啟目錄。')
            # No await from final scope check through allocation and atomic save.
            card = self.directory.save(None, create=True, name=name, game=game,
                                       pic_id=contact, notes=notes, status=status)
            finished = True
            view.stop()
            message = f"已建立公會 `{card['key']}`，已驗證會員可查閱。"
            if edition:
                try:
                    self.directory.details.change(card, EMPTY, edition=edition)
                except (DirectoryUnavailable, DirectoryError):
                    message += ' 版本未能儲存，請開卡補選版本，毋須重建。'
            await self.saved_reply(click, card['key'], message)

        async def cancel(click):
            nonlocal finished
            if not finished:
                finished = True
                view.stop()
                await self.reply(click, '已取消建立公會卡。')
            else:
                await self.reply(click, '這張預覽已處理。')

        view.button('確認建立', confirm, style=discord.ButtonStyle.primary)
        view.button('取消', cancel)
        await self.reply(interaction, embed=embed, view=view)

    @app_commands.rename(key='代碼', name='名稱', game='遊戲', pic='聯絡人', notes='簡介', clear_notes='清空簡介', status='招募狀態')
    @app_commands.describe(key='公會固定代碼（不可更改）', name='新公會名稱，最多 80 字', game='新遊戲，最多 80 字', pic='新聯絡 PIC；不會授予管理權限', notes='新公開簡介／備註，最多 700 字', clear_notes='清空公開簡介；不可同時填 notes', status='新招募狀態')
    @app_commands.choices(status=STATUS_CHOICES)
    async def edit_card(self, interaction: discord.Interaction, key: str, name: str | None = None, game: str | None = None, pic: discord.User | None = None, notes: str | None = None, clear_notes: bool = False, status: str | None = None):
        await self.update_card(interaction, key=key, name=name, game=game, pic=pic,
                               notes=notes, clear_notes=clear_notes, status=status)

    def _write_target(self, key, expected):
        # Slash commands take public input. Only an owner-bound card supplies a snapshot.
        if expected is None:
            key = self.directory.lookup_key(key)
        card = self.directory.get(key)
        if expected is not None and card != expected:
            raise DirectoryError('公會資料剛有更新，請重新開啟公會卡。')
        return card

    async def update_card(self, interaction, *, key, name=None, game=None, pic=None,
                          notes=None, clear_notes=False, status=None, expected=None):
        member = await self.authorize(interaction, editor=True)
        if not member:
            return
        card = self._write_target(key, expected)
        key = card['key']
        if card['archived'] and not is_server_admin(member):
            raise DirectoryError('此操作只限本社群管理員。')
        changes = {}
        if clear_notes and notes is not None:
            raise DirectoryError('清空簡介與新簡介不可同時指定。')
        for field, value, label, limit in [('name', name, '公會名稱', 80), ('game', game, '遊戲', 80), ('notes', notes, '公開簡介', 700)]:
            if value is not None:
                changes[field] = public_text(value, label, limit, empty=field == 'notes')
        if clear_notes:
            changes['notes'] = ''
        if status is not None:
            changes['status'] = status
        if pic is not None:
            changes['pic_id'] = await self.pic(interaction, pic)
            member = await self.authorize(interaction, editor=True)
            if not member:
                return
        if not changes:
            raise DirectoryError('請至少指定一項要修改的資料。')
        # Re-read after the PIC/authorization awaits; gate and write without yielding.
        latest = self.directory.get(key)
        if latest['archived'] and not is_server_admin(member):
            raise DirectoryError('此操作只限本社群管理員。')
        if expected is not None and latest != expected:
            raise DirectoryError('公會資料剛有更新，請重新開啟公會卡後再編輯。')
        code = self.directory.public_code(key)
        self.directory.save(key, **changes)
        await self.saved_reply(interaction, key, f'已更新公會 `{code}`。')

    @app_commands.rename(key='代碼')
    @app_commands.describe(key='要封存的公會代碼')
    async def archive_card(self, interaction: discord.Interaction, key: str):
        await self.set_archived(interaction, key=key, archived=True)

    @app_commands.rename(key='代碼')
    @app_commands.describe(key='要還原的公會代碼')
    async def restore_card(self, interaction: discord.Interaction, key: str):
        await self.set_archived(interaction, key=key, archived=False)

    async def set_archived(self, interaction, *, key, archived, expected=None):
        if not await self.authorize(interaction, admin=True):
            return
        card = self._write_target(key, expected)
        key = card['key']
        if not archived:
            await self.pic(interaction, discord.Object(id=card['pic_id']))
            if not await self.authorize(interaction, admin=True):
                return
            if self.directory.get(key) != card:
                raise DirectoryError('公會資料剛有更新，請重新執行還原。')
        code = self.directory.public_code(key)
        self.directory.save(key, archived=archived)
        message = (f'已封存公會 `{code}`。管理員可從 /公會 列表 選「已封存公會」，按名稱開卡後選「還原公會」。' if archived else
                   f'已還原公會 `{code}`，會員可再次查閱。')
        await self.saved_reply(interaction, key, message)

    list_cards = guild_cards.command(name='列表', description='私人查看公會目錄及代碼，每頁 10 個')(list_directory)
    show = guild_cards.command(name='查看', description='私人開啟一張公會卡，查看聯絡 PIC')(show_card)
    create = guild_cards.command(name='建立', description='管理員／Helper：私人建立公會卡；公開資料供會員查閱')(create_card)
    edit = guild_cards.command(name='編輯', description='管理員／Helper：修改有效公會或交接 PIC；封存公會只限管理員')(edit_card)
    archive = guild_cards.command(name='封存', description='管理員：封存公會，從會員目錄移除並保留資料')(archive_card)
    restore = guild_cards.command(name='還原', description='管理員：用原有代碼還原已封存公會')(restore_card)


async def setup(bot):
    await bot.add_cog(CommunityDirectory(bot))
