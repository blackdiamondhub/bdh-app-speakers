"""Quiet hours: a volume limit for chosen rooms between two times of day.

Configured on the app's Settings page (``quiet_*``) and computed in the hub's
time zone. An admin can lift the limit for the rest of the current window; it
comes back on its own the next time quiet hours start.
"""
import datetime as dt
import json
import logging
import re
import threading
import time
from zoneinfo import ZoneInfo

from bdh_sdk import settings as sdk_settings
from bdh_sdk.location import tzinfo
from bdh_sdk.plugins import as_list
from bdh_sdk.settings import app_setting, as_bool
from bdh_sdk.storage import app_state

from .conf import APP_ID, setting

log = logging.getLogger(__name__)

CACHE_TTL = 5
OVERRIDE_KEY = 'quiet_lifted_until'

_lock = threading.Lock()
_cached = None
_cached_at = 0.0


class QuietError(Exception):
    pass


class PolicyUnavailable(Exception):
    """The quiet-hours settings couldn't be read now (see :func:`strict_cap_for`)."""


def _hm(value, default):
    try:
        h, m = str(value).split(':')[:2]
        return dt.time(int(h), int(m))
    except (TypeError, ValueError):
        return default


def window(now, start, end):
    """(inside, end_at): whether ``now`` is inside start..end and when it ends.

    The window may cross midnight (22:00-07:00). start == end is an empty window.
    """
    t = now.time()
    if start == end:
        return False, None
    if start < end:
        inside = start <= t < end
        end_day = now.date()
    else:
        inside = t >= start or t < end
        end_day = now.date() + dt.timedelta(days=1) if t >= start else now.date()
    if not inside:
        return False, None
    return True, dt.datetime.combine(end_day, end, tzinfo=now.tzinfo)


def _config():
    rooms = setting('quiet_rooms', None, cast=as_list) or []
    return {
        'enabled': bool(setting('quiet_enabled', False, cast=as_bool)),
        'start': _hm(setting('quiet_start', '22:00'), dt.time(22, 0)),
        'end': _hm(setting('quiet_end', '07:00'), dt.time(7, 0)),
        'limit': max(0, min(100, int(setting('quiet_limit', 25, cast=int) or 0))),
        'rooms': [str(r) for r in rooms],
    }


_MISSING = object()
_TIME = re.compile(r'(\d{1,2}):(\d{2})(?::(\d{2}))?')


def _strict_time(value, default):
    if value is _MISSING or value is None:
        return default
    m = _TIME.fullmatch(str(value).strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59 or (m[3] and int(m[3]) > 59):
        raise ValueError(f'bad time {value!r}')
    return dt.time(int(m[1]), int(m[2]))


def _strict_limit(value):
    if value is _MISSING or value is None:
        return 25
    if isinstance(value, bool):
        raise ValueError('bad limit')
    if isinstance(value, str):
        if not value.strip().isdigit():
            raise ValueError(f'bad limit {value!r}')
        value = int(value.strip())
    if not isinstance(value, int) or not 0 <= value <= 100:
        raise ValueError(f'bad limit {value!r}')  # never clamped
    return value


def _strict_rooms(value):
    if value is _MISSING or value is None or value == '':
        return []
    if isinstance(value, str) and value.lstrip().startswith('['):
        value = json.loads(value)  # malformed JSON raises
    if isinstance(value, str):
        value = as_list(value)
    if not isinstance(value, (list, tuple)) or not all(isinstance(r, str) for r in value):
        raise ValueError('bad rooms')
    return list(value)


def _strict_config():
    """:func:`_config` with no defaulting over present but invalid values."""
    enabled = setting('quiet_enabled', _MISSING)
    if enabled is _MISSING or enabled is None:
        enabled = False
    elif not isinstance(enabled, bool):
        text = str(enabled).strip().lower()
        if text not in ('1', '0', 'true', 'false', 'yes', 'no', 'on', 'off', ''):
            raise ValueError(f'bad enabled {enabled!r}')
        enabled = as_bool(enabled)
    return {
        'enabled': enabled,
        'start': _strict_time(setting('quiet_start', _MISSING), dt.time(22, 0)),
        'end': _strict_time(setting('quiet_end', _MISSING), dt.time(7, 0)),
        'limit': _strict_limit(setting('quiet_limit', _MISSING)),
        'rooms': _strict_rooms(setting('quiet_rooms', _MISSING)),
    }


def _strict_tz():
    """The hub's time zone; a malformed location raises (no silent UTC)."""
    loc = app_setting('hub', 'location', None)
    if loc is None:
        return tzinfo()
    if isinstance(loc, str):
        loc = json.loads(loc)
    if not isinstance(loc, dict):
        raise ValueError('bad hub location')
    tz = loc.get('timezone')
    if tz in (None, ''):
        return dt.timezone.utc
    if not isinstance(tz, str):
        raise ValueError('bad hub time zone')
    return ZoneInfo(tz)  # an unknown zone raises


def compute(now=None, deadline=None, cfg=None, tz=None):
    """The quiet-hours status, or None when it is off or covers no rooms.

    ``deadline`` (``time.monotonic()``) bounds the lift-state read; callers
    that need the saved settings read now wrap this in ``settings.strict``.
    """
    cfg = cfg or _config()
    if not cfg['enabled'] or not cfg['rooms']:
        return None
    tz = tz or tzinfo()
    now = (now or dt.datetime.now(tz)).astimezone(tz)
    inside, end_at = window(now, cfg['start'], cfg['end'])
    lifted = False
    if inside:
        until = app_state(APP_ID).get(OVERRIDE_KEY, deadline=deadline)
        lifted = bool(until) and float(until) > now.timestamp()
    return {
        'active': inside and not lifted,
        'lifted': lifted,
        'limit': cfg['limit'],
        'start': cfg['start'].strftime('%H:%M'),
        'end': cfg['end'].strftime('%H:%M'),
        'rooms': cfg['rooms'],
    }


def status(force=False):
    """:func:`compute`, cached for a few seconds (settings are an RPC away)."""
    global _cached, _cached_at
    with _lock:
        if not force and time.monotonic() - _cached_at < CACHE_TTL:
            return _cached
    try:
        found = compute()
    except Exception:  # noqa: BLE001 - a bad setting or the broker being away
        log.warning('quiet hours status failed', exc_info=True)
        found = None
    with _lock:
        _cached, _cached_at = found, time.monotonic()
    return found


def invalidate():
    global _cached_at
    with _lock:
        _cached_at = 0.0


def lift(on, now=None):
    """Lift the limit until the current window ends (on), or put it back (off)."""
    state = app_state(APP_ID)
    if not on:
        state.delete(OVERRIDE_KEY)
        invalidate()
        return
    cfg = _config()
    now = now or dt.datetime.now(tzinfo())
    inside, end_at = window(now, cfg['start'], cfg['end'])
    if not (cfg['enabled'] and inside):
        raise QuietError("Quiet hours aren't on right now")
    state.set(OVERRIDE_KEY, end_at.timestamp())
    invalidate()


def room_choices():
    """Sonos rooms by name for the Settings page, plus saved ones now offline."""
    from .backends import sonos
    names = {z.player_name for z in sonos._discover_all().values()}
    saved = setting('quiet_rooms', None, cast=as_list) or []
    choices = [(n, n) for n in names]
    choices += [(n, f'{n} \u2013 offline') for n in saved if n not in names]
    return sorted(choices, key=lambda c: c[1].lower())


def cap_for(names):
    """The limit if quiet hours are on and every one of these rooms is limited, else None."""
    q = status()
    if not q or not q['active'] or not names:
        return None
    rooms = set(q['rooms'])
    return q['limit'] if all(n in rooms for n in names) else None


def strict_cap_for(names, deadline, now=None):
    """:func:`cap_for` read from the hub now, for a volume step about to be written.

    Nothing cached: the settings, the hub's time zone and the admin's lift
    are all asked for again, bounded by ``deadline``. Raises
    :class:`PolicyUnavailable` when any of them can't be read (the caller
    then refuses to turn up), never falls back to an old value.
    """
    if time.monotonic() >= deadline:
        raise PolicyUnavailable('deadline passed')
    try:
        with sdk_settings.strict(deadline):
            q = compute(now=now, deadline=deadline, cfg=_strict_config(), tz=_strict_tz())
    except Exception as exc:  # noqa: BLE001 - unreadable or invalid policy
        raise PolicyUnavailable(str(exc)) from exc
    if not q or not q['active'] or not names:
        return None
    rooms = set(q['rooms'])
    return q['limit'] if all(n in rooms for n in names) else None
