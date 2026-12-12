"""Optional Riot ID shortcut on the clicker's private Welcome confirmation."""
import asyncio
import sqlite3

import discord

from core.squad_modes import TFT
from features import game_id_ui, game_ids
from features.menu_stats import run_stats
from features.notification_words import text


def plays_tft(member):
    return any(role.name in {TFT, 'TFT', '聯盟戰棋'} and not role.managed
               for role in getattr(member, 'roles', ()))


async def offer_riot_id(i, view, content, hk):
    if not plays_tft(i.user):
        return content
    try:
        if await asyncio.wait_for(run_stats(game_ids.has_provider, i.guild_id, i.user.id, 'riot'), 1):
            return content
    except (sqlite3.Error, OSError, TimeoutError, RuntimeError):
        # A slow or unavailable ID store must not mask successful verification.
        return content

    setup = discord.ui.Button(label='設定 Riot ID', row=1)
    skip = discord.ui.Button(label='今次跳過' if hk else '這次略過', row=1)

    async def current(click, *, setting=False):
        if not await view.interaction_check(click):
            return False
        if (not click.message or not click.message.flags.ephemeral or setup not in view.children
                or (setting and not plays_tft(click.user))):
            await click.response.send_message(text(click.user, 'denied'), ephemeral=True)
            return False
        return True

    async def choose(click):
        if await current(click, setting=True):
            await game_id_ui.open_provider(click, 'riot')

    async def dismiss(click):
        if not await current(click):
            return
        view.remove_item(setup)
        view.remove_item(skip)
        await click.response.edit_message(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())

    setup.callback, skip.callback = choose, dismiss
    view.add_item(setup)
    view.add_item(skip)
    return content + (
        '\n玩 TFT？可以先儲存 Riot ID（名稱#標籤），遲啲喺會員卡設定都得。只會喺同場雙方同意後私下互相顯示。'
        if hk else
        '\n玩 TFT？可以先儲存 Riot ID（名稱#標籤），也可稍後在會員卡設定。只有同場雙方同意後，才會私下互相顯示。'
    )
