"""Event channel packing: a few channels per league that events are scheduled into.

In the code each packed channel is a "slot", one position in the schedule;
users see them as packed event channels.

Event sources make one channel per event, so a busy weekend adds dozens of
channels that are empty outside their few hours. A feed with event slots on
offers a second playlist and guide instead: "Hockey 1", "Hockey 2",
"Football 1"... with each event placed in the first slot of its group that is
free from its start until its end plus a buffer for overtime. A new slot is
added only when every slot of the group is busy.

This module is the scheduler alone: no database, no Flask. schedule() takes
the events and the slots they were given before, and returns where each event
goes. Placements stick: an event keeps its slot from one run to the next so a
recording the DVR has already scheduled on "Hockey 2" still catches the game it
was meant for. Only an event whose times changed so that it now collides in its
slot moves, and an event already on the air never does.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

GROUP_BY_OPTIONS = ('league', 'sport', 'source')
DEFAULT_BUFFER_MINUTES = 90
DEFAULT_RETIRE_DAYS = 3
# Grouping by league: a league with fewer events than this shares its sport's
# channels (0: every league gets its own).
DEFAULT_SMALL_LEAGUE_EVENTS = 3
FALLBACK_GROUP = 'Events'

# Leagues by whatever name a source gives them, merged into one group with a
# logo: (group name, case-insensitive pattern for the source's whole league
# name, logo URL or None). Names are from ESPN and Amazon's event feeds. A league not listed, or listed without a logo, gets a
# drawn one (app/slot_logos.py); a league not listed keeps its source's name.
_ESPN = 'https://a.espncdn.com/i/teamlogos/leagues/500/{}.png'
_ESPN_SOCCER = 'https://a.espncdn.com/i/leaguelogos/soccer/500/{}.png'
_NCAA_BADGE = 'https://www.ncaa.com/modules/custom/casablanca_core/img/sportbanners/{}.png'  # as app/scrapers/ncaa.py
_NFL_SHIELD = 'https://static.www.nfl.com/image/upload/v1554321393/league/nvfr7ogywskqrfaiu38m.svg'  # as app/scrapers/nfl.py
LEAGUES = (
    ('NCAAF', r"ncaaf|ncaa football|college football|ncaa (?:fbs|fcs) football", _NCAA_BADGE.format('football')),
    ('NCAAM', r"ncaam|ncaa men'?s basketball|men'?s college basketball", _NCAA_BADGE.format('basketball')),
    ('NCAAW', r"ncaaw|ncaa women'?s basketball|women'?s college basketball", _NCAA_BADGE.format('basketball')),
    ('NFL', r'nfl|national football league', _NFL_SHIELD),
    ('WNBA', r'wnba', _ESPN.format('wnba')),
    ('NBA', r'nba|national basketball association', _ESPN.format('nba')),
    ('NHL', r'nhl|national hockey league', _ESPN.format('nhl')),
    ('MLB', r'mlb|major league baseball', _ESPN.format('mlb')),
    ('MLS', r'mls|major league soccer', _ESPN_SOCCER.format(19)),
    ('Premier League', r'(?:english )?premier league|epl', _ESPN_SOCCER.format(23)),
    ('Champions League', r'(?:uefa )?champions league', _ESPN_SOCCER.format(2)),
    ('La Liga', r'la ?liga|spanish la ?liga', _ESPN_SOCCER.format(15)),
    ('Serie A', r'(?:italian )?serie a', _ESPN_SOCCER.format(12)),
    ('Bundesliga', r'(?:german )?bundesliga', _ESPN_SOCCER.format(10)),
    ('Ligue 1', r'(?:french )?ligue 1', _ESPN_SOCCER.format(9)),
    ('Liga MX', r'liga mx', _ESPN_SOCCER.format(22)),
    ('NWSL', r"nwsl|national women'?s soccer league", None),
    ('UFL', r'ufl|united football league', None),
    ('LPGA', r'lpga(?: tour)?', None),
    ('PGA Tour', r'pga tour', None),
    ('LIV Golf', r'liv golf(?: league)?', None),
    ('UFC', r'ufc|ultimate fighting championship', None),
    ('PFL', r'pfl|professional fighters league', None),
    ('WWE', r'wwe', None),
    ('AEW', r'aew|all elite wrestling', None),
    ('NASCAR', r'nascar(?: cup series)?', None),
    ('F1', r'f1|formula (?:1|one)', None),
    ('IndyCar', r'indycar(?: series)?', None),
    ('ATP', r'atp(?: tour)?', None),
    ('WTA', r'wta(?: tour)?', None),
    ('PDC', r'pdc|professional darts corporation', None),
    ('PLL', r'pll|premier lacrosse league', None),
    ('PWHL', r"pwhl(?: - professional women'?s hockey league)?|professional women'?s hockey league", None),
    ('AHL', r'ahl|american hockey league', None),
    ('ECHL', r'echl(?: hockey)?', None),
    ('NCAA Hockey', r"ncaah|ncaa (?:men'?s )?hockey", _NCAA_BADGE.format('icehockey')),
    ("NCAA Women's Hockey", r"cwhoc|ncaa women'?s (?:ice )?hockey", _NCAA_BADGE.format('icehockey')),
    ("NCAA Women's Gymnastics", r"cwgym|ncaa women'?s gymnastics", _NCAA_BADGE.format('gymnastics')),
    ("NCAA Men's Soccer", r"ncaam soccer|ncaa men'?s soccer", _NCAA_BADGE.format('soccer')),
    ("NCAA Women's Soccer", r"ncaaw soccer|ncaa women'?s soccer", _NCAA_BADGE.format('soccer')),
)
_LEAGUE_RES = tuple((name, re.compile(pat, re.I), logo) for name, pat, logo in LEAGUES)
_SPACES = re.compile(r'\s+')
_LEAGUE_LOGOS = {name: logo for name, _, logo in LEAGUES}
# Other NCAA leagues ("NCAA Women's Soccer") keep their name and get NCAA's
# badge for the sport, the badges app/scrapers/ncaa.py uses.
_NCAA_SPORT_BADGES = {
    'Baseball': 'baseball', 'Softball': 'softball', 'Soccer': 'soccer', 'Volleyball': 'volleyball',
    'Hockey': 'icehockey', 'Field Hockey': 'fieldhockey', 'Wrestling': 'wrestling',
    'Gymnastics': 'gymnastics', 'Swimming': 'swimming', 'Track and Field': 'trackfield-outdoor',
    'Basketball': 'basketball', 'Football': 'football',
}


def league_group(league: str | None, sport: str | None) -> str:
    """The slot group for an event's league: its name in LEAGUES when it is
    one of them, else the source's own league name, else the sport."""
    raw = _SPACES.sub(' ', (league or '').replace('\u2019', "'")).strip()
    for name, rx, _ in _LEAGUE_RES:
        # the whole name: "NBA G-League" isn't the NBA, nor "NCAAM Soccer" men's basketball
        if raw and rx.fullmatch(raw):
            return name
    return raw or sport or FALLBACK_GROUP


def group_logo(group: str, sport: str | None = None) -> str | None:
    """A league group's logo, or None."""
    if group in _LEAGUE_LOGOS:
        return _LEAGUE_LOGOS[group]
    if group.upper().startswith('NCAA'):
        return _NCAA_BADGE.format(_NCAA_SPORT_BADGES.get(sport or '', 'ncaa'))
    return None


@dataclass(frozen=True)
class SlotEvent:
    """One event to place. start/end are naive UTC (how SQLite stores them)."""
    id: int
    group: str
    start: datetime
    end: datetime
    # Events with the same twin key (one game's broadcasts: same title, same
    # start) go on neighbouring channels when they can. Empty: none.
    twin: str = ''


@dataclass(frozen=True)
class Placement:
    group: str
    slot: int


def naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def group_slug(group: str) -> str:
    """'Pro Wrestling' -> 'pro-wrestling'; stable, URL-safe slot keys."""
    return re.sub(r'[^a-z0-9]+', '-', (group or FALLBACK_GROUP).lower()).strip('-') or 'events'


# Events a normal client can play and ones that need a DRM bridge are tuned
# differently, so each gets its own slots and playlists (as with the rest of a
# feed). Both are named after their group and share its channel numbers; only
# the key that their play URL and guide id use tells them apart.
LANES = ('standard', 'drm')


def slot_key(group: str, slot: int, lane: str = 'standard') -> str:
    key = f'{group_slug(group)}-{slot}'
    return f'drm-{key}' if lane == 'drm' else key


def slot_name(group: str, slot: int = 0, lane: str = 'standard') -> str:
    """Every slot of a group has the group's name; its channel number tells
    slots apart, so a name never changes with the slots around it."""
    return group


def settings_from_filters(filters: dict | None) -> dict:
    """A feed's event-slot settings with defaults filled in and values clamped."""
    raw = (filters or {}).get('event_slots') or {}
    if not isinstance(raw, dict):
        raw = {}
    group_by = raw.get('group_by') if raw.get('group_by') in GROUP_BY_OPTIONS else 'league'

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(raw.get(key, default))))
        except (TypeError, ValueError):
            return default

    custom = raw.get('custom_order') or []
    if isinstance(custom, str):
        custom = custom.splitlines()
    custom = [str(g).strip()[:128] for g in custom if str(g).strip()][:200] if isinstance(custom, list) else []
    return {
        'enabled': bool(raw.get('enabled')),
        'group_by': group_by,
        'buffer_minutes': _int('buffer_minutes', DEFAULT_BUFFER_MINUTES, 0, 24 * 60),
        'retire_days': _int('retire_days', DEFAULT_RETIRE_DAYS, 0, 60),
        'small_league_events': _int('small_league_events', DEFAULT_SMALL_LEAGUE_EVENTS, 0, 1000),
        'chnum_start': _int('chnum_start', DEFAULT_CHNUM_START, 1, 999_000),
        'block_size': _int('block_size', DEFAULT_BLOCK_SIZE, 5, 1000),
        'order': raw.get('order') if raw.get('order') in ORDER_OPTIONS else 'alphabetical',
        'custom_order': custom,
    }


# Settings that lay out the channel numbers: changing any renumbers the slots.
NUMBERING_KEYS = ('group_by', 'chnum_start', 'block_size', 'order', 'custom_order')


def _busy(ev: SlotEvent, buffer: timedelta) -> tuple[datetime, datetime]:
    return ev.start, max(ev.end, ev.start) + buffer


def _fits(busy: list[tuple[datetime, datetime]], window: tuple[datetime, datetime]) -> bool:
    s, e = window
    return all(e <= bs or s >= be for bs, be in busy)


def schedule(events: list[SlotEvent], previous: dict[int, Placement], *,
             now: datetime, buffer_minutes: int = DEFAULT_BUFFER_MINUTES) -> dict[int, Placement]:
    """Place every event in a slot of its group.

    previous maps event id -> the placement it had last run. Events keep it
    when it is still in the same group and doesn't collide with an event kept
    before it; events on the air are kept first, then the rest by start time.
    Everything else goes to the lowest-numbered slot that is free from its start
    to its end plus the buffer, or a new slot after the last.
    """
    now = naive_utc(now)
    buffer = timedelta(minutes=max(0, buffer_minutes))
    order = lambda ev: (ev.start, ev.end, ev.id)
    busy: dict[str, dict[int, list]] = {}
    result: dict[int, Placement] = {}

    def take(ev: SlotEvent, slot: int):
        busy.setdefault(ev.group, {}).setdefault(slot, []).append(_busy(ev, buffer))
        result[ev.id] = Placement(ev.group, slot)

    kept = [ev for ev in events
            if (p := previous.get(ev.id)) and p.group == ev.group and p.slot >= 1]
    on_air = lambda ev: ev.start <= now < _busy(ev, buffer)[1]
    kept.sort(key=lambda ev: (not on_air(ev), order(ev)))
    for ev in kept:
        slot = previous[ev.id].slot
        if on_air(ev) or _fits(busy.get(ev.group, {}).get(slot, []), _busy(ev, buffer)):
            take(ev, slot)

    def free(ev, slot):
        return _fits(busy.get(ev.group, {}).get(slot, []), _busy(ev, buffer))

    placed_twins: dict[tuple[str, str], list[int]] = {}
    for ev in events:
        if ev.twin and ev.id in result:
            placed_twins.setdefault((ev.group, ev.twin), []).append(result[ev.id].slot)
    waiting = sorted((ev for ev in events if ev.id not in result), key=order)
    for ev in waiting:
        if ev.id in result:
            continue
        twins = [t for t in waiting if ev.twin and t.twin == ev.twin and t.group == ev.group and t.id not in result]
        near = placed_twins.get((ev.group, ev.twin), [])
        slot = None
        if near:
            # next to a broadcast of the same game already placed: just after it, else just before
            for cand in [max(near) + k for k in (1, 2, 3)] + [min(near) - k for k in (1, 2, 3)]:
                if cand >= 1 and free(ev, cand):
                    slot = cand
                    break
        if slot is not None:
            take(ev, slot)
            placed_twins[(ev.group, ev.twin)].append(slot)
            continue
        # the lowest slot where this event and its waiting twins fit side by
        # side; they all go in now, before another game can split them
        group = twins or [ev]
        slot = 1
        while not all(free(t, slot + i) for i, t in enumerate(group)):
            slot += 1
        for i, t in enumerate(group):
            take(t, slot + i)
            if t.twin:
                placed_twins.setdefault((t.group, t.twin), []).append(slot + i)
    return result


def slot_counts(placements, retained: dict[str, int] | None = None) -> dict[str, int]:
    """Slots each group shows: its highest slot in use, or a higher one still
    within its retire window (retained), so the lineup doesn't shrink the moment
    a busy day ends."""
    counts = dict(retained or {})
    for p in placements:
        counts[p.group] = max(counts.get(p.group, 0), p.slot)
    return {g: n for g, n in counts.items() if n > 0}


def occupant(windows: list[tuple[int, datetime, datetime]], now: datetime, *,
             buffer_minutes: int = DEFAULT_BUFFER_MINUTES):
    """Which event a slot plays now: the one on the air (start to end plus
    buffer), else the next one to start. windows are (event id, start, end)."""
    now = naive_utc(now)
    buffer = timedelta(minutes=max(0, buffer_minutes))
    live = [w for w in windows if w[1] <= now < max(w[2], w[1]) + buffer]
    if live:
        return min(live, key=lambda w: w[1])[0]
    upcoming = [w for w in windows if w[1] > now]
    return min(upcoming, key=lambda w: w[1])[0] if upcoming else None


# ── Channel numbers ──────────────────────────────────────────────────────────
# Every slot of a group is named after it ("NHL"), so its channel number is
# what tells slots apart and keeps them together in the guide. Each group has
# a block of block_size numbers from the feed's start; its slots, standard and
# DRM alike, take the lowest free number in it and keep that number. Blocks are
# laid out in the feed's order with an empty block between groups, so a group
# that turns up later goes in its sorted place and nobody else moves; when
# there is no room there, it goes at the end. A group that outgrows its block
# takes the next free block, right after its own when it can.
DEFAULT_CHNUM_START = 5000
DEFAULT_BLOCK_SIZE = 100
ORDER_OPTIONS = ('alphabetical', 'custom')


def group_order_key(settings: dict):
    """Sort key for groups: the feed's custom list first, in its order, then
    the rest alphabetically; the catch-all group last."""
    custom = [g.casefold() for g in settings.get('custom_order') or []] if settings.get('order') == 'custom' else []

    def key(group: str):
        name = (group or '').casefold()
        rank = custom.index(name) if name in custom else len(custom)
        return (group == FALLBACK_GROUP, rank, name)
    return key


def assign_blocks(groups, existing: dict[str, list[int]], sort_key) -> dict[str, list[int]]:
    """Block positions for every group in groups, keeping existing ones.

    existing maps group -> its block positions (0 = the first block). New
    groups go between their sorted neighbours when a position is free there,
    else after the last block, leaving a free block before them.
    """
    out = {g: sorted(ps) for g, ps in existing.items() if ps}
    taken = {p for ps in out.values() for p in ps}
    new = sorted((g for g in set(groups) if g not in out), key=sort_key)
    if not out:
        for i, g in enumerate(new):
            out[g] = [i * 2]
        return out
    for g in new:
        k = sort_key(g)
        # Its neighbours in sort order (not wherever earlier groups ended up).
        before = max((h for h in out if sort_key(h) < k), key=sort_key, default=None)
        after = min((h for h in out if sort_key(h) > k), key=sort_key, default=None)
        lo = max(out[before]) if before is not None else -1
        hi = min(out[after]) if after is not None else None
        if hi is None:
            pos = max(taken) + 2
        else:
            free = [p for p in range(lo + 1, hi) if p not in taken]
            # Leave room on both sides when there is some: the middle free one.
            pos = free[len(free) // 2] if free else max(taken) + 2
        out[g] = [pos]
        taken.add(pos)
    return out


def assign_numbers(slots_needed, existing: dict[str, int], blocks: dict[str, list[int]], *,
                   start: int, block_size: int):
    """Channel numbers for slots.

    slots_needed: (slot key, group) pairs, in the order new slots should be
    numbered. existing: slot key -> number it already has. Returns (numbers,
    blocks), blocks grown by any group that ran out of room. A slot keeps its
    number while it stays in a block of its group.
    """
    blocks = {g: sorted(ps) for g, ps in blocks.items()}
    taken = {p for ps in blocks.values() for p in ps}

    def block_of(n):
        return (n - start) // block_size if n >= start else None

    numbers: dict[str, int] = {}
    used: set[int] = set()
    for key, group in slots_needed:
        n = existing.get(key)
        if n is not None and block_of(n) in blocks.get(group, ()) and n not in used:
            numbers[key] = n
            used.add(n)
    for key, group in slots_needed:
        if key in numbers:
            continue
        own = blocks.setdefault(group, [])
        n = next((start + p * block_size + i for p in own for i in range(block_size)
                  if start + p * block_size + i not in used), None)
        if n is None:
            # Full: the next block after its own if free, else a new one at the end.
            nxt = (max(own) + 1) if own else 0
            pos = nxt if nxt not in taken else max(taken) + 2
            own.append(pos)
            taken.add(pos)
            n = start + pos * block_size
        numbers[key] = n
        used.add(n)
    return numbers, blocks
