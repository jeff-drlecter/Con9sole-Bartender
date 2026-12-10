"""A private, mutual signal for one finished squad. Never posts, pings or subscribes."""
import asyncio
from datetime import datetime
import sqlite3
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
from features.squad_plans import HK, tonight_end


def qualified(member):
    return is_verified_member(member) or is_server_admin(member)


def eligible(source, member, message):
    return (source.guild == config.GUILD_ID and qualified(member)
            and message is not None and message.id == source.message and message.embeds
            and message.embeds[0].title == '🏁 本局已結束，下次再戰！')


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

    async def resolve(self, i):
        member, channel, message = await self.source.resolve(i)
        if not eligible(self.source, member, message) or tonight_end(time.time()) != self.until:
            raise SourceUnavailable()
        return channel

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
                self.controls(i, enabled, revision)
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
            lines.append('可從原足跡卡按「發起下次」，先看私人草稿。確認後會在原頻道公開。')
        return '\n'.join(lines)

    def controls(self, i, enabled, revision):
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
        self.add_item(MainMenuButton(row=1))
