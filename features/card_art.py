"""Small bundled illustrations shared by member-facing Discord embeds."""
from hashlib import sha256
import logging
from functools import cache
from io import BytesIO
from pathlib import Path

import discord


BANNER_DIR = Path(__file__).resolve().parents[1] / "assets" / "member_cards"
BANNER_DESCRIPTIONS = {
    "harbour": "月光下的香港與台北天際線，渡輪在海面留下一道金色航跡。",
    "arena": "球場燈光照亮草地，金色彩紙在夜空中飄落。",
    "jade": "翡翠綠細紋與金色線條圍繞俱樂部的數字 9 徽章。",
    "lounge": "暖燈映照酒吧的玻璃杯，背景是深紅色的帷幕。",
    "welcome": "暮色下，香港中銀大廈與台北 101 的燈光映在海面，天星小輪駛過港灣。",
    "assistant": "夜幕下的海港，俱樂部助手在擺著兩支遊戲手把的吧台後揮手。",
    "classic": "夕陽下的海港吧台上放著遊戲手把和冰檸檬茶。",
    "arcade": "紫色霓虹映照著街機搖桿和發光按鍵。",
    "coast": "晴朗海岸的長椅上放著掌上遊戲機，遠處有一艘渡輪。",
}

# These are immutable, reviewed JPEGs. CI also decodes each one. Never accept
# a different image (even another valid banner) under a known style.
_BANNER_SHA256 = {
    "arcade": "fd71adb67fe8c43c31c11b86165443e1f2ef9424b420b84b2f5f0252c4c67e4b",
    "arena": "1758be856f138eb93482cc8334d005721e11df717fad15c4fd9bbf391cf069da",
    "assistant": "1a8f1e8612c4b99a72fdb935af3b0ee053cfd86d7ae4c9107631f78dfb633c46",
    "classic": "79fe1751b8894d9816339c2f8b7bc0414d1ec9ac93c1c0af328226a54f96e111",
    "coast": "c01eebceada1c5938ae03a87021f933e4649dd2ed9328715a7f83ff9542f5837",
    "harbour": "a89dea8332dcf80dadcc65cbc02c2cee5f1aa2a414ee45abada478e024179557",
    "jade": "1de049ecd41ef6d7ea33e52a023d8db66bde8d088afeaa6c48867d8119f0c096",
    "lounge": "a99cd9d1a1ff09a360f2b3773cb0e4c84bf6c325831dc6cd6fdd683f0736385c",
    "welcome": "8b0b78bc16be6ca9f2b7feb03dbb40e841cd2f05b5a44db5a40efc5c1f4a43ef",
}


@cache
def _banner_bytes(style):
    expected = _BANNER_SHA256.get(style)
    if expected is None:
        raise OSError("Unregistered illustration")
    with (BANNER_DIR / f"{style}.jpg").open("rb") as source:
        artwork = source.read(100_000)
    if len(artwork) >= 100_000 or sha256(artwork).hexdigest() != expected:
        raise OSError("Unexpected illustration content")
    return artwork


def banner_file(embed: discord.Embed, style: str, inter: discord.Interaction | discord.Permissions) -> discord.File | None:
    """Attach a known illustration to a fresh embed when the app can upload it."""
    permissions = inter if isinstance(inter, discord.Permissions) else getattr(inter, "app_permissions", None)
    if style not in BANNER_DESCRIPTIONS or not getattr(permissions, "attach_files", False):
        return None
    try:
        artwork = _banner_bytes(style)
    except OSError:
        logging.getLogger(__name__).exception("Card illustration unavailable: %s", style)
        return None
    filename = f"con9sole-{style}.jpg"
    embed.set_image(url=f"attachment://{filename}")
    return discord.File(BytesIO(artwork), filename=filename, description=BANNER_DESCRIPTIONS[style])
