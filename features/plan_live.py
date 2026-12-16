"""Private controls for a single, already linked occurrence."""
from copy import copy
from types import SimpleNamespace

import discord

from core.ui import SafeModal
from features import tempvc_storage
from features.plan_community import sync_community_rooms
from features.plan_services import AccessError, source
from features.squad_plans import confirmed, require_live
from features.tempvc_settings import parse_manual_limit
from utils import is_temp_vc_id


class LiveForm(SafeModal):
    def __init__(self, cog, plan, kind):
        titles = {'details': '修改玩法及尚欠人數', 'name': '修改語音房名', 'limit': '修改語音人數上限'}
        super().__init__(title=titles[kind], timeout=180)
        self.cog, self.plan, self.kind = cog, plan, kind
        if kind == 'details':
            remaining = '' if plan['capacity'] is None else str(
                max(0, plan['capacity'] - plan['party'] - len(confirmed(plan))))
            self.mode = discord.ui.TextInput(default=plan['mode'], required=False, max_length=80)
            self.missing = discord.ui.TextInput(default=remaining, required=False, max_length=2)
            self.add_item(discord.ui.Label(text='平台／玩法', component=self.mode))
            self.add_item(discord.ui.Label(text='尚欠人數', component=self.missing,
                                           description='已扣除確認報名的隊友。填 0 代表已滿，留空不限。'))
        elif kind == 'name':
            self.name = discord.ui.TextInput(default=plan.get('room_alias', ''), required=False, max_length=50)
            self.add_item(discord.ui.Label(text='自訂房名', component=self.name,
                                           description='留空恢復公會或原本房名。'))
        else:
            self.limit = discord.ui.TextInput(placeholder='1–99', max_length=2)
            self.add_item(discord.ui.Label(text='語音房人數上限', component=self.limit,
                                           description='不會更改招募人數。'))

    async def authorize(self, interaction):
        from cogs.squad_plans import allowed
        p = self.plan
        if (interaction.guild_id != p['guild'] or interaction.channel_id != p['channel']
                or interaction.user.id != p['owner']):
            raise AccessError('denied')
        member, channel = await source(self.cog, interaction.guild, interaction.user.id, p)
        if not allowed(SimpleNamespace(guild_id=p['guild'], user=member), channel):
            raise AccessError('denied')
        room = copy(await interaction.guild.fetch_channel(p['voice']))
        if (not isinstance(room, discord.VoiceChannel) or room.id != p['voice']
                or room.guild.id != p['guild'] or room.category_id != channel.category_id):
            raise AccessError('room_unavailable')
        room.guild = member.guild
        perms = room.permissions_for(member)
        if not (perms.view_channel and perms.connect):
            raise AccessError('denied')
        return member

    def check_current(self, interaction, member):
        p = self.plan
        require_live(self.cog.book.get(p['id']), p, member.id, self.cog.book.clock())
        if not is_temp_vc_id(p['voice']) or tempvc_storage.creator_id(p['voice']) != member.id:
            raise AccessError('room_unavailable')
        if self.kind != 'details':
            connected = getattr(getattr(interaction.user, 'voice', None), 'channel', None)
            if not connected or connected.id != p['voice']:
                raise ValueError('請先加入本局語音房，再從原卡修改房間。')

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        p, cog = self.plan, self.cog
        try:
            member = await self.authorize(interaction)
            if self.kind == 'limit':
                from cogs.tempvc import user_can_change_vc_limit
                self.check_current(interaction, member)
                temp = cog.bot.get_cog('TempVC')
                if not temp or not user_can_change_vc_limit(member):
                    raise ValueError('修改語音上限需要 Lv 15 或房控管理權限。')
                await temp.apply_vc_limit_from_modal(interaction, p['voice'], parse_manual_limit(self.limit.value))
                return
            async with cog.lock:
                self.check_current(interaction, member)
                if self.kind == 'details':
                    raw = self.missing.value.strip()
                    if raw and not raw.isdecimal():
                        raise ValueError('尚欠人數請填 0 至 99，留空代表不限。')
                    mode, missing, alias = self.mode.value, int(raw) if raw else None, p.get('room_alias', '')
                else:
                    mode, alias = p['mode'], self.name.value
                    missing = None if p['capacity'] is None else p['capacity'] - p['party'] - len(confirmed(p))
                updated = cog.book.edit_live(p, member.id, mode=mode, missing=missing, alias=alias)
                synced = await sync_community_rooms(cog, updated)
                refreshed = await cog.refresh_card(cog.book.get(p['id']))
            result = '已儲存，原有報名及提醒不變。'
            if not synced or not refreshed:
                result += '原卡或房名仍待同步。'
            elif updated.get('community_rooms_pending'):
                result += '房名會按 Discord 改名限制更新。'
        except (AccessError, discord.HTTPException, OSError):
            result = '無法核對原卡或語音房，請稍後從原卡重新開啟。'
        except ValueError as exc:
            result = str(exc)
        await interaction.edit_original_response(content=result, allowed_mentions=discord.AllowedMentions.none())
