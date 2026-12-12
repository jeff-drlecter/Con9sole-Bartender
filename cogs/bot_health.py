from features.wording import text as wording_text, view_copy as wording_view
import asyncio
import discord
from discord import app_commands
from discord.ext import commands
import config
from core.permissions import can_use_staff_tool, is_server_admin
from core.ui import SafeView
from core.private_source import fresh_member, SourceUnavailable
from core.storage_paths import DATA_DIR
from features.bot_health import storage_health
from features.resource_health import ResourceTrend


async def current_member(interaction):
    if interaction.guild_id != config.GUILD_ID or interaction.guild is None:
        return None
    try:
        return await fresh_member(interaction.guild, interaction.user.id)
    except SourceUnavailable:
        return None


def _fit_fields(embed):
    # Preserve short fields and share the remaining space between large reports.
    fields = embed.fields
    remaining = 5800 - len(embed) + sum(len(f.value) for f in fields)
    ordered = sorted(enumerate(fields), key=lambda pair: len(pair[1].value))
    for position, (index, field) in enumerate(ordered):
        limit = min(1000, remaining // (len(fields) - position))
        if len(field.value) > limit:
            embed.set_field_at(index, name=field.name, value=field.value[:limit - 1] + '…', inline=field.inline)
        remaining -= min(len(field.value), limit)


class HealthView(SafeView):
    def __init__(self, member):
        super().__init__(timeout=180)
        self.owner = member.id
        refresh = discord.ui.Button(label="重新整理", emoji="🔄", row=0)
        async def reload(interaction):
            await interaction.client.get_cog("BotHealth").menu_entry(interaction, refresh=True)
        refresh.callback = reload
        self.add_item(refresh)
        self._checked_in_callback = {refresh.custom_id}
        if is_server_admin(member):
            from features.notification_review_views import open_reviews
            review = discord.ui.Button(label='處理待查通知', emoji='📬')
            review.callback = open_reviews
            self.add_item(review)
            from features.drink_views import FeatureButton
            self.add_item(FeatureButton(label='等級管理', emoji='🎖️', cog='CommunityLevels', method='admin_entry', row=1))
            self.add_item(FeatureButton(label='稱號管理', emoji='🏅', cog='TitleRoles', method='admin_entry', row=1))
            self.add_item(FeatureButton(label='社群日誌', emoji='📋', cog='CommunityAudit', method='menu_entry', row=1))
            audit = discord.ui.Button(label='通知操作紀錄', emoji='📋', row=1)
            async def show_audit(inter):
                await inter.response.defer(ephemeral=True, thinking=True)
                if not is_server_admin(await current_member(inter)):
                    await inter.followup.send('只限管理員。', ephemeral=True)
                    return
                from features.bot_health import review_history
                levels = inter.client.get_cog('CommunityLevels')
                warnings = []
                rows = await asyncio.to_thread(review_history, levels.ledger.path if levels else DATA_DIR / 'community_levels.sqlite3', inter.guild_id, warnings=warnings)
                actions={'sent':'核對已送出','retry':'確認重試','cancel':'取消通知'}
                lines = [f"<t:{int(row['stamp'])}:f>｜{row['kind']}｜{actions[row['action']]}｜操作人 {row['actor']}" for row in rows]
                lines.extend(warnings)
                if not is_server_admin(await current_member(inter)):
                    await inter.followup.send('權限已改變或無法核對。', ephemeral=True)
                    return
                await inter.followup.send(embed=discord.Embed(title='📋 最近通知操作', description='\n'.join(lines) or '暫時未有操作紀錄。'), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            audit.callback = show_audit
            self.add_item(audit)
            self._checked_in_callback.add(audit.custom_id)
        from features.drink_views import FeatureButton
        self.add_item(FeatureButton(label='返回管理工具', emoji='🛠️', cog='Menu', method='open_admin_tool_from_button', row=0))

    async def interaction_check(self, interaction):
        if interaction.guild_id == config.GUILD_ID and interaction.user.id == self.owner:
            # Only our own callbacks defer before their two fresh permission checks.
            # Forwarded buttons still require fresh authorization here.
            custom_id = (getattr(interaction, 'data', None) or {}).get('custom_id')
            if custom_id in self._checked_in_callback:
                return True
            if can_use_staff_tool(await current_member(interaction), 'bot_health'):
                return True
        await interaction.response.send_message(wording_text(interaction.user, '權限已改變或面板唔屬於你，請重新開啟。'), ephemeral=True)
        return False


class BotHealth(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.resources = ResourceTrend()

    async def _deny(self, interaction, refresh):
        text = wording_text(interaction.user, '權限已改變或無法核對，請重新開啟。')
        if refresh:
            await interaction.edit_original_response(content=text, embed=None, view=None)
        else:
            await interaction.followup.send(text, ephemeral=True)

    async def menu_entry(self,interaction, *, refresh=False):
        # A component update can only edit a known private panel.
        flags = getattr(getattr(interaction, 'message', None), 'flags', None)
        refresh = refresh and getattr(flags, 'ephemeral', False) is True
        await interaction.response.defer(ephemeral=True, thinking=not refresh)
        member = await current_member(interaction)
        if not can_use_staff_tool(member, 'bot_health'):
            await self._deny(interaction, refresh)
            return
        embed=discord.Embed(title='🩺 Bot 系統狀態',description=wording_text(interaction.user, '唯讀檢查；唔會修改 XP、角色或重發通知。'))
        for name,label in (
            ('Menu','主選單'),('Drink','酒吧／收藏'),('Cheers',wording_text(interaction.user, '打氣')),('DailyBar','每日任務'),
            ('CommunityLevels','會員等級'),('SquadCards','招募／足跡卡'),('TempVC','小隊語音房'),
            ('RoleManager','角色工具'),('SquadPlans','玩家約局'),('UpdatePublisher','更新公告'),
            ('Confession','匿名投稿'),('TwitchRelay','直播轉發')):
            cog=self.bot.get_cog(name)
            text='已載入' if cog else '未載入'
            if name=='CommunityLevels' and cog:
                text+=f"｜計分 {cog.cfg.get('mode','未知')}｜語音循環 {'運行中' if cog.voice_tick.is_running() else '已停止'}"
            if name=='SquadCards' and cog and getattr(cog,'last_error',None):text+='｜有待查錯誤'
            if name=='SquadCards' and cog:text+=f"｜更新循環 {'運行中' if cog.tick.is_running() else '已停止'}"
            embed.add_field(name=label,value=text,inline=False)
        # Detailed source/account diagnostics are administrator-only.
        if is_server_admin(member):
            outcomes = self.bot.get_cog('CommunityOutcomes')
            if outcomes and hasattr(outcomes, 'health_status'):
                try:
                    status = outcomes.health_status()
                    embed.add_field(name='到場觀測', value=f"可用：{bool(status.get('available'))}｜心跳：{status.get('heartbeat') or '未知'}｜待核對：{bool(status.get('error'))}", inline=False)
                except Exception:
                    embed.add_field(name='到場觀測', value='未知，待核對', inline=False)
            from core.delivery_health import format_health
            for cog_name, label in (('RSSDelivery', '新聞收集／交付'), ('StreamAlerts', '直播查詢／交付')):
                source = self.bot.get_cog(cog_name)
                if source and hasattr(source, 'health_snapshot'):
                    try:
                        status = await asyncio.to_thread(source.health_snapshot)
                        value = format_health(status)
                    except Exception:
                        value = '狀態讀取失敗，待核對。'
                    embed.add_field(name=label, value=value, inline=False)
        titles=self.bot.get_cog('TitleRoles')
        title_status='未載入'
        if titles:
            from features.title_roles import queue_status,settings,safe_role
            count=len(await asyncio.to_thread(queue_status,interaction.guild_id))
            cfg=await asyncio.to_thread(settings,interaction.guild_id)
            unsafe=sum(not safe_role(interaction.guild,interaction.guild.get_role(rid),titles.levels()) for rid in cfg['mapping'].values())
            title_status=f"已載入｜同步循環 {'運行中' if titles.tick.is_running() else '已停止'}｜待同步 {count} 人｜待修正 Role {unsafe} 個"
        embed.add_field(name='展示稱號',value=title_status,inline=False)
        levels=self.bot.get_cog('CommunityLevels')
        health=await asyncio.to_thread(storage_health,levels.ledger.path if levels else DATA_DIR / 'community_levels.sqlite3',interaction.guild_id)
        for name,values in health.items():
            embed.add_field(name=name,value='｜'.join(f'{key}：{value}' for key,value in values.items()),inline=False)
        from features.squad_plans import PlanBook, ACTIVE
        plans = self.bot.get_cog('SquadPlans')
        if isinstance(getattr(plans, 'book', None), PlanBook):
            records = plans.book.all()
            embed.add_field(name='約一局', value=(
                f"活動約局：{sum(p['status'] in ACTIVE for p in records)}｜"
                f"發卡待核對：{sum(p['status'] == 'posting' for p in records)}｜"
                f"建房待核對：{sum(bool(p.get('voice_attempt')) and p['status'] in ACTIVE for p in records)}"), inline=False)
        audit = self.bot.get_cog('CommunityAudit')
        if audit:
            counts, _ = await asyncio.to_thread(audit.store.summary)
            embed.add_field(name='社群日誌', value=f'派送循環：{audit.deliver.is_running()}｜佇列：{counts}｜最近錯誤：{"有待查錯誤" if audit.last_error else "無"}', inline=False)
        if is_server_admin(member):
            trend = await asyncio.to_thread(self.resources.sample, DATA_DIR)
            embed.add_field(name='系統資源（按需取樣，左舊右新）', value=trend, inline=False)
            maintenance = self.bot.get_cog('Maintenance')
            status = await asyncio.to_thread(maintenance.summary, interaction.guild_id) if maintenance else '維護監察未載入'
            embed.add_field(name='維護監察', value=status[:1000] + '\n管理員可用 /maintenance 核對。', inline=False)
        embed.timestamp=discord.utils.utcnow()
        embed.set_footer(text=wording_text(interaction.user, '最近檢查｜循環運行唔代表每項工作已成功；待查通知需逐項核對。'))
        embed.add_field(name='異常處理', value=wording_text(interaction.user, '角色同步：進入等級／稱號管理核對。\n通知：進入待查通知逐項處理，保留操作紀錄。\n召人卡結果不明：先核對原頻道，再用 /squad_recover 配對實際卡片；唔會自動補發。\n收尾通知由背景工作重試；持續積壓請查管理日誌。'), inline=False)
        _fit_fields(embed)
        latest = await current_member(interaction)
        if not can_use_staff_tool(latest, 'bot_health') or is_server_admin(latest) != is_server_admin(member):
            await self._deny(interaction, refresh)
            return
        view=HealthView(latest)
        if refresh:
            await interaction.edit_original_response(embed=embed,view=wording_view(interaction.user, view))
            return
        await interaction.followup.send(embed=embed,view=wording_view(interaction.user, view),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.command(name='bot_health',description='唯讀檢查 Bot 子系統、帳本及待發通知')
    async def health(self,interaction:discord.Interaction):await self.menu_entry(interaction)


async def setup(bot):await bot.add_cog(BotHealth(bot))
