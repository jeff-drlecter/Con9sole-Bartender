"""Position controls live on the original private management reply only."""
import asyncio

import discord

from core.channel_names import is_squad_chat_name
from features.menu_actions import is_private_component
from features.plan_positions import FC, POSITIONS, WITHDRAW, eligible
from features.plan_services import AccessError, fresh_source
from features.squad_chat_prompt import SPORTS

NONE = discord.AllowedMentions.none()
STALE = '未能核對本局、報名或權限，請從原卡重新開啟名單。'


def destination(channel):
    return (isinstance(channel, discord.TextChannel) and channel.id == FC
            and channel.category_id == SPORTS[FC][0] and channel.name.startswith('fc-')
            and is_squad_chat_name(channel.name))


async def authorize(cog, interaction, plan):
    from cogs.squad_plans import can_read
    uid, guild = interaction.user.id, interaction.guild
    if (not guild or guild.id != interaction.guild_id or not eligible(plan, uid, cog.book.clock())
            or plan['guild'] != guild.id or plan['channel'] != interaction.channel_id
            or not destination(interaction.channel) or not can_read(interaction)):
        return False
    try:
        member, channel = await fresh_source(guild, uid, plan['channel'])
        if (member.id != uid or not destination(channel) or not member.guild.default_role
                or any(member.guild.get_role(r) is None for r in member._roles)):
            return False
        card = await channel.fetch_message(plan['message'])
        return (card.id == plan['message'] and card.channel.id == channel.id
                and card.author.id == cog.bot.user.id and not card.webhook_id)
    except (AccessError, discord.HTTPException, discord.RateLimited, OSError):
        return False


class PositionPanel:
    def __init__(self, view, actor, ticket):
        self.view, self.actor = view, actor
        self.message_id = None
        self.lock = asyncio.Lock()
        self.controls = ()
        self.install(ticket)

    def remove(self):
        for item in self.controls:
            self.view.remove_item(item)
        self.controls = ()

    def install(self, ticket):
        self.remove()
        options = [discord.SelectOption(label=f'{code} {name}' if code != 'flex' else name, value=code)
                   for code, name in POSITIONS.items()]
        options.append(discord.SelectOption(label='撤回意向', value=WITHDRAW))
        choose = discord.ui.Select(placeholder='今場踢咩位？選擇、改選或撤回', options=options, row=3)
        refresh = discord.ui.Button(label='更新踢位人數', row=4)
        self.controls = (choose, refresh)
        for item in self.controls:
            async def callback(i, item=item):
                # Read the immutable interaction payload, not a shared Select's latest values.
                data = i.data or {}
                values = data.get('values')
                if (not self.accepts(i) or item not in self.controls or item.custom_id != data.get('custom_id')
                        or (item is choose and (not isinstance(values, list) or len(values) != 1
                            or not isinstance(values[0], str) or values[0] not in (*POSITIONS, WITHDRAW)))):
                    await i.response.send_message(STALE, ephemeral=True, allowed_mentions=NONE)
                    return
                await i.response.defer()
                async with self.lock:
                    value = values[0] if item is choose else None
                    if not await self.update(i, ticket, value):
                        await i.followup.send(STALE, ephemeral=True, allowed_mentions=NONE)
            item.callback = callback
            self.view.add_item(item)

    def handles(self, interaction):
        return any(item.custom_id == (interaction.data or {}).get('custom_id') for item in self.controls)

    def accepts(self, i):
        return (i.user.id == self.actor and is_private_component(i) and self.message_id
                and i.message.id == self.message_id and i.message.id != self.view.initial['message']
                and not self.view.is_finished())

    async def update(self, i, ticket, value):
        from cogs.squad_plans import roster_summary
        from features.plan_roster import roster_page
        view = self.view
        book = view.cog.book
        plan = book.get(view.key)
        if (not self.controls or not view.current_panel(plan)
                or not await authorize(view.cog, i, plan) or not self.accepts(i)):
            return False
        result = book.positions.apply(book, plan, self.actor, page=ticket, value=value)
        if result is None:
            return False
        new_ticket, summary = result
        self.install(new_ticket)
        content = roster_summary(plan, self.actor == plan['owner'])
        if view.rescue and view.rescue.current(plan, i, book.clock()):
            content += '\n' + view.rescue.prompt(i.user)
        embeds, _, last = roster_page(i.guild, plan)
        if last:
            content += '\n請從原卡開啟分頁名單查看全隊。'
        try:
            await i.edit_original_response(content=content + '\n\n' + summary, view=view,
                                           embeds=[] if last else embeds, allowed_mentions=NONE)
        except (discord.HTTPException, discord.RateLimited, OSError):
            # A lost response must not replay a selection or undo a withdrawal.
            await i.followup.send('已處理，但未能更新畫面。請從原卡重新開啟名單核對或撤回。',
                                  ephemeral=True, allowed_mentions=NONE)
        return True
