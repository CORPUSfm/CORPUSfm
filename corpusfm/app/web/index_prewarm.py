"""Background warm of the Artifacts list's indexed-membership cache (packet 1478).

The list's first request after index work used to pay the whole membership refresh (measured idle: 1.08 s of
a 1.11 s request, against ~25 ms warm). This module keeps that cache current from ONE daemon thread per
process, started by the first authenticated page entry rather than by startup, and woken on a fixed 15 s
cadence thereafter — or sooner when `wake` is called (an Artifacts read found no confirmed snapshot, or
queue work that changes membership just finished). Woken cycles are spaced at least `MIN_WAKE_GAP_S`
apart, so a page polling a broken index cannot turn the worker into a scan loop.

A cycle reads one fresh settings record and the store's authoritative membership generation, and scans only
when that generation is new (`library.refresh_indexed_membership`). Nothing here replaces the request path's
The Artifacts list and its status poll read only what this worker publishes; they never scan or wait
on the index themselves, and show an index badge as blank until a snapshot is confirmed.

Lifecycle: the web lifespan `arm`s it with its retained backend and `stop`s it at shutdown. Unarmed — a test,
the CLI, any composition without a lifespan — every entry is inert.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

log = logging.getLogger(__name__)

INTERVAL_S = 15.0
MIN_WAKE_GAP_S = 2.0
JOIN_TIMEOUT_S = 5.0


class _Warmer:
    def __init__(self, backend, *, interval: float = INTERVAL_S,
                 refresh: Optional[Callable] = None, load_config: Optional[Callable] = None,
                 gate_open: Optional[Callable[[], bool]] = None):
        self._backend = backend
        self._interval = interval
        self._refresh = refresh
        self._load_config = load_config
        self._gate_open = gate_open
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # The collaborators resolve lazily so importing this module costs nothing and pulls in no router.
    def _do_refresh(self, cfg) -> str:
        if self._refresh is not None:
            return self._refresh(cfg, may_publish=self.may_publish)
        from corpusfm.app.web.routes.api.library import refresh_indexed_membership
        return refresh_indexed_membership(cfg, may_publish=self.may_publish)

    def _do_load_config(self):
        if self._load_config is not None:
            return self._load_config()
        from corpusfm.app.app_config import load_app_config
        return load_app_config(backend=self._backend)

    def _is_gate_open(self) -> bool:
        if self._gate_open is not None:
            return self._gate_open()
        from corpusfm.server import availability
        return availability.is_open()

    def may_publish(self) -> bool:
        return not self._stop.is_set()

    def run_cycle(self) -> str:
        """One check. No database is touched while the process is paused or this worker is stopping."""
        if self._stop.is_set():
            return "stopped"
        if not self._is_gate_open():
            return "paused"
        try:
            cfg = self._do_load_config()
        except Exception:
            log.debug("index prewarm: settings read failed", exc_info=True)
            return "failed"
        if self._stop.is_set():
            return "stopped"
        try:
            return self._do_refresh(cfg)
        except Exception:
            log.debug("index prewarm: refresh raised", exc_info=True)
            return "failed"

    def _loop(self) -> None:
        import time
        while not self._stop.is_set():
            self._wake.clear()
            started = time.monotonic()
            self.run_cycle()
            if self._wake.wait(self._interval) and not self._stop.is_set():
                gap = MIN_WAKE_GAP_S - (time.monotonic() - started)
                if gap > 0:
                    self._stop.wait(gap)

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        t = threading.Thread(target=self._loop, name="cfm-index-prewarm-watch", daemon=True)
        t.start()
        self._thread = t          # recorded only once it runs, so a failed start leaves nothing behind

    def signal_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def join(self, timeout: float = JOIN_TIMEOUT_S) -> bool:
        t = self._thread
        if t is None or t is threading.current_thread():
            return True
        t.join(timeout)
        return not t.is_alive()


_lock = threading.Lock()
_armed: Optional[_Warmer] = None
_started = False


def arm(backend, **kw) -> None:
    """Make the NEXT authenticated entry able to start the worker. Starts nothing (no startup privilege)."""
    global _armed, _started
    with _lock:
        if _armed is not None:
            return
        _armed = _Warmer(backend, **kw)
        _started = False


def note_entry() -> None:
    """Called on every authenticated page render; starts the one worker the first time, returns at once."""
    global _started
    if _started or _armed is None:
        return
    with _lock:
        if _started or _armed is None:
            return
        try:
            _armed.start()
        except Exception:
            # Best-effort: a page must never fail because its optional warm could not start. Nothing
            # is marked started, so a later entry retries — still under this lock, so at most one.
            log.debug("index prewarm worker could not start; a later entry will retry", exc_info=True)
            return
        _started = True


def wake() -> None:
    """Ask the worker for a prompt cycle instead of its next 15 s tick. Never blocks, never reads.
    Starts the armed worker if no entry has yet (only authenticated routes call this); inert unarmed."""
    note_entry()
    warmer = _armed
    if warmer is not None and _started:
        warmer.wake()


def stop(timeout: float = JOIN_TIMEOUT_S) -> bool:
    """Signal, disarm, then boundedly join. True when the worker has exited (or never ran).

    The old worker's stop signal is set BEFORE it stops being the owner, both under ``_lock``, so no new
    owner can be armed and started while the old one is still entitled to publish. The join is outside
    the lock: a slow scan must not stall entries. A publication already past its ``may_publish`` check
    holds the refresh lock, so any newer owner's refresh is ordered after it and supersedes it."""
    global _armed, _started
    with _lock:
        warmer = _armed
        if warmer is not None:
            warmer.signal_stop()
        _armed, _started = None, False
    if warmer is None:
        return True
    ok = warmer.join(timeout)
    if not ok:
        log.warning("index prewarm worker did not exit within %.1fs; it cannot publish after stop", timeout)
    return ok


def is_running() -> bool:
    with _lock:
        return bool(_started and _armed is not None and _armed._thread is not None
                    and _armed._thread.is_alive())
