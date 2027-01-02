"""A private acknowledgement of an empty report. No release controls here."""
import asyncio
import logging
from time import monotonic, time

import discord

from core.voice_probe_ipc import MANUAL_WAIT, PAIR_WINDOW, _GUILD, _Probe, manual_confirm_open

_ADMIN_CHANNEL = 1425054477597016084
_log = logging.getLogger(__name__)
_CLICK_WINDOW = 75
_MIN_VISIBLE = 60
_CHECK_BUDGET = 4


async def compare_inventory(monitor):
    """Compare the normal inventory with the private report projection.

    Runs without an interaction. No extra HTTP or Gateway request, no
    confirmation receipt. Both projections can share a cache blind spot.
    """
    count = await monitor.read_count()
    if type(count) is not int or count < 0:
        return None
    if projected_count(monitor) != count:
        _log.warning('Voice comparison disagreed or unavailable')
        return None
    _log.info('Voice comparison matched: %s', 'occupied' if count else 'empty')
    return count


def projected_count(monitor):
    """Synchronous local check, including immediately before resident publication."""
    try:
        from cogs.community_levels import _voice_rooms
        guild = monitor.baseline
        cog = monitor.bot.get_cog('CommunityLevels')
        if (not guild or monitor.bot.get_guild(monitor.guild_id) is not guild
                or not cog or not cog.gateway_confirmed or cog.cfg.get('mode') != 'active'
                or not cog.voice_tick.is_running() or cog.voice_tick.failed()
                or not all(room.permissions_for(guild.me).view_channel
                           for room in guild.voice_channels + guild.stage_channels)):
            return None
        rooms = _voice_rooms(guild, guild.me)
        return None if rooms is None else sum(len(members) for _, members in rooms)
    except Exception:
        _log.warning('Voice comparison unavailable')
        return None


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
    if item is not None and not item.checking and item.opened <= requested:
        return _Confirmation(cog, inter.user.id, probe, item, requested)
    return None


class _Confirmation(discord.ui.View):
    def __init__(self, cog, owner, probe, item, requested):
        super().__init__(timeout=_CLICK_WINDOW)
        self.cog, self.owner, self.probe, self.item = cog, owner, probe, item
        self.observed = requested
        self.deadline = min(requested + _CLICK_WINDOW, item.opened + MANUAL_WAIT - 8,
                            item.first + PAIR_WINDOW - 14)
        self.delivered = False
        self._expiry = None

    def track(self, message):
        # No shortened click windows on late delivery. Never extend a pair.
        self.delivered = self.deadline - monotonic() >= _MIN_VISIBLE
        if not self.delivered:
            self.deadline = monotonic()
        self._expiry = asyncio.create_task(self._retire(message))

    async def _retire(self, message):
        # Waiting for a UI update must never claim, cancel or extend the probe.
        done, _ = await asyncio.wait({self.item.answer}, timeout=max(0, self.deadline - monotonic()))
        self.stop()
        button = self.children[0]
        button.disabled = True
        button.label = '本輪核對已結束' if done and not self.item.answer.cancelled() else '本輪按鈕已失效，請以發布結果為準'
        try:
            await message.edit(view=self, allowed_mentions=discord.AllowedMentions.none())
        except (discord.HTTPException, OSError, TimeoutError):
            # A missing/expired private message must not cause a resend.
            _log.warning('Private confirmation display update unavailable')

    def _scope(self, inter):
        return (inter.user.id == self.owner and _eligible(self.cog, inter)
                and self.cog.bot._voice_probe is self.probe
                and self.probe.pending_manual() is self.item
                and self.item.opened <= self.observed)

    def current(self, inter):
        now = monotonic()
        return (self._scope(inter) and self.observed <= now < self.deadline
                and (self.delivered or (self.deadline - now >= _MIN_VISIBLE
                                        and manual_confirm_open(self.observed, now))))

    @property
    def prompt(self):
        cutoff = int(time() + max(0, self.deadline - monotonic()))
        return (f'發布核對 (Beta) · {self.item.candidate[:12]} · {self.item.attempt}\n'
                f'確認窗口最長 {_CLICK_WINDOW} 秒，截止 <t:{cutoff}:T>（<t:{cutoff}:R>）。\n'
                '只限本輪發布人核對版本、執行編號及空房結果後按下方按鈕。'
                '按下後會重新查房。狀態改變、逾時或無法核實即停止。')

    @discord.ui.button(label='已核對本輪空房', style=discord.ButtonStyle.secondary)
    async def confirm(self, inter, button):
        # Acknowledge the component before satisfying the waiter. Revalidate
        # after this await so a delayed response cannot revive an old attempt.
        clicked = monotonic()
        timely = self.delivered and self.observed <= clicked < self.deadline and self._scope(inter)
        try:
            async with asyncio.timeout(3):
                await inter.response.defer(ephemeral=True, thinking=True)
        except (discord.HTTPException, OSError, TimeoutError):
            _log.warning('Private confirmation acknowledgement unavailable')
            return
        accepted = False
        if (timely and clicked <= monotonic() < clicked + 3
                and self._scope(inter) and not self.item.checking):
            # Claim before awaiting. Other private pages for this attempt
            # cannot start another inventory or revive a failed observation.
            self.item.checking = True
            started = monotonic()
            try:
                async with asyncio.timeout(_CHECK_BUDGET):
                    count = await self.probe.read_count()
                accepted = (type(count) is int and count == 0
                            and started <= monotonic() < started + _CHECK_BUDGET
                            and self._scope(inter)
                            and self.probe.confirm_manual(self.item, started))
            except Exception:
                _log.warning('Private confirmation recheck unavailable')
            finally:
                if not accepted and not self.item.answer.done():
                    self.item.answer.set_result(None)
        if accepted:
            self.stop()
        await inter.followup.send('已記錄本輪核對，請以發布結果為準。' if accepted else
                                  '核對已失效或身份不符，未作確認。',
                                  ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
