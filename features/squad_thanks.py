"""Fixed appreciation within a private, verified ended-squad participant flow."""
import asyncio
import re
import sqlite3
import time

import discord

from core.card_navigation import MainMenuButton
from core.permissions import is_verified_member
from core.private_source import Source, SourceUnavailable, fresh_access, visible_people
from core.ui import SafeView, report_ui_error
from features import squad_participants
from features.menu_stats import run_stats
from features.notification_words import text
from features.plan_browse_ui import words
from features.squad_reunion import check, eligible as reunion_eligible

THANKS = '謝謝你一起玩，讓這一局更開心！'
REFRESH_ID = re.compile(r'sqt:r:(?P<owner>[1-9][0-9]{0,19}):(?P<guild>[1-9][0-9]{0,19}):'
                        r'(?P<channel>[1-9][0-9]{0,19}):(?P<message>[1-9][0-9]{0,19})')


async def route_refresh(i):
    """Read-only recovery, dispatched once by Bot even without a surviving View.

    Old random component IDs carry no source and cannot safely be recovered;
    those panels must be reopened from the public footprint.
    """
    data = getattr(i, 'data', None)
    if (getattr(i, 'type', None) != discord.InteractionType.component
            or not isinstance(data, dict) or data.get('component_type') != 2):
        return
    custom_id = data.get('custom_id', '')
    match = REFRESH_ID.fullmatch(custom_id) if isinstance(custom_id, str) else None
    if match is None:
        return
    source = Source(**{key: int(value) for key, value in match.groupdict().items()})
    if not await check(i, source):
        return
    await i.response.defer(ephemeral=True)
    try:
        await Thanks(source).render(i)
    except Exception as exc:
        await report_ui_error(i, exc)


class RefreshThanks(discord.ui.Button):
    def __init__(self, source, label):
        super().__init__(label=label, row=1,
                         custom_id=f'sqt:r:{source.owner}:{source.guild}:{source.channel}:{source.message}')

    def is_dispatchable(self):
        # The global route owns dispatch, including while the view is live.
        # Expiring this View must neither unregister it nor run two callbacks.
        return False

    async def callback(self, interaction):
        await route_refresh(interaction)


def eligible(source, member, message):
    return is_verified_member(member) and reunion_eligible(source, member, message)


async def open_thanks(i, source):
    if not await check(i, source):
        return
    await i.response.defer(ephemeral=True, thinking=True)
    await Thanks(source).render(i)


class Thanks(SafeView):
    def __init__(self, source):
        super().__init__(timeout=180)
        self.source = source
        self.expires = time.monotonic() + 180
        self.lock = asyncio.Lock()
        self.page = 0

    async def interaction_check(self, i):
        return await check(i, self.source)

    async def resolve(self, i):
        member, channel, message = await self.source.resolve(i)
        if time.monotonic() >= self.expires or not eligible(self.source, member, message):
            raise SourceUnavailable()
        return member, channel

    async def render(self, i, recipient=None, delta=0, group=None):
        async with self.lock:
            try:
                member, channel = await self.resolve(i)
                snapshot = await run_stats(squad_participants.get, self.source.message,
                                           self.source.guild, self.source.channel)
                if snapshot is None or str(self.source.owner) not in snapshot['names']:
                    raise SourceUnavailable()
                names = dict(await visible_people(
                    i.guild, channel, snapshot['names'], eligible=lambda m:
                    is_verified_member(m) and channel.permissions_for(m).read_message_history))
                names.pop(self.source.owner, None)
                if recipient is not None:
                    if recipient not in names:
                        raise SourceUnavailable()
                targets = group.intersection(names) if group is not None else set()
                if recipient is not None:
                    targets.add(recipient)
                for uid in targets:
                    target, _ = await fresh_access(i.guild, uid, self.source.channel)
                    if not is_verified_member(target):
                        raise SourceUnavailable()
                await self.resolve(i)
                receipt = ''
                if group is None and recipient is None:
                    sent, received = await run_stats(squad_participants.thanks_status, self.source)
                elif group is None:
                    created, sent, received = await run_stats(squad_participants.thanks, self.source, recipient)
                else:
                    created, sent, received = await run_stats(squad_participants.thanks_many, self.source, targets)
                    receipt = words(i, f'本次新增 {created} 份隊友讚賞。', f'今次新增咗 {created} 份隊友讚賞。') + '\n\n'

                if recipient is not None:
                    receipt = words(i,
                        ('已記錄' if created else '已記錄過，沒有重複送出') + f'給 {names[recipient]} 的隊友讚賞。\n\n',
                        ('已記錄' if created else '已記錄過，冇重複送出') + f'畀 {names[recipient]} 嘅隊友讚賞。\n\n')
                count = len(received.intersection(names))
                candidates = [(uid, name) for uid, name in names.items() if uid not in sent]
                if names and not candidates:
                    heading = words(i, f'💛 已讚賞本局全部 {len(names)} 位隊友',
                                    f'💛 已讚晒今局 {len(names)} 位隊友')
                else:
                    heading = '💛 隊友讚賞'
                body = heading + '\n' + receipt
                if candidates:
                    body += words(i, '可選一位隊友或感謝全場：', '可以揀一位今局隊友，或者一次過多謝全場：')
                    body += '\n「' + THANKS + '」\n'
                if candidates or not names:
                    body += words(i, f'你已讚賞 {len(sent)} 位隊友。\n', f'你已經讚咗 {len(sent)} 位隊友。\n')
                body += words(i, f'你在本局收到 {count} 份讚賞。', f'你今局收到 {count} 份讚賞。')
                body += words(i, '\n只在私人頁面查看；不發通知、不加分，也不公開排名。', '\n只喺私人頁面睇；唔發通知、唔加分，亦唔公開排名。')
                if not names:
                    body += words(i, '\n目前沒有可讚賞的隊友。', '\n暫時冇可讚賞嘅隊友。')
                self.controls(i, candidates, delta, received)
                kwargs = dict(content=body, embed=None, view=self)
            except (SourceUnavailable, OSError, ValueError, sqlite3.Error):
                self.clear_items()
                kwargs = dict(content=text(i.user, 'denied'), embed=None, view=None)
            await i.edit_original_response(**kwargs, allowed_mentions=discord.AllowedMentions.none())

    def controls(self, i, candidates, delta, received):
        self.clear_items()
        pages = max(1, (len(candidates) + 19) // 20)
        self.page = max(0, min(self.page + delta, pages - 1))
        if candidates:
            options = [discord.SelectOption(label=name[:80], value=str(uid), description='留下本局隊友讚賞')
                       for uid, name in candidates[self.page * 20:(self.page + 1) * 20]]
            select = discord.ui.Select(placeholder=words(i, '選擇隊友並送出感謝', '揀隊友並送出多謝'),
                                       options=options, row=0)
            offered = {int(option.value) for option in options}

            async def choose(interaction):
                if not await check(interaction, self.source):
                    return
                await interaction.response.defer(ephemeral=True)
                try:
                    recipient = int(select.values[0])
                    if recipient not in offered:
                        raise ValueError()
                except (ValueError, IndexError):
                    await interaction.edit_original_response(content=text(interaction.user, 'denied'),
                        embed=None, view=None, allowed_mentions=discord.AllowedMentions.none())
                    return
                await self.render(interaction, recipient)

            select.callback = choose
            self.add_item(select)
            group = frozenset(uid for uid, _ in candidates)
            self.group_button(group, words(i, '讚賞全場', '讚全場'))
            returned = group.intersection(received)
            if returned:
                self.group_button(returned, f'回讚（{len(returned)} 人）')
        for key, change, disabled in [('previous', -1, self.page == 0),
                                      ('next', 1, self.page == pages - 1)]:
            button = discord.ui.Button(label=text(i.user, key), disabled=disabled, row=1)

            async def move(interaction, change=change):
                if not await check(interaction, self.source):
                    return
                await interaction.response.defer(ephemeral=True)
                await self.render(interaction, delta=change)

            button.callback = move
            self.add_item(button)
        self.add_item(RefreshThanks(self.source, text(i.user, 'refresh')))
        self.add_item(MainMenuButton(row=2))

    def group_button(self, recipients, label):
        button = discord.ui.Button(label=label, emoji='💛', row=1)

        async def send(interaction):
            if not await check(interaction, self.source):
                return
            await interaction.response.defer(ephemeral=True)
            await self.render(interaction, group=recipients)

        button.callback = send
        self.add_item(button)
