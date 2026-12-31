"""Private directory metadata. Naming someone grants no permissions and sends no messages."""
from __future__ import annotations

import discord

from core.permissions import is_admin_or_helper, is_server_admin, is_verified_member
from features.community_details import EDITIONS, EMPTY, JOBS, proposed_number
from features.community_directory import DirectoryError
from features.community_directory_ui import DirectoryView
from features.community_game import canonical_game
from features import community_scope


def present(guild, uid):
    member = guild.get_member(uid)
    return member is not None and member.id == uid and member.bot is False


def eligible(member):
    return (isinstance(member, discord.Member) and member.bot is False and member.pending is False
            and (is_verified_member(member) or is_admin_or_helper(member)))


def nominate_job(jobs, job, uid):
    if jobs.get(job, {}).get('uid') == uid:
        raise DirectoryError('已選擇同一人，原有列名狀態不變。')
    return dict(jobs, **{job: {'uid': uid, 'accepted': False}})


def respond_job(jobs, value, uid):
    job = value.removeprefix('remove-')
    if jobs.get(job, {}).get('uid') != uid:
        raise DirectoryError('只可處理自己的分工。')
    updated = jobs.copy()
    if value == job:
        updated[job] = dict(jobs[job], accepted=True)
    else:
        del updated[job]
    return updated


def assignments(cog, guild, info, game):
    lines = []
    for job, seat in info['jobs'].items():
        if seat['accepted']:
            member = guild.get_member(seat['uid'])
            visible = (eligible(member) and member.id == seat['uid']
                       and community_scope.member_game_visible(cog, guild, member, game))
            label = f"<@{seat['uid']}>" if visible else '暫未能接洽，請找主聯絡人或 Helper'
            lines.append(f'{JOBS[job]}　{label}')
    return lines


def select(view, placeholder, options, callback):
    menu = discord.ui.Select(placeholder=placeholder, options=options)

    async def choose(interaction):
        if len(menu.values) != 1 or menu.values[0] not in {o.value for o in options}:
            raise DirectoryError('請重新開啟公會卡再選擇。')
        await callback(interaction, menu.values[0])

    menu.callback = choose
    view.add_item(menu)


def edition_options(game, current):
    return [discord.SelectOption(label=value, value=value, default=value == current)
            for value in EDITIONS[game]] + [
                discord.SelectOption(label='不標示版本', value='none', default=current is None)]


class Management(DirectoryView):
    def __init__(self, cog, owner_id, card, info):
        super().__init__(cog, owner_id)
        self.card, self.info = card, info
        self.game = canonical_game(card['game'])

    async def check(self, interaction, *, editor=False, admin=False, withdrawal=False):
        if interaction.user.id != self.owner_id:
            raise DirectoryError('請開啟自己的公會卡。')
        member = await self.cog.authorize(interaction, editor=editor, admin=admin or self.card['archived'])
        if not member:
            return None
        cached = interaction.guild.get_member(self.owner_id)
        if (member.id != self.owner_id or not eligible(cached) or cached.id != self.owner_id
                or (editor and not is_admin_or_helper(cached))
                or ((admin or self.card['archived']) and not is_server_admin(cached))
                or (not withdrawal and self.game not in community_scope.directory_games(self.cog, interaction, member))):
            raise DirectoryError('請在有權查看的遊戲專區重新開啟公會卡。')
        directory, key = self.cog.directory, self.card['key']
        if directory.get(key) != self.card or directory.details.read().get(key, EMPTY) != self.info:
            raise DirectoryError('公會卡剛有變動，請重新開啟。')
        return member

    async def save(self, interaction, message, **changes):
        self.cog.directory.details.change(self.card, self.info, **changes)
        self.stop()
        await self.cog.saved_reply(interaction, self.card['key'], message)

    async def open(self, interaction):
        member = await self.check(interaction, editor=True)
        if not member:
            return
        key = self.card['key']
        display = self.cog.directory.display_details().get(key, self.info)
        lines = [f"公會 `{display['alias'] or key}`", '只設定卡面資料。對方要自行開卡同意列名，不會收到通知或取得管理權限。']
        if not self.card['archived']:
            if self.game in EDITIONS:
                options = edition_options(self.game, self.info['edition'])
                if display['alias'] and not self.info['alias']:
                    options[-1].label = '跟隨預設版本（FC 27）'
                select(self, '選擇遊戲版本', options, self.edition)
            options = []
            for job, label in JOBS.items():
                options.append(discord.SelectOption(label='指定' + label, value=job))
                seat = self.info['jobs'].get(job)
                if seat:
                    state = '已同意' if seat['accepted'] else '待本人同意'
                    lines.append(f'{label} · {state}')
                    options.append(discord.SelectOption(label='移除' + label, value='remove-' + job))
            select(self, '安排分工或移除列名', options, self.assign)
            lines.append('改會名、遊戲、主聯絡人或封存會清除分工。')
        if is_server_admin(member):
            directory = self.cog.directory
            cards = directory._load()['cards']
            alias = proposed_number(self.card, cards, directory.details.read(cards))
            if alias:
                lines.append(f"代碼預覽　`{self.card['key']}` → `{alias}`\n舊碼仍可查看，原約局不變。啟用後不可轉遊戲。")

                async def confirm(click):
                    if await self.check(click, admin=True):
                        await self.save(click, f'已啟用 `{alias}`，舊碼仍可使用。', alias=alias)

                self.button('確認啟用新代碼', confirm, style=discord.ButtonStyle.primary)
        await self.cog.reply(interaction, '\n'.join(lines), view=self if self.children else None)

    async def edition(self, interaction, value):
        if await self.check(interaction, editor=True):
            await self.save(interaction, '已更新遊戲版本，公會代碼不變。', edition=None if value == 'none' else value)

    async def assign(self, interaction, value):
        if not await self.check(interaction, editor=True):
            return
        jobs = self.info['jobs'].copy()
        if value.startswith('remove-'):
            del jobs[value.removeprefix('remove-')]
            await self.save(interaction, '已移除分工。', jobs=jobs)
            return
        view = DirectoryView(self.cog, self.owner_id)
        picker = discord.ui.UserSelect(placeholder='選擇一位在服成員')

        async def nominate(click):
            if not await self.check(click, editor=True):
                return
            if len(picker.values) != 1 or not getattr(picker.values[0], 'id', None):
                raise DirectoryError('請重新選擇一位成員。')
            uid = await self.cog.pic(click, picker.values[0])
            if not await self.check(click, editor=True):
                return
            if not present(click.guild, uid):
                raise DirectoryError('暫時未能確認在服狀態。')
            updated = nominate_job(jobs, value, uid)
            await self.save(click, '已記錄分工。對方可在公會卡按「我的分工」確認。未列名，無發送通知。', jobs=updated)

        picker.callback = nominate
        view.add_item(picker)
        await self.cog.reply(interaction, f'指定{JOBS[value]}。選擇後會取代原人選，待新人選同意先列名。', view=view)

    async def mine(self, interaction):
        member = await self.check(interaction, withdrawal=True)
        if not member:
            return
        in_scope = self.game in community_scope.directory_games(self.cog, interaction, member)
        options = []
        for job, seat in self.info['jobs'].items():
            if seat['uid'] == self.owner_id:
                if in_scope and not seat['accepted']:
                    options.append(discord.SelectOption(label='同意列名為' + JOBS[job], value=job))
                options.append(discord.SelectOption(label=('取消列名' if seat['accepted'] else '婉拒') + ' · ' + JOBS[job],
                                                    value='remove-' + job))
        select(self, '選擇同意、婉拒或取消列名', options, self.respond)
        await self.cog.reply(interaction, f"公會 `{self.cog.directory.public_code(self.card['key'])}`\n同意後，能查看此卡的會員會見到你的名稱及分工。"
                             '可隨時取消，不會派發角色或發送通知。', view=self)

    async def respond(self, interaction, value):
        if not await self.check(interaction, withdrawal=value.startswith('remove-')):
            return
        jobs = respond_job(self.info['jobs'], value, interaction.user.id)
        await self.save(interaction, '已更新你的列名選擇。', jobs=jobs)
