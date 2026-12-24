"""A private, mutual signal for one finished squad. Never posts, pings or subscribes."""
import asyncio
from datetime import datetime
import sqlite3
import re
import time

import discord

import config
from core.card_navigation import MainMenuButton
from core.permissions import is_server_admin, is_verified_member
from core.private_source import SourceUnavailable, visible_people
from core.ui import SafeView
from features import squad_participants
from features.menu_actions import is_private_component
from features.menu_stats import run_stats
from features.notification_words import text
from features.plan_browse_ui import words
from features.squad_game_chat import carry_chat, chat_identity
from features.squad_plans import HK, tonight_end


def qualified(member):
    return is_verified_member(member) or is_server_admin(member)


def eligible(source, member, message):
    return (source.guild == config.GUILD_ID and qualified(member)
            and message is not None and message.id == source.message and message.embeds
            and message.embeds[0].title in {'🏁 本局已結束，下次再戰！', '🎟️ 本局紀念票 · 已結束'})


async def check(i, source):
    if (i.user.id != source.owner or i.guild_id != source.guild or i.channel_id != source.channel
            or not is_private_component(i)):
        await i.response.send_message(text(i.user, 'owner'), ephemeral=True)
        return False
    return True


async def open_reunion(i, source):
    if not await check(i, source):
        return
    await i.response.defer(ephemeral=True, thinking=True)
    panel = Reunion(source, tonight_end(time.time()))
    await panel.render(i)


class Reunion(SafeView):
    def __init__(self, source, until):
        super().__init__(timeout=180)
        self.source, self.until = source, until
        self.lock = asyncio.Lock()

    async def interaction_check(self, i):
        return await check(i, self.source)

    async def resolve(self, i, *, details=False):
        member, channel, message = await self.source.resolve(i)
        if not eligible(self.source, member, message) or tonight_end(time.time()) != self.until:
            raise SourceUnavailable()
        return (member, channel, message) if details else channel

    async def render(self, i, change=None):
        async with self.lock:
            try:
                channel = await self.resolve(i)
                enabled, revision, peers = await run_stats(
                    squad_participants.reunion, self.source, self.until, change=change)
                names = []
                if peers:
                    def permitted(member):
                        return qualified(member) and channel.permissions_for(member).read_message_history
                    people = await visible_people(i.guild, channel, sorted(peers), eligible=permitted)
                    await self.resolve(i)
                    # A player may have withdrawn while Discord was returning the member list.
                    enabled, revision, current = await run_stats(
                        squad_participants.reunion, self.source, self.until)
                    names = [name for uid, name in people if uid in current]
                body = self.describe(i, enabled, names)
                if change is not None and change[0] + 1 != revision:
                    body = text(i.user, 'changed') + '\n' + body
                self.controls(i, enabled, revision, matched=bool(names))
                await i.edit_original_response(content=body, view=self, allowed_mentions=discord.AllowedMentions.none())
            except (SourceUnavailable, OSError, ValueError, sqlite3.Error):
                note = text(i.user, 'denied') if change is None else words(
                    i, '未能確認最新意願，請從原卡重新查看。', '未能確認最新意願，請返原卡再睇。')
                await i.edit_original_response(content=note, view=None,
                                               allowed_mentions=discord.AllowedMentions.none())

    def describe(self, i, enabled, names):
        end = datetime.fromtimestamp(self.until, HK).strftime('%d/%m %H:%M')
        info = words(i, '只有本局也選了「想再玩」的隊友，才能互相看到意願。隨時可撤回，不會通知或自動報名。',
                     '同一局嘅隊友都揀咗「想再玩」，先會互相見到意願。隨時可撤回，唔會通知或者自動報名。')
        lines = ['🤝 **今晚再玩？**', info, f'有效至 {end}（UTC+8）']
        if not enabled:
            lines.append('⚪ 尚未表態')
        elif not names:
            lines.append(words(i, '🟢 已選想再玩，暫時沒有配對。可稍後回到原卡重新整理。',
                               '🟢 已揀想再玩，暫時未配對。可以稍後返原卡重新整理。'))
        else:
            lines.append(f'🟢 同樣想再玩 · {len(names)} 人')
            lines.extend('・' + name for name in names[:10])
            if len(names) > 10:
                lines.append(f'另有 {len(names)-10} 人')
            lines.append(words(i, '按「開再約草稿」填寫時間，先看私人預覽。確認後才在原頻道公開；隊友仍須自行報名。',
                               '按「開再約草稿」填時間，先睇私人預覽。確認後先喺原頻道公開；隊友仍然要自己報名。'))
        return '\n'.join(lines)

    def controls(self, i, enabled, revision, *, matched=False):
        self.clear_items()
        for label, change in [(('撤回意願' if enabled else '想再玩'), (revision, not enabled)),
                              (text(i.user, 'refresh'), None)]:
            button = discord.ui.Button(label=label, row=0, style=(
                discord.ButtonStyle.success if change and not enabled else discord.ButtonStyle.secondary))

            async def respond(interaction, change=change):
                if not await check(interaction, self.source):
                    return
                await interaction.response.defer(ephemeral=True)
                await self.render(interaction, change)

            button.callback = respond
            self.add_item(button)
        if matched:
            button = discord.ui.Button(label='開再約草稿', style=discord.ButtonStyle.primary, row=1)
            button.callback = self.rebook
            self.add_item(button)
        self.add_item(MainMenuButton(row=1))

    async def rebook_context(self, i):
        channel = await self.resolve(i)
        enabled, _, peers = await run_stats(squad_participants.reunion, self.source, self.until)
        if not enabled or not peers:
            raise SourceUnavailable()
        people = await visible_people(i.guild, channel, sorted(peers), eligible=lambda member:
            qualified(member) and channel.permissions_for(member).read_message_history)
        member, channel, message = await self.resolve(i, details=True)
        enabled, _, current = await run_stats(squad_participants.reunion, self.source, self.until)
        if not enabled or not any(uid in current for uid, _ in people):
            raise SourceUnavailable()
        from types import SimpleNamespace
        from cogs.squad_plans import allowed, squad_channel
        plans = i.client.get_cog('SquadPlans')
        if (plans is None or not squad_channel(channel, plans)
                or not allowed(SimpleNamespace(guild_id=i.guild_id, user=member, channel=channel))):
            raise SourceUnavailable()
        # Only the original bot-authored card supplies game/mode. Never carry
        # peer identities, attendance counts, consent or subscriptions forward.
        first = (message.embeds[0].description or '').split('\n', 1)[0]
        game, mode = '', ''
        if first.startswith('🎮 '):
            parts = first[2:].partition(' · ')
            game, mode = (re.sub(r'\\([\\*_~|`])', r'\1', part)[:80]
                          for part in (parts[0], parts[2]))
        return plans, channel, dict(game=game, mode=mode, party=1)

    async def rebook(self, i):
        """Acknowledge before source reads; no roster is carried into a draft."""
        if not await check(i, self.source):
            return
        await i.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            try:
                plans, channel, seed = await self.rebook_context(i)
                await i.edit_original_response(content=words(i,
                    '配對仍有效。繼續填寫時間，再看私人預覽；隊友不會自動報名或收到通知。',
                    '配對仍然有效。繼續填時間，再睇私人預覽；唔會幫隊友報名或者通知佢哋。'),
                    view=RebookEntry(self, plans, channel), allowed_mentions=discord.AllowedMentions.none())
            except (SourceUnavailable, OSError, ValueError, sqlite3.Error):
                await rebook_denied(i)


async def rebook_denied(i):
    await i.edit_original_response(content=words(i,
        '配對或原頻道狀態已變更，請重新整理；未建立約局。',
        '配對或者原頻道狀態變咗，請重新整理；未開約局。'),
        view=None, allowed_mentions=discord.AllowedMentions.none())


class RebookEntry(SafeView):
    def __init__(self, reunion, plans, channel):
        super().__init__(timeout=180)
        self.reunion, self.plans, self.channel = reunion, plans, channel
        self.initial_chat = chat_identity(channel)

    async def interaction_check(self, i):
        return await check(i, self.reunion.source)

    @discord.ui.button(label='填寫再約資料', style=discord.ButtonStyle.primary)
    async def fill(self, i, button):
        if not await self.interaction_check(i):
            return
        from cogs.squad_plans import PlanForm
        from features.wording import modal_copy
        reunion = self.reunion

        class RebookForm(PlanForm):
            async def on_submit(self, interaction):
                # Modal submissions are not component interactions; bind the owner
                # explicitly, then recheck source and both players' current consent.
                if (interaction.user.id != reunion.source.owner
                        or interaction.guild_id != reunion.source.guild
                        or interaction.channel_id != reunion.source.channel):
                    await interaction.response.send_message(text(interaction.user, 'owner'), ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True, thinking=True)
                try:
                    plans, channel, seed = await reunion.rebook_context(interaction)
                except (SourceUnavailable, OSError, ValueError, sqlite3.Error):
                    await rebook_denied(interaction)
                    return
                seed.update(game=self.game.value.strip() or seed['game'],
                            mode=self.mode.value.strip() or seed['mode'],
                            start=self.start.value, party=self.party.value, missing=self.missing.value)
                form = PlanForm(plans, channel, seed=seed)
                carry_chat(form, self.initial_chat, scheduled=True)
                await form.on_submit(interaction)

        # Empty form fields avoid redisplaying source content without a REST check
        # before Discord's short modal acknowledgement deadline. The member chooses
        # what to play; source permissions/consent are verified on submission.
        form = RebookForm(self.plans, self.channel, seed=dict(game='', mode='', party=1))
        carry_chat(form, self.initial_chat, scheduled=True)
        form.game.default = None
        form.game.required = False
        for field in form.children:
            if field.component is form.game:
                field.text = '遊戲（留空沿用原局）'
            elif field.component is form.mode:
                field.text = '平台／模式（留空沿用原局）'
        await i.response.send_modal(modal_copy(i.user, form))
