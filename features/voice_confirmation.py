"""A private acknowledgement of an empty report. No release controls here."""
import asyncio
import logging
from time import monotonic, time

import discord

from core.voice_probe_ipc import MANUAL_CONFIRM, MANUAL_WAIT, PAIR_WINDOW, _GUILD, _Probe, manual_confirm_open

_ADMIN_CHANNEL = 1425054477597016084
_log = logging.getLogger(__name__)


def _eligible(cog, inter):
    if (inter.guild_id != _GUILD or inter.channel_id != _ADMIN_CHANNEL
            or not inter.guild or cog.bot.get_guild(_GUILD) is not inter.guild
            or inter.guild.unavailable or not cog.bot.is_ready()
            or not cog.gateway_confirmed or cog.cfg.get('mode') != 'active'
            or not cog.voice_tick.is_running() or cog.voice_tick.failed()):
        return False
    viewer = inter.guild.get_member(inter.user.id)
    return bool(viewer and not viewer.bot and viewer.guild_permissions.administrator
                and inter.user.guild_permissions.administrator
                and all(room.permissions_for(viewer).view_channel
                        for room in inter.guild.voice_channels + inter.guild.stage_channels))


def offer(cog, inter, requested):
    probe = getattr(cog.bot, '_voice_probe', None)
    if not isinstance(probe, _Probe) or not _eligible(cog, inter):
        return None
    item = probe.pending_manual()
    if item is not None and item.opened <= requested:
        return _Confirmation(cog, inter.user.id, probe, item, requested)
    return None


class _Confirmation(discord.ui.View):
    def __init__(self, cog, owner, probe, item, requested):
        super().__init__(timeout=MANUAL_CONFIRM)
        self.cog, self.owner, self.probe, self.item = cog, owner, probe, item
        self.observed = requested
        self.deadline = min(requested + MANUAL_CONFIRM, item.opened + MANUAL_WAIT, item.first + PAIR_WINDOW)
        self._expiry = None

    def track(self, message):
        # SDK timeouts start at delivery and can reset on interaction. The
        # decision clock started earlier, before the command's first await.
        self._expiry = asyncio.create_task(self._retire(message))

    async def _retire(self, message):
        # Waiting for a UI update must never claim, cancel or extend the probe.
        done, _ = await asyncio.wait({self.item.answer}, timeout=max(0, self.deadline - monotonic()))
        self.stop()
        button = self.children[0]
        button.disabled = True
        button.label = '本輪核對已結束' if done and not self.item.answer.cancelled() else '已失效，未作確認'
        try:
            await message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError, TimeoutError):
            # A missing/expired private message must not cause a resend.
            _log.warning('Private confirmation display update unavailable')

    def current(self, inter):
        return (inter.user.id == self.owner and _eligible(self.cog, inter)
                and self.cog.bot._voice_probe is self.probe
                and self.probe.pending_manual() is self.item
                and manual_confirm_open(self.observed, monotonic()))

    @property
    def prompt(self):
        cutoff = int(time() + max(0, self.deadline - monotonic()))
        return (f'發布核對 (Beta) · {self.item.candidate[:12]} · {self.item.attempt}\n'
                f'確認限時由查房開始計，最長 {MANUAL_CONFIRM} 秒，截止 <t:{cutoff}:T>（<t:{cutoff}:R>）。\n'
                '只限本輪發布人核對版本、執行編號及空房結果後按下方按鈕。'
                '逾時失效，確認後仍須通過自動檢查。')

    @discord.ui.button(label='已核對本輪空房', style=discord.ButtonStyle.secondary)
    async def confirm(self, inter, button):
        # Acknowledge the component before satisfying the waiter. Revalidate
        # after this await so a delayed response cannot revive an old attempt.
        try:
            await inter.response.defer(ephemeral=True, thinking=True)
        except (discord.HTTPException, OSError, TimeoutError):
            _log.warning('Private confirmation acknowledgement unavailable')
            return
        accepted = (self.current(inter)
                    and self.probe.confirm_manual(self.item, self.observed))
        if accepted:
            self.stop()
        await inter.followup.send('已記錄本輪核對，請以發布結果為準。' if accepted else
                                  '核對已失效或身份不符，未作確認。',
                                  ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
