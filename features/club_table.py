"""Draw a clubhouse table from the visible cards only. No external fonts or image inputs."""
from __future__ import annotations

import asyncio
from functools import lru_cache
from io import BytesIO
import logging
import subprocess
import sys
from threading import BoundedSemaphore

import discord
import resvg_py

log = logging.getLogger(__name__)
INK, ROSE, CREAM = "#14283B", "#CA3050", "#FFF9EB"
GOLD, MINT = "#FFDA91", "#79F1CE"
WIDTH, HEIGHT = 880, 400
# Reserve a buffer before submitting work. Bursts retain the accessible text.
_slots = BoundedSemaphore(2)


# Draw the fixed label alphabet as paths so slim Linux and desktop builds
# agree without installing fonts. No caller-supplied text becomes markup.
_GLYPHS = {
    "0": "M3 0C-1 0-1 10 3 10S7 0 3 0Z",
    "1": "M.8 2L3.5 0V10",
    "2": "M0 2.4C0-1 6-1 6 2.4Q6 4 4 6L0 10H6",
    "3": "M0 1Q1 0 3 0C7 0 7 4.8 3 4.8H2M3 4.8C7.5 4.8 7 10 3 10Q1 10 0 9",
    "4": "M5 10V0L0 7H6.5",
    "5": "M6 0H.7L.3 4.6C7 1.6 8 10 3 10Q1 10 0 9",
    "6": "M5.6 .6C1-2-1 4 .5 8C2 12 7 10 6 6Q5 3 1 5L0 6",
    "7": "M0 0H6L1.5 10",
    "8": "M3 4.7C-.4 4.7-.4 0 3 0S6.4 4.7 3 4.7C-1 4.7-1 10 3 10S7 4.7 3 4.7Z",
    "9": "M.5 9C5 12 7 6 5.6 2C4-2-1 0 .1 4Q1 7 5 5L6 4",
    "+": "M0 5H6M3 2V8",
    "A": "M0 10L3 0L6 10M1.2 6.5H4.8",
    "C": "M6 1Q0-2 0 5T6 9",
    "D": "M0 0V10H2Q6 10 6 5T2 0Z",
    "E": "M6 0H0V10H6M0 5H5",
    "J": "M1 0H5V7C5 11 0 11 0 8",
    "K": "M0 0V10M6 0L0 6M2.4 3.6L6 10",
    "L": "M0 0V10H6",
    "P": "M0 10V0H3C7 0 7 5.5 3 5.5H0",
    "Q": "M3 0C-1 0-1 10 3 10S7 0 3 0ZM4 7L7 11",
    "R": "M0 10V0H3C7 0 7 5 3 5H0M2.5 5L6 10",
    "S": "M6 1C0-3-2 4 3 5S6 13 0 9",
    "V": "M0 0L3 10L6 0",
    "Y": "M0 0L3 5L6 0M3 5V10",
}


def _label(x, y, label, height, color):
    paths = "".join(
        f'<path transform="translate({(i - (len(label)-1)/2)*9 - 3} -5)" d="{_GLYPHS[ch]}"/>'
        for i, ch in enumerate(label)
    )
    return (f'<g transform="translate({x} {y}) scale({height/10})" fill="none" '
            f'stroke="{color}" stroke-width="1.48" stroke-linecap="round" '
            f'stroke-linejoin="round">{paths}</g>')


# Native table rendering holds the interpreter lock even in an executor.
# A short-lived isolated interpreter keeps the Discord loop responsive.
# Only fixed artwork goes over stdin. No shell, Bot environment or files.
_TABLE_WORKER = """
import sys
import resvg_py

svg = sys.stdin.buffer.read(65537)
if not svg or len(svg) > 65536:
    raise SystemExit(2)
sys.stdout.buffer.write(resvg_py.svg_to_bytes(svg_string=svg.decode('ascii'), skip_system_fonts=True))
"""


def _table_png(svg):
    result = subprocess.run(
        [sys.executable, "-IB", "-c", _TABLE_WORKER],
        input=svg.encode("ascii"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={}, timeout=2, check=True,
    )
    png = result.stdout
    if not png.startswith(b"\x89PNG\r\n\x1a\n") or not png.endswith(b"IEND\xaeB\x60\x82"):
        raise ValueError("Invalid table image")
    return png


def _svg(width, height, body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
            f'{body}</svg>')


_SUITS = {
    "♦": "M0 -31L23 0 0 31 -23 0Z",
    "♥": "M0 -19C-16 -43 -43 -16 -21 6L0 29 21 6C43 -16 16 -43 0 -19Z",
    "♠": "M0 -31L-22 -7C-40 15 -11 27 -3 12Q-4 24 -13 30H13Q4 24 3 12C11 27 40 15 22 -7Z",
    "♣": "M-6 -3A14 14 0 1 1 6 -3A14 14 0 1 1 3 12Q4 24 13 30H-13Q-4 24 -3 12A14 14 0 1 1 -6 -3Z",
}


def _pip(x, y, suit, scale, color):
    return f'<path transform="translate({x} {y}) scale({scale})" d="{_SUITS[suit]}" fill="{color}"/>'


@lru_cache(maxsize=53)
def _face(card: str | None):
    border = ('<rect y="4" width="106" height="140" rx="10" fill="#082126"/>'
              '<rect width="106" height="140" rx="10" fill="#FFF9EB" stroke="#EDCEA0"/>')
    if card is None:
        return (border + '<rect x="4" y="4" width="98" height="132" rx="7" fill="url(#back)"/>'
                '<rect x="8" y="8" width="90" height="124" rx="5" fill="none" stroke="#FFDA91"/>'
                '<path d="M53 26L90 70 53 114 16 70Z" fill="#132343" stroke="#FFDA91" stroke-width="2"/>'
                + _label(53, 70, "C9", 16, GOLD)
                + _pip(53, 43, "♦", .15, GOLD) + _pip(53, 97, "♦", .15, GOLD))
    rank, suit = card[:-1], card[-1]
    if rank not in (*"A23456789JQK", "10") or suit not in _SUITS:
        raise ValueError("Unknown card")
    color = ROSE if suit in "♥♦" else INK
    return (border + _label(20, 22, rank, 19 if rank != "10" else 16, color)
            + _pip(20, 48, suit, .25, color) + _pip(56, 74, suit, .8, color)
            + _pip(87, 120, suit, .25, color))


def _felt_light():
    # A native full-surface gradient dominates draw time on a shared CPU.
    # Precompute the same three stops as mirrored, opaque two-pixel strips.
    strips = []
    for y in range(28, HEIGHT // 2, 2):
        level = (y + 1 - 6) / (HEIGHT // 2 - 6)
        color = "".join(f"{round(base + rise * level):02x}"
                        for base, rise in ((6, 13), (43, 45), (50, 27)))
        strips.append(f'<path d="M7 {y}h866v2H7Z M7 {HEIGHT-y-2}h866v2H7Z" fill="#{color}"/>')
    return "".join(strips)


_FELT = """
<defs>
  <pattern id="back" width="12" height="12" patternUnits="userSpaceOnUse">
    <rect width="12" height="12" fill="#192953"/>
    <path d="M6 3L8 6 6 9 4 6Z" fill="#42578B"/>
  </pattern>
</defs>
<rect width="880" height="400" fill="#091C27"/>
<rect x="6" y="6" width="868" height="388" rx="22" fill="#072F34" stroke="#BD995F" stroke-width="1.5"/>
""" + _felt_light() + """
<rect x="13" y="13" width="854" height="374" rx="17" fill="none" stroke="#3A6960"/>
<path d="M35 200H845 M197 53V159 M197 241V347" stroke="#4D776B"/>
<path d="M45 55L74 71V55L45 71Z" fill="#FFDA91"/>
<circle cx="59.5" cy="63" r="4.5" fill="#FFDA91" stroke="#14283B" stroke-width="1.5"/>
<rect x="42" y="242" width="35" height="18" rx="8" fill="#79F1CE"/>
<path d="M48 251H56M52 247V255" stroke="#14283B" stroke-width="2.5"/>
<circle cx="65" cy="253" r="2" fill="#14283B"/><circle cx="70" cy="249" r="2" fill="#14283B"/>
""" + _pip(35, 200, "♦", .16, GOLD) + _pip(845, 200, "♦", .16, GOLD)


def render_table(dealer: tuple[str, ...], player: tuple[str, ...], hidden: bool,
                 dealer_total: int, player_total: int) -> bytes:
    parts = [_FELT]
    for name, cards, total, cy, accent in (
        ("DEALER", dealer + ((None,) if hidden else ()), dealer_total, 106, GOLD),
        ("PLAYER", player, player_total, 294, MINT),
    ):
        if type(total) is not int or not 0 <= total <= 99 or len(cards) > 12:
            raise ValueError("Invalid blackjack snapshot")
        parts.append(_label(131, cy-43, name, 14, accent))
        score = str(total) + ("+" if hidden and name == "DEALER" else "")
        parts.append(_label(106, cy+14, score, 48, CREAM if total <= 21 else "#FF8F93"))
        gap = min(123, 496 // max(1, len(cards)-1))
        start = 524 - (106 + gap*(len(cards)-1))//2
        for i, card in enumerate(cards):
            parts.append(f'<g transform="translate({start+i*gap} {cy-70})">{_face(card)}</g>')
    return _table_png(_svg(WIDTH, HEIGHT, "".join(parts)))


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
    rolls = tuple(rolls)
    if len(rolls) not in (2, 3) or any(type(n) is not int or not 1 <= n <= 6 for n in rolls):
        raise ValueError("Expected two or three six-sided dice")
    # Validate before keying the cache: True and 1 have the same hash.
    return _dice_png(rolls)


@lru_cache(maxsize=48)
def _dice_png(rolls):
    parts = ['<g shape-rendering="crispEdges"><rect width="720" height="220" fill="#103538"/>',
             '<rect x="5" y="5" width="710" height="210" rx="20" fill="none" stroke="#518078" stroke-width="2"/>']
    centres = (192, 528) if len(rolls) == 2 else (145, 360, 575)
    if len(rolls) == 2:
        parts.append(_label(360, 108, "VS", 19, "#A9C7BD"))
    for x, value in zip(centres, rolls):
        winner = len(rolls) == 2 and value > min(rolls)
        fill = GOLD if winner else CREAM
        parts.append(f'<rect x="{x-56}" y="26" width="112" height="112" rx="18" fill="{fill}"/>')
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
            parts.append(f'<circle cx="{x+dx}" cy="{82+dy}" r="8" fill="{INK}"/>')
        parts.append(_label(x, 174, str(value), 28, fill))
    parts.append("</g>")
    return resvg_py.svg_to_bytes(svg_string=_svg(720, 220, "".join(parts)), skip_system_fonts=True)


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
        try:
            png = await asyncio.shield(job)
        finally:
            # A fast draw can finish before shield yields. Return its slot now,
            # but keep a cancelled caller's slot until its worker really finishes.
            if job.done():
                _release_slot(job)
            else:
                job.add_done_callback(_release_slot)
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
