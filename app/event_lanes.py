"""Event lanes: a few channels that event channels are scheduled into, instead
of one channel per event (the lanes idea from FruitDeepLinks).

Lanes are ordinary Channel rows in the event_lanes source
(app/scrapers/event_lanes.py), whose scrape places the current event channels
on lanes and writes the lanes' programmes. A lane plays whichever event is on
it at that moment: the play routes swap the lane for that event channel
(app/routes/play.py, lane_play_target) before anything else runs.

This module is the pure part: settings, lane ids and the scheduler. It does not
touch the database.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

SOURCE_NAME = 'event_lanes'
FEED_SLUG = 'event-lanes'
FEED_NAME = 'Event Lanes'

DEFAULT_CHNUM_START = 5000
DEFAULT_OVERTIME_MINUTES = 60
# A lane is also kept free this long before each event, and plays the event
# from then, so a recording that starts a few minutes early gets it.
LEAD_MINUTES = 15
MAX_OVERTIME_MINUTES = 6 * 60
# A lane with no event for this long is dropped.
RETIRE_DAYS = 3

# A lane carries events one bridge setup can play: standard events (kind '')
# or DRM events from one source (kind = that source's name), so the bridge
# playlists can apply their per-source rules to a lane as to its events.
_LANE_ID_RE = re.compile(r'^lane-(\d+)(?:-([a-z0-9_]+))?$')


def lane_id(number: int, kind: str = '') -> str:
    """Channel.source_channel_id of a lane: 'lane-3', or 'lane-3-espn' for a
    lane of ESPN's DRM events."""
    return f'lane-{number}-{kind}' if kind else f'lane-{number}'


def parse_lane_id(source_channel_id: str | None) -> tuple[int, str] | None:
    m = _LANE_ID_RE.match(source_channel_id or '')
    return (int(m.group(1)), m.group(2) or '') if m else None


def lane_name(number: int) -> str:
    return f'Event Lane {number}'


def first_lane_number(settings: dict) -> int:
    """Lane 1's channel number: the Event Lanes feed's start, set on the Feeds page like any feed's. Before the
    feed has one, the number the lanes setting used to hold, or the default."""
    from .models import Feed
    feed = Feed.query.filter_by(slug=FEED_SLUG).first()
    return int(feed.chnum_start) if feed is not None and feed.chnum_start else settings['chnum_start']


def settings_from_config(config: dict | None) -> dict:
    """The lanes' settings (kept in the event_lanes Source.config), with
    defaults filled in and values clamped."""
    config = config or {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(config.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        'chnum_start': _int('chnum_start', DEFAULT_CHNUM_START, 1, 999_000),
        'overtime_minutes': _int('overtime_minutes', DEFAULT_OVERTIME_MINUTES, 0, MAX_OVERTIME_MINUTES),
    }


def naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class LaneEvent:
    """One event channel to place. start/end are naive UTC (as SQLite stores
    them); kind is '' or its DRM source's name (see lane_id)."""
    id: int
    start: datetime
    end: datetime
    kind: str = ''
    # One game's broadcasts (same title, same start) share a twin key and go on
    # neighbouring lanes. Empty: none.
    twin: str = ''


def schedule(events: list[LaneEvent], previous: dict[int, int], lanes: dict[int, str], *,
             now: datetime, overtime_minutes: int = DEFAULT_OVERTIME_MINUTES,
             lead_minutes: int = LEAD_MINUTES) -> dict[int, int]:
    """Place every event on a lane; returns event id -> lane number.

    previous: event id -> its lane last run. lanes: the lanes there are now,
    number -> kind. An event keeps its lane when the lane is still its kind and
    the event doesn't collide with one kept before it (events on air first,
    then by start). Every other event goes on the lowest-numbered lane of its
    kind that is free from its lead-in to its end plus the overtime, or on a new
    lane, numbered with the lowest number no lane has. lanes is updated with
    the new lanes.
    """
    now = naive_utc(now)
    overtime = timedelta(minutes=max(0, overtime_minutes))
    lead = timedelta(minutes=max(0, lead_minutes))
    busy: dict[int, list[tuple[datetime, datetime]]] = {}
    result: dict[int, int] = {}

    def window(ev):
        return ev.start - lead, max(ev.end, ev.start) + overtime

    def free(ev, n):
        if n < 1:
            return False
        if n in lanes and lanes[n] != ev.kind:
            return False
        s, e = window(ev)
        return all(e <= bs or s >= be for bs, be in busy.get(n, ()))

    def new_lane_ok(ev, n):
        # a number no lane has yet can be opened for this event's kind
        return n >= 1 and n not in lanes

    def take(ev, n):
        lanes.setdefault(n, ev.kind)
        busy.setdefault(n, []).append(window(ev))
        result[ev.id] = n

    order = lambda ev: (ev.start, ev.end, ev.id)
    on_air = lambda ev: window(ev)[0] <= now < window(ev)[1]
    kept = [ev for ev in events if lanes.get(previous.get(ev.id)) == ev.kind]
    kept.sort(key=lambda ev: (not on_air(ev), order(ev)))
    for ev in kept:
        n = previous[ev.id]
        if on_air(ev) or free(ev, n):
            take(ev, n)

    placed_twins: dict[str, list[int]] = {}
    for ev in events:
        if ev.twin and ev.id in result:
            placed_twins.setdefault(ev.twin, []).append(result[ev.id])

    waiting = sorted((ev for ev in events if ev.id not in result), key=order)
    for ev in waiting:
        if ev.id in result:
            continue
        near = placed_twins.get(ev.twin, []) if ev.twin else []
        lane = None
        # next to a broadcast of the same game already placed: just after it, else just before
        for cand in [max(near) + k for k in (1, 2, 3)] + [min(near) - k for k in (1, 2, 3)] if near else []:
            if free(ev, cand):
                lane = cand
                break
        if lane is not None:
            take(ev, lane)
            placed_twins[ev.twin].append(lane)
            continue
        # the lowest lane where this event and its waiting twins fit side by
        # side; they all go in now, before another game can split them
        group = [t for t in waiting if ev.twin and t.twin == ev.twin and t.id not in result] or [ev]
        n = 1
        while not all(free(t, n + i) or new_lane_ok(t, n + i) for i, t in enumerate(group)):
            n += 1
        for i, t in enumerate(group):
            take(t, n + i)
            if t.twin:
                placed_twins.setdefault(t.twin, []).append(n + i)
    return result
