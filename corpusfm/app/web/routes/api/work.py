"""Work — artifact-based checkouts and check-in waypoints (packet 1423).

Mounted under the Library permission: anyone who can use the Library can review every checkout and
search work history. Every change is the checkout owner's alone (enforced in the service, not here),
and running a Job additionally requires the Automation permission. Reads never start a Job or publish a
waypoint. Routes are sync ``def`` because every one of them does blocking storage reads.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from corpusfm.server.work import service as W
from corpusfm.server.work import store as S

log = logging.getLogger("corpusfm.work")
router = APIRouter()


def _actor(request: Request) -> W.Actor:
    from corpusfm.app.web.auth import current_user
    u = current_user(request) if "session" in request.scope else None
    if u is None:
        return W.Actor("local", "local", True)
    return W.Actor(u.id, u.display_name or u.username, bool(u.has_gate("automation")))


def _backend():
    from corpusfm.storage import get_backend
    return get_backend()


def _call(fn, *args, **kwargs) -> JSONResponse:
    try:
        return JSONResponse({"ok": True, **(fn(*args, **kwargs) or {})})
    except W.WorkError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status)
    except S.WorkUnavailable as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
    except Exception as exc:
        from corpusfm.server.jobs.store import JobWorkUnavailable
        if isinstance(exc, JobWorkUnavailable):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
        log.warning("work: request failed", exc_info=True)
        return JSONResponse({"ok": False, "error": str(exc) or type(exc).__name__}, status_code=500)


def _runner(request: Request):
    """Run a check-in's comparison in the generation process pool with this user's palettes."""
    from corpusfm.app.web.routes.api import generate as G
    from corpusfm.server.work.continuation import pool_runner
    return pool_runner(G._syntax_palette_selection(request))


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


@router.post("/work/checkouts/preview")
async def checkout_preview(request: Request) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    body = await _body(request)
    return await run_in_threadpool(_call, W.preview_checkout, _backend(), list(body.get("artifacts") or []))


@router.post("/work/checkouts")
async def checkout_create(request: Request) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    body = await _body(request)
    actor = _actor(request)

    def go():
        out = W.create_checkout(_backend(), actor, list(body.get("artifacts") or []),
                                str(body.get("scope") or ""), str(body.get("goals") or ""))
        return {"id": out["checkout"]["id"], "notices": out["notices"]}
    return await run_in_threadpool(_call, go)


@router.get("/work/checkouts")
def checkout_list(request: Request, q: str = "", owner: str = "", status: str = "",
                  all: bool = False, page: int = 1, per_page: int = 25) -> JSONResponse:
    """Everyone's work when ``all``; otherwise the caller's (or one ``owner``'s)."""
    actor = _actor(request)
    status = {"closed": S.COMPLETE}.get(status, status)
    status = status if status in (S.OPEN, S.COMPLETE) else ""
    return _call(lambda: {**W.search(_backend(), actor, q, owner=owner, status=status,
                                      everyone=bool(all or owner), page=page, per_page=per_page),
                          "me": actor.id})


@router.get("/work/owners")
def checkout_owners(request: Request) -> JSONResponse:
    def go():
        seen = {}
        for co in S.checkouts(S.engine(_backend())):
            seen.setdefault(co.get("Owner", ""), co.get("OwnerLabel", ""))
        actor = _actor(request)
        return {"owners": [{"id": k, "label": v} for k, v in sorted(seen.items(), key=lambda kv: kv[1].lower())],
                "me": actor.id}
    return _call(go)


@router.get("/work/checkouts/{checkout_id}")
def checkout_detail(request: Request, checkout_id: str) -> JSONResponse:
    return _call(W.detail, _backend(), checkout_id, _actor(request))


@router.patch("/work/checkouts/{checkout_id}")
async def checkout_update(request: Request, checkout_id: str) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    body = await _body(request)
    actor = _actor(request)

    def go():
        W.update_checkout(_backend(), checkout_id, actor, scope=body.get("scope"),
                          goals=body.get("goals"), status=body.get("status"))
        return {}
    return await run_in_threadpool(_call, go)


@router.post("/work/checkouts/{checkout_id}/checkins")
async def checkin_start(request: Request, checkout_id: str) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    body = await _body(request)
    actor = _actor(request)
    runner = _runner(request)

    def go():
        be = _backend()
        ck = W.start_checkin(be, checkout_id, actor, dict(body.get("choices") or {}))
        W.advance(be, checkout_id, ck["id"], actor, runner=runner)
        return {"id": ck["id"]}
    return await run_in_threadpool(_call, go)


@router.post("/work/checkouts/{checkout_id}/checkins/{checkin_id}/advance")
async def checkin_advance(request: Request, checkout_id: str, checkin_id: str) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    actor = _actor(request)
    runner = _runner(request)

    def go():
        out = W.advance(_backend(), checkout_id, checkin_id, actor, runner=runner)
        return {"status": out["checkin"].get("Status"), "progress": out["progress"]}
    return await run_in_threadpool(_call, go)


@router.delete("/work/checkouts/{checkout_id}/checkins/{checkin_id}")
def checkin_cancel(request: Request, checkout_id: str, checkin_id: str) -> JSONResponse:
    return _call(lambda: W.cancel_checkin(_backend(), checkout_id, checkin_id, _actor(request)) or {})


@router.get("/work/checkouts/{checkout_id}/deletion")
def deletion_preview(request: Request, checkout_id: str, waypoint_id: str = "") -> JSONResponse:
    """Exactly what a deletion would remove now, with the confirmation that binds the delete to it."""
    if waypoint_id:
        return _call(W.preview_waypoint_deletion, _backend(), checkout_id, waypoint_id, _actor(request))
    return _call(W.preview_checkout_deletion, _backend(), checkout_id, _actor(request))


@router.delete("/work/checkouts/{checkout_id}/waypoints/{waypoint_id}")
def waypoint_delete(request: Request, checkout_id: str, waypoint_id: str, confirmation: str = "") -> JSONResponse:
    """Delete this waypoint and every later one, as previewed (or finish an interrupted deletion)."""
    return _call(W.delete_waypoint, _backend(), checkout_id, waypoint_id, _actor(request),
                 confirmation=confirmation)


@router.delete("/work/checkouts/{checkout_id}")
def checkout_delete(request: Request, checkout_id: str, confirmation: str = "") -> JSONResponse:
    """Delete a whole Open checkout's Work history, as previewed (or finish an interrupted deletion)."""
    return _call(W.delete_checkout, _backend(), checkout_id, _actor(request), confirmation=confirmation)


@router.get("/work/checkouts/{checkout_id}/diffs/{diff_id}/objects")
def diff_objects(checkout_id: str, diff_id: str) -> JSONResponse:
    return _call(lambda: {"objects": W.saved_objects(_backend(), checkout_id, diff_id)})


@router.get("/work/checkouts/{checkout_id}/diffs/{diff_id}/view", response_class=HTMLResponse)
def diff_view(checkout_id: str, diff_id: str):
    """The recorded Diff page exactly as it was saved at check-in — never regenerated."""
    try:
        d, bundle = W.saved_diff(_backend(), checkout_id, diff_id)
    except W.WorkError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=exc.status)
    if bundle is None:
        from html import escape
        label = escape(d.get("TrackLabel", ""))
        return HTMLResponse(f"<!doctype html><meta charset='utf-8'><title>{label}</title>"
                            f"<p>{label}: carried forward unchanged at this waypoint — no changes.</p>")
    return HTMLResponse(bundle.get("html", ""))


@router.post("/work/checkouts/{checkout_id}/diffs/{diff_id}/explanations")
async def explanation_add(request: Request, checkout_id: str, diff_id: str) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    body = await _body(request)
    actor = _actor(request)

    def go():
        e = W.add_explanation(_backend(), checkout_id, diff_id, actor, body.get("objects") or [],
                              str(body.get("text") or ""))
        return {"id": e["id"]}
    return await run_in_threadpool(_call, go)


@router.patch("/work/checkouts/{checkout_id}/explanations/{explanation_id}")
async def explanation_edit(request: Request, checkout_id: str, explanation_id: str) -> JSONResponse:
    from starlette.concurrency import run_in_threadpool
    body = await _body(request)
    actor = _actor(request)

    def go():
        W.edit_explanation(_backend(), checkout_id, explanation_id, actor, text=body.get("text"),
                           keys=body.get("objects"))
        return {}
    return await run_in_threadpool(_call, go)


@router.delete("/work/checkouts/{checkout_id}/explanations/{explanation_id}")
def explanation_delete(request: Request, checkout_id: str, explanation_id: str) -> JSONResponse:
    return _call(lambda: W.delete_explanation(_backend(), checkout_id, explanation_id,
                                              _actor(request)) or {})
