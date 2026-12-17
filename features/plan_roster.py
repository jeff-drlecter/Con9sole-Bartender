"""Private roster pages. Resolve avatars from the guild cache only."""
import discord

from core.ui import SafeView
from features.member_names import member_label
from features.plan_services import AccessError, source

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
