"""Draw a clubhouse table from the visible cards only. No external fonts or image inputs."""
from __future__ import annotations

import asyncio
from functools import lru_cache
from io import BytesIO
import logging
from threading import BoundedSemaphore

import discord
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger(__name__)
INK, ROSE, CREAM = "#14283B", "#CA3050", "#FFF9EB"
GOLD, MINT = "#FFDA91", "#79F1CE"
WIDTH, HEIGHT = 880, 400
# Reserve a buffer before submitting work. Bursts retain the accessible text.
_slots = BoundedSemaphore(2)


def _label(draw, x, y, label, size, color, weight=0):
    draw.text((2*x, 2*y), label, font=ImageFont.load_default(size=size*2), anchor="mm",
              fill=color, stroke_width=weight, stroke_fill=color)


def _pip(draw, x, y, suit, scale, color):
    def xy(a, b):
        return (round(x + a*scale), round(y + b*scale))

    def dot(a, b, r):
        draw.ellipse([xy(a-r, b-r), xy(a+r, b+r)], fill=color)

    def shape(*points):
        draw.polygon([xy(*pt) for pt in points], fill=color)

    if suit == "♦":
        shape((0, -31), (23, 0), (0, 31), (-23, 0))
    elif suit == "♥":
        dot(-12, -10, 16)
        dot(12, -10, 16)
        shape((-26, -2), (26, -2), (0, 29))
    else:
        shape((0, -6), (-5, 21), (-12, 30), (12, 30), (5, 21))
        if suit == "♣":
            dot(0, -15, 14)
            dot(-14, 5, 14)
            dot(14, 5, 14)
        else:
            dot(-12, 4, 15)
            dot(12, 4, 15)
            shape((-25, -4), (0, -31), (25, -4))


@lru_cache(maxsize=53)
def _face(card: str | None):
    face = Image.new("RGBA", (212, 288))
    d = ImageDraw.Draw(face)
    d.rounded_rectangle((0, 6, 211, 287), 20, "#082126")
    d.rounded_rectangle((0, 0, 211, 279), 20, CREAM, "#EDCEA0", 2)
    if card is None:
        d.rounded_rectangle((8, 8, 203, 271), 14, "#192953")
        for i in range(20, 203, 24):
            for j in range(20, 268, 24):
                _pip(d, i, j, "♦", .17, "#42578B")
        d.rounded_rectangle((15, 15, 196, 264), 10, outline=GOLD, width=2)
        d.polygon([(106, 51), (180, 140), (106, 229), (32, 140)], "#132343", GOLD, 4)
        _label(d, 53, 69, "C9", 24, GOLD, 1)
        for j in (85, 195):
            _pip(d, 106, j, "♦", .27, GOLD)
    else:
        rank, suit = card[:-1], card[-1]
        color = ROSE if suit in "♥♦" else INK
        _label(d, 20, 22, rank, 28 if rank != "10" else 24, color, 1)
        _pip(d, 40, 95, suit, .49, color)
        _pip(d, 112, 148, suit, 1.6, color)
        _pip(d, 174, 239, suit, .5, color)
    return face


def _badge(d, cy, player, color):
    # Small controller and dealer bow tie, independent of installed emoji fonts.
    x, y = 119, 2*cy
    if player:
        d.rounded_rectangle((x-34, y-17, x+34, y+16), 15, color)
        d.line((x-23, y, x-7, y), INK, 5)
        d.line((x-15, y-8, x-15, y+8), INK, 5)
        for a, b in ((11, 4), (21, -4)):
            d.ellipse((x+a-4, y+b-4, x+a+4, y+b+4), INK)
    else:
        for sign in (-1, 1):
            d.polygon([(x, y), (x+sign*29, y-16), (x+sign*29, y+16)], color)
        d.ellipse((x-9, y-9, x+9, y+9), color, INK, 3)


@lru_cache(maxsize=1)
def _felt():
    # One soft pool of light across the two hands. Keep the outside edge dark.
    light = Image.radial_gradient("L").resize((WIDTH*2, HEIGHT*2))
    table = Image.new("RGB", light.size, "#091C27")
    d = ImageDraw.Draw(table)
    mask = Image.new("L", table.size)
    ImageDraw.Draw(mask).rounded_rectangle((12, 12, 1747, 787), 44, 255)
    tint = Image.new("RGB", table.size, "#062B32")
    tint.paste("#13584D", (0, 0, *table.size), light.point(lambda p: 245-p*.9))
    table.paste(tint, (0, 0), mask)
    d.rounded_rectangle((12, 12, 1747, 787), 44, outline="#BD995F", width=3)
    d.rounded_rectangle((26, 26, 1733, 773), 34, outline="#3A6960", width=2)
    d.line((70, 400, 1690, 400), "#4D776B", 2)
    for x in (70, 1690):
        _pip(d, x, 400, "♦", .3, GOLD)
    return table


def render_table(dealer: tuple[str, ...], player: tuple[str, ...], hidden: bool,
                 dealer_total: int, player_total: int) -> bytes:
    table = _felt().copy()
    d = ImageDraw.Draw(table)
    for is_player, cards, total in ((False, dealer + ((None,) if hidden else ()), dealer_total),
                                    (True, player, player_total)):
        cy = 106 if not is_player else 294
        accent = MINT if is_player else GOLD
        _badge(d, cy-43, is_player, accent)
        _label(d, 131, cy-43, "PLAYER" if is_player else "DEALER", 20, accent, 1)
        _label(d, 106, cy+14, str(total) + ("+" if hidden and not is_player else ""),
               68, CREAM if total <= 21 else "#FF8F93", 2)
        d.line((394, cy*2-106, 394, cy*2+106), "#49756A", 2)
        gap = min(123, 496 // max(1, len(cards)-1))
        start = 524 - (106 + gap*(len(cards)-1))//2
        for i, card in enumerate(cards):
            face = _face(card)
            table.paste(face, (2*(start+i*gap), 2*(cy-70)), face)
    image = table.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    data = BytesIO()
    image.save(data, format="PNG", compress_level=3)
    return data.getvalue()


async def table_file(hand, permissions) -> discord.File | None:
    """Use the game's already redacted snapshot. Never pass wallet or deck to the renderer."""
    return await illustrated_file(permissions, hand.dealer, hand.player, hand.dealer_hidden,
                                  hand.dealer_total, hand.player_total)


def _release_slot(job):
    _slots.release()
    if not job.cancelled():
        job.exception()  # Consume failures even if the requester has already left.


async def illustrated_file(permissions, dealer, player, hidden, dealer_total, player_total):
    description = "上排是莊家，下排是玩家。" + ("莊家只顯示明牌點數。" if hidden else "牌局已結算。")
    return await _picture(permissions, "con9sole-21.png", description, render_table,
                          dealer, player, hidden, dealer_total, player_total)


def render_dice(rolls):
    """Use only the committed rolls, never the RNG, wallet, or player IDs."""
    if len(rolls) not in (2, 3) or any(type(n) is not int or not 1 <= n <= 6 for n in rolls):
        raise ValueError("Expected two or three six-sided dice")
    table = Image.new("RGB", (720, 220), "#103538")
    draw = ImageDraw.Draw(table)
    draw.rounded_rectangle((5, 5, 714, 214), radius=26, outline="#518078", width=2)
    centres = (192, 528) if len(rolls) == 2 else (145, 360, 575)
    if len(rolls) == 2:
        draw.text((360, 108), "VS", font=ImageFont.load_default(size=25), fill="#A9C7BD", anchor="mm")
    for x, value in zip(centres, rolls):
        winner = len(rolls) == 2 and value > min(rolls)
        fill = GOLD if winner else CREAM
        draw.rounded_rectangle((x-56, 26, x+56, 138), radius=18, fill=fill)
        pips = []
        if value % 2:
            pips.append((0, 0))
        if value >= 2:
            pips.extend(((-29, -29), (29, 29)))
        if value >= 4:
            pips.extend(((29, -29), (-29, 29)))
        if value == 6:
            pips.extend(((-29, 0), (29, 0)))
        for dx, dy in pips:
            cx, cy = x + dx, 82 + dy
            draw.ellipse((cx-8, cy-8, cx+8, cy+8), fill=INK)
        draw.text((x, 174), str(value), font=ImageFont.load_default(size=39), fill=fill, anchor="mm")
    data = BytesIO()
    table.save(data, format="PNG")
    return data.getvalue()


async def dice_file(permissions, rolls):
    if not rolls:
        return None
    return await _picture(permissions, "con9sole-dice.png", "骰子點數（從左至右）：" + "、".join(map(str, rolls)),
                          render_dice, tuple(rolls))


async def _picture(permissions, filename, description, render, *values):
    if not getattr(permissions, "attach_files", False) or not _slots.acquire(blocking=False):
        return None
    try:
        try:
            job = asyncio.get_running_loop().run_in_executor(
                None, render, *values)
        except BaseException:
            _slots.release()
            raise
        # A dismissed interaction must not free its slot while its worker still draws.
        job.add_done_callback(_release_slot)
        png = await asyncio.shield(job)
        return discord.File(BytesIO(png), filename=filename, description=description)
    except Exception:
        log.warning("Table illustration unavailable, keeping text only", exc_info=True)
        return None


async def deliver(send, picture, *args, edit, **kwargs):
    """Replace old artwork on edit. Only retry after an explicit upload rejection."""
    media = {"file": picture} if picture else {}
    if edit:
        media = {"attachments": [picture] if picture else []}
    try:
        return await send(*args, **kwargs, **media)
    except discord.HTTPException as exc:
        if not picture or not (exc.status == 413 or exc.code in (40005, 50013)):
            raise
        # A stale attachment permission must not leave the old cards beside new totals.
        return await send(*args, **kwargs, **({"attachments": []} if edit else {}))
