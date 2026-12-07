"""Sonos backend: cached soco discovery, shared state snapshots and actions.

Every browser polls the same cached snapshot, so the speakers see a bounded
amount of traffic no matter how many screens are open. Room ids here are the
raw Sonos uids (RINCON_...); :mod:`speakers.service` prefixes them with
``sonos:``.
"""
import logging
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import soco
from soco.exceptions import SoCoUPnPException
from bdh_sdk.plugins import as_list
from bdh_sdk.storage import app_state

from .. import quiet
from .. import volume as vol
from ..conf import APP_ID, DEFAULT_PRESETS, FLOOR_ORDER, _meta, presets, room_layout, setting  # noqa: F401
from .base import REGROUPED, Backend, SpeakerError, split_id

log = logging.getLogger(__name__)

DISCOVERY_TTL = 60
SNAPSHOT_TTL = 1.5

_lock = threading.Lock()
_found = {}           # uid -> SoCo, every room on the network
_found_at = 0.0
_zones = {}           # uid -> SoCo, the rooms this hub controls
_zones_at = 0.0
_zones_for = None     # the picked list _zones was filtered with
_snapshot = None
_snapshot_at = 0.0
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='sonos')


class SonosError(SpeakerError):
    pass


def _discover_sonos(**kwargs):
    """Discover Sonos zones, optionally binding to a specific interface.

    Set BDH_SPEAKERS_INTERFACE to the IP of the interface on the Sonos LAN
    (needed in Docker with host networking, where soco may pick the wrong
    interface).
    """
    interface = setting('interface', '')
    if interface:
        kwargs.setdefault('interface_addr', interface)
    return soco.discover(**kwargs)


def _model_filter():
    """Lower-cased model-name fragments to control, or None for every model ("*")."""
    raw = setting('models', 'Amp') or 'Amp'
    models = [m.strip().lower() for m in str(raw).split(',') if m.strip()]
    return None if '*' in models else models


def picked_speakers():
    """Sonos uids ticked on the Settings page, or None if never picked.

    The setting holds ids from every backend; ``sonos:<uid>`` and bare uids
    (saved before 1.0) are Sonos rooms.
    """
    picked = setting('speakers', None, cast=as_list)
    if picked is None:
        return None
    out = []
    for value in picked:
        key, uid = split_id(value)
        if key == 'sonos' and uid:
            out.append(uid)
    return out


def _model(zone):
    try:
        return zone.get_speaker_info().get('model_name') or ''
    except Exception:  # noqa: BLE001 - speaker unreachable
        return ''


def _wanted(zone, picked):
    if picked is not None:
        return zone.uid in picked
    models = _model_filter()
    if models is None:
        return True
    model = _model(zone).lower()
    return bool(model) and any(m in model for m in models)


def _discover_all(force=False):
    """{uid: SoCo} for every room on the network (bonded speakers count once)."""
    global _found, _found_at
    with _lock:
        if not force and _found and time.monotonic() - _found_at < DISCOVERY_TTL:
            return dict(_found)
    found = _discover_sonos(timeout=3) or set()
    with _lock:
        if found or not _found:
            _found = {z.uid: z for z in found}
        _found_at = time.monotonic()
        return dict(_found)


def zones(force=False):
    """Return {uid: SoCo} for the rooms this hub controls.

    Those ticked under "Speakers" on the Settings page; until that is saved,
    the rooms whose model matches the ``models`` setting (amps by default).
    """
    global _zones, _zones_at, _zones_for
    picked = picked_speakers()
    with _lock:
        fresh = _zones and time.monotonic() - _zones_at < DISCOVERY_TTL
        if not force and fresh and picked == _zones_for:
            return dict(_zones)
    found = [z for z in _discover_all(force).values() if _wanted(z, picked)]
    with _lock:
        if found or not _zones or picked is not None:
            _zones = {z.uid: z for z in found}
        _zones_at = time.monotonic()
        _zones_for = picked
        return dict(_zones)


def speaker_choices():
    """Every room on the network for the Settings page, plus ticked ones now offline."""
    state = app_state(APP_ID)
    known = state.get('speaker_names') or {}
    choices = {}
    for uid, z in _discover_all().items():
        model = _model(z)
        choices[uid] = f'{z.player_name} ({model})' if model else z.player_name
    if any(known.get(u) != n for u, n in choices.items()):
        state.set('speaker_names', {**known, **choices})
    for uid in picked_speakers() or ():
        if uid not in choices:
            choices[uid] = f'{known.get(uid, uid)} \u2013 offline'
    return sorted(choices.items(), key=lambda c: c[1].lower())


def source_for(uri, track):
    uri = (uri or '').lower()
    if not uri:
        return None
    if 'spotify' in uri:
        return {'name': 'Spotify Connect', 'icon': 'fa-spotify', 'brand': True}
    if 'airplay' in uri:
        return {'name': 'AirPlay', 'icon': 'fa-apple', 'brand': True}
    if uri.startswith('x-sonos-htastream'):
        return {'name': 'TV', 'icon': 'fa-tv', 'brand': False}
    if uri.startswith('x-rincon-stream'):
        return {'name': 'Line-in', 'icon': 'fa-plug', 'brand': False}
    if 'apple' in uri or 'sid=204' in uri:
        return {'name': 'Apple Music', 'icon': 'fa-apple', 'brand': True}
    if 'youtube' in uri or 'sid=284' in uri:
        return {'name': 'YouTube Music', 'icon': 'fa-youtube', 'brand': True}
    if 'mp3radio' in uri or 'sonosapi-stream' in uri or 'sonosapi-radio' in uri:
        return {'name': 'Radio', 'icon': 'fa-radio', 'brand': False}
    return {'name': 'Sonos', 'icon': 'fa-music', 'brand': False}


def _is_input(uri):
    """True for a soundbar's TV input or line-in: there is nothing to pause."""
    uri = (uri or '').lower()
    return uri.startswith('x-sonos-htastream') or uri.startswith('x-rincon-stream')


def _members(group):
    """The rooms in a group.

    soco also lists a home theatre's surrounds and sub as members; they are
    part of their room, not rooms of their own, and can't be unjoined.
    """
    out = []
    for m in group.members:
        try:
            visible = m.is_visible
        except Exception:  # noqa: BLE001 - unreachable; keep it as a room
            visible = True
        if visible:
            out.append(m)
    return out


def _room_state(zone):
    try:
        return {'volume': zone.volume, 'muted': zone.mute, 'online': True}
    except Exception:  # noqa: BLE001
        return {'volume': 0, 'muted': False, 'online': False}


def _group_state(coord):
    out = {'state': 'STOPPED', 'title': '', 'artist': '', 'album': '', 'art': '',
           'source': None, 'volume': None, 'tv': False, 'volume_fresh': False}
    try:
        out['state'] = coord.get_current_transport_info().get('current_transport_state', 'STOPPED')
        t = coord.get_current_track_info()
        uri = t.get('uri', '')
        try:
            media_uri = coord.get_current_media_info().get('uri', '')
        except Exception:  # noqa: BLE001
            media_uri = ''
        out.update(title=t.get('title') or '', artist=t.get('artist') or '',
                   album=t.get('album') or '', art=t.get('album_art') or '',
                   source=source_for(media_uri or uri, t))
        if uri.startswith('x-sonos-htastream'):
            out['title'] = out['title'] or 'TV audio'
        out['tv'] = _is_input(media_uri or uri)
    except Exception:  # noqa: BLE001
        log.debug('group state failed for %s', coord.player_name, exc_info=True)
    try:
        out['volume'] = int(coord.group.volume)
        out['volume_fresh'] = True
    except Exception:  # noqa: BLE001 - the average of the rooms stands in below
        pass
    return out


def _build_snapshot():
    started = time.monotonic()
    zs = zones()
    if not zs:
        return {'rooms': [], 'groups': [], 'presets': presets(), 'ts': time.time()}

    any_zone = next(iter(zs.values()))
    try:
        any_zone.zone_group_state.clear_cache()
    except Exception:  # noqa: BLE001
        pass

    try:
        groups = list(any_zone.all_groups)
    except Exception:  # noqa: BLE001
        groups = []
    # Rooms not picked on the Settings page show up only as greyed-out
    # members of a group that also has a picked room.
    coord_of, guests, coord_zone = {}, {}, {}
    for g in groups:
        members = _members(g)
        if not any(m.uid in zs for m in members):
            continue
        coord_zone[g.coordinator.uid] = g.coordinator
        for m in members:
            coord_of[m.uid] = g.coordinator.uid
            if m.uid not in zs:
                guests[m.uid] = m
    for uid in zs:
        coord_of.setdefault(uid, uid)

    every = {**guests, **zs}
    room_futs = {uid: _pool.submit(_room_state, z) for uid, z in every.items()}
    coords = {}
    for uid, cuid in coord_of.items():
        coords.setdefault(cuid, []).append(uid)

    def zone_for(uid):
        return every.get(uid) or coord_zone.get(uid)

    group_futs = {c: _pool.submit(_group_state, zone_for(c)) for c in coords if zone_for(c)}

    rooms = []
    for uid, z in every.items():
        meta = _meta(z.player_name)
        st = room_futs[uid].result()
        rooms.append({'uid': uid, 'name': z.player_name, 'label': meta['label'],
                      'floor': meta['floor'], 'icon': meta['icon'],
                      'group': coord_of[uid], 'shown': uid in zs, **st})
    order = {f: i for i, f in enumerate(FLOOR_ORDER)}
    rooms.sort(key=lambda r: (not r['shown'], order.get(r['floor'], 99), r['label']))
    room_rank = {r['uid']: i for i, r in enumerate(rooms)}

    out_groups = []
    for cuid, members in coords.items():
        gs = group_futs[cuid].result() if cuid in group_futs else {}
        members = sorted(members, key=lambda u: room_rank[u])
        vols = [r['volume'] for r in rooms if r['uid'] in members]
        if gs.get('volume') is None:
            gs['volume'] = round(sum(vols) / len(vols)) if vols else 0
        gs.setdefault('volume_fresh', False)
        out_groups.append({'id': cuid, 'members': members, 'read_at': started, **gs})
    out_groups.sort(key=lambda g: room_rank[g['members'][0]])
    return {'rooms': rooms, 'groups': out_groups, 'presets': presets(),
            'night': quiet.status(), 'ts': time.time()}


def _quiet_cap(zones_):
    """The quiet-hours limit if every one of these zones is under it, else None."""
    return quiet.cap_for([z.player_name for z in zones_])


def snapshot(force=False):
    global _snapshot, _snapshot_at
    with _lock:
        fresh = _snapshot and time.monotonic() - _snapshot_at < SNAPSHOT_TTL
        if fresh and not force:
            return _snapshot
    snap = _build_snapshot()
    with _lock:
        _snapshot, _snapshot_at = snap, time.monotonic()
    return snap


def invalidate():
    global _snapshot_at
    with _lock:
        _snapshot_at = 0.0


# ---------------------------------------------------------------- actions

def _zone(uid):
    z = zones().get(uid)
    if z is None:
        raise SonosError('Unknown room')
    return z


def _group(group_id):
    """The group with this id (its coordinator's uid) that has a picked room."""
    zs = zones()
    if group_id in zs:
        return zs[group_id].group
    for z in zs.values():
        if z.group.coordinator.uid == group_id:
            return z.group
    raise SonosError('Unknown group')


def _leave(z):
    """Remove a room from its group without stopping the others."""
    group = z.group
    members = [m for m in _members(group) if m.uid != z.uid]
    if not members:
        return
    if group.coordinator.uid == z.uid:
        heir = members[0]
        try:
            z.avTransport.DelegateGroupCoordinationTo([
                ('InstanceID', 0), ('NewCoordinator', heir.uid), ('RejoinGroup', 0)])
            return
        except Exception:  # noqa: BLE001 - fall back to re-forming the group
            log.info('delegate failed; re-forming group', exc_info=True)
            z.unjoin()
            for m in members[1:]:
                m.join(heir)
            return
    z.unjoin()


def join(uid, target_group):
    z = _zone(uid)
    coord = _zone(target_group)
    if coord.uid == z.uid:
        return
    if z.group.coordinator.uid == coord.group.coordinator.uid:
        return
    if z.is_coordinator and len(_members(z.group)) > 1:
        _leave(z)
    z.join(coord.group.coordinator)


def _refresh(z):
    try:
        z.zone_group_state.clear_cache()
    except Exception:  # noqa: BLE001
        pass


def set_rooms(room, uids):
    """Make the player that `room` belongs to contain exactly `uids`.

    Rooms pulled in from other groups leave them without stopping the music
    there. The player keeps its current coordinator (and what it is playing)
    whenever that room stays in.
    """
    zs = zones()
    wanted = [u for u in dict.fromkeys(uids or []) if u in zs]
    if not wanted:
        raise SonosError('Pick at least one room')
    group = _group(room)
    coord = group.coordinator
    current = [m.uid for m in _members(group) if m.uid in zs]
    kept = [u for u in current if u in wanted]
    anchor = coord if coord.uid in wanted else zs[(kept or wanted)[0]]

    # Drop unticked rooms; the coordinator goes last so its hand-off lands on a kept room.
    drop = sorted((zs[u] for u in current if u not in wanted), key=lambda z: z.uid == coord.uid)
    for z in drop:
        _leave(z)
    if coord.uid not in wanted and kept:
        time.sleep(0.5)  # let the coordinator hand-off settle
    _refresh(anchor)

    if anchor.uid not in current and len(_members(anchor.group)) > 1:
        _leave(anchor)
        _refresh(anchor)
    for u in wanted:
        if u != anchor.uid:
            join(u, anchor.uid)
    _refresh(anchor)
    return anchor.group.coordinator.uid


def leave(uid):
    _leave(_zone(uid))


def set_group(names):
    """Group exactly the given rooms (all rooms when names == '*')."""
    zs = zones()
    targets = [z for z in zs.values() if names == '*' or z.player_name in names]
    if not targets:
        raise SonosError('No matching rooms')
    target_ids = {z.uid for z in targets}

    def playing(z):
        try:
            return z.get_current_transport_info()['current_transport_state'] == 'PLAYING'
        except Exception:  # noqa: BLE001
            return False

    coords = [z for z in targets if z.is_coordinator]
    coord = next((z for z in coords if playing(z)), None) or (coords[0] if coords else targets[0])
    if not coord.is_coordinator:
        _leave(coord)
    for m in _members(coord.group):
        if m.uid not in target_ids and m.uid != coord.uid:
            _leave(m)
    for z in targets:
        if z.uid != coord.uid:
            join(z.uid, coord.uid)
    return coord.uid


def _transport_state(z):
    try:
        return z.get_current_transport_info()['current_transport_state']
    except Exception:  # noqa: BLE001
        return ''


def _split(group, shown):
    """Give every room in the group its own player.

    If the coordinator is a room that is not picked on the Settings page it
    would vanish from the hub still playing, so it is paused.
    """
    coord = group.coordinator
    for m in _members(group):
        if m.uid != coord.uid:
            m.unjoin()
    if coord.uid not in shown and _transport_state(coord) == 'PLAYING':
        try:
            coord.pause()
        except Exception:  # noqa: BLE001
            log.info('pause failed for %s', coord.player_name, exc_info=True)


def ungroup(group_id):
    _split(_group(group_id), zones())


def ungroup_all():
    zs = zones()
    seen = set()
    for z in zs.values():
        g = z.group
        if g.coordinator.uid in seen or len(_members(g)) < 2:
            continue
        seen.add(g.coordinator.uid)
        _split(g, zs)


def _on_input(z):
    try:
        uri = z.get_current_media_info().get('uri', '') or z.get_current_track_info().get('uri', '')
    except Exception:  # noqa: BLE001
        return False
    return _is_input(uri)


def pause_all():
    """Pause every playing group with a picked room, except TV / line-in."""
    seen = set()
    for z in zones().values():
        c = z.group.coordinator
        if c.uid in seen:
            continue
        seen.add(c.uid)
        try:
            if _transport_state(c) == 'PLAYING' and not _on_input(c):
                c.pause()
        except Exception:  # noqa: BLE001
            log.info('pause failed for %s', c.player_name, exc_info=True)


# ---------------------------------------------------------------- strict path
#
# Tile buttons act on the group the tile showed, checked against the speakers
# now. Every call here is our own SOAP request with a timeout from the tap's
# deadline (SoCo 0.32.5 ``send_command(timeout=)``); nothing is read from
# SoCo's ``zone_group_state`` cache or its events.

PLAYING_STATES = ('PLAYING', 'TRANSITIONING')
UNREACHABLE = 'Couldn\u2019t reach the speakers'
NOT_PLAYING = 'That group isn\u2019t playing any more'
ON_TV = 'This speaker is playing the TV'
_INSTANCE = [('InstanceID', 0)]


def _soap(service, action, args, deadline, sent=False):
    vol.check_deadline(deadline, sent)
    return service.send_command(action, args, timeout=max(0.05, deadline - time.monotonic()))


def parse_topology(xml_text):
    """``{coordinator uid: [(uid, room name), ...]}`` from ``GetZoneGroupState``.

    Rooms only, as SoCo's ``is_visible``: members marked ``Invisible="1"`` (a
    bonded speaker's other half) are left out, and a home theatre's
    satellites and sub are nested ``Satellite`` elements, not members.
    """
    root = ET.fromstring(xml_text)
    out = {}
    for g in root.iter('ZoneGroup'):
        coord = g.get('Coordinator')
        if coord:
            out[coord] = [(m.get('UUID'), m.get('ZoneName') or '')
                          for m in g.findall('ZoneGroupMember') if m.get('Invisible') != '1']
    return out


def _topology(deadline, sent=False):
    zs = zones()
    if not zs:
        raise (vol.Unknown if sent else vol.Refused)(UNREACHABLE)
    any_zone = next(iter(zs.values()))
    try:
        res = _soap(any_zone.zoneGroupTopology, 'GetZoneGroupState', [], deadline, sent)
        return zs, parse_topology(res['ZoneGroupState'])
    except SpeakerError:
        raise
    except Exception:  # noqa: BLE001
        log.info('live Sonos topology unavailable', exc_info=True)
        raise (vol.Unknown if sent else vol.Refused)(UNREACHABLE) from None


def _live_group(group_id, members, deadline, sent=False):
    """``(coordinator SoCo, room names)`` for the live group led by ``group_id``.

    Only if its rooms are exactly ``members``; otherwise REGROUPED (before a
    write: refused, nothing sent; after one: the outcome is unknown).
    """
    zs, groups = _topology(deadline, sent)
    live = groups.get(group_id)
    uids = {u for u, _ in live or ()}
    if live is None or uids != set(members) or not uids & set(zs):
        raise (vol.Unknown if sent else vol.Refused)(REGROUPED)
    coord = zs.get(group_id) or _found.get(group_id)
    if coord is None:
        raise (vol.Unknown if sent else vol.Refused)(UNREACHABLE)
    return coord, [name for _, name in live]


def transport_exact(group_id, members, op):
    """:func:`transport` on the group led by ``group_id`` with exactly ``members``; no redirect."""
    coord, _names = _live_group(group_id, members, time.monotonic() + vol.BUDGET)
    _run(coord, op)


def step_volume(group_id, members, direction, deadline):
    """One tile volume step on the live group; see :mod:`speakers.volume`.

    Group volume (as the Speakers page's group slider): Sonos keeps the
    rooms' balance. Nothing is sent unless the group is still exactly
    ``members``, playing and not on a TV or line-in input.
    """
    coord, names = _live_group(group_id, members, deadline)
    av, grc = coord.avTransport, coord.groupRenderingControl
    try:
        state = _soap(av, 'GetTransportInfo', _INSTANCE, deadline).get('CurrentTransportState')
        uri = _soap(av, 'GetMediaInfo', _INSTANCE, deadline).get('CurrentURI') or ''
        if state not in PLAYING_STATES:
            raise vol.Refused(NOT_PLAYING)
        if _is_input(uri):
            raise vol.Refused(ON_TV)
        _soap(grc, 'SnapshotGroupVolume', _INSTANCE, deadline)
        level = int(_soap(grc, 'GetGroupVolume', _INSTANCE, deadline)['CurrentVolume'])
        if direction == vol.UP:
            try:
                cap = quiet.strict_cap_for(names, deadline)
            except quiet.PolicyUnavailable:
                raise vol.Refused(vol.NO_POLICY) from None
            target = vol.up_target(level, cap)
        else:
            target = vol.down_target(level)
        # The group can change during the reads above: check it again right
        # before the write, same coordinator and the same rooms, or send nothing.
        coord2, names2 = _live_group(group_id, members, deadline)
        if getattr(coord2, 'uid', None) != getattr(coord, 'uid', None) or sorted(names2) != sorted(names):
            raise vol.Refused(REGROUPED)
        vol.check_deadline(deadline)
    except SpeakerError:
        raise
    except Exception:  # noqa: BLE001 - nothing was sent yet
        log.info('volume step: Sonos read failed', exc_info=True)
        raise vol.Refused(UNREACHABLE) from None
    try:
        grc.send_command('SetGroupVolume', _INSTANCE + [('DesiredVolume', target)],
                         timeout=max(0.05, deadline - time.monotonic()))
    except SoCoUPnPException:
        log.info('SetGroupVolume refused', exc_info=True)
        raise vol.Refused('The speakers didn\u2019t accept that') from None
    except Exception:  # noqa: BLE001
        log.info('SetGroupVolume: no answer', exc_info=True)
        raise vol.Unknown(vol.UNKNOWN) from None
    try:
        _live_group(group_id, members, deadline, sent=True)
        got = int(_soap(grc, 'GetGroupVolume', _INSTANCE, deadline, sent=True)['CurrentVolume'])
    except SpeakerError:
        raise
    except Exception:  # noqa: BLE001
        raise vol.Unknown(vol.UNKNOWN) from None
    if got != target:
        raise vol.Unknown(vol.UNKNOWN)
    return None


def transport(group_id, op):
    _run(_group(group_id).coordinator, op)


def _run(c, op):
    if op in ('play', 'pause') and _on_input(c):
        raise SonosError('This speaker is playing the TV')
    if op == 'play':
        c.play()
    elif op == 'pause':
        c.pause()
    elif op == 'next':
        c.next()
    elif op == 'previous':
        c.previous()
    else:
        raise SonosError('Unknown transport op')


def play_item(group_id, item):
    """Play a favorite or station on the group; a soundbar showing the TV is left alone."""
    c = _group(group_id).coordinator
    if _transport_state(c) == 'PLAYING' and _on_input(c):
        raise SonosError('This speaker is playing the TV')
    c.play_uri(item.uri, item.meta or '', title=item.title)


def set_group_volume(group_id, volume):
    group = _group(group_id)
    group.volume = _clamp(volume, _quiet_cap(_members(group)))


def set_room_volume(uid, volume):
    z = _zone(uid)
    z.volume = _clamp(volume, _quiet_cap([z]))


def set_room_mute(uid, muted):
    _zone(uid).mute = bool(muted)


def _clamp(v, cap=None):
    return max(0, min(100 if cap is None else cap, int(v)))


# ---------------------------------------------------------------- backend

class SonosBackend(Backend):
    key = 'sonos'
    label = 'Sonos'
    supports = frozenset({'grouping', 'night'})

    def snapshot(self, force=False):
        snap = snapshot(force)
        rooms = [{**r, 'can_group': True, 'origin': self.label} for r in snap['rooms']]
        groups = [{**g, 'can_pause': not g.get('tv')} for g in snap['groups']]
        return {'rooms': rooms, 'groups': groups}

    def invalidate(self):
        invalidate()

    def choices(self):
        return speaker_choices()

    def names(self):
        return {z.player_name for z in _discover_all().values()}

    def extra(self):
        return {'night': quiet.status()}

    def transport(self, group, op):
        transport(group, op)

    def transport_exact(self, group, members, op):
        transport_exact(group, members, op)

    def step_volume(self, group, members, direction, deadline):
        return step_volume(group, members, direction, deadline)

    def play_item(self, group, item):
        play_item(group, item)

    def set_group_volume(self, group, volume):
        set_group_volume(group, volume)

    def set_room_volume(self, room, volume):
        set_room_volume(room, volume)

    def set_room_mute(self, room, muted):
        set_room_mute(room, muted)

    def pause_all(self):
        pause_all()

    def set_members(self, group, rooms):
        return set_rooms(group, rooms)

    def set_group(self, names):
        return set_group(names)

    def ungroup(self, group):
        ungroup(group)

    def ungroup_all(self):
        ungroup_all()
