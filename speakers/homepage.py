"""Homepage tile: the speaker groups playing now, with play/pause, skip and volume.

Sonos has no real "stopped": idle speakers sit paused for months. So the tile
lists groups that are playing, plus groups that stopped playing within the
last ``pause_grace`` minutes (so a quick pause can be undone from the tile).
Groups that were already paused when we first saw them are never listed.
"""
import base64
import binascii
import hashlib
import logging
import re
import time

from bdh_sdk import ON, Action, Status, StatusRow, Stepper
from django.core.cache import cache

from . import quiet, service
from . import volume as vol
from .backends import SpeakerError
from .backends.base import REGROUPED
from .conf import setting

log = logging.getLogger(__name__)

# Shared through the cache so every hub worker agrees on what's "recent".
STATE_KEY = 'speakers:tile'
STATE_TTL = 24 * 3600
# How long a button press wins over what the speakers report, while they
# catch up.
EXPECT_SECONDS = 4
REFRESH = 3
PLAYING = frozenset({'PLAYING', 'TRANSITIONING'})

PAUSE = Action('pause', 'fa-solid fa-pause', 'Pause', primary=True)
PLAY = Action('play', 'fa-solid fa-play', 'Play', primary=True)
NEXT = Action('next', 'fa-solid fa-forward-step', 'Next')
PAUSE_ALL = Action('pause_all', 'fa-solid fa-pause', 'Pause everything', primary=True)
RESUME = Action('resume', 'fa-solid fa-play', 'Resume', primary=True)
VOL_DOWN, VOL_UP = 'vol_down', 'vol_up'
VOLUME_ICON = 'fa-solid fa-volume-low'


def _grace():
    try:
        return max(0, int(setting('pause_grace', 5))) * 60
    except (TypeError, ValueError):
        return 300


def _load():
    return cache.get(STATE_KEY) or {'playing': {}, 'paused': {}, 'expect': {}, 'resume': {}}


def _save(state):
    cache.set(STATE_KEY, state, STATE_TTL)


def _music(snap):
    """Groups that can be paused: a soundbar on its TV input is left off the tile."""
    return [g for g in snap.get('groups', ()) if not g.get('tv') and g.get('can_pause', True)]


def _playing(group, state, now):
    expect = state['expect'].get(group['id'])
    if expect and now < expect[1]:
        return expect[0] == 'play'
    return group.get('state') in PLAYING


def _track(snap, now):
    """Update which groups are playing or recently paused; return the state."""
    state = _load()
    grace = _grace()
    ids = set()
    for g in _music(snap):
        gid = g['id']
        ids.add(gid)
        if _playing(g, state, now):
            state['playing'][gid] = now
            state['paused'].pop(gid, None)
        elif gid in state['playing']:
            state['playing'].pop(gid)
            state['paused'][gid] = now
    for key in ('playing', 'paused'):
        state[key] = {g: t for g, t in state[key].items() if g in ids}
    state['paused'] = {g: t for g, t in state['paused'].items() if now - t < grace}
    state['expect'] = {g: e for g, e in state['expect'].items() if now < e[1]}
    state['resume'] = {g: t for g, t in state['resume'].items()
                       if g in state['paused'] and now - t < grace}
    _save(state)
    return state


ROW_PREFIX = 'g-'
# Group ids are well under 150 characters; base32 makes that 240, plus the digest.
MAX_ROW_ID = 320
_ROW_RE = re.compile(r'g-([a-z2-7]+)-([a-z2-7]{8})')


def _b32(raw):
    return base64.b32encode(raw).decode('ascii').rstrip('=').lower()


def members_digest(members):
    """8 characters that change whenever the group's rooms change."""
    return _b32(hashlib.sha256('\x1f'.join(sorted(map(str, members))).encode('utf-8')).digest()[:5])


def row_id(gid, members):
    """A tile row id for group ``gid`` with rooms ``members``: the hub only takes ``[-a-zA-Z0-9_]+``.

    Group ids carry their backend (``sonos:RINCON_…``, ``ha:<instance>:media_player.x``),
    so they are base32-encoded: reversible, one row id per group id. The member
    digest makes a row drawn before a regroup a different row from the group now.
    """
    return f'{ROW_PREFIX}{_b32(str(gid).encode("utf-8"))}-{members_digest(members)}'


def parse_row(rid):
    """``(group id, members digest)`` behind tile row ``rid``; SpeakerError for anything else."""
    rid = str(rid or '')
    m = _ROW_RE.fullmatch(rid) if len(rid) <= MAX_ROW_ID else None
    if not m:
        raise SpeakerError('Unknown speaker group')
    body, digest = m.group(1).upper(), m.group(2)
    try:
        gid = base64.b32decode(body + '=' * (-len(body) % 8)).decode('utf-8')
    except (binascii.Error, ValueError):
        raise SpeakerError('Unknown speaker group') from None
    if not gid or _b32(gid.encode('utf-8')) != m.group(1):
        raise SpeakerError('Unknown speaker group')
    return gid, digest


def group_id(rid):
    """The group id behind tile row ``rid``; SpeakerError for anything else."""
    return parse_row(rid)[0]


def _current_group(gid):
    """The group ``gid`` as the tile shows it (playing or recently paused), else SpeakerError."""
    group = next((g for g in _music(service.snapshot()) if g['id'] == gid), None)
    if group is None:
        raise SpeakerError('That group isn\u2019t playing any more')
    return group


def volume_level(group, rooms):
    """The level the tile's − / + step from, or None when the group can't take a step.

    The group is playing (as the speakers report it), every room in it is
    online and can have its volume set, and its level was read just now (not
    a fallback). Each tap reads the speakers again (speakers.volume).
    """
    if group.get('can_step') is False:
        return None  # a hidden room is in the group (service._drop_members)
    if group.get('state') not in PLAYING or not group.get('volume_fresh'):
        return None
    level = group.get('volume')
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100:
        return None
    for uid in group['members']:
        r = rooms.get(uid)
        if r is None or not r.get('online', True) or r.get('can_volume', True) is False:
            return None
    return level


def _cap(group, rooms):
    """The quiet-hours limit shown for a Sonos group (each tap checks it again)."""
    if group.get('backend', 'sonos') != 'sonos':
        return None
    return quiet.cap_for([rooms[u].get('name', '') for u in group['members']])


def _stepper(group, rooms):
    level = volume_level(group, rooms)
    if level is None:
        return None
    cap = _cap(group, rooms)
    waiting = vol.fenced(group['members'])
    top = 100 if cap is None else min(100, cap)
    # At any limit + is off, so the number says why: never a bare number by a disabled +.
    text = f'Max {level}%' if level >= top else f'{level}%'
    return Stepper(
        down=Action(VOL_DOWN, 'fa-solid fa-minus', 'Volume down', disabled=waiting or level <= 0),
        up=Action(VOL_UP, 'fa-solid fa-plus', 'Volume up', disabled=waiting or level >= top),
        text=text, icon=VOLUME_ICON,
    )


def _row(group, labels, playing, rooms=None):
    title = ' + '.join(labels.get(u, u) for u in group['members'])
    detail = ' – '.join(x for x in (group.get('title'), group.get('artist')) if x)
    return StatusRow(
        id=row_id(group['id'], group['members']), title=title, detail=detail, image=group.get('art') or '',
        dimmed=not playing, actions=(PAUSE if playing else PLAY, NEXT),
        stepper=_stepper(group, rooms or {}) if playing else None,
    )


def status():
    try:
        snap = service.snapshot()
    except Exception:  # noqa: BLE001
        log.info('speakers snapshot failed for the homepage', exc_info=True)
        return None
    now = time.time()
    state = _track(snap, now)
    labels = {r['uid']: r['label'] for r in snap.get('rooms', ())}
    rooms = {r['uid']: r for r in snap.get('rooms', ())}
    rows, playing, fresh = [], 0, bool(snap.get('fresh', True))
    for g in _music(snap):
        on = g['id'] in state['playing']
        if on or g['id'] in state['paused']:
            rows.append(_row(g, labels, on, rooms))
            playing += on
            fresh = fresh and bool(g.get('volume_fresh', True))
    if not rows:
        return None
    # fresh=False: a level on the tile is a fallback, not what the speakers said now.
    if playing:
        return Status(f'{playing} playing', level=ON, rows=tuple(rows),
                      actions=(PAUSE_ALL,), refresh=REFRESH, fresh=fresh)
    return Status('Paused', rows=tuple(rows),
                  actions=(RESUME,) if state['resume'] else (), refresh=REFRESH, fresh=fresh)


def _expect(state, gid, op, now):
    state['expect'][gid] = (op, now + EXPECT_SECONDS)


def remember_paused(gids):
    """Groups the assistant paused: the tile offers Resume for them, as after Pause everything."""
    if not gids:
        return
    now = time.time()
    state = _load()
    for gid in gids:
        _expect(state, gid, 'pause', now)
        state['playing'].pop(gid, None)
        state['paused'][gid] = now
        state['resume'][gid] = now
    _save(state)


def to_resume():
    """Ids of the groups paused recently from the tile or the assistant, to resume."""
    return list(_load()['resume'])


def resumed(gids):
    if not gids:
        return
    now = time.time()
    state = _load()
    for gid in gids:
        _expect(state, gid, 'play', now)
        state['resume'].pop(gid, None)
    _save(state)


def run_action(rid, action_id):
    now = time.time()
    deadline = time.monotonic() + vol.BUDGET  # the tile budget covers the lookups too
    if rid:
        if action_id not in ('play', 'pause', 'next', VOL_DOWN, VOL_UP):
            raise SpeakerError('Unknown action')
        gid, digest = parse_row(rid)
        members = _current_group(gid)['members']
        if members_digest(members) != digest:
            raise SpeakerError(REGROUPED)
        if action_id in (VOL_DOWN, VOL_UP):
            # Homepage only (the hub never offers stepper ids to the assistant or MCP).
            # The live group, level and limit are read again for the step.
            try:
                return service.step_volume(
                    gid, members, vol.UP if action_id == VOL_UP else vol.DOWN, deadline=deadline)
            finally:
                service.invalidate()
    state = _load()
    try:
        if rid:
            # Checked against the live topology at dispatch: no redirect after a regroup.
            service.transport_exact(gid, members, action_id)
            if action_id != 'next':
                _expect(state, gid, action_id, now)
            state['resume'].pop(gid, None)
        elif action_id == 'pause_all':
            playing = list(state['playing'])
            service.pause_all()
            for gid in playing:
                _expect(state, gid, 'pause', now)
            state['resume'] = dict.fromkeys(playing, now)
        elif action_id == 'resume':
            for gid in list(state['resume']):
                try:
                    service.transport(gid, 'play')
                    _expect(state, gid, 'play', now)
                except Exception:  # noqa: BLE001
                    log.info('resume failed for %s', gid, exc_info=True)
            state['resume'] = {}
        else:
            raise SpeakerError('Unknown action')
    finally:
        _save(state)
        service.invalidate()
    return None
