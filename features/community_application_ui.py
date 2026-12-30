"""Private, per-team admission. Contact listings never confer review authority."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from functools import partial
import logging
import uuid

import discord

import config
from core.permissions import is_admin_or_helper
from features import community_applications as store, community_scope, game_id_options, game_ids
from features.community_details import game_label
from features.community_directory import DirectoryError
from features.community_directory_ui import DirectoryView
from features.community_game import canonical_game
from features.community_management import eligible, select
from features.community_numbers import FIRST_FC

STALE = '申請、分區或審批權限有變。請重新開啟私人公會目錄。'
RESULTS = {
    'pending': '待遊戲內核對',
    'approved': 'PIC 已確認在遊戲內批准。歡迎加入，入 Game 睇吓！',
    'rejected': '多謝你有興趣加入！今次未能接納，期待之後有機會一齊玩。',
    'withdrawn': '你已撤回申請。',
    'expired': '申請已到期，如仍有興趣可以重新申請。',
    'revoked': '公會或審批安排有變，原申請已停止。請重新確認。',
}


def safe(value):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value))


def require(condition):
    if not condition:
        raise DirectoryError(STALE)


async def _notify_result(member: discord.Member, request_id: str, approved: bool):
    """Best effort after commit. No replay, public fallback or delivery disclosure to the PIC."""
    result = '已獲批准' if approved else '未獲接納'
    # The pinned SDK enforces this nonce on internal HTTP retries (25 characters).
    nonce = 'c9a' + base64.urlsafe_b64encode(bytes.fromhex(request_id)).decode('ascii').rstrip('=')
    try:
        async with asyncio.timeout(10):
            await member.send(
                f'你的入會申請（{request_id[:8]}）{result}。可到公會列表的「我的申請」查看結果。',
                allowed_mentions=discord.AllowedMentions.none(), nonce=nonce)
    except Exception:
        logging.getLogger(__name__).warning('Application result DM unconfirmed, no retry')


async def failed(cog, interaction):
    # Never echo an exception, submitted handle or modal payload.
    await cog.reply(interaction, '未能完成，請先查看「我的申請」或重開公會卡確認最新狀態。')


class Panel(DirectoryView):
    async def on_error(self, interaction, error, item):
        await failed(self.cog, interaction)


async def members(cog, interaction, owner, joined, other=None):
    guild = interaction.guild
    require(guild and guild.id == interaction.guild_id == config.GUILD_ID
            and interaction.user.id == owner and joined and not guild.unavailable)
    await interaction.response.defer(ephemeral=True, thinking=True)
    fresh = await cog.bot.fetch_guild(config.GUILD_ID)
    require(fresh.id == guild.id and not fresh.unavailable and fresh.owner_id == guild.owner_id)
    uids = [owner] if other is None else [owner, other]
    result = await asyncio.gather(*(fresh.fetch_member(uid) for uid in uids))
    require(not guild.unavailable and fresh.owner_id == guild.owner_id)
    for uid, member in zip(uids, result):
        cached = guild.get_member(uid)
        require(eligible(member) and member.id == uid and member.guild is fresh
                and eligible(cached) and cached.guild is guild and cached.id == uid
                and game_ids.membership_key(member)
                and game_ids.membership_key(member) == game_ids.membership_key(cached))
    require(eligible(interaction.user) and interaction.user.guild is guild
            and game_ids.membership_key(result[0]) == joined == game_ids.membership_key(interaction.user))
    return result


def pages(view, rows, page, callback):
    start = page * 10
    if start:
        view.button('上一頁', partial(callback, page=page-1))
    if start + 10 < len(rows):
        view.button('下一頁', partial(callback, page=page+1))
    return rows[start:start+10]


def withdraw_button(view, confirm):
    view.button('確認撤回', confirm, style=discord.ButtonStyle.danger)


def consent_buttons(view, submit, cancel):
    view.button('同意分享並提交', submit, style=discord.ButtonStyle.primary)
    view.button('取消', cancel)


def review_buttons(view, decision, review, confirm):
    if decision is None:
        view.button('已在遊戲內批准', partial(review, decision=True))
        view.button('拒絕', partial(review, decision=False))
        return '\n未找到申請請先保留待批，切勿代其他玩家確認。'
    label = '確認已在遊戲內批准' if decision else '確認拒絕'
    view.button(label, confirm, style=discord.ButtonStyle.primary if decision else discord.ButtonStyle.danger)
    return '\n請再次確認申請人及決定。助手不會操作遊戲或派發身份組。'


def receipt_label(row):
    # Older receipts lacked a request number. Use only the applicant's stored key,
    # never a directory lookup or a bare code now assigned to a different club.
    original = 'FC 001' if row.key == FIRST_FC else row.key
    return f'公會原碼 {original} · 申請編號 {row.request_id[:8]}'


async def mine(interaction, *, cog, owner, joined, page=0, withdraw=None):
    await members(cog, interaction, owner, joined)
    identity = (config.GUILD_ID, owner, joined)
    if withdraw:
        store.withdraw(*identity, withdraw)
        stale = cog.application_drafts.pop(owner, None)
        if stale:
            stale.stop()
    rows = store.mine(*identity)
    view = Panel(cog, owner)
    show = partial(mine, cog=cog, owner=owner, joined=joined)
    view.button('重新整理', show)
    lines = ['**我的入會申請 (Beta)**', '只供本人查看 · 結果保留 7 日。請核對申請編號，舊回條請對照公會原碼。']
    if withdraw:
        lines.append('已撤回，審批人無法再查閱該份 Game ID。')
    if not rows:
        lines.append('目前沒有申請或近期結果。')
    page = min(page, max(0, (len(rows)-1)//10))
    options = []
    for row in pages(view, rows, page, show):
        label = receipt_label(row)
        lines.append(f'`{label}`　{RESULTS[row.status]}')
        if row.status == 'pending':
            options.append(discord.SelectOption(label=label, value=row.request_id))
    if options:
        async def confirm(click, value):
            await members(cog, click, owner, joined)
            row = next((r for r in store.mine(*identity) if r.request_id == value and r.status == 'pending'), None)
            require(row)
            prompt = Panel(cog, owner)
            withdraw_button(prompt, partial(show, withdraw=value))
            await cog.reply(click, f'確認撤回 `{receipt_label(row)}`？已看過的資料無法收回。', view=prompt)
        select(view, '選擇要撤回的申請', options, confirm)
    await cog.reply(interaction, '\n'.join(lines), view=view)


class Form(discord.ui.Modal):
    def __init__(self, action, title, callback):
        super().__init__(title=title, timeout=300)
        self.action, self.callback = action, callback

    async def on_submit(self, interaction):
        require(interaction.user.id == self.action.owner)
        await self.callback(interaction)

    async def on_error(self, interaction, error):
        await failed(self.action.cog, interaction)


@dataclass(frozen=True)
class Admission:
    cog: object
    card: dict
    info: dict
    owner: int
    joined: str
    pic: int

    @property
    def team(self):
        return config.GUILD_ID, self.card['key'], self.info['revision']

    @property
    def title(self):
        key = self.card['key']
        display = self.cog.directory.display_details().get(key, self.info)
        code = display['alias'] or key
        return f"**{safe(self.card['name'])}** · {safe(game_label(self.card, display))} · `{code}`"

    @property
    def providers(self):
        game = canonical_game(self.card['game'])
        rec = game_id_options.GAMES.get(game, game_id_options.Recommendation())
        return [k for k in rec.keys if k in game_ids.PROVIDERS]

    async def check(self, interaction, *, editor=False, reviewer=False, applicant=None, removing=False):
        other = applicant.member if applicant else None if reviewer or removing else self.pic
        require(other != self.owner)
        people = await members(self.cog, interaction, self.owner, self.joined, other)
        guild = interaction.guild
        actor = people[0]
        game = canonical_game(self.card['game'])
        require(game and game in community_scope.directory_games(self.cog, interaction, actor))
        if editor:
            require(all(is_admin_or_helper(m) for m in (actor, interaction.user, guild.get_member(self.owner))))
        if reviewer:
            require(self.owner == self.pic)
        if other is not None:
            require(community_scope.member_pair_visible(self.cog, guild, people[1], game))
            if applicant:
                require(game_ids.membership_key(people[1]) == applicant.joined)
        _, key, revision = self.team
        require(self.cog.directory.get(key) == self.card and self.card['status'] == 'open'
                and not self.card['archived'] and revision > 0
                and self.cog.directory.details.read().get(key) == self.info
                and self.info['jobs'].get('review') == {'uid': self.pic, 'accepted': True})
        grant = store.config(*self.team)
        if not editor:
            if grant is None:
                raise DirectoryError('本公會尚未啟用私人入會審批，請先向主聯絡人查詢。')
            require(grant.pic == self.pic and grant.provider in self.providers
                    and grant.pic_joined == game_ids.membership_key(people[0 if reviewer else 1]))
        return grant, people[-1]

    async def settings(self, interaction):
        expected, _ = await self.check(interaction, editor=True, removing=True)
        view = Panel(self.cog, self.owner)
        versions = self.cog.grant_versions
        version = versions.setdefault(self.team[1], object())
        if expected:
            async def disable(click):
                await self.check(click, editor=True, removing=True)
                store.configure(*self.team, None, None, None, None, expected)
                versions[self.team[1]] = object()
                await self.cog.reply(click, '已停用入會審批，待批申請已停止。')
            view.button('停用並撤銷待批申請', disable, style=discord.ButtonStyle.danger)
        if self.pic != self.owner:
            async def setup(click):
                field = discord.ui.Select(placeholder='遊戲待批名單顯示的 ID', options=[
                    discord.SelectOption(label=game_ids.PROVIDERS[k], value=k) for k in self.providers])
                region = discord.ui.TextInput(max_length=32, placeholder='例如 PC 亞洲服，跨區可填「不限」')

                async def preview(submit):
                    current, reviewer = await self.check(submit, editor=True)
                    require(version is versions.get(self.team[1]) and current == expected
                            and len(field.values) == 1 and field.values[0] in self.providers)
                    provider = field.values[0]
                    location = region.value.strip()
                    require(location and not any(c in location for c in '@<>\n\r`'))
                    joined = game_ids.membership_key(reviewer)
                    prompt = Panel(self.cog, self.owner)
                    async def confirm(button):
                        active, target = await self.check(button, editor=True)
                        require(version is versions.get(self.team[1]) and expected == active
                                and game_ids.membership_key(target) == joined and not prompt.is_finished())
                        store.configure(*self.team, self.pic, joined, provider, location, expected)
                        versions[self.team[1]] = object()
                        prompt.stop()
                        await self.cog.reply(button, '已啟用私人入會審批。沒有發送通知或更改身份組。')
                    prompt.button('確認授權此人審批', confirm, style=discord.ButtonStyle.primary)
                    await self.cog.reply(submit, f'{self.title}\n授權 <@{self.pic}> 查閱及決定新申請？'
                                         f'\n{game_ids.PROVIDERS[provider]} · {safe(location)}'
                                         '\n更改設定會停止原有待批申請。', view=prompt)
                form = Form(self, '設定入會審批 (Beta)', preview)
                form.add_item(discord.ui.Label(text='核對一個 ID 類型', component=field))
                form.add_item(discord.ui.Label(text='平台／區服', component=region))
                await click.response.send_modal(form)
            view.button('指定審批人及 ID 類型', setup)
        state = '已有設定，審批前會重新核對資格。' if expected else '未啟用'
        await self.cog.reply(interaction, f'{self.title}\n私人入會審批 · {state}'
                             '\n列名不會自動授權。不可授權自己。更改分工、版本或代碼會停止待批申請。', view=view)

    async def start(self, interaction):
        grant, _ = await self.check(interaction)
        try:
            previous = store.preview_version(*self.team, grant, self.owner, self.joined)
        except ValueError:
            return await self.cog.reply(interaction, '暫不能新增申請，請先到「我的申請」查看待批狀態。')
        view = Panel(self.cog, self.owner)
        self.cog.application_drafts[self.owner] = view
        label = game_ids.PROVIDERS[grant.provider]

        async def enter(click):
            # Never prefill the modal from an earlier view. Fetch a primary ID
            # only on explicit request after a fresh authorization.
            field = discord.ui.TextInput(max_length=81, placeholder='只供今次核對，不會更改會員卡')

            async def preview(submit):
                await self.preview(submit, grant, view, previous, field.value)

            form = Form(self, '入會核對 (Beta)', preview)
            form.add_item(discord.ui.Label(text=label, component=field))
            await click.response.send_modal(form)

        view.button('用我的主帳號預覽', partial(self.preview, grant=grant, source=view, previous=previous))
        view.button('只填今次的 ID', enter)
        await self.cog.reply(interaction, f'{self.title}\n{safe(grant.region)} · {label}'
                             '\n請先在遊戲內申請。下一步只會預覽，確認後才分享。', view=view)

    async def preview(self, interaction, grant, source, previous, value=None):
        current, _ = await self.check(interaction)
        require(current == grant and self.cog.application_drafts.get(self.owner) is source and not source.is_finished())
        require(store.preview_version(*self.team, grant, self.owner, self.joined) == previous)
        primary_revision = None
        if value is None:
            primary = game_ids.application_primary(config.GUILD_ID, self.owner, grant.provider)
            if not primary:
                return await self.cog.reply(interaction, '未登記相符的主帳號，請選「只填今次的 ID」。')
            value, primary_revision = primary
        try:
            handle = store.validate_handle(grant.provider, value)
        except ValueError:
            return await self.cog.reply(interaction, '請核對 Game ID 格式，只填遊戲內顯示的 ID。')
        request_id = uuid.uuid4().hex
        view = Panel(self.cog, self.owner)
        self.cog.application_drafts[self.owner] = view

        async def submit(click):
            require(click.user.id == self.owner and not view.is_finished()
                    and self.cog.application_drafts.get(self.owner) is view)
            view.stop()
            current, _ = await self.check(click)
            require(current == grant and self.cog.application_drafts.get(self.owner) is view)
            code = self.cog.directory.public_code(self.card['key'])
            store.submit(*self.team, grant, self.owner, self.joined, handle, request_id,
                         previous=previous, primary_revision=primary_revision, result_dm=True)
            await self.cog.reply(click, f'公會 `{code}` · 申請編號 `{request_id[:8]}`\n'
                                 '已送交指定 PIC 私人核對。請到公會列表 → 我的申請查看結果或撤回。')

        async def cancel(click):
            require(click.user.id == self.owner and not view.is_finished())
            view.stop()
            await self.cog.reply(click, '已取消此預覽，沒有提交申請。')

        consent_buttons(view, submit, cancel)
        await self.cog.reply(interaction, f'{self.title}\n{safe(grant.region)} · {game_ids.PROVIDERS[grant.provider]} '
                             f'`{handle}`\n只向本會審批人 <@{grant.pic}> 分享此 ID，供今次入會核對，最長 7 日。'
                             '\n結案或撤回後停止查閱，已看過的資料無法收回。'
                             '\n提交後，助手會在批准或拒絕時嘗試私訊你一次。未收到也可在「我的申請」查看結果。', view=view)

    async def inbox(self, interaction, page=0):
        grant, _ = await self.check(interaction, reviewer=True)
        rows = store.queue(*self.team, grant)
        view = Panel(self.cog, self.owner)
        available = pages(view, rows, min(page, max(0, (len(rows)-1)//10)), self.inbox)
        if available:
            async def review(click, token):
                row = next((r for r in available if r.request_id == token), None)
                require(row)
                await self.review(click, grant, row)
            select(view, '選擇待批編號，私人核對', [
                discord.SelectOption(label='入會申請 · ' + row.request_id[:8], value=row.request_id)
                for row in available], review)
        await self.cog.reply(interaction, f'{self.title}\n待批 {len(rows)} 宗。只在遊戲內核實後才回報。', view=view)

    async def review(self, interaction, grant, row, decision=None):
        current, applicant = await self.check(interaction, reviewer=True, applicant=row)
        require(current == grant and row.key == self.card['key'])
        detail = store.detail(*self.team, grant, row.request_id)
        require(detail.member == row.member and detail.joined == row.joined)
        view = Panel(self.cog, self.owner)
        text = (f'{self.title} · {row.request_id[:8]}\n申請人　{safe(applicant.display_name)} '
                f'（{safe(applicant.name)}）\n{safe(grant.region)} · '
                f'{game_ids.PROVIDERS[grant.provider]} `{detail.handle}`')
        async def confirm(click):
            active, recipient = await self.check(click, reviewer=True, applicant=row)
            require(active == grant)
            notify = store.decide(*self.team, grant, row.request_id, decision,
                                  applicant=(recipient.id, game_ids.membership_key(recipient)))
            view.stop()
            if notify:
                await _notify_result(recipient, row.request_id, decision)
            await self.cog.reply(click, '已記錄決定。申請人可在「我的申請」查看結果。')

        text += review_buttons(view, decision, partial(self.review, grant=grant, row=row), confirm)
        if decision is not None:
            text += '\n如申請人提交時已確認私訊安排，助手會嘗試私訊對方一次。'
        await self.cog.reply(interaction, text, view=view)


def add_actions(view, cog, card, info, viewer):
    seat = info['jobs'].get('review')
    joined = game_ids.membership_key(viewer)
    if not (joined and seat and seat['accepted'] and card['status'] == 'open' and not card['archived']):
        return
    action = Admission(cog, card, info, viewer.id, joined, seat['uid'])
    if not action.providers:
        return
    if is_admin_or_helper(viewer):
        view.button('入會審批設定 (Beta)', action.settings)
    if viewer.id == action.pic:
        view.button('待批申請 (Beta)', action.inbox)
    else:
        view.button('申請入會 (Beta)', action.start)
