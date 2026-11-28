"""Running a check-in's comparison, from any interface or from the server itself (packet 1471).

One submission path: the comparison is CPU-bound rendering, so it runs in the generation process pool
with the initiating user's validated syntax palettes, and its completion is reported through
``service.comparison_finished``. The web routes, the MCP tools and the server-side continuation all
use :func:`pool_runner`; each supplies the palettes of the user the check-in belongs to.

Server-side continuation closes the gap where a check-in's Job run landed while neither the owner's
page nor an agent was connected: the Queue's ingest step calls :func:`on_run_landed` once the run's
artifact and run result are durable, and the startup/recovery edge calls :func:`reconcile` so a
signal missed across a restart is picked up. Neither creates a Queue record; the pending WORK record
and its exact run ids are already the durable state.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from corpusfm.server.work import service as W
from corpusfm.server.work import store as S

log = logging.getLogger("corpusfm.work")


def palettes_for_prefs(prefs: Optional[dict]) -> dict:
    from corpusfm.extensions.export.syntax_palettes import resolve_selection
    return resolve_selection(prefs or {}).as_dict()


def palettes_for_owner(owner_id: str) -> dict:
    """The check-in owner's saved, validated palette selection (defaults when unreadable)."""
    prefs = None
    try:
        from corpusfm.app.web.users import get_user_by_id
        u = get_user_by_id(owner_id) if owner_id else None
        prefs = u.prefs if u is not None else None
    except Exception:
        log.debug("work: owner palette lookup failed", exc_info=True)
    return palettes_for_prefs(prefs)


def pool_runner(palettes: dict) -> Callable[[str, str], None]:
    """``runner(checkin_id, claim)`` for ``service.advance``: submit the comparison to the generation
    process pool and record its outcome when the worker ends."""
    from corpusfm.server.work.compare import compare_checkin_job

    def run(checkin_id: str, claim: str) -> None:
        from corpusfm.app.web.routes.api import generate as G
        fut = G._get_pool().submit(compare_checkin_job, checkin_id, claim, palettes)

        def _done(f) -> None:
            error = ""
            try:
                res = f.result()
                if not res.get("ok"):
                    error = res.get("error") or "unknown error"
                    log.info("work: check-in %s comparison did not publish: %s", checkin_id, error)
            except BaseException as exc:
                error = str(exc) or type(exc).__name__
                log.warning("work: check-in %s comparison worker ended abnormally", checkin_id, exc_info=True)
            W.comparison_finished(checkin_id, claim=claim, error=error)
        fut.add_done_callback(_done)
    return run


def owner_runner(owner_id: str) -> Callable[[str, str], None]:
    return pool_runner(palettes_for_owner(owner_id))


def _continue(backend, ck: dict, runner_factory) -> Optional[dict]:
    try:
        return W.advance_unattended(backend, ck["id"], runner=runner_factory(ck.get("Owner", "")))
    except Exception:
        log.warning("work: could not continue check-in %s", ck.get("id"), exc_info=True)
        return None


def on_run_landed(backend, run_id: str, *, runner_factory=owner_runner) -> list[str]:
    """A Job run's artifact and run result are durable: continue every pending check-in waiting on that
    exact run. Returns the check-in ids continued. Never raises."""
    if not run_id:
        return []
    try:
        eng = S.engine(backend)
        pending = S._rows(eng, Type=S.CHECKIN, Status=S.PENDING)
    except Exception:
        log.warning("work: pending check-ins could not be read after run %s landed", run_id, exc_info=True)
        return []
    out = []
    for ck in pending:
        if any(t.get("run_id") == run_id for t in ck.get("Tracks", [])):
            if _continue(backend, ck, runner_factory) is not None:
                out.append(ck["id"])
    return out


def reconcile(backend, *, runner_factory=owner_runner) -> list[str]:
    """Continue every check-in left pending or mid-comparison (e.g. across a restart). A failed
    check-in is left for its owner. Returns the check-in ids continued. Never raises."""
    try:
        eng = S.engine(backend)
        rows = S._rows(eng, Type=S.CHECKIN, Status=S.PENDING) + S._rows(eng, Type=S.CHECKIN, Status=S.COMPARING)
    except Exception:
        log.warning("work: unfinished check-ins could not be read for reconciliation", exc_info=True)
        return []
    out = []
    for ck in rows:
        if _continue(backend, ck, runner_factory) is not None:
            out.append(ck["id"])
    return out
