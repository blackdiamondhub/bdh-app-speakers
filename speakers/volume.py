"""Volume steps from the homepage tile: − / + in 5% steps, one tap at a time.

Each tap reads the group's level from the speakers now, works out the next
step and writes it, all inside :data:`BUDGET` seconds:

* **Up** goes to the next multiple of 5, but never above the quiet-hours
  limit (Sonos rooms that are all limited, read from the hub now). At the
  limit, or when the limit can't be read, up is refused and nothing is sent.
* **Down** is one 5% step below the live level, floor 0. It never reads the
  limit, so it always works.

**Fences.** A write fences every room it touches. Another step on any of
those rooms is refused ("Still waiting for the last change") until both:

1. the worker that wrote has finished (its socket answered, failed or was
   cut), and
2. a read of that room was taken after that (:func:`note_read`, called by
   :func:`speakers.service.snapshot`).

There is no timer: a socket that drips keeps the fence up for as long as it
runs. The hook only waits up to the budget; the worker and its fence live on.
Refusals that sent nothing drop the fence at once.

**Residual (accepted).** Home Assistant, or the hub's broker, may still apply a
request after our socket gave up. Once our worker has finished and a later
read was taken we don't hold the fence for that, so such a late apply shows
up as a volume change after the next step.

Single process: the Speakers runtime runs one Uvicorn worker, so these
fences and the I/O pool are shared by every request.
"""
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

from .backends import SpeakerError

log = logging.getLogger(__name__)

BUDGET = 4.0
STEP = 5
POOL_SIZE = 4

UP, DOWN = 'up', 'down'

WAITING = 'Still waiting for the last change'
BUSY = 'Busy, try again'
AT_LIMIT = 'At the quiet-hours limit'
AT_MAX = 'Already at 100%'
AT_MIN = 'Already at 0%'
NO_POLICY = 'Couldn\u2019t check the quiet-hours limit'
TOO_SLOW = 'The speakers took too long; try again'
UNKNOWN = 'The speakers didn\u2019t answer in time; check Speakers'

_pool = ThreadPoolExecutor(max_workers=POOL_SIZE, thread_name_prefix='speakers-vol')
_slots = threading.BoundedSemaphore(POOL_SIZE)
_lock = threading.Lock()
_fences = {}  # room uid -> Fence


class Refused(SpeakerError):
    """A step turned down before anything was sent; its fence goes at once."""


class Unknown(SpeakerError):
    """Something was sent but its effect isn't known."""


class Fence:
    __slots__ = ('rooms', 'done_at')

    def __init__(self, rooms):
        self.rooms = tuple(rooms)
        self.done_at = None  # time.monotonic() when the worker finished


def up_target(level, cap=None):
    """The level one step up from ``level``; Refused at 100 or the cap."""
    ceiling = 100 if cap is None else min(100, cap)
    target = min(ceiling, (level // STEP + 1) * STEP)
    if target <= level:
        raise Refused(AT_MAX if ceiling >= 100 else AT_LIMIT)
    return target


def down_target(level):
    """The level one step down from ``level`` (floor 0); Refused at 0."""
    if level <= 0:
        raise Refused(AT_MIN)
    return max(0, (math.ceil(level / STEP) - 1) * STEP)


def check_deadline(deadline, sent=False):
    """Before a send: past the deadline nothing more goes out."""
    if time.monotonic() >= deadline:
        raise (Unknown(UNKNOWN) if sent else Refused(UNKNOWN))


def fenced(rooms):
    """True while any of ``rooms`` waits for an earlier step."""
    with _lock:
        return any(r in _fences for r in rooms)


def note_read(read_at):
    """Rooms read from the speakers: ``{room uid: time.monotonic() the read started}``.

    Lifts the fence of every room read after its worker finished.
    """
    with _lock:
        for room, at in read_at.items():
            f = _fences.get(room)
            if f is not None and f.done_at is not None and at > f.done_at:
                del _fences[room]


def _drop(fence):
    with _lock:
        for r in fence.rooms:
            if _fences.get(r) is fence:
                del _fences[r]


def _finished(fence, future):
    fence.done_at = time.monotonic()
    exc = future.exception()
    if isinstance(exc, Refused):
        _drop(fence)
    elif exc is not None and not isinstance(exc, Unknown):
        log.info('volume step failed', exc_info=exc)
    _slots.release()  # last: a free slot means this worker is fully done


def run(rooms, work, deadline=None):
    """Run ``work(deadline)`` for a step on ``rooms``; returns its message (None = done).

    ``deadline`` (``time.monotonic()``) is set when the tile's hook starts, so
    the lookups before the step count against the same budget. ``work``
    raises :class:`Refused` when it sent nothing, :class:`Unknown` (or
    anything else) when it may have.
    """
    if deadline is None:
        deadline = time.monotonic() + BUDGET
    rooms = tuple(dict.fromkeys(rooms))
    if not rooms:
        raise SpeakerError('Unknown speaker group')
    if time.monotonic() >= deadline:
        raise Refused(TOO_SLOW)  # no time left: nothing reserved, nothing sent
    fence = Fence(rooms)
    with _lock:
        if any(r in _fences for r in rooms):
            raise SpeakerError(WAITING)
        if not _slots.acquire(blocking=False):
            raise SpeakerError(BUSY)
        for r in rooms:
            _fences[r] = fence
    try:
        future = _pool.submit(work, deadline)
    except BaseException:
        _slots.release()
        _drop(fence)
        raise
    future.add_done_callback(lambda f: _finished(fence, f))
    try:
        return future.result(timeout=max(0.0, deadline - time.monotonic()))
    except FutureTimeout:
        return UNKNOWN
    except Refused:
        raise
    except Unknown as exc:
        return str(exc)
    except Exception:  # noqa: BLE001 - may have been sent: report, keep the fence
        return UNKNOWN


def reset():
    """Forget every fence (tests)."""
    with _lock:
        _fences.clear()
