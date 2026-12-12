"""Only accept complete self-submissions. Never follow a member-supplied URL."""
import asyncio
import re

import aiohttp
import discord

import config
from features import game_ids

LABELS = {'psn': 'PSN', 'ea': 'EA ID', 'riot': 'Riot', 'steam': 'Steam 好友代碼'}
FORMAT = ('請用「平台:ID」每則填一個，例如 `PSN:Player_01`、`EA:Player_01`、'
          '`Steam:12345678` 或 `Riot:Player#TW`。Steam 請到「好友 → 新增好友」複製數字好友代碼，請勿填寫登入資料。')
HINT = FORMAT + '\n發送後 5 分鐘內可編輯，之後請重新發送。登記成功會公開顯示這個 ID。'


def is_preview(msg):
    return msg.channel.id == config.SQUAD_TEST_CHANNEL_ID and msg.content.startswith('試填 ')


def parse(content):
    match = re.fullmatch(r'(psn|ea(?: id)?|riot(?: id)?|steam) *[:：] *([^\r\n]+)',
                         content.strip(' '), re.I | re.ASCII)
    if not match:
        return None
    provider = match[1].lower().split()[0]
    value = match[2].strip(' ')
    if not value or not value.isprintable():
        return None
    try:
        game_ids.validate(provider, value)
    except ValueError:
        return None
    if provider == 'psn' and not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]{2,15}', value):
        return None
    if provider == 'ea' and not re.fullmatch(r'[A-Za-z0-9_-]{3,32}', value):
        return None
    if provider == 'steam' and (len(value) > 10 or not 0 < int(value) < 2**32):
        return None
    if provider == 'riot' and not re.fullmatch(r'[\w ]{1,16}#[^\W_]{2,5}', value):
        return None
    return provider, value


async def profile_link(provider, value):
    """Check exact public identity, not ownership. A 200, redirect or generic page proves nothing."""
    if provider not in ('psn', 'steam') or parse(f'{provider}:{value}') != (provider, value):
        return None
    if provider == 'psn':
        url = target = f'https://profile.playstation.com/{value}'
        marker = f'<title>PlayStation Profile | {value}</title>'
    else:
        account = 76561197960265728 + int(value)
        url = f'https://steamcommunity.com/profiles/{account}'
        target = url + '/?xml=1'
        marker = f'<steamID64>{account}</steamID64>'
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4),
                                        cookie_jar=aiohttp.DummyCookieJar(), trust_env=False) as session:
            async with session.get(target, allow_redirects=False) as response:
                if response.status != 200:
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    if len(body) + len(chunk) > 262144:
                        return None
                    body.extend(chunk)
                page = body.decode('utf-8', errors='replace')
                if marker.lower() not in page.lower():
                    return None
                if provider == 'psn':
                    page = re.sub(r'<(script|style)\b[^>]*>.*?</\1>', '', page, flags=re.S | re.I)
                    visible = ' '.join(re.sub(r'<[^>]*>', ' ', page).split()).lower()
                    if not re.search(rf'\bonline id {re.escape(value.lower())}(?: |$)', visible):
                        return None
                return url
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        pass
    return None


def card(member, provider, value, link):
    # Positive list only. Never call the private card renderer or read wallet/other IDs.
    embed = discord.Embed(title='🎮 Con9sole 會員卡', colour=0xE5B65B)
    embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
    text = f'`{value}`'
    if link:
        text += f'  ·  [開啟個人檔案]({link})'
    embed.add_field(name=LABELS[provider], value=text, inline=False)
    embed.add_field(name='你的會員卡也可以這樣用',
                    value='從主選單開啟會員卡，管理各平台 ID。組隊時雙方同意，就能私下互加好友。')
    embed.set_footer(text='玩家自填 · 本卡只顯示這次公開登記的 ID · 更改請重新發送')
    return embed
