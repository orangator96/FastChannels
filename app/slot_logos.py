"""Logos for event slot channels that have no league logo (app/event_slots.py).

A colored badge with the sport's icon and the group's name ("PGA Tour",
"Hockey"), drawn with Pillow at Channels DVR's 4:3 logo size. Each sport
always gets the same color and icon, so its slots look alike from one day to
the next; a sport without an icon gets a generic one. Icons:
app/static/event_slots/ (see its README for where they come from).
"""
from __future__ import annotations

import io
import os
import zlib
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

_ICON_DIR = os.path.join(os.path.dirname(__file__), 'static', 'event_slots')
_SIZE = (360, 270)          # the image proxy's logo canvas (app/routes/images.py)
_GENERIC_ICON = 'sports'   # a whistle

# app.sports names -> icon file
_SPORT_ICONS = {
    'Football': 'sports_football', 'Australian Football': 'sports_rugby', 'Rugby': 'sports_rugby',
    'Basketball': 'sports_basketball', 'Baseball': 'sports_baseball', 'Softball': 'sports_baseball',
    'Hockey': 'sports_hockey', 'Field Hockey': 'sports_hockey', 'Lacrosse': 'sports_hockey',
    'Soccer': 'sports_soccer', 'Tennis': 'sports_tennis', 'Padel': 'sports_tennis',
    'Pickleball': 'sports_tennis', 'Squash': 'sports_tennis', 'Golf': 'sports_golf',
    'MMA': 'sports_mma', 'Boxing': 'sports_mma', 'Pro Wrestling': 'sports_kabaddi',
    'Wrestling': 'sports_kabaddi', 'Motorsports': 'sports_motorsports', 'Cricket': 'sports_cricket',
    'Volleyball': 'sports_volleyball', 'Handball': 'sports_handball', 'Gymnastics': 'sports_gymnastics',
    'Track and Field': 'sprint', 'Cycling': 'directions_bike', 'Swimming': 'pool', 'Rowing': 'rowing',
    'Surfing': 'surfing', 'Skiing': 'downhill_skiing', 'Esports': 'sports_esports',
    'Darts': 'darts', 'Billiards': 'billiards', 'Bowling': 'bowling',
}

# Deep enough for white text; a sport not listed picks one by its name.
_SPORT_COLORS = {
    'Football': '#6d4c41', 'Basketball': '#e65100', 'Baseball': '#c62828', 'Softball': '#ad1457',
    'Hockey': '#1565c0', 'Soccer': '#2e7d32', 'Tennis': '#827717', 'Golf': '#33691e',
    'MMA': '#b71c1c', 'Boxing': '#b71c1c', 'Motorsports': '#ef6c00', 'Darts': '#6a1b9a',
    'Pro Wrestling': '#4527a0', 'Volleyball': '#00838f', 'Rugby': '#4e342e', 'Cricket': '#00695c',
}
_PALETTE = ('#1565c0', '#2e7d32', '#6a1b9a', '#c62828', '#00838f', '#ef6c00', '#4527a0', '#ad1457', '#37474f')


def sport_color(sport: str | None) -> str:
    if sport in _SPORT_COLORS:
        return _SPORT_COLORS[sport]
    return _PALETTE[zlib.crc32((sport or '').encode()) % len(_PALETTE)]


def _icon(sport: str | None) -> Image.Image:
    name = _SPORT_ICONS.get(sport or '', _GENERIC_ICON)
    path = os.path.join(_ICON_DIR, f'{name}.png')
    if not os.path.exists(path):
        path = os.path.join(_ICON_DIR, f'{_GENERIC_ICON}.png')
    return Image.open(path).convert('RGBA')


def _layout(draw: ImageDraw.ImageDraw, text: str, max_width: int):
    """The largest font the name fits at: on one line, else split in two."""
    words = text.split()
    splits = [(' '.join(words[:i]), ' '.join(words[i:])) for i in range(1, len(words))]
    for size in (64, 56, 48, 42, 36):
        font = ImageFont.load_default(size)
        if draw.textlength(text, font=font) <= max_width:
            return font, [text]
    for size in (40, 36, 32, 28, 24):
        font = ImageFont.load_default(size)
        fits = [s for s in splits if max(draw.textlength(p, font=font) for p in s) <= max_width]
        if fits:
            return font, list(min(fits, key=lambda s: abs(len(s[0]) - len(s[1]))))
    return ImageFont.load_default(24), [text]


@lru_cache(maxsize=256)
def render(name: str, sport: str | None) -> bytes:
    """PNG bytes of the badge for a slot group."""
    w, h = _SIZE
    img = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((8, 8, w - 8, h - 8), radius=36, fill=sport_color(sport))
    icon = _icon(sport).resize((120, 120), Image.LANCZOS)
    img.alpha_composite(icon, ((w - 120) // 2, 40))
    font, lines = _layout(draw, (name or '').strip()[:48], w - 48)
    step = font.size + 4
    top = 200 - step * (len(lines) - 1) / 2
    for i, line in enumerate(lines):
        draw.text((w // 2, top + i * step), line, font=font, fill='white',
                  anchor='mm', stroke_width=1, stroke_fill='white')
    out = io.BytesIO()
    img.save(out, format='PNG', optimize=True)
    return out.getvalue()
