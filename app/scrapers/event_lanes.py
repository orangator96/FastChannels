"""Event lanes source: places the current event channels on lanes and writes
the lanes and their guide (app/event_lanes.py).

Its "scrape" reads this server's own event channels instead of a website, and
it is switched on from Settings, not the Sources page (internal = True keeps it
off that page). Lanes play through the play routes' swap to the event on them
(app/routes/play.py, lane_play_target).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from .. import event_lanes as lanes_mod
from .base import BaseScraper, ChannelData, ProgramData

logger = logging.getLogger(__name__)

# How far back an event channel's programmes are read for its start and end.
_PROGRAM_LOOKBACK = timedelta(hours=12)
# Guide filler reaches this far past the last placed event.
_FILLER_TAIL = timedelta(hours=24)
_STREAM_URL = 'event-lane'   # never played: the play routes swap a lane for its event


class EventLanesScraper(BaseScraper):
    source_name = lanes_mod.SOURCE_NAME
    added_in = None
    display_name = 'Event Lanes'
    scrape_interval = 15
    min_scrape_interval = 5
    advanced = False
    # Off the Sources page; switched on and set up under Settings → Feeds & Guide.
    internal = True
    # Lanes mark their own DRM ones (_sync_drm); the worker's per-source DRM
    # sync would otherwise clear them, since this source has no license handling.
    manages_drm_bridge = True
    play_manifest_check = False
    # A lane missing from a scrape has been retired: drop it then.
    channel_miss_threshold = 1
    epg_quality = 'basic'

    @classmethod
    def uses_provider_numbers(cls, config: dict | None) -> bool:
        return True

    # ── channels ─────────────────────────────────────────────────────────

    def fetch_channels(self) -> list[ChannelData]:
        settings = lanes_mod.settings_from_config(self.config)
        start = lanes_mod.first_lane_number(settings)
        now = datetime.utcnow()
        lanes = self._place(settings, now)
        self._sync_drm(lanes)
        return [
            ChannelData(
                source_channel_id=lanes_mod.lane_id(n, kind),
                name=lanes_mod.lane_name(n),
                stream_url=_STREAM_URL,
                provider_number=str(start + n - 1),   # Event Lane 3 is always the third number
                description='Plays whichever event is scheduled on it.',
            )
            for n, kind in sorted(lanes.items())
        ]

    def _events(self, now: datetime) -> tuple[list[lanes_mod.LaneEvent], dict[int, str]]:
        """The event channels to place, and their titles."""
        from sqlalchemy import func

        from ..extensions import db
        from ..generators.m3u import _build_channel_query
        from ..models import Program

        standard = _build_channel_query({'event': '1'}).all()
        drm = _build_channel_query({'event': '1'}, activity='drm_bridge').all()
        kinds = {ch.id: '' for ch in standard}
        kinds.update({ch.id: ch.source.name for ch in drm if ch.source})
        if not kinds:
            return [], {}
        times = {
            cid: (lanes_mod.naive_utc(s), lanes_mod.naive_utc(e))
            for cid, s, e in (
                db.session.query(Program.channel_id, func.min(Program.start_time), func.max(Program.end_time))
                .filter(Program.channel_id.in_(list(kinds)), Program.end_time > now - _PROGRAM_LOOKBACK)
                .group_by(Program.channel_id).all())
            if s and e
        }
        titles = {}
        for cid, start, title in (db.session.query(Program.channel_id, Program.start_time, Program.title)
                                  .filter(Program.channel_id.in_(list(times))).all()):
            if lanes_mod.naive_utc(start) == times[cid][0]:
                titles[cid] = (title or '').strip()
        events = [
            lanes_mod.LaneEvent(cid, start, end, kinds[cid],
                                twin=f'{titles[cid].casefold()}|{start.isoformat()}' if titles.get(cid) else '')
            for cid, (start, end) in times.items()
        ]
        return events, titles

    def _place(self, settings: dict, now: datetime) -> dict[int, str]:
        """Place the events, save the placements, and return the lanes there
        are now (number -> kind)."""
        from ..extensions import db
        from ..models import EventLanePlacement

        overtime = timedelta(minutes=settings['overtime_minutes'])
        retire_before = now - timedelta(days=lanes_mod.RETIRE_DAYS)
        rows = {r.channel_id: r for r in EventLanePlacement.query.all()}
        for cid, row in list(rows.items()):
            if row.end_time + overtime < retire_before:
                db.session.delete(row)
                del rows[cid]
        lanes = {}
        for row in rows.values():
            lanes.setdefault(row.lane, row.kind)

        events, titles = self._events(now)
        # Only events that haven't finished (overtime included) are placed;
        # finished ones keep their rows, so their lanes stay listed.
        events = [ev for ev in events if ev.end + overtime > now]
        placed = lanes_mod.schedule(events, {cid: r.lane for cid, r in rows.items()}, lanes,
                                    now=now, overtime_minutes=settings['overtime_minutes'])
        by_id = {ev.id: ev for ev in events}
        for cid, lane in placed.items():
            ev = by_id[cid]
            row = rows.get(cid)
            if row is None:
                row = EventLanePlacement(channel_id=cid)
                db.session.add(row)
                rows[cid] = row
            row.lane, row.kind = lane, ev.kind
            row.title = (titles.get(cid) or '')[:512] or None
            row.start_time, row.end_time = ev.start, ev.end
        for cid, row in list(rows.items()):
            # Gone before it finished: cancelled or no longer an event channel.
            if cid not in placed and row.end_time + overtime > now:
                db.session.delete(row)
                del rows[cid]
        db.session.commit()
        lanes = {}
        for row in rows.values():
            lanes.setdefault(row.lane, row.kind)
        logger.info('[%s] %d events on %d lanes', self.source_name, len(placed), len(lanes))
        return lanes

    def _sync_drm(self, lanes: dict[int, str] | None = None) -> None:
        """A lane of DRM events is bridge-only, like its events."""
        from ..extensions import db
        from ..models import Channel, Source

        source = Source.query.filter_by(name=self.source_name).first()
        if not source:
            return
        changed = 0
        for ch in Channel.query.filter_by(source_id=source.id).all():
            parsed = lanes_mod.parse_lane_id(ch.source_channel_id)
            want = bool(parsed and parsed[1])
            if bool(ch.requires_drm_bridge) != want:
                ch.requires_drm_bridge = want
                changed += 1
        if changed:
            db.session.commit()

    # ── guide ────────────────────────────────────────────────────────────

    def fetch_epg(self, channels: list[ChannelData], **kwargs) -> list[ProgramData]:
        """Each lane's guide: the programmes of the events placed on it, an
        uncategorized "Overtime" block after each, and hourly "No event
        scheduled" blocks in between. The blocks follow the "Fill the guide
        before and after events" setting."""
        from ..extensions import db
        from ..models import AppSettings, Channel, EventLanePlacement, Program, Source

        self._sync_drm()   # lanes new this run exist now
        settings = lanes_mod.settings_from_config(self.config)
        overtime = timedelta(minutes=settings['overtime_minutes'])
        app_settings = AppSettings.get()
        filler = app_settings.event_guide_filler if app_settings.event_guide_filler is not None else True
        now = datetime.utcnow()
        guide_start = (now - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)

        # This run rewrites every lane's guide from now on, so a cancelled
        # event's programme doesn't linger past what the placements cover.
        source = Source.query.filter_by(name=self.source_name).first()
        if source:
            lane_ids = [cid for (cid,) in db.session.query(Channel.id).filter_by(source_id=source.id)]
            if lane_ids:
                (Program.query.filter(Program.channel_id.in_(lane_ids), Program.end_time > guide_start)
                 .delete(synchronize_session=False))

        by_lane: dict[str, list] = {}
        for row in EventLanePlacement.query.order_by(EventLanePlacement.start_time).all():
            by_lane.setdefault(lanes_mod.lane_id(row.lane, row.kind), []).append(row)
        wanted = {c.source_channel_id for c in channels}
        programs: list[ProgramData] = []
        for sid, rows in by_lane.items():
            if sid not in wanted:
                continue
            lane_programs: list[ProgramData] = []
            for i, row in enumerate(rows):
                copied = self._copy_programs(sid, row)
                lane_programs.extend(copied)
                end = max([p.end_time for p in copied] + [row.end_time])
                hold_until = end + overtime
                if i + 1 < len(rows):
                    hold_until = min(hold_until, rows[i + 1].start_time)
                if filler and hold_until > end:
                    title = row.title or 'the last event'
                    lane_programs.append(ProgramData(
                        sid, f'Overtime: {title}', end, hold_until,
                        description=f'Kept free in case {title} runs long; tuning in now plays it.'))
            if filler:
                lane_programs.extend(self._gap_filler(sid, lane_programs, guide_start, now))
            programs.extend(p for p in lane_programs if p.end_time > guide_start)
        if filler:
            for sid in wanted - set(by_lane):
                programs.extend(self._gap_filler(sid, [], guide_start, now))
        return programs

    @staticmethod
    def _copy_programs(sid: str, row) -> list[ProgramData]:
        from ..models import Program

        copied = [
            ProgramData(sid, p.title, lanes_mod.naive_utc(p.start_time), lanes_mod.naive_utc(p.end_time),
                        description=p.description, poster_url=p.poster_url, category=p.category,
                        rating=p.rating, episode_title=p.episode_title, season=p.season, episode=p.episode,
                        original_air_date=p.original_air_date, is_live=p.is_live,
                        program_type=p.program_type, series_id=p.series_id, episode_id=p.episode_id)
            for p in Program.query.filter_by(channel_id=row.channel_id).order_by(Program.start_time)
        ]
        if not copied:
            # The event channel is gone (ended and deleted): its placement still
            # says what was on.
            copied = [ProgramData(sid, row.title or 'Event', row.start_time, row.end_time)]
        return copied

    @staticmethod
    def _gap_filler(sid: str, lane_programs: list[ProgramData], guide_start: datetime,
                    now: datetime) -> list[ProgramData]:
        """Hourly "No event scheduled" blocks wherever the lane has nothing,
        from guide_start to a day past its last programme."""
        busy = sorted((p.start_time, p.end_time) for p in lane_programs)
        horizon = max([now + _FILLER_TAIL] + [e + _FILLER_TAIL for _, e in busy])
        blocks, t = [], guide_start
        for start, end in busy + [(horizon, horizon)]:
            while t < start:
                block_end = min(t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1), start)
                blocks.append(ProgramData(sid, 'No event scheduled', t, block_end,
                                          description='Shows the next event placed on this lane.'))
                t = block_end
            t = max(t, end)
        return blocks


# ── playing a lane ───────────────────────────────────────────────────────

def lane_event_channel(lane, now: datetime | None = None):
    """The event channel on a lane (a Channel of this source) now: the one on
    the air, overtime and lead-in included; None between events."""
    from ..models import Channel, EventLanePlacement

    parsed = lanes_mod.parse_lane_id(lane.source_channel_id)
    if not parsed:
        return None
    number, kind = parsed
    settings = lanes_mod.settings_from_config(lane.source.config if lane.source else None)
    now = lanes_mod.naive_utc(now) if now else datetime.utcnow()
    overtime = timedelta(minutes=settings['overtime_minutes'])
    lead = timedelta(minutes=lanes_mod.LEAD_MINUTES)
    rows = [r for r in EventLanePlacement.query.filter_by(lane=number, kind=kind).all()
            if r.start_time - lead <= now < r.end_time + overtime]
    # On the air beats starting soon; of those, the latest start.
    rows.sort(key=lambda r: (r.start_time > now, -r.start_time.timestamp() if r.start_time <= now
                             else r.start_time.timestamp()))
    for row in rows:
        channel = Channel.query.get(row.channel_id)
        if channel is not None and channel.source is not None:
            return channel
    return None
