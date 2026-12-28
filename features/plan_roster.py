"""Private roster pages. Resolve avatars from the guild cache only."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import discord

from core.ui import SafeView
from features.member_names import member_label
from features.plan_services import AccessError, fresh_source, source

SIZE = 6
ANIMALS = ('🐻', '🐱', '🐶', '🦊', '🐧', '🐼')
NONE = discord.AllowedMentions.none()


def roster_page(guild, plan, page=0):
    ids = [plan['owner'], *plan['members']]
    last = (len(ids) - 1) // SIZE
    page = max(0, min(page, last))
    embeds = []
    for uid in ids[page * SIZE:(page + 1) * SIZE]:
        if uid == plan['owner']:
            status, color = '👑 發起人', 0xE9AA45
        elif uid in plan.get('unconfirmed', ()):
            status, color = '💭 待重新確認', 0x939BB3
        elif uid in plan.get('late', ()):
            status, color = '🕒 稍後到', 0x6689E9
        else:
            status, color = '✅ 已確認', 0x31B290
        embed = discord.Embed(color=color)
        member = guild.get_member(uid) if hasattr(guild, 'get_member') else None
        avatar = getattr(member, 'display_avatar', None)
        # Author names are plain text. Never render a display name as a link or ping.
        name = ' '.join(member_label(member).split())[:100]
        if name and avatar:
            embed.set_author(name=f'{name}  ·  {status}', icon_url=avatar.with_size(64).url)
        else:
            embed.description = f'{ANIMALS[uid % len(ANIMALS)]} <@{uid}>  ·  {status}'
        embeds.append(embed)
    return embeds, page, last


class RosterPages(SafeView):
    def __init__(self, cog, plan, viewer, page, last):
        super().__init__(timeout=180)
        self.cog, self.viewer, self.page = cog, viewer, page
        self.key, self.channel, self.message = plan['id'], plan['channel'], plan['message']
        self.previous.disabled = page == 0
        self.forward.disabled = page == last

    async def turn(self, i, offset, *, new_reply=False):
        def current():
            p = self.cog.book.get(self.key)
            if (not p or p['guild'] != i.guild_id or p['channel'] != self.channel
                    or p['message'] != self.message or i.channel_id != self.channel):
                raise AccessError('source_mismatch')
            return p

        if i.user.id != self.viewer:
            await i.response.send_message('請從原卡開啟自己的名單。', ephemeral=True)
            return
        if new_reply:
            # A roster opened from room controls must not replace those controls.
            await i.response.defer(ephemeral=True, thinking=True)
        else:
            await i.response.defer()
        try:
            await source(self.cog, i.guild, self.viewer, current())
            plan = current()
        except (AccessError, OSError, discord.HTTPException):
            await i.edit_original_response(content='無法核對原卡或權限，請從原卡重新開啟名單。',
                                           embeds=[], view=None, allowed_mentions=NONE)
            return
        embeds, page, last = roster_page(i.guild, plan, self.page + offset)
        view = RosterPages(self.cog, plan, self.viewer, page, last) if last else None
        await i.edit_original_response(content=f'隊友名單 · {page + 1}/{last + 1}',
                                       embeds=embeds, view=view, allowed_mentions=NONE)

    @discord.ui.button(label='上一頁')
    async def previous(self, i, button):
        await self.turn(i, -1)

    @discord.ui.button(label='下一頁')
    async def forward(self, i, button):
        await self.turn(i, 1)


class OnTimeButton(discord.ui.Button):
    """Bound to one member's private reply to the original card."""

    def __init__(self, panel, actor, category):
        super().__init__(label='改為準時', style=discord.ButtonStyle.primary, row=1)
        self.panel, self.actor, self.category = panel, actor, category
        self.message_id = self.roster = None
        self.loading = False
        self.expires = asyncio.get_running_loop().time() + panel.timeout

    def accepts(self, i):
        from features.menu_actions import is_private_component
        from cogs.squad_plans import allowed, can_read
        plan = self.panel.initial
        return bool(self.message_id and not self.panel.is_finished() and self in self.panel.children
                    and asyncio.get_running_loop().time() < self.expires
                    and i.user.id == self.actor and is_private_component(i)
                    and i.message.id == self.message_id and i.message.id != plan['message']
                    and (i.data or {}).get('custom_id') == self.custom_id
                    and i.guild and i.guild.id == i.guild_id == plan['guild']
                    and i.channel_id == plan['channel'] and can_read(i) and allowed(i)
                    and i.channel.id == plan['channel'] and i.channel.category_id == self.category)

    def current(self, i, plan):
        """No await between checking the latest gateway state and writing or rendering."""
        from cogs.squad_plans import allowed, can_read
        from features.plan_positions_ui import destination
        from features.squad_plans import confirmed
        view = self.panel
        current = view.cog.book.get(view.key)
        guild = i.guild
        member = guild.get_member(self.actor)
        channel = guild.get_channel(plan['channel'])
        if (guild.unavailable is not False or not member or not channel
                or member.id != self.actor or member.guild is not guild or channel.guild is not guild
                or member.bot or member.pending or not guild.default_role
                or any(guild.get_role(r) is None for r in member._roles)
                or not view.current_panel(current) or view.is_finished()
                or current['status'] != 'open' or current.get('revision') != plan['revision']
                or self.actor not in confirmed(current)):
            return False
        latest = SimpleNamespace(guild_id=guild.id, user=member, channel=channel)
        return (can_read(latest) and channel.category_id == self.category and allowed(latest)
                and (not view.positions or destination(channel)))

    async def authorized(self, i):
        from cogs.squad_plans import allowed
        from features.plan_positions_ui import destination
        p = self.panel.initial
        card = await i.channel.fetch_message(p['message'])
        if (card.id != p['message'] or card.channel.id != p['channel']
                or card.author.id != self.panel.cog.bot.user.id or card.webhook_id):
            return False
        member, channel = await fresh_source(i.guild, self.actor, p['channel'])
        return (member.id == self.actor and not member.pending and member.guild.default_role
                and all(member.guild.get_role(r) is not None for r in member._roles)
                and channel.id == p['channel'] and channel.category_id == self.category
                and allowed(SimpleNamespace(user=member, guild_id=i.guild_id), channel)
                and (not self.panel.positions or destination(channel)))

    async def callback(self, i):
        from features.plan_positions_ui import STALE
        if not self.accepts(i):
            await i.response.send_message(STALE, ephemeral=True, allowed_mentions=NONE)
            return
        if self.loading:
            await i.response.send_message('名單未載入完成，請稍後再試或從原卡重開名單。',
                                          ephemeral=True, allowed_mentions=NONE)
            return
        await i.response.defer()
        view = self.panel
        # A position change and a timing change edit the same ephemeral reply.
        async with view.positions.lock if view.positions else nullcontext():
            async with view.cog.lock:
                try:
                    if not self.accepts(i) or not await self.authorized(i):
                        raise AccessError('stale')
                    with view.cog.book.lock:
                        if not self.accepts(i) or not self.current(i, view.initial):
                            raise AccessError('stale')
                        plan = view.cog.book.mark_on_time(view.initial, self.actor)
                except (AccessError, ValueError, OSError, discord.HTTPException, discord.RateLimited):
                    await i.followup.send(STALE, ephemeral=True, allowed_mentions=NONE)
                    return
                view.remove_item(self)
                try:
                    refreshed = await view.cog.refresh(plan)
                except (discord.HTTPException, discord.RateLimited, OSError):
                    refreshed = False  # The RSVP write has already committed.
            try:
                await self.render(i, plan, refreshed)
            except (discord.HTTPException, discord.RateLimited, OSError):
                await i.followup.send('已改為準時，請從原卡重新開啟名單核對。',
                                      ephemeral=True, allowed_mentions=NONE)

    async def render(self, i, plan, refreshed):
        from cogs.squad_plans import roster_summary
        view = self.panel
        note = '已改為準時。名額及提醒設定不變。'
        if not refreshed:
            await i.edit_original_response(content=note + '原卡未能確認更新，請重新開啟名單核對。',
                                           embeds=[], view=None, allowed_mentions=NONE)
            return
        if not self.current(i, plan):
            await i.followup.send(note + '請從原卡重新開啟名單。', ephemeral=True, allowed_mentions=NONE)
            return
        content = note + '\n' + roster_summary(plan, False)
        if view.positions:
            positions = view.cog.book.positions
            entry = positions.entries.get((view.key, self.actor))
            content += '\n\n' + positions.summary(plan, entry.choice if entry else None)
        # Show the changed player's own page, including when the roster spans replies.
        page = (plan['members'].index(self.actor) + 1) // SIZE
        embeds, page, last = roster_page(i.guild, plan, page)
        await i.edit_original_response(content=content, embeds=[] if last else embeds,
                                       view=view, allowed_mentions=NONE)
        if last and self.roster and self.current(i, plan):
            await self.roster.edit(content=f'隊友名單 · {page + 1}/{last + 1}', embeds=embeds,
                                   view=RosterPages(view.cog, plan, self.actor, page, last),
                                   allowed_mentions=NONE)
