"""Playlists and guide for event channel packing (scheduler: app/event_slots.py).

In the code each packed channel is a "slot": one position in the schedule.

A feed with event slots on gets its events as slots: one channel per slot
named after their league or sport ("NHL") instead of one per event, and
numbered in a block per group so they sit together in the guide. As with the
rest of a feed, events a normal client can play and bridge-only (DRM) events
are kept apart: each set has its own slots and playlists, the standard one at
/feeds/<slug>/packed/m3u and the DRM one once per bridge at
/feeds/<slug>/packed/<bridge>/m3u. Both share their group's block of numbers,
and one guide, /feeds/<slug>/packed/epg.xml, covers both
(app/routes/event_slots.py).

Placements are saved (EventSlotAssignment) so an event keeps its slot between
requests, and a slot keeps showing for the feed's retire days after its last
event so the lineup doesn't change with every quiet afternoon. Built on
request, not as an artifact: a slot lineup is a few dozen channels.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlencode
from xml.etree.ElementTree import Element, SubElement, tostring

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from .. import event_slots as slots
from ..extensions import db
from ..models import (AppSettings, Channel, EventSlotAssignment, EventSlotGroup, EventSlotNumber,
                      EventSlotSeenGroup, Program)
from ..url import proxy_logo_url
from .m3u import _build_channel_query, _esc, _sanitize, feed_to_query_filters
from .xmltv import _append_category, _dt, _esc_attr, _event_filler, _local_short

log = logging.getLogger(__name__)

# How far back an event's programmes are read: an event on the air started
# before now, and a long one (a golf round) started many hours before.
_PROGRAM_LOOKBACK = timedelta(days=1)


@dataclass
class Slot:
    lane: str                     # 'standard' | 'drm'
    group: str
    number: int
    key: str
    name: str
    logo: str | None = None       # a league's logo; None draws one (app/slot_logos.py)
    sport: str | None = None
    chno: int | None = None
    # (event channel id, start, end), by start; naive UTC
    windows: list[tuple[int, datetime, datetime]] = field(default_factory=list)


@dataclass
class Lineup:
    settings: dict
    slots: list[Slot]
    events: dict[int, Channel]


def _group_of(ch: Channel, group_by: str) -> str:
    if group_by == 'source':
        return ch.source.display_name if ch.source else slots.FALLBACK_GROUP
    if group_by == 'sport':
        return ch.sport or slots.FALLBACK_GROUP
    return slots.league_group(ch.league, ch.sport)


def _event_channels(feed) -> tuple[list[Channel], set[int]]:
    """The feed's event channels, and which of them are bridge-only (DRM), split
    the way the feed's standard and bridge playlists split them."""
    filters = feed_to_query_filters(feed.filters or {})
    filters['event'] = '1'
    standard = _build_channel_query(filters).all()
    drm = _build_channel_query(filters, activity='drm_bridge').all()
    return standard + drm, {ch.id for ch in drm}


def _event_times(channel_ids: list[int], now: datetime) -> dict[int, tuple[datetime, datetime]]:
    if not channel_ids:
        return {}
    rows = (db.session.query(Program.channel_id, func.min(Program.start_time), func.max(Program.end_time))
            .filter(Program.channel_id.in_(channel_ids), Program.end_time > now - _PROGRAM_LOOKBACK)
            .group_by(Program.channel_id).all())
    return {cid: (slots.naive_utc(s), slots.naive_utc(e)) for cid, s, e in rows if s and e}


def _first_titles(channel_ids: list[int], times: dict) -> dict[int, str]:
    """Each event's first programme title, to spot broadcasts of one game."""
    if not channel_ids:
        return {}
    rows = (db.session.query(Program.channel_id, Program.start_time, Program.title)
            .filter(Program.channel_id.in_(channel_ids)).all())
    return {cid: (title or '').strip().casefold() for cid, start, title in rows
            if cid in times and slots.naive_utc(start) == times[cid][0]}


def _small_leagues(channels: dict, times: dict, settings: dict, rows: list) -> set[str]:
    """Leagues with fewer events than the feed's small-league setting: their
    events share their sport's channels. A league that already has channels
    of its own (placements still listed) keeps them, so a quiet day doesn't
    move it back and forth."""
    if settings['group_by'] != 'league' or not settings['small_league_events']:
        return set()
    counts: dict[str, int] = {}
    for cid in times:
        lg = slots.league_group(channels[cid].league, channels[cid].sport)
        counts[lg] = counts.get(lg, 0) + 1
    has_own = {r.group_key for r in rows}
    return {lg for lg, n in counts.items() if n < settings['small_league_events'] and lg not in has_own}


def _save(feed_id: int, placed: dict[int, slots.Placement], lanes: dict[int, str], times: dict,
          rows: dict, now: datetime, settings: dict) -> None:
    buffer = timedelta(minutes=settings['buffer_minutes'])
    retire_before = now - timedelta(days=settings['retire_days'])
    for cid, p in placed.items():
        start, end = times[cid]
        row = rows.get(cid)
        lane = lanes[cid]
        if row is None:
            db.session.add(EventSlotAssignment(feed_id=feed_id, channel_id=cid, lane=lane, group_key=p.group,
                                               slot=p.slot, start_time=start, end_time=end))
        else:
            row.lane, row.group_key, row.slot = lane, p.group, p.slot
            row.start_time, row.end_time = start, end
    for cid, row in rows.items():
        if cid in placed:
            continue
        # Gone before it ended: cancelled or filtered out, so it frees its slot.
        # Gone after: kept until the retire window passes so its slot stays listed.
        if row.end_time + buffer > now or row.end_time < retire_before:
            db.session.delete(row)
    db.session.commit()


def build_lineup(feed, now: datetime | None = None) -> Lineup:
    """Place the feed's events in slots, save the placements, return the slots."""
    settings = slots.settings_from_filters(feed.filters)
    now = slots.naive_utc(now) if now else datetime.utcnow()
    event_list, drm_ids = _event_channels(feed)
    channels = {ch.id: ch for ch in event_list}
    lanes = {cid: 'drm' if cid in drm_ids else 'standard' for cid in channels}
    times = _event_times(list(channels), now)
    titles = _first_titles(list(times), times)
    small = _small_leagues(channels, times, settings,
                           EventSlotAssignment.query.filter_by(feed_id=feed.id).all())

    def group(ch):
        g = _group_of(ch, settings['group_by'])
        return (ch.sport or slots.FALLBACK_GROUP) if g in small else g

    events = [slots.SlotEvent(cid, group(channels[cid]), *times[cid],
                              f'{titles[cid]}|{times[cid][0].isoformat()}' if titles.get(cid) else '')
              for cid in channels if cid in times]

    for attempt in range(2):
        rows = {r.channel_id: r for r in EventSlotAssignment.query.filter_by(feed_id=feed.id)}
        placed: dict[int, slots.Placement] = {}
        for lane in slots.LANES:
            # An event that moved lane (its DRM status changed) starts over in its new one.
            previous = {cid: slots.Placement(r.group_key, r.slot) for cid, r in rows.items() if r.lane == lane}
            placed.update(slots.schedule([ev for ev in events if lanes[ev.id] == lane], previous,
                                         now=now, buffer_minutes=settings['buffer_minutes']))
        try:
            _save(feed.id, placed, lanes, times, rows, now, settings)
            break
        except IntegrityError:
            # Another request (the playlist and the guide are often fetched
            # together) saved first; place again on top of what it saved.
            db.session.rollback()
            if attempt:
                raise

    rows = EventSlotAssignment.query.filter_by(feed_id=feed.id).all()
    # League groups get their league's logo (app/event_slots.LEAGUES).
    sport_of = {placed[cid].group: channels[cid].sport for cid in placed}
    lineup = []
    for lane in slots.LANES:
        lane_placed = {cid: p for cid, p in placed.items() if lanes[cid] == lane}
        retained: dict[str, int] = {}
        for r in rows:
            if r.lane == lane and r.channel_id not in placed:
                retained[r.group_key] = max(retained.get(r.group_key, 0), r.slot)
        counts = slots.slot_counts(lane_placed.values(), retained)
        by_slot: dict[tuple[str, int], list] = {}
        for cid, p in lane_placed.items():
            by_slot.setdefault((p.group, p.slot), []).append((cid, *times[cid]))
        for g in sorted(counts, key=lambda g: (g == slots.FALLBACK_GROUP, g.casefold())):
            logo = slots.group_logo(g, sport_of.get(g)) if settings['group_by'] == 'league' else None
            sport = g if settings['group_by'] == 'sport' else sport_of.get(g)
            for n in range(1, counts[g] + 1):
                lineup.append(Slot(lane, g, n, slots.slot_key(g, n, lane), slots.slot_name(g, n, lane),
                                   logo, sport, windows=sorted(by_slot.get((g, n), []), key=lambda w: w[1])))
    remember_groups(settings['group_by'], {s.group for s in lineup}, now)
    _number(feed, lineup, settings)
    lineup.sort(key=lambda s: (s.chno, s.key))
    return Lineup(settings, lineup, channels)


def _number(feed, lineup: list[Slot], settings: dict) -> None:
    """Give each slot its channel number (app/event_slots.assign_numbers), and
    save the group blocks and numbers so they hold from one request to the next."""
    key = slots.group_order_key(settings)
    # New slots are numbered in the feed's group order, standard before DRM.
    needed = [(s.key, s.group) for s in sorted(lineup, key=lambda s: (key(s.group), s.lane != 'standard', s.number))]
    for attempt in range(2):
        group_rows = EventSlotGroup.query.filter_by(feed_id=feed.id).all()
        number_rows = {r.slot_key: r for r in EventSlotNumber.query.filter_by(feed_id=feed.id)}
        existing_blocks: dict[str, list[int]] = {}
        for r in group_rows:
            existing_blocks.setdefault(r.group_key, []).append(r.position)
        # Groups seen before get their block too, so one between seasons keeps
        # its sorted place when the numbers are laid out afresh.
        seen = {r.group_key for r in EventSlotSeenGroup.query.filter_by(group_by=settings['group_by'])}
        blocks = slots.assign_blocks({s.group for s in lineup} | seen, existing_blocks, key)
        numbers, blocks = slots.assign_numbers(needed, {k: r.chno for k, r in number_rows.items()}, blocks,
                                               start=settings['chnum_start'], block_size=settings['block_size'])
        try:
            had = {(r.group_key, r.position) for r in group_rows}
            for g, positions in blocks.items():
                for p in positions:
                    if (g, p) not in had:
                        db.session.add(EventSlotGroup(feed_id=feed.id, group_key=g, position=p))
            # A group keeps its blocks when its slots retire, so it returns to
            # the same numbers next season; a retired slot frees its number.
            for k, r in number_rows.items():
                if k not in numbers:
                    db.session.delete(r)
            group_of = {s.key: s.group for s in lineup}
            for k, n in numbers.items():
                group = group_of[k]
                if k in number_rows:
                    number_rows[k].chno, number_rows[k].group_key = n, group
                else:
                    db.session.add(EventSlotNumber(feed_id=feed.id, slot_key=k, group_key=group, chno=n))
            db.session.commit()
            break
        except IntegrityError:
            db.session.rollback()
            if attempt:
                raise
    for s in lineup:
        s.chno = numbers[s.key]


def remember_groups(group_by: str, groups, now: datetime) -> None:
    """Note groups as seen (EventSlotSeenGroup); kept until removed by hand."""
    groups = {g for g in groups if g and g != slots.FALLBACK_GROUP}
    if not groups:
        return
    rows = {r.group_key: r for r in EventSlotSeenGroup.query.filter(
        EventSlotSeenGroup.group_by == group_by, EventSlotSeenGroup.group_key.in_(groups))}
    for g in groups:
        if g in rows:
            rows[g].last_seen = now
        else:
            db.session.add(EventSlotSeenGroup(group_by=group_by, group_key=g, last_seen=now))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()   # another request noted the same group first


def clear_numbering(feed_id: int) -> None:
    """Forget a feed's number layout, so the next build lays its groups out
    afresh (its order, grouping, start or block size changed)."""
    EventSlotGroup.query.filter_by(feed_id=feed_id).delete()
    EventSlotNumber.query.filter_by(feed_id=feed_id).delete()


def slot_logo_url(slot: Slot, base_url: str, image_proxy: bool) -> str:
    """The league's logo through the image proxy, else a drawn badge."""
    if slot.logo:
        return proxy_logo_url(slot.logo, base_url, image_proxy_enabled=image_proxy) or slot.logo
    query = urlencode({k: v for k, v in (('name', slot.group), ('sport', slot.sport)) if v})
    return f'{base_url}/images/packed-logo.png?{query}'


# Bridges a DRM slot playlist can be tuned through: path and ?via= name -> label.
BRIDGES = {
    'ah4c': 'ah4c',
    'fc-player': 'Single-port',
    'capture': 'Built-in',
    'prismcast': 'PrismCast',
}


def slot_play_url(feed, slot: Slot, base_url: str, bridge: str | None = None) -> str:
    url = f'{base_url}/play/packed/{feed.slug}/{slot.key}.m3u8'
    return f'{url}?via={bridge}' if bridge else url


def _tvg_id(feed, slot: Slot) -> str:
    return f'fc-packed.{feed.slug}.{slot.key}'


def generate_slots_m3u(feed, base_url: str, now: datetime | None = None, bridge: str | None = None) -> str:
    """The standard slots, or with bridge set the DRM slots tuned through it."""
    base_url = (base_url or '').rstrip('/')
    lineup = build_lineup(feed, now)
    _s = AppSettings.get()
    image_proxy = _s.image_proxy_enabled if _s.image_proxy_enabled is not None else True
    lane = 'drm' if bridge else 'standard'
    lines = ['#EXTM3U']
    for slot in (s for s in lineup.slots if s.lane == lane):
        tvg_id = _tvg_id(feed, slot)
        attrs = [
            f'channel-id="{tvg_id}"',
            f'tvg-id="{tvg_id}"',
            f'tvg-name="{_esc(slot.name)}"',
            f'tvg-chno="{slot.chno}"',
            f'group-title="{_esc(slot.group)}"',
            'tvc-guide-categories="Sports"',
        ]
        attrs.append(f'tvg-logo="{_esc(slot_logo_url(slot, base_url, image_proxy))}"')
        lines.append(f'#EXTINF:-1 {" ".join(attrs)},{_sanitize(slot.name)}')
        lines.append(slot_play_url(feed, slot, base_url, bridge))
    return '\n'.join(lines) + '\n'


def _programme(tvg_id: str, prog: Program, ch: Channel, settings: AppSettings) -> str:
    lang = (ch.language or '').strip() or 'en'
    el = Element('programme', attrib={'start': _dt(prog.start_time), 'stop': _dt(prog.end_time),
                                      'channel': tvg_id})
    SubElement(el, 'title', lang=lang).text = _sanitize(prog.title)
    if prog.episode_title:
        SubElement(el, 'sub-title', lang=lang).text = _sanitize(prog.episode_title)
    if prog.description:
        SubElement(el, 'desc', lang=lang).text = _sanitize(prog.description)
    seen: set[str] = set()
    for cat in f'{prog.category or ""};{ch.category or ""};Sports'.split(';'):
        if cat.strip():
            _append_category(el, cat.strip(), seen, lang=lang)
    if ch.source:
        _append_category(el, ch.source.display_name, seen, lang=lang)
    if prog.poster_url and (settings.epg_program_posters is None or settings.epg_program_posters):
        SubElement(el, 'icon', src=prog.poster_url)
    if prog.is_live:
        SubElement(el, 'live')
    return tostring(el, encoding='unicode') + '\n'


def generate_slots_xmltv(feed, base_url: str, now: datetime | None = None):
    """Generator of XMLTV text: each slot's events, and blocks between them
    saying what's next so the row is never blank."""
    base_url = (base_url or '').rstrip('/')
    lineup = build_lineup(feed, now)
    settings = AppSettings.get()
    now = slots.naive_utc(now) if now else datetime.utcnow()
    epg_start = (now - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    epg_end = now + timedelta(days=5)
    buffer = timedelta(minutes=lineup.settings['buffer_minutes'])

    yield '<?xml version="1.0" encoding="UTF-8"?>\n'
    yield f'<tv generator-info-name="FastChannels" generator-info-url="{_esc_attr(base_url)}">\n'
    for slot in lineup.slots:
        el = Element('channel', id=_tvg_id(feed, slot))
        SubElement(el, 'display-name').text = slot.name
        SubElement(el, 'display-name').text = str(slot.chno)
        image_proxy = settings.image_proxy_enabled if settings.image_proxy_enabled is not None else True
        SubElement(el, 'icon', src=slot_logo_url(slot, base_url, image_proxy))
        yield tostring(el, encoding='unicode') + '\n'

    for slot in lineup.slots:
        tvg_id = _tvg_id(feed, slot)
        t = epg_start
        for i, (cid, start, end) in enumerate(slot.windows):
            ch = lineup.events[cid]
            programs = (Program.query.filter(Program.channel_id == cid, Program.end_time > epg_start,
                                             Program.start_time < epg_end)
                        .order_by(Program.start_time).all())
            if not programs:
                continue
            first = programs[0]
            if t < first.start_time:
                yield from _event_filler(tvg_id, 'en', t, first.start_time, f'Next: {first.title}',
                                         f'{first.title} starts {_local_short(first.start_time)}.')
            for prog in programs:
                if prog.start_time >= t:
                    yield _programme(tvg_id, prog, ch, settings)
                    t = prog.end_time
            # The slot is held for the buffer after the scheduled end, in case
            # the game runs long; say so instead of announcing the next one.
            nxt = slot.windows[i + 1][1] if i + 1 < len(slot.windows) else None
            hold = min(t + buffer, nxt or epg_end, epg_end)
            if t < hold:
                yield from _event_filler(tvg_id, 'en', t, hold, f'{programs[-1].title} (if it runs long)',
                                         f'Scheduled to end {_local_short(programs[-1].end_time)}; '
                                         f'this channel stays on it in case it runs long.')
                t = hold
        if t < epg_end:
            yield from _event_filler(tvg_id, 'en', t, epg_end, 'No event scheduled',
                                     f'{slot.name} shows the next {slot.group} event when one is scheduled.')
    yield '</tv>\n'
