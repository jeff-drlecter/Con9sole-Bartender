"""Only accept complete self-submissions. Never follow a member-supplied URL."""
import asyncio
import re

import aiohttp

import config
from features import game_ids, steam_profiles as steam

LABELS = {'psn': 'PSN', 'ea': 'EA ID', 'riot': 'Riot', 'steam': 'Steam 好友代碼'}
FORMAT = ('請用「平台:ID」每則填一個，例如 `PSN:Player_01`、`EA:Player_01`、'
          '`Steam:12345678` 或 `Riot:Player#TW`。Steam 可填數字好友代碼、SteamID64、自訂網址代稱，或直接貼 Steam 個人檔案網址。請勿提供登入資料。')
HINT = FORMAT + '\n發送後 5 分鐘內可編輯，之後請重新發送。登記成功會公開顯示這個 ID。'


def is_preview(msg):
    return msg.channel.id == config.SQUAD_TEST_CHANNEL_ID and msg.content.startswith('試填 ')


def parse(content):
    match = re.fullmatch(r'(psn|ea(?: id)?|riot(?: id)?|steam(?: ?id(?:64)?)?) *[:：] *([^\r\n]+)',
                         content.strip(' '), re.I | re.ASCII)
    if not match:
        try:
            return 'steam', steam.parse(content.strip(' '), bare=True)
        except ValueError:
            return None
    provider = match[1].lower().split()[0]
    value = match[2].strip(' ')
    if not value or not value.isprintable():
        return None
    try:
        if provider.startswith('steam'):
            return 'steam', steam.parse(value, bare=match[1].endswith('64'), allow_slug=True)
        game_ids.validate(provider, value)
    except ValueError:
        return None
    if provider == 'psn' and not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_-]{2,15}', value):
        return None
    if provider == 'ea' and not re.fullmatch(r'[A-Za-z0-9_-]{3,32}', value):
        return None
    if provider == 'riot' and not re.fullmatch(r'[\w ]{1,16}#[^\W_]{2,5}', value):
        return None
    return provider, value


async def profile_link(provider, value):
    """Check exact public identity, not ownership. A 200, redirect or generic page proves nothing."""
    if provider == 'steam':
        target = steam.lookup_url(value)
    elif provider == 'psn' and parse(f'psn:{value}') == (provider, value):
        target = f'https://profile.playstation.com/{value}'
        marker = f'<title>PlayStation Profile | {value}</title>'
    else:
        return None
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
                if provider == 'steam':
                    return steam.checked_link(value, page)
                if marker.lower() not in page.lower():
                    return None
                page = re.sub(r'<(script|style)\b[^>]*>.*?</\1>', '', page, flags=re.S | re.I)
                visible = ' '.join(re.sub(r'<[^>]*>', ' ', page).split()).lower()
                if re.search(rf'\bonline id {re.escape(value.lower())}(?: |$)', visible):
                    return target
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        pass
    return None


async def resolve(registration):
    """Only a verified vanity path may become a stored friend code."""
    if not registration:
        return None, None
    provider, value = registration
    link = await profile_link(provider, value)
    if provider == 'steam' and value.startswith('id/'):
        if not link:
            raise ValueError(steam.UNRESOLVED)
        registration = ('steam', steam.parse(link, bare=True))
    return registration, link


def add_registration(embed, provider, value, link):
    # Positive list only. Never call the private card renderer or read wallet/other IDs.
    text = f'`{value}`'
    if link:
        text += f'  ·  [開啟個人檔案]({link})'
    embed.add_field(name=LABELS[provider], value=text, inline=False)
    embed.add_field(name='💡 我的會員卡', inline=False,
                    value='按「登記 ID」可私下管理遊戲帳號。組隊時雙方同意，就能互加好友。')
    embed.set_footer(text='玩家自填 · 本卡只顯示這次公開登記的 ID · 更改請重新發送')
    return embed


def search_term(content):
    parsed = parse(content)
    if parsed:
        provider, value = parsed
        if provider == 'steam' and value.startswith('id/'):
            return value[3:]
        return None
    match = re.fullmatch(r'steam(?: ?id)? *[:：] *([^\r\n]+)', content.strip(' '), re.I | re.ASCII)
    return steam.search_name(match[1]) if match else None
