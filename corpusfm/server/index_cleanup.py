"""Periodic search-index cleanup (roadmap: Maintenance — search index cleanup).

One web-owned daemon clock. Its first run is SIX HOURS after the app started, then every six hours
on the same grid (``start + k × 6 h``). A run that overlaps a grid point skips that point rather than
catching up, and a restart starts a new grid.

Each run removes only what can be proven unreachable (``CORPUSfmVectorIndex.sweep_unreferenced``):

* the rows, state marker and rebuild intent of a record UUID that FileMaker AUTHORITATIVELY does not
  hold — asked twice through ``engine.keys_present`` (chunked, every page followed, a short read
  raises), and never while that UUID's source is being changed or a build of it is running; and
* rows of an ABANDONED generation of an artifact FileMaker does hold — neither the complete
  generation its marker names nor one a build in this process can still write.

It does nothing at all when CORPUSfm is paused, when no search index exists, when a schema reset is
pending, or while ingestion, re-ingestion, summarizing or indexing work is queued or running. An
incomplete read deletes nothing. Every outcome is one operator log line; there is no alert, HISTORY
event or user notice.

Scope: one managed writer per store (CLAUDE.md deployment invariant 3). A hand-run second process
writing the same store is not protected beyond the existing build check that refuses to publish an
attempt whose stored rows no longer match its acknowledged writes.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Callable, Optional

from corpusfm.storage import queue_record as Q

log = logging.getLogger("corpusfm.index_cleanup")

INTERVAL_S = 6 * 3600

# Queue step types whose work creates, replaces or indexes an artifact. git_export is excluded: it has
# no handler and a record of it would otherwise block cleanup indefinitely.
_BUSY_STEPS = frozenset({Q.UPLOAD, Q.ACQUIRE, Q.INGEST, Q.REINGEST, Q.SUMMARIZE, Q.INDEX})


def next_deadline(anchor: float, now: float, interval: float) -> float:
    """The first grid point ``anchor + k × interval`` (k ≥ 1) strictly after ``now``."""
    k = max(1, math.floor((now - anchor) / interval) + 1)
    return anchor + k * interval


def run_once(backend, *, index=None) -> dict:
    """One cleanup pass. Never raises; returns the outcome that was logged."""
    from corpusfm.server import availability
    started = time.monotonic()
    out: dict = {"state": ""}
    try:
        if not availability.is_open():
            out["state"] = "skipped_paused"
            return out
        eng = getattr(backend, "engine", None)
        if eng is None:
            out["state"] = "skipped_no_inventory"
            return out
        if index is None:
            from corpusfm.app.app_config import load_app_config
            from corpusfm.server.ai.vector_index import get_stored_index
            index = get_stored_index(load_app_config(backend=backend))
        if index is None:
            out["state"] = "skipped_no_index"
            return out
        from corpusfm.storage.repos import queue_repo
        repo = queue_repo(backend)
        busy = (repo.active_types() & _BUSY_STEPS) if repo is not None else set()
        if busy:
            out["state"] = "skipped_active_work"
            out["active"] = sorted(busy)
            return out

        def present(uuids: list) -> set:
            return set(eng.keys_present("STORAGE", uuids))

        out = index.sweep_unreferenced(present, still_open=availability.is_open)
        return out
    except Exception as exc:  # noqa: BLE001 — a failed pass is a skipped pass; the next one is 6 h away
        out["state"] = "failed"
        out["error"] = f"{type(exc).__name__}: {exc}"
        log.warning("search index cleanup failed; nothing further was removed in this pass",
                    exc_info=True)
        return out
    finally:
        out["duration_s"] = round(time.monotonic() - started, 3)
        _log(out)


def _log(out: dict) -> None:
    state = out.get("state", "")
    if state.startswith("skipped"):
        log.info("search index cleanup skipped (%s%s)", state[len("skipped_"):],
                 f": {', '.join(out['active'])}" if out.get("active") else "")
        return
    if state == "failed":
        return
    log.info("search index cleanup %s in %.1fs: %d artifacts / %d rows examined; removed %d orphaned "
             "artifacts (%d rows) and %d abandoned generations (%d rows) in %d commits; %d artifacts "
             "skipped as busy; %d unmarked rows left; longest index lock %.2fs",
             state, out.get("duration_s", 0.0), out.get("uuids", 0), out.get("rows", 0),
             out.get("orphan_uuids", 0), out.get("orphan_rows", 0), out.get("abandoned_generations", 0),
             out.get("abandoned_rows", 0), out.get("commits", 0), out.get("skipped_uuids", 0),
             out.get("unmarked_rows", 0), out.get("max_gate_s", 0.0))


class IndexCleanupClock:
    """The six-hour grid anchored at construction (app startup). ``stop()`` prevents any later pass;
    it does not interrupt one already running."""

    def __init__(self, backend, *, interval_s: float = INTERVAL_S,
                 run: Optional[Callable[[object], object]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self._backend = backend
        self._interval = interval_s
        self._run_fn = run or run_once
        self._clock = clock
        self._anchor = clock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="cfm-index-cleanup", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while True:
            now = self._clock()
            if self._stop.wait(max(0.0, next_deadline(self._anchor, now, self._interval) - now)):
                return
            self._run_fn(self._backend)


_clock_lock = threading.Lock()
_current: Optional[IndexCleanupClock] = None


def start(backend) -> IndexCleanupClock:
    """Start the process's one cleanup clock (idempotent), anchored now."""
    global _current
    with _clock_lock:
        if _current is None:
            _current = IndexCleanupClock(backend)
            _current.start()
        return _current


def stop(timeout: float = 2.0) -> None:
    """Prevent any later pass; wait briefly for an idle clock to exit (a running pass is not joined)."""
    global _current
    with _clock_lock:
        current, _current = _current, None
    if current is not None:
        current.stop()
        if current._thread is not None:
            current._thread.join(timeout)
