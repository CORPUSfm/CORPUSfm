"""Checkout, check-in, waypoint and explanation operations (packet 1423).

A checkout is work documentation anchored on existing catalog artifacts, one fixed track per artifact.
A check-in accounts for every track (run its Job, offer a stored artifact, or carry forward), waits until
every track's artifact is available, then records one Diff per track against that track's artifact at the
immediately preceding waypoint. Only the owner changes a checkout; everyone with Library access reviews.

Existing mechanisms only: Job runs go through ``queue_handlers.enqueue_job_run`` with a pre-allocated run
id saved on the check-in BEFORE the enqueue, and resolve through that exact run (never latest-by-Job).
Artifact lifetime is ordinary: pruning, deletion and re-ingestion are never blocked, and a missing input
is reported as missing.

Packet 1470 lifecycle: a Closed checkout (stored ``complete``) is read-only until its owner reopens it.
Source availability is computed from the artifact references on every read, never stored. The owner may
delete any waypoint (with every later one) or the whole checkout; both refuse while a check-in is
unfinished, hide the affected records first and then remove them, so an interrupted deletion is finished
by repeating it and never leaves a partial history visible. Artifacts and Job runs are never touched.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid as _uuidlib
from dataclasses import dataclass
from typing import Callable, Optional

from corpusfm.server.work import store as S
from corpusfm.server.work.compare import check_inputs, describe

log = logging.getLogger("corpusfm.work")


CARRY, ARTIFACT, JOB = "carry", "artifact", "job"
MODES = (CARRY, ARTIFACT, JOB)


class WorkError(ValueError):
    """A refused work operation; the message is shown to the user as-is."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Actor:
    id: str
    label: str
    can_run_jobs: bool = False


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(checkout_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(checkout_id, threading.Lock())


def _meta(backend, uuid: str):
    try:
        return backend.get_artifact_meta(uuid) if uuid else None
    except Exception:
        return None


def _checkout(eng, checkout_id: str) -> dict:
    co = S.get(eng, checkout_id, S.CHECKOUT)
    if co is None:
        raise WorkError("Checkout not found.", 404)
    return co


def _owned(eng, checkout_id: str, actor: Actor) -> dict:
    co = _checkout(eng, checkout_id)
    if co.get("Owner") != actor.id:
        raise WorkError("Only the checkout's owner can change it.", 403)
    return co


def _owned_open(eng, checkout_id: str, actor: Actor) -> dict:
    """The owner, on an Open checkout: every change except reopening needs both."""
    co = _owned(eng, checkout_id, actor)
    if co.get("Status") == S.DELETING:
        raise WorkError("This checkout is being deleted.", 409)
    if co.get("Status") != S.OPEN:
        raise WorkError("This checkout is Closed. Reopen it to make changes.", 409)
    return co


def _checkout_search(co: dict) -> str:
    return S.search_text(co.get("Scope"), co.get("Goals"),
                         [t["opening"].get("file_name") for t in co.get("Tracks", [])],
                         [t["opening"].get("name") for t in co.get("Tracks", [])])


# ── Job information and pruning notices ───────────────────────────────────────

def _job(job_uuid: str):
    if not job_uuid:
        return None
    try:
        from corpusfm.server.jobs.store import find_job_by_id
        return find_job_by_id(job_uuid)
    except Exception:
        return None


def pruning_notice(job) -> str:
    """Informational only: this Job removes older artifacts as new ones land."""
    proc = getattr(job, "process", None)
    if job is None or not getattr(proc, "enable_artifact_limit", False):
        return ""
    keep = int(getattr(proc, "max_artifacts", 0) or 0)
    if keep <= 0:
        return ""
    return (f"Job '{job.name}' keeps only its newest {keep} artifact{'s' if keep != 1 else ''}; older "
            "ones, including artifacts this checkout refers to, are removed as new runs land. A removed "
            "artifact cannot be compared again, though Diffs already recorded remain.")


def _refs_chain(eng, co: dict, track_id: str) -> list[dict]:
    """A track's artifact references, newest first: each completed waypoint's offered artifact, then
    the opening artifact."""
    refs = []
    confirmed = set(_intent_ids(co))
    for w in reversed([w for w in S.waypoints(eng, co["id"]) if w["id"] not in confirmed]):
        for t in w.get("Tracks", []):
            if t["track_id"] == track_id and t.get("offered"):
                refs.append(t["offered"])
    refs += [t["opening"] for t in co["Tracks"] if t["track_id"] == track_id]
    return refs


def track_context(co: dict) -> dict:
    """Per fixed track: its position and whether another track has the same file name. Same-file tracks
    are told apart in the UI by their opening artifact's captured time (and origin), never by renaming
    the file; the track id stays the identity."""
    names = [(t.get("label") or "").lower() for t in co.get("Tracks", [])]
    return {t["track_id"]: {"ordinal": i + 1, "same_file": names.count(names[i]) > 1}
            for i, t in enumerate(co.get("Tracks", []))}


def track_names(co: dict) -> dict:
    """Each track's name for messages: the file name, plus its track number when another track has
    the same file."""
    ctx = track_context(co)
    return {t["track_id"]: (t.get("label", "") + (f" (track {ctx[t['track_id']]['ordinal']})"
                                                     if ctx[t["track_id"]]["same_file"] else ""))
            for t in co.get("Tracks", [])}


def track_states(eng, co: dict) -> list[dict]:
    """Each fixed track: its current artifact (latest waypoint, else opening), the default Job (the most
    recent reference carrying a Job identity that still exists) and any pruning notice."""
    out = []
    for t in co["Tracks"]:
        chain = _refs_chain(eng, co, t["track_id"])
        current = chain[0] if chain else t["opening"]
        job_uuid = next((r.get("job_uuid") for r in chain if r.get("job_uuid")), "")
        job = _job(job_uuid)
        out.append({"track_id": t["track_id"], "label": t.get("label", ""), "opening": t["opening"],
                    **track_context(co)[t["track_id"]], "current": current,
                    "default_job": ({"uuid": job.id, "name": job.name} if job is not None else None),
                    "job_reference": job_uuid, "notice": pruning_notice(job)})
    return out


# ── Checkouts ─────────────────────────────────────────────────────────────────

def preview_checkout(backend, artifact_uuids: list[str]) -> dict:
    """What a new checkout would hold: the artifacts and the informational pruning notices."""
    items, notices = [], []
    for u in dict.fromkeys(a for a in artifact_uuids if a):
        meta = _meta(backend, u)
        if meta is None:
            raise WorkError(f"Artifact {u} is not in the catalog.", 404)
        if not getattr(meta, "is_schema", False):
            raise WorkError(f"{meta.file_name or u} is not a comparable schema artifact.")
        items.append(S.artifact_ref(meta))
        n = pruning_notice(_job(meta.job_uuid))
        if n and n not in notices:
            notices.append(n)
    if not items:
        raise WorkError("Select at least one artifact to check out.", 400)
    return {"artifacts": items, "notices": notices}


def create_checkout(backend, actor: Actor, artifact_uuids: list[str], scope: str, goals: str) -> dict:
    preview = preview_checkout(backend, artifact_uuids)
    eng = S.engine(backend)
    key = S.new_id()
    ts = S.now()
    tracks = [{"track_id": f"t{i + 1}", "label": ref.get("file_name") or ref.get("name") or f"Track {i + 1}",
               "opening": ref} for i, ref in enumerate(preview["artifacts"])]
    co = {"Type": S.CHECKOUT, "Owner": actor.id, "OwnerLabel": actor.label, "CheckoutId": key,
          "Status": S.OPEN, "Scope": str(scope or ""),
          "Goals": str(goals or ""), "Tracks": tracks,
          "CreatedAt": ts, "UpdatedAt": ts, "OrderKey": ts}
    co["SearchText"] = _checkout_search(co)
    row = S.create(eng, key, co)
    return {"checkout": row, "notices": preview["notices"]}


def _status_value(status) -> str:
    """``closed`` is the displayed name of the stored ``complete`` status."""
    v = str(status or "").strip().lower()
    v = S.COMPLETE if v == "closed" else v
    if v not in (S.OPEN, S.COMPLETE):
        raise WorkError("Status must be open or closed.", 400)
    return v


def update_checkout(backend, checkout_id: str, actor: Actor, *, scope=None, goals=None,
                    status=None) -> dict:
    """The owner edits Scope/Goals while Open, closes (read-only history) and reopens."""
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned(eng, checkout_id, actor)
        if co.get("Status") == S.DELETING:
            raise WorkError("This checkout is being deleted.", 409)
        target = _status_value(status) if status is not None else co.get("Status")
        if target == S.OPEN:
            co["Status"] = S.OPEN
        if (scope is not None or goals is not None) and co.get("Status") != S.OPEN:
            raise WorkError("This checkout is Closed. Reopen it to make changes.", 409)
        if scope is not None:
            co["Scope"] = str(scope)
        if goals is not None:
            co["Goals"] = str(goals)
        if target == S.COMPLETE:
            if S.unfinished_checkin(eng, checkout_id) is not None:
                raise WorkError("Finish or cancel the pending check-in before closing the checkout.")
            if S.deleting_waypoints(eng, checkout_id) or _intent_ids(co):
                raise WorkError("Finish the interrupted waypoint deletion before closing the checkout.")
            co["Status"] = S.COMPLETE
        co["UpdatedAt"] = co["OrderKey"] = S.now()
        co["SearchText"] = _checkout_search(co)
        return S.update(eng, co)


# ── Check-ins ─────────────────────────────────────────────────────────────────

def start_checkin(backend, checkout_id: str, actor: Actor, choices: dict, *,
                  enqueue: Optional[Callable] = None) -> dict:
    """Account for every track and start the requested Jobs. ``choices`` maps track id →
    ``{"mode": "job"}`` (the track's known Job) | ``{"mode": "artifact", "artifact_uuid"}`` | ``{"mode": "carry"}``.

    The check-in record (with each Job's pre-allocated run id) is written BEFORE any Job is enqueued,
    so every run this check-in starts is associated with it exactly. Nothing is compared yet."""
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned_open(eng, checkout_id, actor)
        if S.unfinished_checkin(eng, checkout_id) is not None:
            raise WorkError("This checkout already has a pending check-in.")
        if S.deleting_waypoints(eng, checkout_id) or _intent_ids(co):
            raise WorkError("A waypoint deletion did not finish. Finish deleting before checking in.")
        states = {s["track_id"]: s for s in track_states(eng, co)}
        names = track_names(co)
        blocked = check_in_blocked(backend, co, list(states.values()))
        if blocked:
            raise WorkError(blocked, 409)
        if set(choices or {}) != set(states):
            raise WorkError("Every track must be accounted for exactly once: run its Job, choose an "
                            "artifact, or carry it forward.", 400)
        tracks, jobs = [], []
        for t in co["Tracks"]:
            tid = t["track_id"]
            st = states[tid]
            ch = choices[tid] or {}
            mode = ch.get("mode")
            if mode not in MODES:
                raise WorkError(f"{names[tid]}: choose how this track is accounted for.", 400)
            entry = {"track_id": tid, "label": t["label"], "mode": mode, "previous": st["current"],
                     "offered": None, "error": ""}
            if mode == CARRY:
                entry["offered"] = st["current"]
            elif mode == ARTIFACT:
                meta = _meta(backend, ch.get("artifact_uuid", ""))
                if meta is None:
                    raise WorkError(f"{names[tid]}: the chosen artifact is not in the catalog.", 404)
                if not getattr(meta, "is_schema", False):
                    raise WorkError(f"{names[tid]}: the chosen artifact is not a comparable schema artifact.")
                entry["offered"] = S.artifact_ref(meta)
            else:
                if not actor.can_run_jobs:
                    raise WorkError("Running a Job requires the Automation permission.", 403)
                # Only the track's own known Job: never a client-named or similarly named substitute.
                job = _job((st["default_job"] or {}).get("uuid", ""))
                if job is None:
                    raise WorkError(f"{names[tid]}: no existing Job is associated with this track; "
                                    "choose an artifact or carry it forward.")
                entry.update({"job_uuid": job.id, "job_name": job.name,
                              "run_id": str(_uuidlib.uuid4()), "queue_id": "",
                              "notice": pruning_notice(job)})
                jobs.append((entry, job))
            tracks.append(entry)
        if jobs:
            from corpusfm.server.jobs.store import assert_job_work_permitted
            assert_job_work_permitted()
        waypoints = S.waypoints(eng, checkout_id)
        key = S.new_id()
        ts = S.now()
        ck = {"Type": S.CHECKIN, "Owner": co["Owner"], "CheckoutId": checkout_id, "WaypointId": key,
              "Status": S.PENDING, "Sequence": len(waypoints) + 1,
              "Predecessor": waypoints[-1]["id"] if waypoints else "", "Tracks": tracks, "Error": "",
              "Claim": "", "CreatedAt": ts, "OrderKey": ts}
        ck = S.create(eng, key, ck)
        co["UpdatedAt"] = co["OrderKey"] = ts
        S.update(eng, co)
        if jobs:
            from corpusfm.server import queue_handlers
            run = enqueue or queue_handlers.enqueue_job_run
            for entry, job in jobs:
                try:
                    qid, _rid = run(backend, job_name=job.name, job_uuid=job.id,
                                    file_name=getattr(job, "file", "") or "", trigger="manual",
                                    run_id=entry["run_id"])
                    entry["queue_id"] = qid
                except Exception as exc:
                    log.warning("work: Job %s could not be started for check-in %s", job.id, key,
                                exc_info=True)
                    entry["error"] = f"The Job could not be started: {exc}"
            S.update(eng, ck)
        return ck


def _job_track(backend, t: dict) -> dict:
    """The exact run's state. ``ready`` carries the run's own landed artifact."""
    from corpusfm.server.history import get_run_record
    run_id = t.get("run_id", "")
    rec = get_run_record(backend, run_id)
    if rec is not None and (rec.status or "") == "ok" and rec.archive_path:
        meta = _meta(backend, rec.archive_path)
        if meta is None:
            return {"state": "failed", "detail": f"The run's artifact {rec.archive_path} is no longer "
                                                 "in the catalog."}
        if getattr(meta, "run_uuid", "") and meta.run_uuid != run_id:
            return {"state": "failed", "detail": "The landed artifact does not belong to this run."}
        return {"state": "ready", "offered": S.artifact_ref(meta)}
    from corpusfm.server import queue_handlers
    from corpusfm.storage import queue_record as Q
    try:
        row = queue_handlers.find_run_in_queue(backend, run_id)
    except Exception:
        row = None
    if row is not None:
        if Q.is_failed(row.jor):
            return {"state": "failed", "detail": "The Job run failed: " + (row.jor.get("Outcome") or "")
                    + " Retry it from the Queue, or cancel this check-in."}
        return {"state": "waiting", "detail": f"Job run in progress ({row.jor.get('Type', '')})."}
    if rec is not None and rec.status and rec.status != "ok":
        return {"state": "failed", "detail": f"The Job run ended {rec.status}: {rec.error or ''}".strip()}
    if t.get("error"):
        return {"state": "failed", "detail": t["error"]}
    return {"state": "waiting", "detail": "Waiting for the Job run to report."}


def progress(backend, ck: dict) -> dict:
    """A read: each track's readiness and the comparison inputs still missing. Writes nothing."""
    tracks = []
    for t in ck.get("Tracks", []):
        view = {"track_id": t["track_id"], "label": t.get("label", ""), "mode": t["mode"],
                "previous": t.get("previous"), "offered": t.get("offered"),
                "job_name": t.get("job_name", ""), "run_id": t.get("run_id", ""),
                "queue_id": t.get("queue_id", ""), "notice": t.get("notice", "")}
        if t["mode"] == JOB and not t.get("offered"):
            view.update(_job_track(backend, t))
        else:
            view["state"] = "ready"
        tracks.append(view)
    ready = all(v["state"] == "ready" for v in tracks)
    missing = check_inputs(backend, tracks) if ready else []
    return {"tracks": tracks, "ready": ready and not missing, "missing": missing}


def advance(backend, checkout_id: str, checkin_id: str, actor: Actor, *,
            runner: Callable[[str, str], None]) -> dict:
    """Owner action: record resolved Job results on the check-in and, once every track's artifact is
    available, start the comparison. A failed Job keeps it pending; carrying forward is never automatic."""
    eng = S.engine(backend)
    with _lock(checkout_id):
        _owned(eng, checkout_id, actor)
        return _advance_locked(backend, eng, checkout_id, checkin_id, runner)


def advance_unattended(backend, checkin_id: str, *, runner: Callable[[str, str], None]) -> Optional[dict]:
    """Server-side continuation (packet 1471): the same advance the owner's page performs, for a
    check-in its owner already started, with no browser or agent connected. Never starts a check-in
    and never retries a failed comparison — a failure stays for the owner to examine. Returns None
    when there is nothing to continue."""
    eng = S.engine(backend)
    ck = S.get(eng, checkin_id, S.CHECKIN)
    if ck is None or ck.get("Status") not in (S.PENDING, S.COMPARING):
        return None
    checkout_id = ck.get("CheckoutId", "")
    with _lock(checkout_id):
        ck = S.get(eng, checkin_id, S.CHECKIN)
        if ck is None or ck.get("Status") not in (S.PENDING, S.COMPARING):
            return None
        return _advance_locked(backend, eng, checkout_id, checkin_id, runner)


def _advance_locked(backend, eng, checkout_id: str, checkin_id: str, runner) -> dict:
    ck = S.get(eng, checkin_id, S.CHECKIN)
    if ck is None or ck.get("CheckoutId") != checkout_id:
        raise WorkError("Check-in not found.", 404)
    if ck.get("Status") == S.COMPLETE:
        return {"checkin": ck, "progress": None}
    if ck.get("Status") not in S.UNFINISHED:          # e.g. a waypoint being deleted
        raise WorkError("Check-in not found.", 404)
    if ck.get("Status") == S.COMPARING and checkin_id in _running:
        return {"checkin": ck, "progress": None}
    prog = progress(backend, ck)
    changed = False
    for t, v in zip(ck["Tracks"], prog["tracks"]):
        if t["mode"] == JOB and not t.get("offered") and v["state"] == "ready":
            t["offered"] = v["offered"]
            changed = True
    if prog["ready"]:
        ck.update({"Status": S.COMPARING, "Claim": _uuidlib.uuid4().hex, "Error": ""})
        S.update(eng, ck)
        _running.add(checkin_id)
        try:
            runner(checkin_id, ck["Claim"])
        except Exception as exc:
            _running.discard(checkin_id)
            ck.update({"Status": S.FAILED, "Error": f"The comparison could not start: {exc}",
                       "Claim": ""})
            S.update(eng, ck)
    elif changed:
        S.update(eng, ck)
    return {"checkin": ck, "progress": prog}


_running: set[str] = set()


def comparison_finished(checkin_id: str, *, claim: str = "", error: str = "", backend=None) -> None:
    """The comparison worker ended. If it ended without publishing or recording its own failure (a
    worker that could not start or open storage), record that error so the check-in reads as failed
    with a reason instead of comparing forever. Only for the same claim: never over a newer attempt."""
    _running.discard(checkin_id)
    if not (claim and error):
        return
    try:
        eng = S.engine(backend)
        ck = S.get(eng, checkin_id, S.CHECKIN)
        if ck is not None and ck.get("Status") == S.COMPARING and ck.get("Claim") == claim:
            ck.update({"Status": S.FAILED, "Error": f"The comparison could not run: {error}", "Claim": ""})
            S.update(eng, ck)
    except Exception:
        log.warning("work: could not record the failed comparison of %s", checkin_id, exc_info=True)


def cancel_checkin(backend, checkout_id: str, checkin_id: str, actor: Actor) -> None:
    """Discard a pending check-in. Jobs it started keep running and their artifacts stay."""
    eng = S.engine(backend)
    with _lock(checkout_id):
        _owned(eng, checkout_id, actor)
        ck = S.get(eng, checkin_id, S.CHECKIN)
        if ck is None or ck.get("CheckoutId") != checkout_id:
            raise WorkError("Check-in not found.", 404)
        if ck.get("Status") == S.COMPLETE:
            raise WorkError("A completed check-in is a waypoint; delete it from the waypoint instead.")
        if ck.get("Status") not in S.UNFINISHED:
            raise WorkError("Check-in not found.", 404)
        for d in S.diffs(eng, waypoint_id=checkin_id):
            S.delete(eng, d["id"])
        S.delete(eng, checkin_id)
        _running.discard(checkin_id)


# ── Deletion (packet 1470) ────────────────────────────────────────────────────

def _purge(eng, checkout_id: str, records: list[dict]) -> int:
    """Delete records that belong to ``checkout_id``; refuse any that do not."""
    n = 0
    for r in records:
        if r.get("CheckoutId") != checkout_id:
            raise WorkError("Refused to delete a record that belongs to another checkout.", 500)
        S.delete(eng, r["id"])
        n += 1
    return n


INTENT = "PendingDeletion"


def _intent_ids(co: dict) -> list[str]:
    """The waypoints an owner confirmed for deletion that are not yet fully deleted."""
    return list((co.get(INTENT) or {}).get("waypoint_ids") or [])


def _waypoint_cascade(eng, co: dict, waypoint_id: str) -> tuple[list[dict], bool]:
    """The waypoints a deletion of ``waypoint_id`` removes, oldest first, and whether this finishes an
    interrupted deletion. Raises the same refusals the deletion itself would."""
    checkout_id = co["id"]
    intent = co.get(INTENT) or {}
    if intent.get("waypoint_ids"):
        if waypoint_id not in intent["waypoint_ids"]:
            raise WorkError("An earlier waypoint deletion did not finish. Finish it first.", 409)
        rows = {r["id"]: r for r in S.checkins(eng, checkout_id)}
        return [rows.get(w) or {"id": w, "Sequence": q}
                for w, q in zip(intent["waypoint_ids"], intent.get("sequences") or [])], True
    if S.unfinished_checkin(eng, checkout_id) is not None:
        raise WorkError("Complete or cancel the pending check-in before deleting a waypoint.")
    target = S.get(eng, waypoint_id, S.CHECKIN)
    if target is None or target.get("CheckoutId") != checkout_id or \
            target.get("Status") not in (S.COMPLETE, S.DELETING):
        raise WorkError("Waypoint not found.", 404)
    seq = target.get("Sequence") or 0
    doomed = [w for w in S.waypoints(eng, checkout_id) if (w.get("Sequence") or 0) >= seq]
    # Waypoints hidden by an interrupted deletion recorded before this rule (no intent) go too.
    doomed += S.deleting_waypoints(eng, checkout_id)
    doomed.sort(key=lambda r: r.get("Sequence") or 0)
    return doomed, False


def _cascade_counts(eng, waypoint_ids: list[str]) -> dict:
    diffs = sum(len(S.diffs(eng, waypoint_id=w)) for w in waypoint_ids)
    expl = sum(len(S.explanations(eng, waypoint_id=w)) for w in waypoint_ids)
    return {"waypoints": len(waypoint_ids), "diffs": diffs, "explanations": expl}


def _deletion_token(target: str, checkout_id: str, waypoint_id: str, ids) -> str:
    """Identifies the exact set of records a deletion removes. A record added, removed or replaced
    since the preview changes it; counts alone could not see one explanation replacing another."""
    blob = json.dumps([target, checkout_id, waypoint_id, sorted(ids)], separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _waypoint_set(eng, checkout_id: str, waypoint_id: str, doomed: list[dict]) -> str:
    wids = [w["id"] for w in doomed]
    ids = wids + [r["id"] for w in wids for r in S.diffs(eng, waypoint_id=w) + S.explanations(eng, waypoint_id=w)]
    return _deletion_token("waypoint", checkout_id, waypoint_id, ids)


def _checkout_set(eng, checkout_id: str) -> str:
    ids = [r["id"] for r in S.records_of(eng, checkout_id) if r["id"] != checkout_id]
    return _deletion_token("checkout", checkout_id, "", ids)


def _confirm(confirmation: Optional[str], current: str) -> None:
    """``None`` is an in-process caller that already decided; the web and MCP adapters always pass a
    string, so a missing or stale preview is refused there before anything is written."""
    if confirmation is not None and confirmation != current:
        raise WorkError("The Work this deletion would remove is not what was previewed: records were "
                        "added, removed or replaced since, or no preview was confirmed. Nothing was "
                        "deleted. Preview the deletion again and confirm the new preview.", 409)


def preview_waypoint_deletion(backend, checkout_id: str, waypoint_id: str, actor: Actor) -> dict:
    """Exactly what ``delete_waypoint`` would remove now, under the same refusals. Writes nothing."""
    eng = S.engine(backend)
    co = _owned_open(eng, checkout_id, actor)
    doomed, finishing = _waypoint_cascade(eng, co, waypoint_id)
    seqs = [w.get("Sequence") or 0 for w in doomed] or [0]
    return {"target": "waypoint", "checkout_id": checkout_id, "waypoint_id": waypoint_id,
            "finishes_interrupted": finishing, "from_sequence": min(seqs), "to_sequence": max(seqs),
            "waypoint_ids": [w["id"] for w in doomed], **_cascade_counts(eng, [w["id"] for w in doomed]),
            "confirmation": _waypoint_set(eng, checkout_id, waypoint_id, doomed),
            "kept": "Earlier waypoints, every artifact and every Job run are kept."}


def preview_checkout_deletion(backend, checkout_id: str, actor: Actor) -> dict:
    """Exactly what ``delete_checkout`` would remove now, under the same refusals. Writes nothing."""
    eng = S.engine(backend)
    co = _owned(eng, checkout_id, actor)
    finishing = co.get("Status") == S.DELETING
    if not finishing:
        if co.get("Status") != S.OPEN:
            raise WorkError("This checkout is Closed. Reopen it before deleting it.", 409)
        if S.unfinished_checkin(eng, checkout_id) is not None:
            raise WorkError("Complete or cancel the pending check-in before deleting the checkout.")
    wps = [c for c in S.checkins(eng, checkout_id) if c.get("Status") in (S.COMPLETE, S.DELETING)]
    return {"target": "checkout", "checkout_id": checkout_id, "title": checkout_title(co),
            "finishes_interrupted": finishing, **_cascade_counts(eng, [w["id"] for w in wps]),
            "confirmation": _checkout_set(eng, checkout_id),
            "kept": "Every artifact and every Job run are kept."}


def delete_waypoint(backend, checkout_id: str, waypoint_id: str, actor: Actor, *,
                    confirmation: Optional[str] = None) -> dict:
    """Delete one waypoint and every later one: their saved Diffs and explanations go, earlier history,
    artifacts and Job runs stay.

    The confirmed cascade is recorded on the checkout record (one write) BEFORE anything is hidden or
    removed. Every later step — hiding newest first, then removing — works from that record, so an
    interruption anywhere is finished by repeating the request: the whole confirmed suffix goes, never
    less and never anything written since."""
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned_open(eng, checkout_id, actor)
        doomed, finishing = _waypoint_cascade(eng, co, waypoint_id)
        if not finishing:            # finishing carries out an intent already confirmed and recorded
            _confirm(confirmation, _waypoint_set(eng, checkout_id, waypoint_id, doomed))
        intent = co.get(INTENT) or {}
        if not finishing:
            intent = {"waypoint_ids": [w["id"] for w in doomed],
                      "sequences": [w.get("Sequence") or 0 for w in doomed], "at": S.now()}
            co[INTENT] = intent
            S.update(eng, co)                                  # the durable record of what was confirmed
        ids = intent["waypoint_ids"]
        try:
            rows = {r["id"]: r for r in S.checkins(eng, checkout_id)}
            # Hide newest first, then remove each waypoint's explanations, Diffs and record.
            for wid in reversed(ids):
                w = rows.get(wid)
                if w is not None and w.get("Status") == S.COMPLETE:
                    w["Status"] = S.DELETING
                    w["DeletedAt"] = S.now()
                    S.update(eng, w)
            for wid in reversed(ids):
                _purge(eng, checkout_id, S.explanations(eng, waypoint_id=wid))
                _purge(eng, checkout_id, S.diffs(eng, waypoint_id=wid))
                if wid in rows:
                    _purge(eng, checkout_id, [rows[wid]])
        except WorkError:
            raise
        except Exception as exc:
            log.warning("work: waypoint deletion in %s did not finish", checkout_id, exc_info=True)
            raise WorkError("The waypoints were removed from the history, but deleting their saved records "
                            f"did not finish ({exc}). Choose Finish deleting to complete it.", 500) from exc
        co.pop(INTENT, None)
        co["UpdatedAt"] = co["OrderKey"] = S.now()
        S.update(eng, co)
        seqs = intent.get("sequences") or [0]
        return {"deleted": len(ids), "from_sequence": min(seqs), "to_sequence": max(seqs),
                "finished_interrupted": finishing}


def delete_checkout(backend, checkout_id: str, actor: Actor, *, confirmation: Optional[str] = None) -> dict:
    """Delete a whole Open checkout: its opening record, tracks, waypoints, saved Diffs and explanations.
    Artifacts and Job runs stay. Repeating it after an interruption finishes it."""
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned(eng, checkout_id, actor)
        if co.get("Status") != S.DELETING:
            if co.get("Status") != S.OPEN:
                raise WorkError("This checkout is Closed. Reopen it before deleting it.", 409)
            if S.unfinished_checkin(eng, checkout_id) is not None:
                raise WorkError("Complete or cancel the pending check-in before deleting the checkout.")
            _confirm(confirmation, _checkout_set(eng, checkout_id))
            co["Status"] = S.DELETING
            co["DeletedAt"] = S.now()
            S.update(eng, co)
        rank = {S.EXPLANATION: 0, S.DIFF: 1, S.CHECKIN: 2}
        rows = [r for r in S.records_of(eng, checkout_id) if r["id"] != checkout_id]
        rows.sort(key=lambda r: rank.get(r.get("Type"), 3))
        try:
            n = _purge(eng, checkout_id, rows)
            S.delete(eng, checkout_id)
        except WorkError:
            raise
        except Exception as exc:
            log.warning("work: checkout deletion %s did not finish", checkout_id, exc_info=True)
            raise WorkError("The checkout was removed from Work, but deleting its saved records did not "
                            f"finish ({exc}). Choose Finish deleting to complete it.", 500) from exc
        return {"deleted": n + 1}


# ── Source availability (computed on every read; never stored) ────────────────

OK, MISSING_OLDER, MISSING_LATEST, UNKNOWN = "ok", "missing_older", "missing_latest", "unknown"


def _presence(backend, uuids) -> Optional[set]:
    """The referenced artifacts still in the catalog, or None when that cannot be determined."""
    ids = [u for u in dict.fromkeys(uuids) if u]
    if not ids:
        return set()
    try:
        return set(S.engine(backend).keys_present("STORAGE", ids))
    except Exception:
        log.warning("work: artifact availability could not be determined", exc_info=True)
        return None


def _wp_refs(co: dict, wps: list[dict]) -> list[tuple[int, str, list[dict]]]:
    """(sequence, waypoint id, the artifacts its comparisons used — both sides) — waypoint 0 is the
    opening set."""
    out = [(0, "", [t["opening"] for t in co.get("Tracks", [])])]
    for w in wps:
        out.append((w.get("Sequence") or 0, w["id"],
                    [r for t in w.get("Tracks", []) for r in (t.get("previous") or {}, t.get("offered") or {})]))
    return out


def _latest_refs(co: dict, wps: list[dict]) -> dict:
    latest = {t["track_id"]: t["opening"] for t in co.get("Tracks", [])}
    for w in wps:
        for t in w.get("Tracks", []):
            if t.get("offered"):
                latest[t["track_id"]] = t["offered"]
    return latest


def sources(co: dict, wps: list[dict], present: Optional[set]) -> dict:
    """Checkout-level and per-waypoint source state from actual artifact references. A missing latest
    artifact (red) blocks the next check-in; an older one (amber) is a warning only."""
    latest = _latest_refs(co, wps)
    latest_ids = {r.get("uuid") for r in latest.values()}
    labels = track_names(co)
    if present is None:
        return {"state": UNKNOWN, "missing_latest": [], "missing_older": [], "waypoints": {},
                "blocked_reason": ""}
    per_wp, older = {}, []
    for seq, wid, refs in _wp_refs(co, wps):
        gone = list({r["uuid"]: r for r in refs if r.get("uuid") and r["uuid"] not in present}.values())
        state = OK
        if any(r["uuid"] in latest_ids for r in gone):
            state = MISSING_LATEST
        elif gone:
            state = MISSING_OLDER
        per_wp[wid or "0"] = {"state": state, "missing": gone}
        older += [r for r in gone if r["uuid"] not in latest_ids]
    missing_latest = [{"track_id": tid, "label": labels.get(tid, ""), "artifact": r}
                      for tid, r in latest.items() if r.get("uuid") and r["uuid"] not in present]
    state = MISSING_LATEST if missing_latest else (MISSING_OLDER if older else OK)
    reason = ""
    if missing_latest:
        reason = "Check-in blocked: " + "; ".join(
            f"{m['label']}: its latest artifact {describe(m['artifact'])} is no longer in the catalog"
            for m in missing_latest) + "."
    uniq_older = list({r["uuid"]: r for r in older}.values())
    return {"state": state, "missing_latest": missing_latest, "missing_older": uniq_older,
            "waypoints": per_wp, "blocked_reason": reason}


def check_in_blocked(backend, co: dict, states: list[dict]) -> str:
    """The precise reason a check-in cannot start because a latest predecessor artifact is gone."""
    current = {s["track_id"]: s["current"] for s in states}
    present = _presence(backend, [r.get("uuid") for r in current.values()])
    if present is None:
        return ""        # undetermined: the comparison re-checks its inputs and reports what is missing
    labels = track_names(co)
    gone = [(tid, r) for tid, r in current.items() if r.get("uuid") and r["uuid"] not in present]
    if not gone:
        return ""
    return "Check-in blocked: " + "; ".join(
        f"{labels.get(tid, tid)}: its latest artifact {describe(r)} is no longer in the catalog"
        for tid, r in gone) + "."


# ── Explanations ──────────────────────────────────────────────────────────────

def _diff_for(eng, checkout_id: str, diff_id: str) -> dict:
    d = S.get(eng, diff_id, S.DIFF)
    if d is None or d.get("CheckoutId") != checkout_id:
        raise WorkError("Recorded Diff not found.", 404)
    if _checkout(eng, checkout_id).get("Status") == S.DELETING:
        raise WorkError("Recorded Diff not found.", 404)
    return d


def _selection(eng, diff: dict, keys) -> list[dict]:
    keys = [str(k) for k in dict.fromkeys(keys or []) if k]
    if not keys:
        raise WorkError("Select at least one changed object from this Diff.", 400)
    index = S.get_json_blob(eng, diff["id"], S.OBJECT_INDEX)
    if index is None:
        raise WorkError("This recorded Diff's object list is missing from storage.", 500)
    by_key = {e["key"]: e for e in index}
    unknown = [k for k in keys if k not in by_key]
    if unknown:
        raise WorkError("An explanation can only select objects from its own recorded Diff.", 400)
    return [by_key[k] for k in keys]


def add_explanation(backend, checkout_id: str, diff_id: str, actor: Actor, keys, text: str) -> dict:
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned_open(eng, checkout_id, actor)
        diff = _diff_for(eng, checkout_id, diff_id)
        _waypoint_of(eng, diff, co)
        objs = _selection(eng, diff, keys)
        text = str(text or "")
        if not text.strip():
            raise WorkError("Write the explanation.", 400)
        ts = S.now()
        row = {"Type": S.EXPLANATION, "Owner": diff["Owner"], "CheckoutId": checkout_id,
               "WaypointId": diff["WaypointId"], "TrackId": diff["TrackId"], "DiffId": diff_id,
               "Objects": [o["key"] for o in objs], "ObjectNames": [o.get("name", "") for o in objs],
               "Text": text, "CreatedAt": ts, "UpdatedAt": ts, "OrderKey": ts,
               "SearchText": S.search_text(text, [o.get("name", "") for o in objs])}
        out = S.create(eng, S.new_id(), row)
        _touch(eng, co)
        return out


def _waypoint_of(eng, diff: dict, co: Optional[dict] = None) -> dict:
    """A Diff is explained only while its waypoint is part of the history (not hidden, and not in a
    confirmed deletion)."""
    w = S.get(eng, diff.get("WaypointId", ""), S.CHECKIN)
    if co is None:
        co = S.get(eng, diff.get("CheckoutId", ""), S.CHECKOUT) or {}
    if w is None or w.get("Status") != S.COMPLETE or w["id"] in _intent_ids(co):
        raise WorkError("Recorded Diff not found.", 404)
    return w


def _touch(eng, co: dict) -> None:
    co["UpdatedAt"] = co["OrderKey"] = S.now()
    S.update(eng, co)


def _explanation(eng, checkout_id: str, explanation_id: str) -> dict:
    e = S.get(eng, explanation_id, S.EXPLANATION)
    if e is None or e.get("CheckoutId") != checkout_id:
        raise WorkError("Explanation not found.", 404)
    return e


def edit_explanation(backend, checkout_id: str, explanation_id: str, actor: Actor, *, text=None,
                     keys=None) -> dict:
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned_open(eng, checkout_id, actor)
        e = _explanation(eng, checkout_id, explanation_id)
        _waypoint_of(eng, e, co)
        if keys is not None:
            objs = _selection(eng, _diff_for(eng, checkout_id, e["DiffId"]), keys)
            e["Objects"] = [o["key"] for o in objs]
            e["ObjectNames"] = [o.get("name", "") for o in objs]
        if text is not None:
            t = str(text)
            if not t.strip():
                raise WorkError("An explanation cannot be empty; delete it instead.", 400)
            e["Text"] = t
        e["UpdatedAt"] = S.now()
        e["SearchText"] = S.search_text(e["Text"], e.get("ObjectNames", []))
        out = S.update(eng, e)
        _touch(eng, co)
        return out


def delete_explanation(backend, checkout_id: str, explanation_id: str, actor: Actor) -> None:
    eng = S.engine(backend)
    with _lock(checkout_id):
        co = _owned_open(eng, checkout_id, actor)
        _waypoint_of(eng, _explanation(eng, checkout_id, explanation_id), co)
        S.delete(eng, explanation_id)
        _touch(eng, co)


# ── Reads ─────────────────────────────────────────────────────────────────────

def _diff_summary(d: dict) -> dict:
    return {"id": d["id"], "track_id": d.get("TrackId", ""), "label": d.get("TrackLabel", ""),
            "a": d.get("A") or {}, "b": d.get("B") or {}, "carried": bool(d.get("Carried")),
            "counts": d.get("Counts") or {}, "object_count": d.get("ObjectCount", 0),
            "compared_at": d.get("ComparedAt", "")}


def _explanation_view(e: dict) -> dict:
    return {"id": e["id"], "diff_id": e.get("DiffId", ""), "waypoint_id": e.get("WaypointId", ""),
            "track_id": e.get("TrackId", ""), "objects": e.get("Objects", []),
            "object_names": e.get("ObjectNames", []), "text": e.get("Text", ""),
            "created_at": e.get("CreatedAt", ""), "updated_at": e.get("UpdatedAt", "")}


def _short(label: str) -> str:
    return label[:-6] if label.lower().endswith(".fmp12") else label


def checkout_title(co: dict) -> str:
    """The stable, concise label of a checkout: its tracks' file names (Scope can run to pages)."""
    names = [_short(t.get("label", "")) for t in co.get("Tracks", [])]
    seen: dict = {}
    for n in names:
        seen[n] = seen.get(n, 0) + 1
    return " + ".join(n + (f" ({k} tracks)" if k > 1 else "") for n, k in seen.items()) or "Checkout"


def _updated(co: dict, wps: list[dict]) -> str:
    return max([co.get("UpdatedAt", "")] + [w.get("CompletedAt", "") for w in wps])


def checkout_summary(co: dict, wps: Optional[list] = None) -> dict:
    return {"id": co["id"], "title": checkout_title(co), "owner": co.get("Owner", ""),
            "owner_label": co.get("OwnerLabel", ""),
            "status": co.get("Status", ""), "scope": co.get("Scope", ""), "goals": co.get("Goals", ""),
            "tracks": [{"track_id": t["track_id"], "label": t.get("label", ""), "opening": t["opening"],
                        **track_context(co)[t["track_id"]]} for t in co.get("Tracks", [])],
            "created_at": co.get("CreatedAt", ""), "updated_at": _updated(co, wps or [])}


def detail(backend, checkout_id: str, actor: Actor) -> dict:
    """The fixed-track timeline with computed source availability. A read: never starts a Job,
    publishes a waypoint or changes a stored status."""
    eng = S.engine(backend)
    co = _checkout(eng, checkout_id)
    cks = [] if co.get("Status") == S.DELETING else S.checkins(eng, checkout_id)
    confirmed = set(_intent_ids(co))
    wps = [c for c in cks if c.get("Status") == S.COMPLETE and c["id"] not in confirmed]
    hidden = [c for c in cks if c.get("Status") == S.DELETING or c["id"] in confirmed]
    unfinished = next((c for c in cks if c.get("Status") in S.UNFINISHED), None)
    gone = co.get("Status") == S.DELETING
    all_diffs = {} if gone else {d["id"]: d for d in S.diffs(eng, checkout_id=checkout_id)}
    all_expl = [] if gone else S.explanations(eng, checkout_id=checkout_id)
    refs = [t["opening"] for t in co.get("Tracks", [])]
    for c in wps + ([unfinished] if unfinished else []):
        for t in c.get("Tracks", []):
            refs += [t.get("previous") or {}, t.get("offered") or {}]
    present = _presence(backend, [r.get("uuid") for r in refs])
    src = sources(co, wps, present)

    def avail(ref) -> Optional[bool]:
        if not (ref or {}).get("uuid") or present is None:
            return None
        return ref["uuid"] in present

    latest_ids = {r.get("uuid") for r in _latest_refs(co, wps).values()}

    def state(ref) -> str:
        a = avail(ref)
        if a is None:
            return UNKNOWN
        return OK if a else (MISSING_LATEST if ref["uuid"] in latest_ids else MISSING_OLDER)

    timeline = []
    for ck in wps:
        diffs = []
        for t in ck["Tracks"]:
            d = all_diffs.get(t.get("diff_id", ""))
            if d is not None:
                diffs.append({**_diff_summary(d), "a_available": avail(d.get("A")),
                              "b_available": avail(d.get("B")), "a_state": state(d.get("A")),
                              "b_state": state(d.get("B"))})
        timeline.append({
            "id": ck["id"], "sequence": ck.get("Sequence", 0), "completed_at": ck.get("CompletedAt", ""),
            "created_at": ck.get("CreatedAt", ""),
            "tracks": [{"track_id": t["track_id"], "label": t.get("label", ""), "mode": t["mode"],
                        "job_name": t.get("job_name", ""), "run_id": t.get("run_id", ""),
                        "diff_id": t.get("diff_id", "")} for t in ck["Tracks"]],
            "diffs": diffs,
            "explanations": [_explanation_view(e) for e in all_expl if e.get("WaypointId") == ck["id"]],
            "source": src["waypoints"].get(ck["id"], {"state": UNKNOWN, "missing": []}),
        })
    baseline = {"sequence": 0, "created_at": co.get("CreatedAt", ""),
                "artifacts": [{"track_id": t["track_id"], "label": t.get("label", ""), "artifact": t["opening"],
                               "available": avail(t["opening"])} for t in co.get("Tracks", [])],
                "source": src["waypoints"].get("0", {"state": UNKNOWN, "missing": []})}
    pending = None
    if unfinished is not None:
        pending = {"id": unfinished["id"], "status": unfinished.get("Status"),
                   "error": unfinished.get("Error", ""), "created_at": unfinished.get("CreatedAt", ""),
                   "running": unfinished["id"] in _running, **progress(backend, unfinished)}
    is_owner = co.get("Owner") == actor.id
    states = track_states(eng, co)
    for st_ in states:
        st_["available"] = avail(st_["current"])
    deleting = co.get("Status") == S.DELETING
    return {"checkout": checkout_summary(co, wps), "is_owner": is_owner, "can_run_jobs": actor.can_run_jobs,
            "can_change": bool(is_owner and co.get("Status") == S.OPEN and not hidden),
            "deleting": deleting, "track_states": states, "baseline": baseline, "waypoints": timeline,
            "pending": pending,
            "source": {k: src[k] for k in ("state", "blocked_reason", "missing_latest", "missing_older")},
            "unfinished_deletion": _unfinished(co, hidden)}


def _unfinished(co: dict, hidden: list[dict]) -> Optional[dict]:
    """What the Finish deleting action will complete: the confirmed cascade, or (for a deletion
    interrupted before intents were recorded) the hidden waypoints."""
    intent = co.get(INTENT) or {}
    if intent.get("waypoint_ids"):
        seqs = intent.get("sequences") or [0]
        return {"waypoint_id": intent["waypoint_ids"][0], "count": len(intent["waypoint_ids"]),
                "from_sequence": min(seqs), "to_sequence": max(seqs)}
    if not hidden:
        return None
    first = min(hidden, key=lambda r: r.get("Sequence") or 0)
    return {"waypoint_id": first["id"], "count": len(hidden), "from_sequence": first.get("Sequence") or 0,
            "to_sequence": max((r.get("Sequence") or 0) for r in hidden)}


def saved_diff(backend, checkout_id: str, diff_id: str) -> tuple[dict, Optional[dict]]:
    """The recorded Diff and its saved comparison bundle (None for a carried-forward track). Never loads
    an artifact; a missing bundle is an error, not a reason to recompute."""
    eng = S.engine(backend)
    d = _diff_for(eng, checkout_id, diff_id)
    _waypoint_of(eng, d)
    if d.get("Carried"):
        return d, None
    bundle = S.get_json_blob(eng, diff_id, S.COMPARISON)
    if bundle is None:
        raise WorkError("This recorded Diff's saved comparison is missing from storage.", 500)
    return d, bundle


def saved_objects(backend, checkout_id: str, diff_id: str) -> list[dict]:
    eng = S.engine(backend)
    d = _diff_for(eng, checkout_id, diff_id)
    _waypoint_of(eng, d)
    if d.get("Carried"):
        return []
    index = S.get_json_blob(eng, diff_id, S.OBJECT_INDEX)
    if index is None:
        raise WorkError("This recorded Diff's object list is missing from storage.", 500)
    return index


def _list_rows(backend, eng, cos: list[dict]) -> list[dict]:
    """List rows: title, owner, status, computed source state, waypoint count, last updated. Open
    first, then most recently updated. Source state is computed for these rows only."""
    by_co: dict = {}
    if cos:
        for c in S._rows(eng, Type=S.CHECKIN):
            if c.get("Status") == S.COMPLETE:
                by_co.setdefault(c.get("CheckoutId"), []).append(c)
        confirmed = {wid for co in cos for wid in _intent_ids(co)}
        by_co = {k: [c for c in v if c["id"] not in confirmed] for k, v in by_co.items()}
    for v in by_co.values():
        v.sort(key=lambda r: r.get("Sequence") or 0)
    refs = []
    for co in cos:
        for _, _, rs in _wp_refs(co, by_co.get(co["id"], [])):
            refs += [r.get("uuid") for r in rs]
    present = _presence(backend, refs)
    rows = []
    for co in cos:
        wps = by_co.get(co["id"], [])
        rows.append({"kind": "checkout", **checkout_summary(co, wps), "waypoint_count": len(wps),
                     "source_state": sources(co, wps, present)["state"]})
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    rows.sort(key=lambda r: 0 if r["status"] == S.OPEN else 1)
    return rows


def list_checkouts(backend, actor: Actor, *, owner: str = "", status: str = "", everyone: bool = False,
                   page: int = 1, per_page: int = 25, offset: Optional[int] = None) -> dict:
    eng = S.engine(backend)
    if not everyone and not owner:
        owner = actor.id
    cos = [c for c in S.checkouts(eng, owner=owner, status=status) if c.get("Status") != S.DELETING]
    return _paged(_list_rows(backend, eng, cos), page, per_page, offset)


def _paged(items: list, page: int, per_page: int, offset: Optional[int] = None) -> dict:
    """A page by number, or — when ``offset`` is given — the window starting at that item, so a caller
    that received fewer items than it asked for continues exactly where it stopped."""
    per_page = max(1, min(int(per_page or 25), 200))
    page = max(1, int(page or 1))
    start = (page - 1) * per_page if offset is None else max(0, int(offset))
    return {"items": items[start:start + per_page], "total": len(items), "page": page,
            "per_page": per_page}


_SEARCH_PAGE = 200


def search(backend, actor: Actor, q: str, *, owner: str = "", status: str = "", everyone: bool = False,
           page: int = 1, per_page: int = 25, offset: Optional[int] = None) -> dict:
    """The approved work search: scope, goals, explanations, saved file names and saved changed-object
    names. Every match is enumerated (paged reads followed to exhaustion), then filtered by the parent
    checkout's owner and status. A Diff hit is an observed change; an explanation hit is the owner's
    account of it — the two are returned as different kinds."""
    needle = S.search_text(q)
    if not needle:
        return list_checkouts(backend, actor, owner=owner, status=status, everyone=everyone,
                              page=page, per_page=per_page, offset=offset)
    eng = S.engine(backend)
    if not everyone and not owner:
        owner = actor.id
    eq = {"Owner": owner} if owner else {}
    hits = []
    n = 1
    while True:
        rows, _ = eng.page(S.TBL, eq=eq, isin={"Type": [S.CHECKOUT, S.DIFF, S.EXPLANATION]},
                           contains={"SearchText": needle}, orderby="OrderKey", desc=True,
                           page=n, per_page=_SEARCH_PAGE)
        hits += [{**r.jor, "id": r.key} for r in rows]
        if len(rows) < _SEARCH_PAGE:
            break
        n += 1
    parents = {}
    ids = list({h.get("CheckoutId") or h["id"] for h in hits})
    for r in eng.get_by_keys(S.TBL, ids):
        if r.jor.get("Type") == S.CHECKOUT:
            parents[r.key] = {**r.jor, "id": r.key}
    seq = {}
    items = []
    for h in hits:
        co = parents.get(h.get("CheckoutId") or h["id"])
        if co is None or co.get("Status") == S.DELETING or (status and co.get("Status") != status):
            continue
        base = {"checkout_id": co["id"], "title": checkout_title(co), "owner_label": co.get("OwnerLabel", ""),
                "status": co.get("Status", ""), "scope": co.get("Scope", ""),
                "updated_at": co.get("UpdatedAt", "")}
        t = h.get("Type")
        if t == S.CHECKOUT:
            items.append({"kind": "checkout", **base, "goals": co.get("Goals", "")})
            continue
        wid = h.get("WaypointId", "")
        if wid not in seq:
            w = S.get(eng, wid, S.CHECKIN)
            seq[wid] = (w or {}).get("Sequence", 0) if (w or {}).get("Status") == S.COMPLETE else None
        if seq[wid] is None or wid in _intent_ids(co):
            continue
        common = {**base, "waypoint_id": wid, "sequence": seq[wid], "track_id": h.get("TrackId", "")}
        if t == S.DIFF:
            items.append({"kind": "diff", **common, "diff_id": h["id"],
                          "label": track_names(co).get(h.get("TrackId", ""), h.get("TrackLabel", "")),
                          "matched_objects": _matching_names(h, needle)})
        else:
            items.append({"kind": "explanation", **common, "diff_id": h.get("DiffId", ""),
                          "explanation_id": h["id"], "text": h.get("Text", ""),
                          "objects": h.get("Objects", []), "object_names": h.get("ObjectNames", [])})
    return _paged(items, page, per_page, offset)


def _matching_names(diff_row: dict, needle: str) -> list[str]:
    """Every saved changed-object name the search matched — uncapped; readers bound their own pages."""
    return [n for n in diff_row.get("ObjectNames", []) if needle in (n or "").lower()]


def describe_ref(ref: dict) -> str:
    return describe(ref or {})


def checkin_state(backend, checkout_id: str, checkin_id: str) -> dict:
    """One check-in's lifecycle, read-only: ``waiting`` on its exact Job runs, ``ready`` to compare,
    ``blocked`` by a missing comparison input, ``comparing``, ``failed`` with the reason, or ``complete``
    with its waypoint and Diff ids. A failed Job track leaves the stored status pending; it reads as
    failed here so the reason is not mistaken for progress."""
    eng = S.engine(backend)
    ck = S.get(eng, checkin_id, S.CHECKIN)
    if ck is None or ck.get("CheckoutId") != checkout_id or ck.get("Status") == S.DELETING \
            or checkin_id in _intent_ids(_checkout(eng, checkout_id)):
        raise WorkError("Check-in not found. A cancelled check-in or deleted waypoint is gone.", 404)
    base = {"checkout_id": checkout_id, "checkin_id": checkin_id, "sequence": ck.get("Sequence", 0),
            "stored_status": ck.get("Status"), "created_at": ck.get("CreatedAt", "")}
    if ck.get("Status") == S.COMPLETE:
        return {**base, "state": "complete", "waypoint_id": checkin_id,
                "completed_at": ck.get("CompletedAt", ""),
                "diff_ids": {t["track_id"]: t.get("diff_id", "") for t in ck.get("Tracks", [])}}
    if ck.get("Status") == S.FAILED:
        return {**base, "state": "failed", "error": ck.get("Error", ""),
                "next": "Examine the reason; advance the check-in to retry the comparison, or cancel it."}
    if ck.get("Status") == S.COMPARING:
        running = checkin_id in _running
        return {**base, "state": "comparing", "running_here": running,
                "next": ("The saved comparison is being recorded." if running else
                         "No comparison is running in this process (interrupted); the server restarts "
                         "it on recovery, or advance the check-in now.")}
    prog = progress(backend, ck)
    failed = [t for t in prog["tracks"] if t["state"] == "failed"]
    if failed:
        state, nxt = "failed", "A Job run failed: retry it from the Queue, or cancel this check-in."
    elif any(t["state"] == "waiting" for t in prog["tracks"]):
        state, nxt = "waiting", "The server continues automatically when the exact Job run lands."
    elif prog["missing"]:
        state, nxt = "blocked", "A comparison input is no longer in the catalog; cancel this check-in."
    else:
        state, nxt = "ready", "Every artifact is available; advance the check-in to start the comparison."
    return {**base, "state": state, "next": nxt, "missing": prog["missing"],
            "tracks": [{k: t.get(k) for k in ("track_id", "label", "mode", "state", "detail", "job_name",
                                              "run_id", "queue_id")} for t in prog["tracks"]]}
