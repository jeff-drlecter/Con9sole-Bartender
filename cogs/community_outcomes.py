"""Admin-private outcomes; the sampler never sends messages or awards XP."""
import asyncio
import logging
import time
import os
import uuid
import discord
from discord import app_commands
from discord.ext import commands, tasks
import config
from core.permissions import is_server_admin
from core.storage_paths import DATA_DIR
from features.community_outcomes import Outcomes, display, window, test_channel
from features.co_participation import CoParticipation
from features.language_preferences import language
from features.squad_outcome_state import session_origin
from features.wording import text as wording_text

def source_contract(plan):
    try:
        from features.plan_services import contract
    except ImportError:
        return dict(guild=plan['guild'],plan=plan['id'],session=plan.get('session'),
                    source=dict(channel=plan['channel'],message=plan.get('message')),
                    origin=plan.get('origin','legacy'),created_at=plan.get('created_at'),test=plan.get('analytics_test'))
    return contract(plan)


log = logging.getLogger(__name__)


class CommunityOutcomes(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = Outcomes(DATA_DIR / 'community_outcomes.sqlite3')
        # Explicit known test IDs allow historical exclusion after rename/deletion.
        self.excluded = {int(v) for v in os.getenv('OUTCOMES_TEST_CHANNEL_IDS', '').split(',') if v.strip()}
        self.run_id = uuid.uuid4().hex
        self.observation_lock = asyncio.Lock()
        self.coplay = CoParticipation()
        self.last_success = None
        self.last_error = None
        self.sample.start()

    def cog_unload(self):
        self.sample.cancel()

    async def observe(self):
        if not hasattr(self, 'observation_lock'):
            self.observation_lock = asyncio.Lock()
            self.coplay = CoParticipation()
        async with self.observation_lock:
            try:
                await self._observe()
            except Exception:
                self.coplay.reset()
                self.run_id = uuid.uuid4().hex  # Never bridge an unrecordable DB failure.
                raise

    async def _observe(self):
        if not self.bot.is_ready():
            self.coplay.reset()
            if getattr(self, 'run_id', None):
                await asyncio.to_thread(self.store.heartbeat, self.run_id, success=False, guild=config.GUILD_ID)
            return
        cards, plans = self.bot.get_cog('SquadCards'), self.bot.get_cog('SquadPlans')
        guild = self.bot.get_guild(config.GUILD_ID)
        if not cards or not plans or not guild:
            self.last_error = 'sources_unavailable'
            self.coplay.reset()
            if getattr(self, 'run_id', None):
                await asyncio.to_thread(self.store.heartbeat, self.run_id, success=False, guild=config.GUILD_ID)
            return
        samples = {}
        now = time.time()
        trial_start = getattr(config, 'FC_WELCOME_PILOT_START', 0)
        record_trial = type(trial_start) is int and trial_start > 0 and trial_start <= now <= trial_start+28*86400
        locations = {m.id: c.id for c in getattr(guild, "voice_channels", []) for m in c.members if not m.bot}
        for key, session in list(cards.state['sessions'].items()):
            channel = guild.get_channel(int(key))
            p = plans.book.get(session.get('plan_id'))
            origin = session_origin(session, p, guild.id)
            if not channel or channel == guild.afk_channel or origin not in ('linked', 'natural'):
                continue
            contract = source_contract(p) if p else None
            source = dict(channel=contract['source']['channel'] if contract else channel.id,
                          voice=channel.id, origin=origin, plan_origin=contract['origin'] if contract else None)
            if record_trial:
                from features.fc_welcome_metrics import observed_game
                source['game'] = observed_game(p, session, channel, cards)
            else:
                from features.club_growth import session_game
                # A trial-only route hint ending is not a change of game.
                if (p or session).get('game'):
                    source['game'] = session_game(p, session)
            samples[(guild.id, session['id'], channel.id)] = {m.id for m in channel.members if not m.bot}
            await asyncio.to_thread(self.store.observe, guild.id, session['id'], p['id'] if p else None,
                list(channel.members), test=bool(test_channel(channel) or channel.id in self.excluded
                    or (p and (p.get('analytics_test') or p.get('test') or p.get('is_test')
                               or test_channel(guild.get_channel(p['channel'])) or p['channel'] in self.excluded))),
                source=source)
        for (gid, sid, voice), qualified in self.coplay.sample(samples, locations, now):
            await asyncio.to_thread(self.store.mark_coplay, gid, sid, voice, qualified)
        if getattr(self, 'run_id', None):
            await asyncio.to_thread(self.store.heartbeat, self.run_id, success=True, guild=guild.id)
            self.last_success = now
            self.last_error = None

    @tasks.loop(seconds=5)
    async def sample(self):
        try:
            await self.observe()
        except Exception:
            try:
                await asyncio.to_thread(self.store.heartbeat, self.run_id, success=False, guild=config.GUILD_ID)
            except Exception:
                pass  # A failed store cannot record its own outage; keep retrying.
            self.last_error = 'observation_failed'
            log.exception('Outcome observation unavailable; no attendance inferred')

    @sample.before_loop
    async def before_sample(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.guild.id == config.GUILD_ID and before.channel != after.channel:
            try:
                await self.observe()
            except Exception:
                self.last_error = 'observation_failed'
                if getattr(self, 'run_id', None):
                    await asyncio.to_thread(self.store.heartbeat, self.run_id, success=False, guild=config.GUILD_ID)
                log.exception('Outcome voice observation unavailable')

    @commands.Cog.listener()
    async def on_disconnect(self):
        # A quick reconnect still invalidates unobserved partial intervals.
        async with self.observation_lock:
            self.coplay.reset()
            self.last_error = 'gateway_disconnected'
            self.run_id = uuid.uuid4().hex
            await asyncio.to_thread(self.store.heartbeat, self.run_id, success=False, guild=config.GUILD_ID)

    def health_status(self):
        return dict(available=self.bot.is_ready() and self.sample.is_running() and self.last_error is None
                    and self.last_success is not None and 0 <= time.time()-self.last_success <= 10,
                    heartbeat=self.last_success, error=self.last_error)

    async def menu_entry(self, inter):
        if not await self.authorized(inter):
            await inter.response.send_message(wording_text(inter.user,'只限本伺服器管理員。'),ephemeral=True)
            return
        view=discord.ui.View(timeout=180)
        for label, method in [('約局成效','report'),('首次觀察／再次到場','returns_report'),
                              ('成員／觀測基線','baseline_report'),('FC 新人試行 (Beta)','fc_trial_report'),
                              ('語音到場時段','play_times_report'),('新人到場／邀請來源','club_growth_report'),
                              ('社群儀表板','community_dashboard_report')]:
            button=discord.ui.Button(label=label,style=discord.ButtonStyle.secondary)
            async def choose(i, method=method):
                if i.user.id!=inter.user.id or i.guild_id!=inter.guild_id:
                    await i.response.send_message(wording_text(i.user, '請開啟自己的管理選單。'),ephemeral=True,
                                                  allowed_mentions=discord.AllowedMentions.none())
                    return
                handler = getattr(type(self),method)
                await getattr(handler, 'callback', handler)(self,i)
            button.callback=choose
            view.add_item(button)
        if not await self.authorized(inter):
            await inter.response.send_message(wording_text(inter.user, '權限已改變，統計未送出。'),ephemeral=True,
                                              allowed_mentions=discord.AllowedMentions.none())
            return
        await inter.response.send_message(wording_text(inter.user, '選擇私人統計範圍。'),view=view,ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())

    async def authorized(self, inter):
        if (inter.guild_id != config.GUILD_ID or inter.guild is None
                or getattr(inter.guild, 'id', None) != config.GUILD_ID):
            return False
        try:
            from core.private_source import fresh_member, SourceUnavailable
            member = await fresh_member(inter.guild, inter.user.id)
        except SourceUnavailable:
            return False
        return not member.bot and is_server_admin(member)

    def baseline_scope(self, guild, as_of):
        """A transient session snapshot, never historical skip/attendance counts."""
        cards, plans = self.bot.get_cog('SquadCards'), self.bot.get_cog('SquadPlans')
        if not cards or not plans:
            return dict(as_of=as_of,status='sources_unavailable',counts={})
        counts = {}
        for key, session in list(cards.state['sessions'].items()):
            channel = guild.get_channel(int(key))
            origin = session_origin(session, plans.book.get(session.get('plan_id')), guild.id)
            reason = ('channel_unavailable' if channel is None else
                      'afk' if channel == guild.afk_channel else origin)
            counts[reason] = counts.get(reason, 0) + 1
        return dict(as_of=as_of,status='recorded_sessions_only',counts=counts,
                    historical_reason='historical_reason_not_recorded')

    async def baseline_report(self, inter: discord.Interaction):
        from features.growth_baseline import enumerate_members, baseline, render
        await inter.response.defer(ephemeral=True,thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '只限本伺服器管理員。'),ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            members = await enumerate_members(inter.guild)
            now = time.time()
            scope = self.baseline_scope(inter.guild, now)
            # No confirmed private test-account registry has been supplied.
            result = await asyncio.to_thread(baseline,self.store.path,inter.guild_id,now,members,
                                             excluded_channels=self.excluded)
            result['session_scope'] = scope
            result['current_health'] = self.health_status()
            output = render(result,language(inter.user))
        except Exception:
            # Exception text and IDs must not reach the private report or public logs.
            log.warning('Growth baseline unavailable; no missing counts inferred')
            output = wording_text(inter.user, '統計資料暫時無法讀取；缺漏未當作零。')
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '權限已改變，統計未送出。'),ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
            return
        # Split on authored line boundaries; recheck fresh Admin rights per output.
        chunks = ['']
        for line in output.splitlines():
            if len(chunks[-1]) + len(line) + 1 > 1900:
                chunks.append('')
            chunks[-1] += ('\n' if chunks[-1] else '') + line
        for index, chunk in enumerate(chunks):
            if index and not await self.authorized(inter):
                await inter.followup.send(wording_text(inter.user, '權限已改變，統計未送出。'),ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())
                return
            await inter.followup.send(chunk,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def fc_trial_report(self, inter: discord.Interaction):
        """Existing private Admin menu only; no census, send or reward side effect."""
        from features.fc_welcome_metrics import report, render
        await inter.response.defer(ephemeral=True, thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '只限本伺服器管理員。'), ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            start = getattr(config, 'FC_WELCOME_PILOT_START', 0)
            # Off/scheduled reports need no referral store and never create one.
            invites = self.bot.get_cog('Invites')
            referrals = getattr(getattr(invites, 'store', None), 'path', None)
            output = await asyncio.to_thread(report, self.store.path, referrals, inter.guild_id,
                                             start, time.time(), excluded_channels=self.excluded)
            output = render(output, language(inter.user))
        except Exception:
            log.warning('FC welcome trial metrics unavailable; no missing counts inferred')
            output = wording_text(inter.user, '試行統計來源暫時無法核實；缺漏未當作零，沒有回填資料。')
        chunks = ['']
        for line in output.splitlines():
            if len(chunks[-1])+len(line)+1 > 1900:
                chunks.append('')
            chunks[-1] += ('\n' if chunks[-1] else '')+line
        for chunk in chunks:
            if not await self.authorized(inter):
                await inter.followup.send(wording_text(inter.user, '權限已改變，統計未送出。'), ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())
                return
            await inter.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def club_growth_report(self, inter: discord.Interaction):
        from features.club_growth import report, render
        await inter.response.defer(ephemeral=True, thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '只限本伺服器管理員。'), ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            invites = self.bot.get_cog('Invites')
            referrals = getattr(getattr(invites, 'store', None), 'path', None)
            result = await asyncio.to_thread(report, self.store.path, referrals, inter.guild_id, time.time(),
                                             excluded_channels=self.excluded)
            output = render(result)
        except Exception:
            log.warning('Club growth report unavailable; no missing counts inferred')
            output = wording_text(inter.user, '統計資料暫時無法讀取；缺漏未當作零。')
        if not await self.authorized(inter):
            output = wording_text(inter.user, '權限已改變，統計未送出。')
        await inter.followup.send(output, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def community_dashboard_report(self, inter: discord.Interaction):
        from features.community_dashboard import report, render
        from features.growth_baseline import enumerate_members

        await inter.response.defer(ephemeral=True, thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '只限本伺服器管理員。'), ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            membership = await enumerate_members(inter.guild)
        except Exception:
            log.warning('Dashboard membership unavailable; roster denominator unknown')
            membership = None
        try:
            invites = self.bot.get_cog('Invites')
            referrals = getattr(getattr(invites, 'store', None), 'path', None)
            output = await asyncio.to_thread(report, self.store.path, referrals, inter.guild_id, time.time(),
                                             membership, excluded_channels=self.excluded)
            output = render(output)
        except Exception:
            log.warning('Community dashboard unavailable; no missing counts inferred')
            output = wording_text(inter.user, '統計資料暫時無法讀取；缺漏未當作零。')
        if not await self.authorized(inter):
            output = wording_text(inter.user, '權限已改變，統計未送出。')
        await inter.followup.send(output, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def play_times_report(self, inter: discord.Interaction):
        from features.community_play_times import report, render
        await inter.response.defer(ephemeral=True, thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '只限本伺服器管理員。'), ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            result = await asyncio.to_thread(report, self.store.path, inter.guild_id, time.time(),
                                             excluded_channels=self.excluded)
            output = render(result, language(inter.user))
        except Exception:
            log.warning('Arrival-time report unavailable; no missing counts inferred')
            output = wording_text(inter.user, '統計資料暫時無法讀取；缺漏未當作零。')
        chunks = ['']
        for line in output.splitlines():
            if len(chunks[-1]) + len(line) + 1 > 1900:
                chunks.append('')
            chunks[-1] += ('\n' if chunks[-1] else '') + line
        for chunk in chunks:
            if not await self.authorized(inter):
                await inter.followup.send(wording_text(inter.user, '權限已改變，統計未送出。'), ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())
                return
            await inter.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(period=[app_commands.Choice(name=app_commands.locale_str('香港今天'), value='day'),
                                 app_commands.Choice(name=app_commands.locale_str('香港本週（星期一開始）'), value='week'),
                                 app_commands.Choice(name=app_commands.locale_str('香港上週'), value='previous_week')])
    @app_commands.command(name='community_outcomes', description='私人查看約局成效與資料缺漏（管理員）')
    async def report(self, inter: discord.Interaction, period: str = 'week'):
        await inter.response.defer(ephemeral=True, thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '只限本伺服器管理員。'), ephemeral=True)
            return
        plans = self.bot.get_cog('SquadPlans')
        if not plans:
            await inter.followup.send(wording_text(inter.user, '約局資料未就緒，無法提供統計。'), ephemeral=True)
            return
        now = time.time()
        start, end = window(period, now)
        snapshot = plans.book.all()
        excluded = self.excluded  # Stored event source, never today's name as historical evidence.
        try:
            result = await asyncio.to_thread(self.store.report, inter.guild_id, snapshot, start, end,
                                             excluded_channels=excluded, as_of=now)
        except Exception:
            log.exception('Outcome report unavailable; missing data must not become zero')
            await inter.followup.send(wording_text(inter.user, '統計資料暫時無法讀取，請稍後再試；未將缺漏當作零。'), ephemeral=True)
            return
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user, '權限已改變，統計未送出。'), ephemeral=True)
            return
        await inter.followup.send(wording_text(inter.user, display(result, language(inter.user))), ephemeral=True,
                                  allowed_mentions=discord.AllowedMentions.none())

    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(origin=[app_commands.Choice(name=app_commands.locale_str('全部已知來源'),value='all'),
                                 app_commands.Choice(name=app_commands.locale_str('連接約局'),value='linked'),
                                 app_commands.Choice(name=app_commands.locale_str('自然語音'),value='natural')])
    @app_commands.command(name='observed_returns',description='私人查看首次觀察及 7／28 日再次到場（管理員）')
    async def returns_report(self, inter: discord.Interaction, days: app_commands.Range[int,1,90] = 60, origin: str = 'all'):
        from features.observed_returns import returns, render
        await inter.response.defer(ephemeral=True,thinking=True)
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user,'只限本伺服器管理員。'),ephemeral=True)
            return
        now=time.time()
        from datetime import datetime, timedelta
        from features.observed_returns import HK
        start=(datetime.fromtimestamp(now,HK).replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=days-1)).timestamp()
        try:
            result=await asyncio.to_thread(returns,self.store.path,inter.guild_id,start,now,now,
                excluded_channels=self.excluded, origins=('linked','natural') if origin=='all' else (origin,))
        except Exception:
            log.exception('Return report unavailable')
            await inter.followup.send('統計資料暫時無法讀取；缺漏未當作零。',ephemeral=True)
            return
        if not await self.authorized(inter):
            await inter.followup.send(wording_text(inter.user,'權限已改變，統計未送出。'),ephemeral=True)
            return
        await inter.followup.send(render(result,language(inter.user)),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(CommunityOutcomes(bot))
