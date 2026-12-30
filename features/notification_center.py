"""Two independent consent categories; owner-bound, fresh, private UI."""
from datetime import datetime
from zoneinfo import ZoneInfo
import sqlite3
import discord
from core.private_source import Source, SourceUnavailable, fresh_access
from core.ui import SafeView
from features.notification_words import text
from features import plan_reminder_client as reminders
from features.menu_stats import run_stats
from features import squad_interest

NONE=discord.AllowedMentions.none()
PAGE_SIZE = 20
LOCAL_TIME = ZoneInfo('Asia/Hong_Kong')
PLAN_STATES = {'open', 'due', 'gathering', 'live', 'ended', 'cancelled', 'expired',
               'history', 'unconfirmed', 'withdrawn'}


def plan_start(row):
    stamp = row.get('start')
    if not stamp or stamp < 0:
        return None
    try:
        return datetime.fromtimestamp(stamp, LOCAL_TIME)
    except (OverflowError, OSError, ValueError):
        return None


async def game_rows(i, member, rows):
    result=[]
    for row in rows:
        # Own consent may always be withdrawn; redact inaccessible game labels.
        visible=False
        for card in (await run_stats(squad_interest.cards,row['id']))[-20:]:
            try:
                current,channel=await fresh_access(i.guild,member.id,card['channel_id'])
                p=channel.permissions_for(current)
                if channel.guild.id==i.guild_id and p.view_channel and p.read_message_history and not getattr(channel,'nsfw',False):
                    visible=True;break
            except SourceUnavailable: continue
        result.append(dict(row,label=row['label'] if visible else text(member,'hidden_subscription')))
    return result


class CenterView(SafeView):
    def __init__(self,cog,source,member,section='home',page=0,*,visible=(),row_count=0,plan_state='ready',selected=None,unattributed=0):
        super().__init__(timeout=180)
        self.cog,self.source,self.member,self.section,self.page=cog,source,member,section,page
        self.unattributed=unattributed
        self.row_count = row_count
        self.rows = visible
        self.plan_state=plan_state;self.selected=selected
        if section=='home':
            for key in ('plans','games'):
                self.button(text(member,key),lambda i,key=key:self.open(i,key),0)
        elif section in ('plans','games'):
            if visible:
                pick=discord.ui.Select(placeholder=text(member,'manage_plan' if section=='plans' else 'manage_game'),
                    options=[self.option(r) for r in visible])
                async def choose(i):
                    if section=='plans': await self.open(i,'detail',page=self.page,key=pick.values[0])
                    else: await self.cancel_game(i,pick.values[0])
                pick.callback=choose;self.add_item(pick)
            if page>0:self.button(text(member,'previous'),lambda i:self.open(i,section,page=page-1),1)
            if (page+1)*PAGE_SIZE < row_count:self.button(text(member,'next'),lambda i:self.open(i,section,page=page+1),1)
        elif selected:
            for enabled,key,allowed in [(True,'enable',selected['can_enable']), (False,'disable',selected['can_disable'])]:
                self.button(text(member,key),lambda i,enabled=enabled:self.set_plan(i,enabled),0,disabled=not allowed)
            url=reminders.card_url(selected.get('url'),source.guild)
            if url:self.add_item(discord.ui.Button(label=text(member,'original'),url=url,row=1))
        self.button(text(member,'refresh'),lambda i:self.open(i,section,page=page,key=selected['id'] if selected else None),2)
        if section == 'detail':
            self.button(text(member, 'back'), lambda i: self.open(i, 'plans', page=self.page), 2)
        elif section != 'home':
            self.button(text(member, 'back'), lambda i: self.open(i, 'home'), 2)
        self.button(text(member,'menu'),self.back,2)
        self.button(text(member,'choose_game'),self.guide,3)

    def button(self,label,callback,row,disabled=False):
        button=discord.ui.Button(label=label,row=row,disabled=disabled);button.callback=callback;self.add_item(button)

    async def interaction_check(self,i):
        if i.user.id==self.source.owner:return True
        await i.response.send_message(text(i.user,'owner'),ephemeral=True);return False

    async def begin(self,i):
        if not await self.interaction_check(i):return None
        if not i.response.is_done():await i.response.defer(ephemeral=True)
        try:return (await self.source.resolve(i))[0]
        except SourceUnavailable:
            await i.edit_original_response(content=text(i.user,'denied'),embed=None,view=None);return None

    async def open(self,i,section,*,page=0,key=None):
        from features.menu_actions import is_private_component
        if not await self.interaction_check(i):
            return
        if not is_private_component(i):
            await i.response.send_message(text(i.user, 'denied'), ephemeral=True)
            return
        # Only acknowledge navigation here. show_center resolves the source both
        # before loading data and immediately before rendering the private panel.
        if not i.response.is_done():
            await i.response.edit_message(content=text(i.user, 'loading'), embed=None, view=None,
                                          allowed_mentions=NONE)
        await show_center(self.cog,i,replace=True,section=section,page=page,key=key,source=self.source)

    async def set_plan(self,i,enabled):
        if await self.begin(i) is None:return
        try:
            # 03 must re-authorize and atomically reject a stale registration/version.
            result=await reminders.set_choice(i.client,i.guild,i.user.id,self.selected['id'],enabled,self.selected['version'])
            note=text(i.user,'saved' if result.get('status')=='updated' else 'changed')
        except Exception:
            # Never replay an uncertain write or restore a cached enabled value.
            await i.edit_original_response(content=text(i.user,'uncertain'),embed=None,view=CenterView(self.cog,self.source,i.user))
            return
        await show_center(self.cog,i,replace=True,section='detail',page=self.page,key=self.selected['id'],source=self.source,note=note)

    async def cancel_game(self,i,key):
        member=await self.begin(i)
        if member is None:return
        from core.action_guard import shared_async_lock
        try:
            async with self.cog.lock:
                scope=await run_stats(squad_interest.canonical_scope,key)
                async with shared_async_lock('subscription-consent',i.guild_id,scope):
                    await self.source.resolve(i)
                    current=await run_stats(squad_interest.own_preferences,i.guild_id,member.id)
                    if key not in {r['id'] for r in current}:raise ValueError('changed')
                    await run_stats(squad_interest.cancel,key,i.guild_id,member.id)
            note=text(member,'game_cancelled')
        except (SourceUnavailable,OSError,ValueError,sqlite3.Error):note=text(member,'changed')
        await show_center(self.cog,i,replace=True,section='games',page=self.page,source=self.source,note=note)

    async def back(self,i):
        if await self.begin(i) is None:return
        menu=i.client.get_cog('Menu')
        if menu:await menu.open_main_menu(i)
        else:await self.guide(i)

    async def guide(self,i):
        if await self.begin(i) is None:return
        from core.newcomer_routes import show_next_steps
        await show_next_steps(i,reason='no_destination',replace=True,return_to=lambda j:self.open(j,'home'))

    def embed(self):
        e=discord.Embed(title=text(self.member,'center' if self.section=='home' else 'plans' if self.section=='detail' else self.section))
        if self.section=='home':
            e.description=text(self.member,'independent')
            e.add_field(name=text(self.member,'plans'),value=self.plan_state,inline=False)
            e.add_field(name=text(self.member,'games'),value=str(self.row_count),inline=False)
        elif self.section=='games':
            e.description='\n'.join(self.game_line(r) for r in self.rows) or text(self.member,'unattributed' if self.unattributed else 'no_games')
            e.add_field(name=text(self.member,'games'),value=text(self.member,'delivery_note'),inline=False)
        elif self.section=='plans':
            e.description=('\n'.join(self.line(r) for r in self.rows) or text(self.member,'no_plans')) if self.plan_state=='ready' else text(self.member,'plan_unavailable')
        else:e.description=self.line(self.selected) if self.selected else text(self.member,'changed')
        if self.unattributed:
            e.add_field(name=text(self.member,'unknown'),value=text(self.member,'unattributed'),inline=False)
        total = max(1, (self.row_count + PAGE_SIZE - 1) // PAGE_SIZE) if self.section != 'home' else 1
        e.set_footer(text=text(self.member, 'page', page=self.page + 1, total=total))
        return e

    def game_line(self,r):
        label=discord.utils.escape_mentions(discord.utils.escape_markdown(r['label']))[:140]
        return f"• {label} · {self.game_status(r)}"

    def game_status(self, r):
        status=text(self.member,r['kind'])
        if r.get('uncertain'):
            status=(status+' · ' if r['kind']!='pending' else '')+text(self.member,'delivery_uncertain')
        elif r.get('pending') and r['kind']!='pending':
            status+=' · '+text(self.member,'pending')
        return status

    def plan_status(self, row):
        state = row['status'] if row['status'] in PLAN_STATES else 'unknown'
        consent = text(self.member, 'on' if row['enabled'] else 'off')
        return f"{text(self.member, state)} · {consent}"

    def option(self, row):
        if self.section == 'games':
            return discord.SelectOption(label=row['label'][:100], value=row['id'],
                                        description=self.game_status(row))
        # Discord select descriptions are plain text, so include the timezone.
        start = plan_start(row)
        when = start.strftime('%d/%m %H:%M UTC+8 · ') if start else ''
        return discord.SelectOption(label=row['game'][:100], value=row['id'],
                                    description=when + self.plan_status(row))

    def line(self, r):
        game = discord.utils.escape_mentions(discord.utils.escape_markdown(r['game']))[:140]
        start = plan_start(r)
        when = ' · ' + discord.utils.format_dt(start, style='f') if start else ''
        return f"• {game}{when} · {self.plan_status(r)}"


async def show_center(cog,i,*,replace=False,section='home',page=0,key=None,source=None,note=None):
    source=source or Source(i.user.id,i.guild_id,i.channel_id)
    if not i.response.is_done():await i.response.defer(ephemeral=True,thinking=not replace)
    try:
        member,_,_=await source.resolve(i)
        plan_rows=[];plan_state='ready'
        if section in ('home','plans','detail'):
            try:plan_rows=await reminders.query(i.client,i.guild,member.id)
            except reminders.ReminderUnavailable:plan_state='unavailable'
        rows = plan_rows
        if section in ('home', 'games'):
            rows = await run_stats(squad_interest.own_preferences, i.guild_id, member.id)
        selected=next((r for r in plan_rows if r['id']==key),None) if section=='detail' else None
        if section == 'detail' and selected is None:
            section = 'plans'
            # Withdrawing the last reminder for an ended plan removes its row.
            # Preserve a confirmed write result, but never hide a failed reload.
            note = (note or text(member, 'changed')) if plan_state == 'ready' else text(member, 'plan_unavailable')
        if section=='home':plan_state=str(len(plan_rows)) if plan_state=='ready' else text(member,'plan_unavailable')
        # Each click reloads the list. Only resolve and retain labels for this page.
        page = max(0, min(page, (len(rows) - 1) // PAGE_SIZE))
        visible = rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE] if section in ('plans', 'games') else []
        if section == 'games':
            visible = await game_rows(i, member, visible)
        unattributed=await run_stats(squad_interest.unattributed_deliveries,i.guild_id,member.id) if section in ('home','games') else 0
        member,_,_=await source.resolve(i)
        view = CenterView(cog, source, member, section, page, visible=visible, row_count=len(rows),
                          plan_state=plan_state, selected=selected, unattributed=unattributed)
        kwargs=dict(content=note,embed=view.embed(),view=view,allowed_mentions=NONE)
    except (SourceUnavailable,discord.HTTPException,OSError,ValueError,sqlite3.Error):
        kwargs=dict(content=text(i.user,'denied'),embed=None,view=None,allowed_mentions=NONE)
    if replace:await i.edit_original_response(**kwargs)
    else:await i.followup.send(**kwargs,ephemeral=True)
