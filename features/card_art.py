"""Small bundled illustrations shared by member-facing Discord embeds."""
import logging
from functools import cache
from io import BytesIO
from pathlib import Path

import discord
from PIL import Image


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


@cache
def _banner_bytes(style):
    artwork = (BANNER_DIR / f"{style}.jpg").read_bytes()
    # Decode once per bundled asset so a damaged JPEG follows the missing-file fallback.
    with Image.open(BytesIO(artwork), formats=["JPEG"]) as image:
        image.load()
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
