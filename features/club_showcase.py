"""On-demand discovery via authorized Discord links only. Never mirror forum content."""
import asyncio
from datetime import datetime

import discord

import config
from core.card_navigation import MainMenuView
from core.private_source import Source, SourceUnavailable, fresh_access
from features.club_hub import NONE, member_context
from features.squad_plans import HK
from features.tonight_matching_ui import check


async def _preview(i, build):
    source = Source(i.user.id, i.guild_id, i.channel_id)
    if not await check(i, source):
        return
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        async with asyncio.timeout(18):
            await member_context(i, source)
            checked = []
            text = await build(i, checked)
            member, _ = await member_context(i, source)
            for channel in checked:
                channel.guild = member.guild
                p = channel.permissions_for(member)
                if not p.view_channel or not p.read_message_history:
                    raise SourceUnavailable()
    except (SourceUnavailable, discord.HTTPException, OSError):
        text = '暫時無法核對存取權或載入內容，請稍後再試。'
    await i.edit_original_response(content=text, view=MainMenuView(), allowed_mentions=NONE)


async def open_playtest(i):
    await _preview(i, _playtest)


async def _playtest(i, checked):
    intro = ['🕹️ **開發者與玩家試玩日** · 每月首個星期日 21:00（香港時間）為建議時段，實際安排請看招募帖。',
             '開發者可複製這份招募格式，一款遊戲一帖。',
             '遊戲名稱｜平台與版本｜試玩時段及人數｜參加方式｜希望收到的回饋',
             '玩家可在原帖回覆「平台／版本、玩到哪一步、最喜歡的地方、遇到的問題」。請勿公開私人聯絡資料。']
    try:
        _, forum = await fresh_access(i.guild, i.user.id, config.PLAYTEST_FORUM_ID)
    except SourceUnavailable:
        forum = None
    # Only a link into Discord, never pull age-gated posts into another area.
    if isinstance(forum, discord.ForumChannel) and forum.id == config.PLAYTEST_FORUM_ID:
        checked.append(forum)
        intro.append(f'前往 <#{forum.id}> · 瀏覽及發帖依 Discord 年齡與權限限制。')
    else:
        intro.append('暫時未能核對試玩區入口。可在 <id:customize> 選擇「遊戲開發與試玩」後重試。')
    return '\n'.join(intro)


async def open_highlights(i):
    await _preview(i, _highlights)


def featured(thread, guild_id, now):
    if (thread.guild.id != guild_id or thread.parent_id not in config.GAME_GUIDE_FORUM_IDS
            or thread.type != discord.ChannelType.public_thread or thread.archived
            or not now.replace(day=1, hour=0, minute=0, second=0, microsecond=0) <= thread.created_at <= now):
        return False
    labels = [thread.name, *(tag.name for tag in thread.applied_tags)]
    return any(word in label.casefold() for word in ('精華', '精彩片段', 'highlight') for label in labels)


async def _highlights(i, checked):
    now = datetime.now(HK)
    candidates = sorted((t for t in await i.guild.active_threads() if featured(t, i.guild.id, now)),
                        key=lambda t: t.id, reverse=True)
    links = []
    for t in candidates[:6]:
        try:
            _, thread = await fresh_access(i.guild, i.user.id, t.id)
        except SourceUnavailable:
            continue
        if (not isinstance(thread, discord.Thread) or thread.id != t.id or thread.parent_id != t.parent_id
                or not featured(thread, i.guild.id, now) or not isinstance(thread.parent, discord.ForumChannel)
                or thread.parent.is_nsfw()):
            continue
        # Do not embed a member-supplied title, username, or external preview.
        checked.append(thread.parent)
        links.append(f'{thread.created_at.astimezone(HK):%d/%m} · <#{thread.parent_id}> → <#{thread.id}>')
        if len(links) == 3:
            break
    return '\n'.join(['✨ **本月玩家精華** · 香港時間',
                      *(links or ['暫未找到可顯示的精華。']),
                      '只從本月新開、仍活躍的攻略庫精華帖選出最多三篇。可在攻略庫發帖，標題加「精華」分享自己的精彩片段。'])
