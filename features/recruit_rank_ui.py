"""Only the recruiting player may opt into a public tier and a private card update."""
from types import SimpleNamespace

import discord
import config
from core.ui import SafeModal
from features.language_preferences import language
from features.recruit_rank import LADDERS, UNRANKED, declaration, describe, ladder

NONE = discord.AllowedMentions.none()


class RankForm(SafeModal):
    def __init__(self, actor, key, submit, *, voice=False):
        self.actor, self.key, self.submit = actor.id, key, submit
        label, tiers, _, maximum = LADDERS[key]
        hk = language(actor) == 'hk'
        super().__init__(title=f'{label} · 我的排位', timeout=180)
        choices = [UNRANKED, *tiers]
        options = [discord.SelectOption(label=t, value=t) for t in choices]
        if not voice:
            options.append(discord.SelectOption(label='這次不顯示，也不更新會員卡', value='skip'))
        self.tier = discord.ui.Select(options=options, placeholder='新賽季可選「尚未定級」')
        note = ('送出後更新原招募卡' if voice else '確認發起後顯示於招募卡') + '，並更新你的私人會員卡（顯示 30 天）。'
        if hk:
            note = ('送出後更新原招募卡' if voice else '確認開局後喺招募卡顯示') + '，同時更新你嘅私人會員卡（顯示 30 日）。'
        self.add_item(discord.ui.Label(text='今季排位（自行填報）' if hk else '本季牌階（自行填報）',
                                      description=note, component=self.tier))
        self.division = discord.ui.Select(required=False, min_values=0, placeholder='沒有小級可留空',
            options=[discord.SelectOption(label=d, value=d) for d in ('I', 'II', 'III', 'IV', 'V')[:maximum]])
        self.add_item(discord.ui.Label(text='小級（選填）', component=self.division))
        self.season = discord.ui.TextInput(required=False, placeholder='只填數字，例如 19', max_length=3)
        self.add_item(discord.ui.Label(text='賽季編號（選填）', component=self.season))

    async def on_submit(self, i):
        if i.guild_id != config.GUILD_ID or i.user.id != self.actor or self.is_finished():
            return await i.response.send_message('請重新開啟自己的招募設定。', ephemeral=True)
        tier = self.tier.values[0] if len(self.tier.values) == 1 else ''
        division = self.division.values[0] if self.division.values else ''
        try:
            rank = None if tier == 'skip' else declaration(self.key, tier, division, self.season.value.strip())
        except ValueError as exc:
            return await i.response.send_message(str(exc), ephemeral=True)
        await self.submit(i, rank)


def draft_rank_line(view):
    rank = getattr(view, 'recruit_rank', None)
    if not rank:
        return ''
    return f"\n🏅 發起人自報排位：{describe(rank, rank['ladder'])}（發起後公開於招募卡，同步私人會員卡）"


def add_rank(view, data, owner, *, channel_id=None):
    key = ladder(data.get('game'), data.get('mode'))
    if not key:
        return
    # Deliberately separate from editable/reusable seed data. Never prefill a previous rank.
    view.recruit_rank = None
    button = discord.ui.Button(label='我的排位（選填）', emoji='🏅', row=1)

    def current(i):
        return (i.user.id == owner and i.guild_id == config.GUILD_ID and not view.used
                and not view.is_finished() and ladder(data['game'], data['mode']) == key)

    async def open_form(i):
        if not current(i):
            return await i.response.send_message('請重新開啟自己的草稿。', ephemeral=True)
        expected = view.recruit_rank

        async def selected(click, rank):
            await update_preview(view, click, owner, channel_id or view.channel.id,
                                 lambda: current(click) and view.recruit_rank is expected,
                                 'recruit_rank', rank)

        await i.response.send_modal(RankForm(i.user, key, selected))
    button.callback = open_form
    view.add_item(button)


async def update_preview(view, i, owner, channel_id, current, field, value):
    """One lock for both private editors, including pending interest conversions."""
    from cogs.squad_plans import allowed
    from features.plan_services import fresh_source, AccessError
    hk = language(i.user) == 'hk'
    if not current() or getattr(view, 'rank_busy', False):
        return await i.response.send_message('草稿更新咗，請重新揀。' if hk else '草稿已更新，請重新選擇。', ephemeral=True)
    # InterestDraft also checks this flag before and after its authorization await.
    view.rank_busy = True
    updated = False
    try:
        await i.response.defer()
        member, channel = await fresh_source(i.guild, owner, channel_id)
        if not current() or not allowed(SimpleNamespace(user=member, guild_id=i.guild_id), channel):
            raise AccessError('expired')
        setattr(view, field, value)
        await i.edit_original_response(content=view.summary(), view=view, allowed_mentions=NONE)
        updated = True
    except (AccessError, discord.HTTPException, OSError):
        await i.followup.send('未能確認更新，草稿已關閉。請重新開啟。', ephemeral=True)
    finally:
        if not updated:
            view.used = True
            setattr(view, field, None)
        view.rank_busy = False
