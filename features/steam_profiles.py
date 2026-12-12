"""Steam Community public individual accounts. Never request submitted URLs."""
import re
from xml.etree import ElementTree

BASE = 76561197960265728
SLUG = r'[A-Za-z0-9_-]{2,64}'
URL = re.compile(
    rf'https?://steamcommunity\.com/(?:id/({SLUG})|profiles/([0-9]{{17}}))/?'
    r'(?:\?l=[a-zA-Z_-]{2,24})?', re.ASCII | re.I)
INVALID = '請填 Steam 數字好友代碼、SteamID64 或 Steam 社群個人檔案網址。請勿提供登入名稱或密碼。'
UNRESOLVED = '無法核對這個 Steam 個人檔案，未儲存。請從 Steam「好友 → 新增好友」複製數字好友代碼再試。'


def friend_code(value):
    """Preserve existing friend code spelling. Fold valid 64-bit IDs to account IDs."""
    if re.fullmatch('[0-9]{1,10}', value) and 0 < int(value) < 2**32:
        return value
    if re.fullmatch('[0-9]{17}', value) and 0 < int(value) - BASE < 2**32:
        return str(int(value) - BASE)
    raise ValueError(INVALID)


def parse(value, *, bare=False, allow_slug=False):
    if value.startswith('<') and value.endswith('>'):
        value = value[1:-1]
    match = URL.fullmatch(value)
    if match:
        return 'id/' + match[1] if match[1] else friend_code(match[2])
    if bare and not re.fullmatch('[0-9]{17}', value):
        raise ValueError(INVALID)
    if value.isdecimal():
        return friend_code(value)
    if allow_slug and re.fullmatch(SLUG, value) and re.search('[a-zA-Z]', value):
        return 'id/' + value
    raise ValueError(INVALID)


def profile_url(code):
    return f'https://steamcommunity.com/profiles/{BASE + int(friend_code(code))}'


def lookup_url(value):
    if re.fullmatch('id/' + SLUG, value):
        return f'https://steamcommunity.com/{value}/?xml=1'
    return profile_url(value) + '/?xml=1'


def checked_link(value, page):
    if '<!DOCTYPE' in page or '<!ENTITY' in page or '\x00' in page:
        return None
    try:
        root = ElementTree.fromstring(page)
    except (ElementTree.ParseError, ValueError):
        return None
    if root.tag != 'profile':
        return None

    def field(name):
        nodes = root.findall(name)
        return (nodes[0].text or '').strip() if len(nodes) == 1 and not len(nodes[0]) else ''

    account = field('steamID64')
    if not re.fullmatch('[0-9]{17}', account):
        return None
    try:
        url = profile_url(account)
    except ValueError:
        return None
    if value.startswith('id/'):
        return url if field('customURL').casefold() == value[3:].casefold() else None
    if url != profile_url(value):
        raise ValueError(UNRESOLVED)
    return url


def search_name(value):
    """Only build a search link for a display name, never a submitted URL."""
    value = value.strip(' ')
    if (re.fullmatch(r'[\w .-]{1,64}', value)
            and any(c.isalpha() for c in value) and 'www.' not in value.lower()):
        return value
    return None
