"""Invitation-only, disposable two-person rehearsal. No live directory or room adapter."""
from __future__ import annotations

import asyncio
from functools import partial
import hashlib
import sqlite3
import time

import discord

import config
from core.permissions import is_server_admin
from features.community_management import eligible, nominate_job, respond_job
from features.game_ids import membership_key

CHANNEL = 1564479766013149286  # 驗收手記
# Pin the invited guest without putting a personal snowflake into the directory or UI.
GUEST = 'b1e455c119e7cacb8e8569175d41ad54c8fe17b3fb1e883b0e96fb0e277c7534'
OWNER = '1699c417c9ab6b3b2e04221d29a28b7dea7df4b0044c211c9e20dfae192c999e'
DURATION = 20 * 60
DENIED = '無法確認本輪資格或按鈕已失效。請由驗收手記重新進入。'
MENTIONS = discord.AllowedMentions.none()


def require(ok):
    if not ok:
        raise ValueError


def participant(member, channel):
    require(eligible(member) and membership_key(member) and member.guild is channel.guild
            and channel.permissions_for(member).view_channel)
    if member.id == member.guild.owner_id:
        require(is_server_admin(member) and hashlib.sha256(member.name.encode()).hexdigest() == OWNER)
        return True
    digest = hashlib.sha256(f'{member.guild.id}/{member.id}'.encode()).hexdigest()
    require(digest == GUEST and not is_server_admin(member))
    return False


def location(i):
    guild, channel = i.guild, i.channel
    require(i.guild_id == config.GUILD_ID and guild and guild.id == i.guild_id
            and not guild.unavailable and isinstance(channel, discord.TextChannel)
            and channel.guild is guild and channel.id == i.channel_id == CHANNEL)
    current = guild.get_channel(CHANNEL)
    sibling = guild.get_channel(config.SQUAD_TEST_CHANNEL_ID)
    require(isinstance(current, discord.TextChannel) and isinstance(sibling, discord.TextChannel)
            and current.category and '測試' in current.category.name
            and current.category_id == sibling.category_id == channel.category_id)
    return current


async def verify(bot, i, seats):
    channel = location(i)
    admin = participant(i.user, channel)
    identity = (i.user.id, membership_key(i.user))
    require(seats.get(admin, identity) == identity and (admin or True in seats))
    expected = {**seats, admin: identity}
    guild = await bot.fetch_guild(config.GUILD_ID)
    require(guild.id == config.GUILD_ID and not guild.unavailable)
    source, *members = await asyncio.gather(guild.fetch_channel(CHANNEL),
                                           *(guild.fetch_member(uid) for uid, _ in expected.values()))
    channel = location(i)
    require(bot.is_ready() and guild.owner_id == i.guild.owner_id
            and isinstance(source, discord.TextChannel) and source.guild is guild
            and source.id == channel.id and source.category_id == channel.category_id
            and participant(i.user, channel) == admin)
    for (role, (uid, joined)), member in zip(expected.items(), members):
        cached = i.guild.get_member(uid)
        require(participant(member, source) == role and participant(cached, channel) == role
                and member.id == uid == cached.id and membership_key(member) == joined == membership_key(cached))
    return admin, identity


async def deny(i):
    send = i.followup.send if i.response.is_done() else i.response.send_message
    await send(DENIED, ephemeral=True, allowed_mentions=MENTIONS)


class PairDemo:
    """One round at a time. Re-entry replaces one private panel, never extends the lease."""
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.active = None
        self.unloaded = False

    def close(self):
        self.unloaded = True
        if self.active:
            self.active.finish()

    async def enter(self, i):
        try:
            require(i.type == discord.InteractionType.application_command)
            await i.response.defer(ephemeral=True, thinking=True)
            async with self.lock:
                current = self.active
                admin, identity = await verify(self.bot, i, current.seats if current else {})
                require(not self.unloaded and self.active is current)
                if not current:
                    require(admin)
                    self.active = current = Round(self)
                current.check()
                require(admin or current.started)
                current.seats[admin] = identity
                old = current.pages.get(admin)
                if old:
                    old.clear()
                page = current.pages[admin] = Page(current, admin)
                await page.home(i)
                await page.publish(i)
        except (ValueError, discord.DiscordException, TimeoutError, sqlite3.Error):
            await deny(i)


class Round:
    def __init__(self, controller):
        self.controller = controller
        self.deadline = time.monotonic() + DURATION
        self.timer = asyncio.get_running_loop().call_later(DURATION, self.finish)
        self.seats = {}
        self.pages = {}
        self.jobs = {}
        self.selected = None
        self.started = False
        self.admission = None

    def check(self):
        if time.monotonic() >= self.deadline:
            self.finish()
        require(self.controller.active is self)

    def finish(self):
        if self.controller.active is not self:
            return
        self.controller.active = None
        self.timer.cancel()
        for page in self.pages.values():
            page.clear()
        self.pages.clear()
        self.seats.clear()
        self.jobs.clear()
        self.selected = None
        if self.admission:
            self.admission.close()
            self.admission = None


def button(view, label, callback):
    item = discord.ui.Button(label=label)
    item.callback = callback
    view.add_item(item)


class Page:
    """Collect child panels synchronously. Only the outer gate edits a Discord message."""
    def __init__(self, session, admin):
        self.session, self.admin = session, admin
        self.message_id = self.view = self.content = self.embed = None

    def clear(self):
        if self.view:
            self.view.stop()
        self.view = self.message_id = self.content = self.embed = None

    async def show(self, content, view, *, home=False, embed=None):
        self.content, self.view, self.embed = content, view, embed
        if not home:
            button(view, '返回驗收', self.home)
        button(view, '結束並清除', self.end)

    async def publish(self, i):
        session, view = self.session, self.view
        session.check()
        view.timeout = max(1, session.deadline - time.monotonic())
        for item in view.children:
            item.callback = partial(self.dispatch, view, item.callback)
        role = '指定 PIC／模擬房主' if self.admin else '申請人／非房主'
        msg = await i.edit_original_response(
            content=f'**公會雙人驗收 (Beta)** · {role} · 全部虛構，不發通知\n{self.content}',
            view=view, embed=self.embed, allowed_mentions=MENTIONS)
        self.content = self.embed = None
        if session.controller.active is session:
            self.message_id = msg.id
        else:
            view.stop()

    def valid(self, i, view):
        from features.squad_community import private_source
        session = self.session
        session.check()
        require(session.pages.get(self.admin) is self and view is self.view and not view.is_finished()
                and private_source(i, session.seats[self.admin][0], self.message_id))

    async def dispatch(self, view, action, i):
        controller = self.session.controller
        try:
            self.valid(i, view)
            await i.response.defer()
            async with controller.lock:
                self.valid(i, view)
                admin, _ = await verify(controller.bot, i, self.session.seats)
                self.valid(i, view)
                require(admin == self.admin)
                await action(i)
                if not self.session.controller.active:
                    return
                require(self.view is not view)
                view.stop()
                await self.publish(i)
        except (ValueError, discord.DiscordException, TimeoutError, sqlite3.Error):
            await deny(i)

    async def end(self, i):
        self.session.finish()
        await i.edit_original_response(content='本輪已結束並清除。已顯示的內容無法收回。',
                                       view=None, embed=None, allowed_mentions=MENTIONS)

    async def start(self, i):
        from features.community_demo_admission import DemoAdmission
        require(self.admin and not self.session.started)
        self.session.admission = DemoAdmission()
        self.session.started = True
        await self.home(i)

    async def home(self, i):
        view = discord.ui.View()
        if not self.session.started:
            button(view, '開始一次驗收', self.start)
            return await self.show('20 分鐘內有效。只用預設測試資料，兩人均可隨時清除。', view, home=True)
        if False not in self.session.seats:
            button(view, '重新整理', self.home)
            return await self.show('等另一位測試者用「/公會 查看」輸入「雙人驗收」。', view, home=True)
        button(view, '公會分工', self.jobs)
        button(view, '入會申請', self.applications)
        button(view, '模擬房卡', self.room)
        await self.show('分工與審批分開。切換帳號後可用同一代碼重新進入。', view, home=True)

    async def applications(self, i):
        await self.session.admission.open(i, admin=self.admin, show=self.show)

    async def jobs(self, i):
        view = discord.ui.View()
        before = self.session.jobs
        seat = before.get('recruit')
        visible = seat and seat['accepted']
        label = '測試隊員' if visible else '未列名'

        async def change(click):
            require(self.session.jobs is before)
            if self.admin:
                self.session.jobs = nominate_job(before, 'recruit', 2)
            else:
                self.session.jobs = respond_job(before, 'remove-recruit' if visible else 'recruit', 2)
            await self.jobs(click)

        if self.admin and not seat:
            button(view, '提名測試隊員', change)
        if not self.admin and seat:
            button(view, '取消列名' if visible else '同意列名', change)
        button(view, '重新整理', self.jobs)
        await self.show(f'測試 FC · 招募聯絡　{label}\n列名只供本輪雙方查看，不會授予審批權。', view)

    async def room(self, i):
        view = discord.ui.View()
        button(view, '選擇公會', self.pick)
        button(view, '重新整理', self.room)
        name = '測試 FC' if self.session.selected else '未選擇'
        await self.show(f'模擬房卡 · FC 27 · {name}\n只有模擬房主可以更改。', view)

    async def pick(self, i):
        from features.squad_community import CommunityPicker
        if not self.admin:
            return await self.show('你不是模擬房主，房卡未改動。', discord.ui.View())
        picker = CommunityPicker(PracticeRoom(self), i.user.id, self.choose, self.session.selected, game='FC 27')
        await picker.render(i)

    async def choose(self, i, key):
        require(self.admin and key in (None, 'demo-fc'))
        self.session.selected = key
        await self.room(i)


class PracticeRoom:
    """Only the community picker interface, with no access to real room operations."""
    def __init__(self, page):
        self.page = page
        self.directory = self

    def cards(self):
        return [dict(key='demo-fc', name='測試 FC', game='EA SPORTS FC', archived=False),
                dict(key='demo-mh', name='測試 MH', game='Monster Hunter', archived=False)]

    def get(self, key):
        for card in self.cards():
            if card['key'] == key:
                return card
        raise ValueError

    async def authorize(self, i, **kwargs):
        return self.page.admin and self.page.session.seats[True][0] == i.user.id

    async def send_panel(self, i, *, embed, view, replace):
        await self.page.show('只列出同遊戲公會。', view, embed=embed)
