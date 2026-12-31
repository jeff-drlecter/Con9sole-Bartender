"""Private, freshly queried pages; original cards retain the signup controls."""
from datetime import datetime
from features.squad_plans import HK, PLAY_STYLES, PREFERENCES, tonight_end
import math
import discord
from core.ui import SafeView, SafeModal
from features.community_game import same_game
from features.squad_game_chat import carry_chat, chat_identity
from features.plan_services import query, fresh_source, AccessError
from features.plan_community import add_draft_picker, draft_line
from features.language_preferences import language
from features.resident_package import TONIGHT_PRESETS
from features.team_context import add_context, preview_line


def words(i,neutral,hk):return hk if language(i.user)=='hk' else neutral


async def next_steps(i):
    from core import newcomer_routes
    if hasattr(newcomer_routes,'show_next_steps'):
        await newcomer_routes.show_next_steps(i,reason='no_destination')
    else:await newcomer_routes.show_route(i,'games')


def clipped(value, limit):
    text = discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))
    return text if len(text) <= limit else text[:limit - 1].rstrip('\\') + '…'


def accepting(cog, row):
    """A freshly authorized card, still within its signup window; never a live room."""
    if row.get('availability') != 'available' or not row.get('url'):
        return False
    if row.get('status') not in {'open', 'due', 'gathering'}:
        return False
    from features.squad_plans import deadline
    plan = cog.book.get(row['id'])
    return bool(plan and plan['status'] == row['status']
                and plan.get('revision',0) == row.get('revision')
                and cog.book.clock() <= deadline(plan))


def has_space(cog, row):
    if not accepting(cog, row):
        return False
    # An absent legacy capacity is unknown, not an unlimited recruitment card.
    if 'capacity' not in row or 'remaining' not in row:
        return False
    return (row['capacity'] is None and row['remaining'] is None
            or type(row['remaining']) is int and row['remaining'] > 0)


def can_pick(cog, row, actor):
    if not has_space(cog, row):
        return False
    from features.squad_plans import confirmed
    plan = cog.book.get(row['id'])
    return actor != plan['owner'] and actor not in confirmed(plan)


def tonight_pick(cog, row, actor, now, end):
    """Only future, verified slots; even an unconfirmed RSVP is already joined."""
    start = row.get('start')
    if type(start) not in (int, float) or not math.isfinite(start) or not now < start < end:
        return False
    if not can_pick(cog, row, actor):
        return False
    return actor not in cog.book.get(row['id'])['members']


def order_tonight(book, i, rows):
    # Only use channels that have already passed this request's source checks.
    if len(rows) < 2:
        return
    eligible = {row['channel'] for row in rows}
    frequent = book.frequent_channels(i.guild_id, i.user.id, eligible)

    def priority(row):
        if row['channel'] == i.channel_id:
            return 0
        if row['channel'] in frequent:
            return 1
        return 2 if row.get('play_style') == 'beginner' else 3

    rows.sort(key=lambda row: (priority(row), row['start'], row['id']))


async def browse(cog,i,*,mine=False,page=0,game='',space=False,tonight=False,beginner=False,replace=False,
                 previous_paging=None):
    tonight = tonight and not mine
    if not i.response.is_done():await i.response.defer(ephemeral=True)
    order, layout, size = TONIGHT_PRESETS['standard']
    if tonight:
        from features.resident_search import feature_mode
        preset = await feature_mode(i, 'tonight')
        order, layout, size = TONIGHT_PRESETS.get(preset, TONIGHT_PRESETS['standard'])
    # A page number from a different sort or size could silently skip results.
    reset = tonight and previous_paging is not None and previous_paging != (order, size)
    if reset:
        page = 0
    soonest = order == 'soonest'
    unavailable=False
    try:
        rows=await query(cog,i.guild,i.user.id,mine=mine,game=game,tonight=tonight,beginner=beginner,
                         one_away=tonight,fc_platform=tonight)
    except (AccessError,discord.HTTPException,OSError):
        rows=[];unavailable=True
    if space:
        rows=[r for r in rows if has_space(cog,r)]
    if beginner:
        rows=[r for r in rows if r.get('play_style') == 'beginner']
    now = cog.book.clock()
    end = tonight_end(now)
    if tonight:
        rows=[r for r in rows if tonight_pick(cog,r,i.user.id,now,end)]
        if soonest:
            rows.sort(key=lambda row: (row['start'], row['id']))
        else:
            order_tonight(cog.book, i, rows)
    pages = max(1, (len(rows) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    embed=discord.Embed(title=words(i,'我的約局' if mine else '看看現有約局','我嘅約局' if mine else '睇吓現有約局'))
    states=dict(open='預約中',due='待開局',gathering='集合中',live='進行中',ended='已結束',cancelled='已取消',expired='未開局',history='歷史紀錄',card_deleted='原卡已刪除',source_deleted='來源已刪除',temporary_failure='暫時無法核對',unknown_result='發送結果待核對',source_mismatch='原卡不符',posting='發送結果待核對')
    labels={0:'進行中',1:'即將開始',2:'歷史／來源狀態'}
    filters=[]
    if game:filters.append('遊戲：'+clipped(game,80))
    if beginner:filters.append('🌱 新手友善')
    if space:filters.append('尚有空位（不包括進行中房間）')
    if tonight:
        filters.append('今晚有空 · 截至 '+datetime.fromtimestamp(end,HK).strftime('%d/%m 04:00')+' UTC+8（不含截止時間）')
    if filters:embed.description='篩選：'+' · '.join(filters)
    if soonest and len(rows) > 1:
        embed.description += '\n' + words(i, '按開局時間由早到晚排列。', '最早開局嘅排先。')
    elif tonight and len(rows) > 1:
        embed.description += '\n' + words(i,
            '優先順序為本頻道、你常用來發起約局的頻道、新手友善約局。同類按時間排列。',
            '先列出呢個頻道、你常用嚟開局嘅頻道，再列出新手友善嘅局。同類按時間排。')
    if tonight and not game:
        embed.description+='\n'+words(i, '按「篩選遊戲」輸入遊戲名稱（例如 FC），或選「新手友善」。',
                                       '撳「揀遊戲篩選」輸入遊戲名（例如 FC），或者揀「新手友善」。')
    for r in rows[page*size:(page+1)*size]:
        detail=''
        if r['start']:detail+=f"<t:{int(r['start'])}:f>"
        minimum = r.get('one_away_minimum') if tonight else None
        if minimum is not None and tonight_pick(cog, r, i.user.id, cog.book.clock(), end):
            lead = words(i, '只差你一人！', '差你一個就夠人！')
            limit = f" · 上限 {r['capacity']} 人" if r['capacity'] is not None else ''
            detail += f"\n**{lead}** 預計 {r['total']} 人 · {minimum} 人成局{limit}"
        elif 'total' in r:detail+=f" · 預計 {r['total']} 人"
        detail+='\n'
        time_end = len(detail)
        if r['status']=='live':detail+='房間空位未核對\n'
        elif accepting(cog,r):
            if 'capacity' in r and r['capacity'] is None:detail+='招募人數不限\n'
            elif type(r.get('remaining')) is int:
                detail+=f"尚有 {r['remaining']} 個名額\n" if r['remaining']>0 else '報名已滿額\n'
            else:detail+='空位待核對\n'
        elif r['status'] in {'open','due','gathering'} and r.get('url'):
            detail+='報名狀態待核對\n'
        suffix = f" · {states.get(r['status'], '狀態待核對')}\n"
        link_label='前往原卡報名' if can_pick(cog,r,i.user.id) else '查看原卡'
        link = f"[{link_label}]({r['url']})" if r['url'] else states.get(r['availability'],'來源目前無法使用')
        style = PLAY_STYLES.get(r.get('play_style'))
        mic = PREFERENCES['mic'] if tonight and r.get('mic_optional') else ''
        platform = f"伺服器／跨平台（自報） · {r['server']}\n" if tonight and r.get('server') else ''
        if platform and style:
            # A longer translation must not displace the FC mode, mic or link.
            fixed = detail + r['mode'] + suffix + (' · ' + mic if mic else '') + '\n' + platform + link
            budget = 440 - len(fixed)
            if len(style) > budget:
                style = style[:budget-1] + '…' if budget > 0 else ''
        badges = ' · '.join(filter(None, (style, mic)))
        tags = (badges + '\n' if badges else '') + platform
        # Clip once, independent of layout. Keep the full original-card link last.
        mode_limit = min(160, 440 - len(detail) - len(suffix) - len(tags) - len(link))
        mode = clipped(r['mode'], mode_limit) if mode_limit > 0 else ''
        blocks = {'time': detail[:time_end], 'places': detail[time_end:],
                  'mode': mode + suffix, 'tags': tags}
        value = ''.join(blocks[key] for key in layout) + link
        embed.add_field(name=clipped(f"{r['game']} · {labels[r['group']]}",120),value=value,inline=False)
    if not rows:
        empty=words(i,'目前沒有符合篩選的約局，可清除篩選或發起約局。','暫時冇符合篩選嘅約局，可以清除篩選或發起約局。') if filters else words(i,'目前沒有可顯示的約局，可以發起約局，找隊友一起玩。','暫時冇可顯示嘅約局，可以發起約局，搵隊友一齊玩。')
        embed.description=((embed.description+'\n\n') if embed.description else '')+empty
    if unavailable:embed.description=words(i,'暫時無法核對約局；這不代表沒有約局。請重新整理。','暫時核對唔到約局；唔代表冇約局。請重新整理。')
    if reset and rows:
        embed.description += '\n' + words(i, '顯示設定已更新，已返回第一頁。', '顯示設定改咗，已返到第一頁。')
    embed.set_footer(text=f'{page+1}/{pages} · 名額以原卡最新狀態為準 · 報名不等於到場')
    view=BrowsePages(cog,i.user.id,i.guild_id,mine,page,game,len(rows),space=space,tonight=tonight,
                     paging=(order, size),beginner=beginner,empty=not rows and not unavailable,
                     random_pick=sum(can_pick(cog,r,i.user.id) for r in rows)>=2)
    if language(i.user)=='hk':
        view.children[3].label='揀遊戲篩選'
    if view.ideas_button is not None:
        view.ideas_button.label=words(i,'✨ 今晚玩什麼？','✨ 今晚玩咩好？')
    await i.edit_original_response(attachments=[], content=None,embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())


class BrowsePages(SafeView):
    def __init__(self,cog,owner,guild,mine,page,game,total,*,space=False,tonight=False,beginner=False,
                 empty=False,random_pick=False,paging=('standard', 10)):
        super().__init__(timeout=180)
        self.cog,self.owner,self.guild,self.mine,self.page,self.game=cog,owner,guild,mine,page,game
        self.beginner=beginner
        self.space=space
        self.tonight=tonight and not mine
        self.ideas_button=None
        for label,offset in [('上一頁',-1),('刷新',0),('下一頁',1)]:
            b=discord.ui.Button(label=label,disabled=(offset<0 and page==0) or (offset>0 and (page+1)*paging[1]>=total),row=0)
            async def callback(i,offset=offset):
                if not await self.interaction_check(i):return
                await browse(cog,i,mine=mine,page=page+offset,game=game,space=space,tonight=self.tonight,
                             beginner=self.beginner,replace=True,previous_paging=paging)
            b.callback=callback;self.add_item(b)
        b=discord.ui.Button(label='篩選遊戲',row=1);b.callback=self.filter;self.add_item(b)
        b=discord.ui.Button(label='尚有空位',style=discord.ButtonStyle.primary if space else discord.ButtonStyle.secondary,row=1);b.callback=self.available;self.add_item(b)
        b=discord.ui.Button(label='清除篩選',disabled=not (game or space or self.tonight or beginner),row=1 if mine else 3);b.callback=self.clear;self.add_item(b)
        b=discord.ui.Button(label='🌱 新手友善',style=discord.ButtonStyle.primary if beginner else discord.ButtonStyle.secondary,row=3)
        b.callback=self.novice;self.add_item(b)
        if random_pick:
            b=discord.ui.Button(label='🎲 隨機挑一局',row=2);b.callback=self.pick;self.add_item(b)
        if empty:
            b=discord.ui.Button(label='發起約局',style=discord.ButtonStyle.success,row=2);b.callback=self.create;self.add_item(b)
            if not mine:
                self.ideas_button=discord.ui.Button(label='✨ 今晚玩什麼？',row=2)
                self.ideas_button.callback=self.ideas;self.add_item(self.ideas_button)
        b=discord.ui.Button(label='返回主選單',row=2);b.callback=self.back;self.add_item(b)
        if not mine:
            b=discord.ui.Button(label='今晚有空',style=discord.ButtonStyle.primary if self.tonight else discord.ButtonStyle.secondary,row=1)
            b.callback=self.available_tonight;self.add_item(b)
        if self.tonight:
            b=discord.ui.Button(label='登記今晚有空', row=3)
            b.callback=self.match_players;self.add_item(b)
    async def match_players(self,i):
        if not await self.interaction_check(i):return
        from features.tonight_matching_ui import open_matching
        await open_matching(self.cog,i)

    async def interaction_check(self,i):
        if i.user.id==self.owner and i.guild_id==self.guild:return True
        await i.response.send_message(words(i,'請開啟自己的約局選單。','請開啟自己嘅約局選單。'),ephemeral=True);return False
    async def filter(self,i):
        if not await self.interaction_check(i):return
        await i.response.send_modal(GameFilter(self,i.user))

    async def available(self,i):
        if not await self.interaction_check(i):return
        await browse(self.cog,i,mine=self.mine,game=self.game,space=not self.space,tonight=self.tonight,beginner=self.beginner)

    async def available_tonight(self,i):
        if not await self.interaction_check(i):return
        await browse(self.cog,i,mine=self.mine,game=self.game,space=self.space,tonight=not self.tonight,beginner=self.beginner)

    async def novice(self,i):
        if not await self.interaction_check(i):return
        await browse(self.cog,i,mine=self.mine,game=self.game,space=self.space,tonight=self.tonight,beginner=not self.beginner)

    async def pick(self,i):
        if not await self.interaction_check(i):return
        await i.response.defer(ephemeral=True)
        try:
            rows=await query(self.cog,i.guild,i.user.id,mine=self.mine,game=self.game,tonight=self.tonight,
                             beginner=self.beginner)
        except (AccessError,discord.HTTPException,OSError):
            await i.edit_original_response(attachments=[], content=words(i,'暫時無法核對約局；請重新整理。','暫時核對唔到約局，請重新整理。'),embed=None,view=self,allowed_mentions=discord.AllowedMentions.none())
            return
        choices=[r for r in rows if can_pick(self.cog,r,i.user.id)]
        if self.beginner:
            choices=[r for r in choices if r.get('play_style') == 'beginner']
        if self.tonight:
            now=self.cog.book.clock()
            end=tonight_end(now)
            choices=[r for r in choices if tonight_pick(self.cog,r,i.user.id,now,end)]
        if not choices:
            await i.edit_original_response(attachments=[], content=words(i,'目前沒有可核對為尚有空位的約局，請重新整理或清除篩選。','暫時冇核對到尚有空位嘅約局，請重新整理或清除篩選。'),embed=None,view=self,allowed_mentions=discord.AllowedMentions.none())
            return
        from random import choice
        row=choice(choices)
        mode = ' · ' + clipped(row['mode'], 120) if row['mode'] else ''
        slots = '招募人數不限' if row['remaining'] is None else f"尚有 {row['remaining']} 個名額"
        embed=discord.Embed(title=words(i,'🎲 不如玩這一局？','🎲 不如玩呢一局？'),
            description=f"{clipped(row['game'],120)}{mode}\n<t:{int(row['start'])}:f> · {slots}\n[前往原卡查看及報名]({row['url']})")
        if row.get('play_style') in PLAY_STYLES:embed.description+='\n'+PLAY_STYLES[row['play_style']]
        if self.tonight:
            embed.description+='\n今晚有空 · 截至 '+datetime.fromtimestamp(end,HK).strftime('%d/%m 04:00')+' UTC+8（不含截止時間）'
        embed.set_footer(text=words(i,'未代你報名 · 名額以原卡最新狀態為準','未幫你報名 · 名額以原卡最新狀態為準'))
        await i.edit_original_response(attachments=[], content=None,embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())

    async def clear(self,i):
        if not await self.interaction_check(i):return
        await browse(self.cog,i,mine=self.mine)

    async def create(self,i):
        if not await self.interaction_check(i):return
        await self.cog.choose_destination(i)

    async def ideas(self,i):
        if not await self.interaction_check(i):return
        from cogs.squad_plans import can_read
        if not can_read(i):
            await i.response.send_message(words(i,'請重新開啟自己的約局選單。','請重新開啟自己嘅約局選單。'),ephemeral=True)
            return
        from features.plan_inspiration import inspire
        await inspire(self.cog,i)

    async def back(self,i):
        if not await self.interaction_check(i):return
        from core.newcomer_routes import NextSteps
        from core.private_source import Source
        await NextSteps(Source(self.owner,self.guild,i.channel_id)).back(i)


class GameFilter(SafeModal):
    def __init__(self,view,member=None):
        super().__init__(title='揀遊戲篩選' if language(member)=='hk' else '篩選遊戲');self.view=view
        self.game=discord.ui.TextInput(label='遊戲名（留空顯示全部）' if language(member)=='hk' else '遊戲名稱（留空顯示全部）',required=False,max_length=80)
        self.add_item(self.game)
    async def on_submit(self,i):
        if not await self.view.interaction_check(i):return
        await browse(self.view.cog,i,mine=self.view.mine,game=self.game.value.strip(),space=self.view.space,tonight=self.view.tonight,beginner=self.view.beginner)


class InstantDraft(SafeView):
    def __init__(self,cog,channel,owner,seed,member=None):
        super().__init__(timeout=180)
        self.cog,self.channel,self.owner,self.seed=cog,channel,owner,seed
        self.initial_chat = chat_identity(channel)
        self.used=False
        self.member=member
        self.host_notices=bool(seed.get('host_notices', True))
        add_draft_picker(self, self.seed, owner)
        from features.recruit_rank_ui import add_rank
        add_rank(self, self.seed, owner)
        add_context(self, self.seed, owner)
    def summary(self):
        from features.recruit_rank_ui import draft_rank_line
        s=self.seed
        safe=lambda value:discord.utils.escape_mentions(discord.utils.escape_markdown(str(value)))
        note='只係你嘅招募設定，唔會代其他人報名。' if language(self.member)=='hk' else '只代表你的招募設定，不會代他人報名。'
        return (f"🎮 {safe(s['game']) or '請先修改遊戲'}\n平台／模式：{safe(s['mode']) or '未填'} · 原有 {s['party']} 人 · 尚欠 {s['missing']} 人\n"
                f"{note}\n有人報名時提醒我：{'開啟' if self.host_notices else '關閉'}（原頻道短訊息，其他有權限成員可見）。\n現在玩不建立活動；原有隊友不用重複報名。"
                + draft_line(self.cog, s) + draft_rank_line(self) + preview_line(self, s, self.member)
                + f"\n確認後發布至 <#{self.channel.id}>")
    async def interaction_check(self,i):
        if getattr(self, 'rank_busy', False):
            await i.response.send_message('正在更新草稿，請稍後再試。', ephemeral=True)
            return False
        if i.user.id==self.owner and not self.used and not self.is_finished():return True
        await i.response.send_message(words(i,'此草稿已關閉，請重新開啟。','呢份草稿已關閉，請重新開啟。'),ephemeral=True);return False
    @discord.ui.button(label='發起',style=discord.ButtonStyle.success)
    async def publish(self,i,b):
        if not await self.interaction_check(i):return
        from cogs.squad_plans import PlanForm, allowed, same_chat_destination, squad_channel
        self.used=True # Before any await: a second click cannot submit this draft.
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            member,ch=await fresh_source(i.guild,i.user.id,self.channel.id)
            from types import SimpleNamespace
            if (not squad_channel(ch, self.cog) or not same_chat_destination(self.cog, self.initial_chat, ch)
                    or not allowed(SimpleNamespace(guild_id=i.guild_id,user=member,channel=ch))):
                raise AccessError('denied')
        except (AccessError,discord.HTTPException,OSError):
            await i.edit_original_response(attachments=[], content=words(i,'目的地目前無法使用，草稿未發起。','目的地暫時用唔到，草稿未發起。'),view=None);return
        from features.plan_delivery import options
        from features.squad_plans import counts
        party,capacity=counts(self.seed['party'],self.seed['missing'])
        form=PlanForm(self.cog,ch,instant=True,seed=self.seed,confirmed=True,
            team_context=self.team_context, community_key=self.seed.get('community_key'), recruit_rank=getattr(self, 'recruit_rank', None),
            delivery_options=options(party,capacity,instant=True,notices=self.host_notices))
        carry_chat(form, self.initial_chat)
        await form.on_submit(i)
    @discord.ui.button(label='切換報名提醒',row=1)
    async def notice(self,i,b):
        if not await self.interaction_check(i):return
        self.host_notices=not self.host_notices
        self.seed['host_notices']=self.host_notices
        await i.response.edit_message(content=self.summary(),view=self)
    @discord.ui.button(label='修改')
    async def edit(self,i,b):
        if not await self.interaction_check(i):return
        self.used=True
        form = draft_form(self.cog, self.channel, self.owner, self.seed, self.team_context)
        await i.response.send_modal(carry_chat(form, self.initial_chat))
    @discord.ui.button(label='取消')
    async def cancel(self,i,b):
        if not await self.interaction_check(i):return
        self.used=True
        await i.response.edit_message(content=words(i,'草稿已取消。','草稿已取消。'),embed=None,view=None)


def draft_form(cog,channel,owner,seed,context=None):
    from cogs.squad_plans import PlanForm
    from features.squad_plans import counts
    class EditDraft(PlanForm):
        async def on_submit(self,i):
            if i.user.id!=owner:return
            try:
                party,capacity=counts(self.party.value,self.missing.value)
                game=self.game.value.strip()
                if not game:raise ValueError('請填遊戲名稱。')
            except ValueError as e:
                await i.response.send_message(str(e),ephemeral=True);return
            data=dict(game=game,mode=self.mode.value.strip(),party=party,missing='' if capacity is None else capacity-party)
            if seed.get('community_key') and same_game(seed.get('game'), game):
                data['community_key'] = seed['community_key']
            if 'host_notices' in seed:
                data['host_notices'] = seed['host_notices']
            view = carry_chat(InstantDraft(cog, channel, owner, data, i.user), self.initial_chat)
            if context and game == seed['game'] and data['mode'] == seed['mode']:
                view.team_context = context
            await i.response.send_message(view.summary(),view=view,ephemeral=True)
    return EditDraft(cog,channel,instant=True,seed=seed)
