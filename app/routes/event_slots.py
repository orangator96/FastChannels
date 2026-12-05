"""Event channel packing output: a feed's packed playlists and guide, the
packed channel play URL, drawn logos, and adding the playlists to Channels DVR.
In the code a packed channel is a "slot" (app/event_slots.py).

  /feeds/<slug>/packed/m3u            standard packed channels (app/generators/event_slots.py)
  /feeds/<slug>/packed/<bridge>/m3u   DRM ones tuned through a bridge: ah4c,
                                      fc-player (single-port), capture (Built-in), prismcast
  /feeds/<slug>/packed/epg.xml        the guide for both
  /play/packed/<slug>/<key>.m3u8      plays the event on the channel now
  /images/packed-logo.png             a channel's logo when its league has none (app/slot_logos.py)
  /api/feeds/<id>/push-packed-to-dvr  adds one of the playlists to Channels DVR

A slot's play URL is the same whichever event is in it, so it decides at tune
time: the event on the air (start to end plus the buffer), else the next one to
start. A standard slot plays as /play/<source>/<id>.m3u8 would; a DRM slot goes
through the bridge its playlist names in ?via=, the same way that bridge's own
feed playlist sends the channel.
"""
from __future__ import annotations

import logging
from datetime import datetime

import requests as _req
from flask import Blueprint, Response, abort, g, jsonify, redirect, request, stream_with_context

from .. import event_slots as slots
from ..extensions import db
from ..generators.event_slots import BRIDGES, build_lineup, generate_slots_m3u, generate_slots_xmltv
from ..models import AppSettings, Channel, EventSlotAssignment, Feed
from ..url import public_base_url

log = logging.getLogger(__name__)

event_slots_bp = Blueprint('event_slots', __name__)


def _slot_feed(slug: str) -> Feed:
    feed = Feed.query.filter_by(slug=slug, is_enabled=True).first_or_404()
    if not slots.settings_from_filters(feed.filters)['enabled']:
        abort(404)
    return feed


def _bridge_ready(bridge: str, settings: AppSettings | None = None) -> bool:
    from .. import capture, fc_player_bridge
    settings = settings or AppSettings.get()
    if bridge == 'ah4c':
        return fc_player_bridge.ah4c_bridge_active(settings)
    if bridge == 'fc-player':
        return fc_player_bridge.hdmi_bridge_active(settings)
    if bridge == 'capture':
        return bool(settings.bridge_enabled) and capture.is_active()
    if bridge == 'prismcast':
        return settings.prismcast_capture_configured()
    return False


@event_slots_bp.route('/feeds/<slug>/packed/m3u')
def feed_slots_m3u(slug):
    feed = _slot_feed(slug)
    return Response(generate_slots_m3u(feed, public_base_url()), mimetype='application/x-mpegurl',
                    headers={'Content-Disposition': f'inline; filename="{slug}-packed.m3u"'})


@event_slots_bp.route('/feeds/<slug>/packed/<bridge>/m3u')
def feed_slots_bridge_m3u(slug, bridge):
    if bridge not in BRIDGES:
        abort(404)
    feed = _slot_feed(slug)
    return Response(generate_slots_m3u(feed, public_base_url(), bridge=bridge), mimetype='application/x-mpegurl',
                    headers={'Content-Disposition': f'inline; filename="{slug}-packed-{bridge}.m3u"'})


@event_slots_bp.route('/feeds/<slug>/packed/epg.xml')
def feed_slots_epg(slug):
    feed = _slot_feed(slug)
    return Response(stream_with_context(generate_slots_xmltv(feed, public_base_url())),
                    mimetype='application/xml')


@event_slots_bp.route('/images/packed-logo.png')
def slot_logo():
    from .. import slot_logos
    name = (request.args.get('name') or '').strip()[:64]
    sport = (request.args.get('sport') or '').strip()[:64] or None
    if not name:
        abort(404)
    return Response(slot_logos.render(name, sport), mimetype='image/png',
                    headers={'Cache-Control': 'public, max-age=604800'})


def _slot_windows(feed: Feed, key: str) -> list:
    return [(r.channel_id, r.start_time, r.end_time)
            for r in EventSlotAssignment.query.filter_by(feed_id=feed.id)
            if slots.slot_key(r.group_key, r.slot, r.lane) == key]


def _occupant(feed: Feed, key: str) -> Channel | None:
    """Reads the saved placements, the ones the guide was built from; places
    the events first if there are none yet (slots turned on, guide not read)."""
    settings = slots.settings_from_filters(feed.filters)
    windows = _slot_windows(feed, key)
    if not windows:
        build_lineup(feed)
        windows = _slot_windows(feed, key)
    cid = slots.occupant(windows, datetime.utcnow(), buffer_minutes=settings['buffer_minutes'])
    return db.session.get(Channel, cid) if cid else None


def _play_through_bridge(channel: Channel, bridge: str):
    """Tune a DRM event the way the bridge's own feed playlist does."""
    from . import play as play_routes
    from ..generators.m3u import _ah4c_play_url, _prismcast_bridge_url

    settings = AppSettings.get()
    if not _bridge_ready(bridge, settings):
        return Response(f'This channel plays through {BRIDGES[bridge]}, which is not set up.\n',
                        status=503, mimetype='text/plain')
    if bridge == 'ah4c':
        ah4c_url = (settings.effective_fc_player_bridge_ah4c_url() or '').strip().rstrip('/')
        return redirect(_ah4c_play_url(channel, ah4c_url), 302)
    if bridge == 'fc-player':
        return play_routes.play_fc_player_bridge(channel.source.name, channel.source_channel_id)
    if bridge == 'capture':
        from .. import capture
        ext = 'ts' if capture.read_config()['stream_format'] == 'ts' else 'm3u8'
        return redirect(f'/play/capture/{channel.id}.{ext}', 302)
    prismcast_url = (settings.effective_prismcast_url() or '').strip().rstrip('/')
    inner = (settings.effective_prismcast_inner_url() or public_base_url()).strip().rstrip('/')
    return redirect(_prismcast_bridge_url(channel, prismcast_url, inner), 302)


@event_slots_bp.route('/play/packed/<slug>/<key>.m3u8')
def play_slot(slug, key):
    from . import play as play_routes

    feed = _slot_feed(slug)
    channel = _occupant(feed, key)
    if channel is None or not channel.source:
        return Response('Nothing is scheduled on this channel.\n', status=404, mimetype='text/plain')
    drm = key.startswith('drm-')
    bridge = request.args.get('via') if drm else None
    if drm and bridge not in BRIDGES:
        return Response('A DRM channel plays through a bridge; use its bridge playlist.\n',
                        status=400, mimetype='text/plain')
    log.info('[play-slot] request_id=%s feed=%s slot=%s -> %s/%s (%s)%s',
             getattr(g, 'request_id', '-'), slug, key, channel.source.name, channel.source_channel_id,
             channel.name, f' via {bridge}' if bridge else '')
    if bridge:
        return _play_through_bridge(channel, bridge)
    # Same request, no second redirect: play() resolves and redirects itself.
    return play_routes.play(channel.source.name, channel.source_channel_id)


@event_slots_bp.route('/api/packed-groups')
def packed_groups():
    """Group names the feed editor's order picker offers for a grouping: the
    known ones (leagues in app/event_slots.LEAGUES, app.sports, enabled
    sources), those of the event channels there are now, and every one seen
    before (EventSlotSeenGroup)."""
    from ..channel_tags import event_channel_clause
    from ..generators.event_slots import _group_of
    from ..models import Source
    from ..sports import KNOWN_SPORTS

    group_by = request.args.get('group_by')
    if group_by not in slots.GROUP_BY_OPTIONS:
        group_by = 'league'
    if group_by == 'league':
        names = {name for name, _, _ in slots.LEAGUES}
    elif group_by == 'sport':
        names = set(KNOWN_SPORTS)
    else:
        names = {s.display_name for s in Source.query.filter_by(is_enabled=True)}
    from ..generators.event_slots import remember_groups
    from ..models import EventSlotSeenGroup
    current = {_group_of(ch, group_by)
               for ch in Channel.query.filter(event_channel_clause(), Channel.is_active == True)}  # noqa: E712
    remember_groups(group_by, current, datetime.utcnow())
    names |= current
    names |= {r.group_key for r in EventSlotSeenGroup.query.filter_by(group_by=group_by)}
    names.discard(slots.FALLBACK_GROUP)
    return jsonify({'group_by': group_by, 'groups': sorted(names, key=str.casefold)})


@event_slots_bp.route('/api/feeds/<int:feed_id>/push-packed-to-dvr', methods=['POST'])
def push_slots_to_dvr(feed_id):
    """Add the feed's standard slots, or its DRM slots through one bridge, to
    Channels DVR as a custom source named apart from the feed's other sources.
    Both use the slots guide."""
    from .api_dvr import _dvr_put_source

    feed = Feed.query.get_or_404(feed_id)
    if not slots.settings_from_filters(feed.filters)['enabled']:
        return jsonify({'error': 'Event channel packing is off for this feed.'}), 400
    settings = AppSettings.get()
    dvr_url = (settings.effective_channels_dvr_url() or '').strip()
    if not dvr_url:
        return jsonify({'error': 'Channels DVR URL is not configured in Settings.'}), 400
    bridge = (request.get_json(silent=True) or {}).get('bridge') or None
    if bridge is not None and bridge not in BRIDGES:
        return jsonify({'error': f'Unknown bridge {bridge!r}.'}), 400
    if bridge and not _bridge_ready(bridge, settings):
        return jsonify({'error': f'{BRIDGES[bridge]} is not set up.'}), 400

    lane = 'drm' if bridge else 'standard'
    if not any(s.lane == lane for s in build_lineup(feed).slots):
        return jsonify({'error': 'This feed has no ' + ('DRM ' if bridge else '') + 'packed event channels yet.'}), 400

    base = public_base_url()
    m3u = f'{base}/feeds/{feed.slug}/packed/{bridge}/m3u' if bridge else f'{base}/feeds/{feed.slug}/packed/m3u'
    # The stream format each bridge's own feed playlist is added with (api_dvr.py).
    if bridge in ('ah4c', 'fc-player'):
        dvr_type = 'MPEG-TS'
    elif bridge == 'capture':
        from .. import capture
        dvr_type = 'MPEG-TS' if capture.read_config()['stream_format'] == 'ts' else 'HLS'
    else:
        dvr_type = 'HLS'
    name = f'FastChannels {feed.name} Packed Events' + (f' {BRIDGES[bridge]}' if bridge else '')
    try:
        r = _dvr_put_source(dvr_url, name, dvr_type, m3u, f'{base}/feeds/{feed.slug}/packed/epg.xml')
        r.raise_for_status()
    except _req.exceptions.ConnectionError:
        return jsonify({'error': f'Could not connect to Channels DVR at {dvr_url}'}), 502
    except _req.exceptions.Timeout:
        return jsonify({'error': 'Channels DVR timed out.'}), 504
    except _req.exceptions.HTTPError as exc:
        return jsonify({'error': f'DVR {exc.response.status_code}: {exc.response.text[:300]}'}), 502
    return jsonify({'ok': True, 'sources_added': [name]})
