"""A bounded observation shares one deadline across its subprocess requests."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import math
import os
import signal
import threading
import time


_DEADLINE = ContextVar("job_observation_deadline", default=None)
_ACTIVE_PGIDS: set[int] = set()
_ACTIVE_PGIDS_LOCK = threading.Lock()
_SHUTTING_DOWN = False


def register_active_process_group(pgid: int) -> bool:
    """Track an active subprocess group; return False once worker shutdown has begun."""
    with _ACTIVE_PGIDS_LOCK:
        if _SHUTTING_DOWN:
            return False
        _ACTIVE_PGIDS.add(pgid)
        return True


def unregister_active_process_group(pgid: int) -> None:
    with _ACTIVE_PGIDS_LOCK:
        _ACTIVE_PGIDS.discard(pgid)


def is_shutting_down() -> bool:
    with _ACTIVE_PGIDS_LOCK:
        return _SHUTTING_DOWN


def reap_active_process_groups(*, mark_shutdown: bool = False) -> None:
    """Terminate all tracked observation subprocess groups."""
    global _SHUTTING_DOWN
    with _ACTIVE_PGIDS_LOCK:
        if mark_shutdown:
            _SHUTTING_DOWN = True
        pgids = list(_ACTIVE_PGIDS)
        _ACTIVE_PGIDS.clear()
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class ObservationTimeout(Exception):
    """Observation failed; this says nothing about the scientific Job outcome."""


@contextmanager
def observation_deadline(seconds):
    if seconds is None or seconds == 0:
        yield
        return
    seconds = float(seconds)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("observation timeout must be positive and finite")
    deadline = time.monotonic() + seconds
    existing = _DEADLINE.get()
    token = _DEADLINE.set(min(existing, deadline) if existing is not None else deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining_timeout(command, timeout):
    deadline = _DEADLINE.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ObservationTimeout("job_observation_timed_out")
    return min(timeout, remaining)


def observation_timeout(error):
    if _DEADLINE.get() is not None:
        return ObservationTimeout("job_observation_timed_out")
    return error


@contextmanager
def cancel_observation_on_signal():
    """Unwind subprocess cleanup when the supervising worker stops the CLI."""
    def cancel(signum, _frame):
        # Suppress repeated termination while subprocess groups are reaped.
        for watched in previous:
            signal.signal(watched, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    previous = {watched: signal.getsignal(watched)
                for watched in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    for watched in previous:
        signal.signal(watched, cancel)
    try:
        yield
    finally:
        for watched, handler in previous.items():
            signal.signal(watched, handler)
