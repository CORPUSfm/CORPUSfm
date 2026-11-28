"""Work over MCP (packet 1471): the connected CORPUSfm user's Work actions, through the Work service.

MCP is another interface to the same user, not a Work role. The owner is the immutable user id the
credential resolves to — never a tool argument, never the audit username. Ownership, Open/Closed and
pending rules are the service's; Job mode needs that user's Automation gate on this connection.

Every result is a JSON object with ``ok`` and ``outcome``:

- ``done``        — the action happened; created ids and current state are returned.
- ``refused``     — the service refused it before changing anything; ``error`` says why.
- ``failed``      — it failed in a known state (e.g. a deletion that must be finished); ``error`` says so.
- ``unavailable`` — storage or Job work is unavailable; nothing was changed.
- ``unknown``     — an unexpected error after the action may have written. ``inspection`` reports what
                    Work holds now; do not repeat a create or start before reading it.

Results are bounded: lists are paged and a saved Diff is returned as counts, a page of changed objects
and the path of its saved page, never the saved page itself. Long Scope, Goal and explanation text is
returned as an EXCERPT, labelled in ``excerpts`` with its full length; ``work_read_text`` reads the
complete saved text in pages (offsets in Unicode code points, with a revision that detects a change
between pages). Nothing shortened is presented as the whole value.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Callable, Optional

from corpusfm.server.work import service as W
from corpusfm.server.work import store as S

log = logging.getLogger("corpusfm.work")

LIST_TEXT = 300
EXPLANATION_TEXT = 2000
MAX_PAGE = 50
MAX_WAYPOINTS = 25
MAX_OBJECTS = 200
MAX_SELECTED = 50
WAYPOINT_EXPLANATIONS = 3      # previews per waypoint in work_get; the rest are counted, not returned
RESULT_BYTES = 36_000          # below the MCP response backstop, which would cut a JSON result mid-string
MAX_EXPLANATIONS = 5           # one page of explanations in work_get_diff (2,000 chars each)
TEXT_FIELDS = ("scope", "goals", "explanation")
LIST_KINDS = ("explanation_objects", "matched_objects")
MAX_TEXT_PAGE = 24_000         # code points per work_read_text page, before the byte fit (ASCII ≈ 24 KB)

LOST_RESPONSE = ("If this call's result never arrives, its outcome is unknown: read Work first "
                 "(work_list / work_get) and only repeat it if the record is not there.")


class Refused(Exception):
    """The caller is not a named active CORPUSfm user (or lacks the connection to be one)."""


def _bounded(v: dict, fields: tuple, n: int) -> dict:
    """Long text fields become excerpts — the leading ``n`` code points, unmarked inside the value —
    each labelled in ``excerpts`` with its full length. The complete text is read with work_read_text."""
    out = dict(v)
    for f in fields:
        t = out.get(f)
        if isinstance(t, str) and len(t) > n:
            out[f] = t[:n]
            out.setdefault("excerpts", {})[f] = {"returned": n, "length": len(t),
                                                 "read_full": "work_read_text"}
    return out


def _list_ref(kind: str, checkout_id: str, **ids) -> dict:
    """Where the complete list is read: work_read_list with these arguments."""
    return {"tool": "work_read_list", "checkout_id": checkout_id, "list": kind,
            **{k: v for k, v in ids.items() if v}}


def _keep(item: dict, fields: tuple, n: int, ref: dict) -> None:
    """Keep the first ``n`` entries of each list field, counting what is withheld and naming the
    complete read path — a shortened list never looks complete."""
    total = item.get("objects_total", max(len(item.get(f) or []) for f in fields))
    if total <= n and "list_read_full" not in item:
        return
    for f in fields:
        if isinstance(item.get(f), list):
            item[f] = item[f][:n]
    item["objects_total"] = total
    item["objects_withheld"] = total - min(n, total)
    item["list_read_full"] = ref


def _shrink(item: dict, fields: tuple, ref: dict, too_big: Callable[[], bool]) -> None:
    """Halve ``item``'s lists (down to none) while the result is too big."""
    while too_big():
        n = max(len(item.get(f) or []) for f in fields)
        if n == 0:
            return
        _keep(item, fields, n // 2, ref)


def _explanation(e: dict, checkout_id: str, text: int = EXPLANATION_TEXT,
                 selected: int = MAX_SELECTED) -> dict:
    """An explanation with excerpted text and a bounded list of the objects it selects."""
    out = _bounded(e, ("text",), text)
    _keep(out, ("objects", "object_names"), selected,
          _list_ref("explanation_objects", checkout_id, explanation_id=out.get("id", "")))
    return out


def _saved_page(checkout_id: str, diff_id: str) -> str:
    try:
        from corpusfm.app.web.deployment import web_prefix
        prefix = web_prefix()
    except Exception:
        prefix = ""
    return f"{prefix}/api/work/checkouts/{checkout_id}/diffs/{diff_id}/view"


def _page(n, default: int, cap: int) -> int:
    try:
        return max(1, min(cap, int(n or default)))
    except (TypeError, ValueError):
        return default


def _off(n) -> int:
    try:
        return max(0, int(n or 0))
    except (TypeError, ValueError):
        return 0


def dumps(d: dict) -> str:
    return json.dumps(d, ensure_ascii=False, default=str)


def run(fn: Callable[[], dict], *, mutation: bool = False,
        inspect: Optional[Callable[[], dict]] = None) -> str:
    """Call ``fn`` and report its outcome truthfully (see the module docstring)."""
    from corpusfm.server.jobs.store import JobWorkUnavailable
    try:
        out = dumps({"ok": True, "outcome": "done", **(fn() or {})})
        if not mutation and len(out.encode("utf-8", "surrogatepass")) > RESULT_BYTES:
            return dumps({"ok": False, "outcome": "refused",
                          "error": f"This result would be {len(out.encode('utf-8', 'surrogatepass')):,} bytes, "
                                   f"over the {RESULT_BYTES:,}-byte Work result limit; ask for a smaller page."})
        return out
    except Refused as exc:
        return dumps({"ok": False, "outcome": "refused", "error": str(exc)})
    except W.WorkError as exc:
        return dumps({"ok": False, "outcome": "refused" if exc.status < 500 else "failed",
                      "error": str(exc)})
    except (S.WorkUnavailable, JobWorkUnavailable) as exc:
        return dumps({"ok": False, "outcome": "unavailable", "error": str(exc)})
    except Exception as exc:
        log.warning("work mcp: action failed", exc_info=True)
        err = str(exc) or type(exc).__name__
        if not mutation:
            return dumps({"ok": False, "outcome": "failed", "error": err})
        out = {"ok": False, "outcome": "unknown", "error": err,
               "next": "The action may or may not have been recorded. Examine the inspection (or read "
                       "Work) before repeating it; do not repeat it blindly."}
        if inspect is not None:
            try:
                out["inspection"] = inspect()
            except Exception as iexc:
                out["inspection"] = {"error": f"Work could not be read to check: {iexc}"}
        return dumps(out)


# ── Reads ─────────────────────────────────────────────────────────────────────

def list_work(be, actor: W.Actor, query: str, owner: str, status: str, page, per_page, offset=None) -> dict:
    status = {"closed": S.COMPLETE}.get(status or "", status or "")
    status = status if status in (S.OPEN, S.COMPLETE) else ""
    owner = (owner or "me").strip()
    everyone = owner == "all"
    owner_id = "" if owner in ("me", "all") else owner
    lim = _page(per_page, 25, MAX_PAGE)
    start = _off(offset) if offset is not None else ((_off(page) or 1) - 1) * lim
    res = W.search(be, actor, query or "", owner=owner_id, status=status, everyone=everyone or bool(owner_id),
                   per_page=lim, offset=start)
    items = []
    for it in res["items"]:
        it = {k: v for k, v in it.items() if k != "tracks"} if it.get("kind") == "checkout" else dict(it)
        if "status" in it:
            it["status"] = "closed" if it["status"] == S.COMPLETE else it["status"]
        it = _bounded(it, ("scope", "goals", "text"), LIST_TEXT)
        fields, ref = _item_lists(it, query)
        if fields:
            _keep(it, fields, MAX_SELECTED, ref)
        items.append(it)
    out = {"me": actor.id, "total": res["total"], "per_page": res["per_page"], "offset": start,
           "page": (_off(page) or 1) if offset is None else None, "items": items}

    def counts():
        out["next_offset"] = start + len(out["items"])
        out["items_withheld"] = max(0, res["total"] - out["next_offset"])
    counts()
    while _size(out) > RESULT_BYTES and len(out["items"]) > 1:          # whole items only
        out["items"] = out["items"][:-1]
        counts()
        out["page_reduced"] = ("Fewer items were returned to keep this result within the MCP size limit; "
                               "continue with offset=next_offset.")
    if out["items"]:                                           # one item alone too large: shorten its lists
        fields, ref = _item_lists(out["items"][0], query)
        if fields:
            _shrink(out["items"][0], fields, ref, lambda: _size(out) > RESULT_BYTES)
    return out


def _item_lists(it: dict, query: str) -> tuple[tuple, Optional[dict]]:
    if it.get("kind") == "explanation":
        return ("objects", "object_names"), _list_ref("explanation_objects", it["checkout_id"],
                                                      explanation_id=it.get("explanation_id"))
    if it.get("kind") == "diff":
        return ("matched_objects",), _list_ref("matched_objects", it["checkout_id"],
                                               diff_id=it.get("diff_id"), query=query)
    return (), None


def get_work(be, actor: W.Actor, checkout_id: str, waypoint_offset, waypoint_limit) -> dict:
    d = W.detail(be, checkout_id, actor)
    wps = list(reversed(d["waypoints"]))                     # newest first
    off, lim = _off(waypoint_offset), _page(waypoint_limit, 10, MAX_WAYPOINTS)
    shown = []
    for w in wps[off:off + lim]:
        w = dict(w)
        ex = w["explanations"]
        w["explanations"] = [_explanation(e, checkout_id, LIST_TEXT) for e in ex[:WAYPOINT_EXPLANATIONS]]
        w["explanations_total"] = len(ex)
        w["explanations_withheld"] = max(0, len(ex) - WAYPOINT_EXPLANATIONS)
        shown.append(w)
    co = _bounded(d["checkout"], ("scope", "goals"), EXPLANATION_TEXT)
    co["status"] = "closed" if co["status"] == S.COMPLETE else co["status"]
    pending = None
    if d["pending"]:
        pending = W.checkin_state(be, checkout_id, d["pending"]["id"])
    out = {"checkout": co, "is_owner": d["is_owner"], "can_change": d["can_change"],
           "can_run_jobs": d["can_run_jobs"], "track_states": d["track_states"],
           "baseline": d["baseline"], "pending_checkin": pending, "source": d["source"],
           "unfinished_deletion": d["unfinished_deletion"],
           "waypoints_total": len(wps), "waypoint_offset": off, "waypoints": shown,
           "waypoints_withheld": max(0, len(wps) - off - len(shown))}
    while _size(out) > RESULT_BYTES and len(out["waypoints"]) > 1:      # whole waypoints only
        out["waypoints"] = out["waypoints"][:-1]
        out["waypoints_withheld"] = len(wps) - off - len(out["waypoints"])
        out["page_reduced"] = "Fewer waypoints were returned to keep this result within the MCP size limit."
    too_big = lambda: _size(out) > RESULT_BYTES                                   # noqa: E731
    for w in out["waypoints"]:                    # one waypoint alone too large: shorten, then withhold
        for e in w["explanations"]:
            _shrink(e, ("objects", "object_names"),
                    _list_ref("explanation_objects", checkout_id, explanation_id=e.get("id")), too_big)
        while too_big() and w["explanations"]:
            w["explanations"] = w["explanations"][:-1]
            w["explanations_withheld"] = w["explanations_total"] - len(w["explanations"])
    return out


def _digest(v) -> str:
    return hashlib.sha256(dumps(v).encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _entry_part(entry: dict, index: int, eoff: int, rev: str, build: Callable[[dict], dict]) -> dict:
    """One bounded piece of a single entry too large for a result. The entry is carried as its JSON
    serialization (``encoding: json``), paged in Unicode code points; concatenating the pieces in order
    and parsing them gives the entry exactly. ``revision`` identifies the entry; a different one passed
    back is refused. ``build(part)`` places the piece in the caller's result."""
    text = dumps(entry)
    cur = _digest(entry)
    if rev and rev != cur:
        raise W.WorkError(f"Entry {index} changed after revision {rev}; it is now revision {cur}. "
                          f"Read it again from entry_offset 0.", 409)
    if eoff > len(text):
        raise W.WorkError(f"entry_offset {eoff} is past the end of entry {index} ({len(text)} characters).", 400)
    n = max(1, min(len(text) - eoff, RESULT_BYTES))

    def part(k: int) -> dict:
        done = eoff + k >= len(text)
        return {"index": index, "key": entry.get("key", ""), "encoding": "json",
                "unit": "unicode code points", "revision": cur, "length": len(text), "offset": eoff,
                "returned": k, "text": text[eoff:eoff + k], "complete": done,
                "next_entry_offset": None if done else eoff + k}
    res = build(part(n))
    while _size(res) > RESULT_BYTES and n > 1:
        n = max(1, n * 3 // 4)
        res = build(part(n))
    return res


def get_diff(be, checkout_id: str, diff_id: str, bucket: str, name: str, offset, limit,
             explanation_id: str, explanation_offset=0, explanation_limit=5,
             entry_offset=0, entry_revision: str = "") -> dict:
    eng = S.engine(be)
    d = W._diff_for(eng, checkout_id, diff_id)
    W._waypoint_of(eng, d)
    objs = W.saved_objects(be, checkout_id, diff_id)
    if bucket:
        objs = [o for o in objs if o.get("bucket") == bucket]
    if name:
        needle = name.lower()
        objs = [o for o in objs if needle in (o.get("name") or "").lower()]
    off, lim = _off(offset), _page(limit, 50, MAX_OBJECTS)
    expl = [e for e in S.explanations(eng, waypoint_id=d["WaypointId"]) if e.get("DiffId") == diff_id]
    out = {"diff": W._diff_summary(d), "waypoint_id": d["WaypointId"],
           "saved_page": _saved_page(checkout_id, diff_id),
           "objects_total": len(objs), "object_offset": off, "objects": objs[off:off + lim],
           "objects_withheld": max(0, len(objs) - off - len(objs[off:off + lim])),
           "explanations_total": len(expl)}
    eoff, elim = _off(explanation_offset), _page(explanation_limit, 5, MAX_EXPLANATIONS)
    out.update({"explanation_offset": eoff,
                "explanations": [_explanation(W._explanation_view(e), checkout_id)
                                 for e in expl[eoff:eoff + elim]],
                "explanations_withheld": max(0, len(expl) - eoff - elim)})
    if explanation_id:
        e = W._explanation(eng, checkout_id, explanation_id)
        if e.get("DiffId") != diff_id:
            raise W.WorkError("That explanation belongs to another Diff.", 404)
        out["explanation"] = _explanation(W._explanation_view(e), checkout_id, EXPLANATION_TEXT, MAX_OBJECTS)
    out["next_offset"] = off + len(out["objects"])
    out["next_entry_offset"] = None
    part_from = _off(entry_offset)
    if part_from or entry_revision:                       # continuing inside one oversized object
        if off >= len(objs):
            raise W.WorkError(f"There is no object at offset {off}.", 400)
        return _fit(out, objs, off, checkout_id, part_from=part_from, part_rev=entry_revision)
    return _fit(out, objs, off, checkout_id)


def _size(d: dict) -> int:
    """Encoded size, plus room for the ``ok``/``outcome`` envelope ``run`` adds."""
    return len(dumps(d).encode("utf-8", "surrogatepass")) + 64


def _fit(out: dict, objs: list, off: int, checkout_id: str = "", *, part_from: Optional[int] = None,
         part_rev: str = "") -> dict:
    """Keep the result under RESULT_BYTES with whole items only: fewer objects (at least one), then
    fewer explanations, then shorter selection lists on the requested explanation. An object that still
    cannot fit whole — or one already being read in pieces (``part_from``) — is returned as an
    ``object_part`` (see ``_entry_part``); the page then holds no whole objects and ``next_offset`` /
    ``next_entry_offset`` say where the read continues. Offsets and withheld counts stay exact."""
    too_big = lambda: _size(out) > RESULT_BYTES                                   # noqa: E731
    reduced = "Fewer items were returned to keep this result within the MCP size limit."

    def set_objects(n: int) -> None:
        out["objects"] = out["objects"][:n]
        out["objects_withheld"] = max(0, len(objs) - off - n)
        out["next_offset"] = off + n
        out["page_reduced"] = reduced
    if part_from is not None:
        set_objects(0)
    while too_big() and len(out["objects"]) > 1:
        set_objects(max(1, len(out["objects"]) - max(1, len(out["objects"]) // 4)))
    while too_big() and out["explanations"]:
        out["explanations"] = out["explanations"][:-1]
        out["explanations_withheld"] = out["explanations_total"] - out["explanation_offset"] - len(out["explanations"])
        out["page_reduced"] = reduced
    if out.get("explanation"):
        e = out["explanation"]
        _shrink(e, ("objects", "object_names"),
                _list_ref("explanation_objects", checkout_id, explanation_id=e.get("id")), too_big)
    if part_from is None and too_big() and out["objects"]:
        part_from = 0
        set_objects(0)
    if part_from is None:
        return out

    def build(part: dict) -> dict:
        done = part["complete"]
        return {**out, "objects": [], "object_part": part,
                "next_offset": off + 1 if done else off,
                "next_entry_offset": None if done else part["next_entry_offset"],
                "objects_withheld": len(objs) - off - (1 if done else 0)}
    return _entry_part(objs[off], off, part_from, part_rev, build)


def revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def read_text(be, checkout_id: str, field: str, explanation_id: str, offset, limit, rev: str) -> dict:
    """One page of a saved Scope, Goal or explanation text. Offsets and lengths count Unicode code
    points, so a page never splits an encoded character and the pages concatenate to the exact saved
    text. ``revision`` identifies the text read; pass it back on the next page and a change between
    pages is refused rather than stitched together."""
    field = (field or "").strip().lower()
    if field not in TEXT_FIELDS:
        raise W.WorkError("field must be scope, goals or explanation.", 400)
    eng = S.engine(be)
    out = {"checkout_id": checkout_id, "field": field}
    if field == "explanation":
        if not explanation_id:
            raise W.WorkError("Pass the explanation_id to read an explanation.", 400)
        e = W._explanation(eng, checkout_id, explanation_id)
        W._waypoint_of(eng, e)
        text = e.get("Text", "")
        out["explanation_id"] = explanation_id
    else:
        text = W._checkout(eng, checkout_id).get("Scope" if field == "scope" else "Goals", "")
    text = text or ""
    cur = revision(text)
    if rev and rev != cur:
        raise W.WorkError(f"This text changed after revision {rev}; it is now revision {cur} "
                          f"({len(text)} characters). Read it again from offset 0.", 409)
    off = _off(offset)
    if off > len(text):
        raise W.WorkError(f"offset {off} is past the end of the text ({len(text)} characters).", 400)
    end = min(len(text), off + _page(limit, MAX_TEXT_PAGE, MAX_TEXT_PAGE))
    out.update({"revision": cur, "unit": "unicode code points", "length": len(text), "offset": off})

    def page(e: int) -> dict:
        return {**out, "returned": e - off, "next_offset": e, "complete": e == len(text),
                "text": text[off:e]}
    res = page(end)
    while _size(res) > RESULT_BYTES and end - off > 1:          # escaped text can outgrow its length
        end = off + max(1, (end - off) * 3 // 4)
        res = page(end)
    return res


def read_list(be, checkout_id: str, kind: str, explanation_id: str, diff_id: str, query: str,
              offset, limit, rev: str, entry_offset=0) -> dict:
    """One page of a complete stored list: an explanation's selected objects (``key`` + ``name``), or
    the changed-object names a search ``query`` matched in a saved Diff. Pages hold whole entries only;
    ``revision`` refuses a page from a changed list. An entry too large for any result is returned in
    pieces (``entry_part``, see ``_entry_part``); the list is complete only after its last piece."""
    kind = (kind or "").strip().lower()
    eng = S.engine(be)
    if kind == "explanation_objects":
        if not explanation_id:
            raise W.WorkError("Pass the explanation_id whose selected objects to read.", 400)
        e = W._explanation(eng, checkout_id, explanation_id)
        W._waypoint_of(eng, e)
        keys, names = e.get("Objects") or [], e.get("ObjectNames") or []
        entries = [{"key": k, "name": names[i] if i < len(names) else ""} for i, k in enumerate(keys)]
        where = {"explanation_id": explanation_id}
    elif kind == "matched_objects":
        needle = S.search_text(query)
        if not diff_id or not needle:
            raise W.WorkError("Pass the diff_id and the search query whose matches to read.", 400)
        d = W._diff_for(eng, checkout_id, diff_id)
        W._waypoint_of(eng, d)
        entries = [{"name": n} for n in W._matching_names(d, needle)]
        where = {"diff_id": diff_id, "query": query}
    else:
        raise W.WorkError("list must be explanation_objects or matched_objects.", 400)
    cur = hashlib.sha256(dumps(entries).encode("utf-8", "surrogatepass")).hexdigest()[:32]
    if rev and rev != cur:
        raise W.WorkError(f"This list changed after revision {rev}; it is now revision {cur} "
                          f"({len(entries)} entries). Read it again from offset 0.", 409)
    off = _off(offset)
    if off > len(entries):
        raise W.WorkError(f"offset {off} is past the end of the list ({len(entries)} entries).", 400)
    out = {"checkout_id": checkout_id, "list": kind, **where, "revision": cur, "total": len(entries),
           "offset": off}

    def page(n: int) -> dict:
        return {**out, "entries": entries[off:off + n], "next_offset": off + n, "next_entry_offset": None,
                "withheld": len(entries) - off - n, "complete": off + n == len(entries)}

    def build(part: dict) -> dict:
        done = part["complete"]
        nxt = off + 1 if done else off
        return {**out, "entries": [], "entry_part": part, "next_offset": nxt,
                "next_entry_offset": None if done else part["next_entry_offset"],
                "withheld": len(entries) - nxt, "complete": done and nxt == len(entries)}
    eoff = _off(entry_offset)
    if eoff:
        if off >= len(entries):
            raise W.WorkError(f"There is no entry at offset {off}.", 400)
        return _entry_part(entries[off], off, eoff, "", build)
    n = min(len(entries) - off, _page(limit, MAX_OBJECTS, MAX_OBJECTS))
    res = page(n)
    while _size(res) > RESULT_BYTES and n > 1:
        n = max(1, n * 3 // 4)
        res = page(n)
    if _size(res) > RESULT_BYTES:                         # one entry alone is too large: read it in pieces
        return _entry_part(entries[off], off, 0, "", build)
    return res


# ── Lost-response inspection ──────────────────────────────────────────────────

def inspect_created(be, actor: W.Actor, artifact_uuids: list[str], since: str) -> dict:
    eng = S.engine(be)
    want = list(dict.fromkeys(a for a in artifact_uuids if a))
    found = [{"checkout_id": c["id"], "title": W.checkout_title(c), "created_at": c.get("CreatedAt", "")}
             for c in S.checkouts(eng, owner=actor.id)
             if c.get("CreatedAt", "") >= since
             and [t["opening"].get("uuid") for t in c.get("Tracks", [])] == want]
    return {"matching_checkouts_created_since_call": found,
            "reading": ("A checkout matching this request now exists; it is probably this call's."
                        if found else "No matching checkout exists; the create did not land.")}


def inspect_checkin(be, checkout_id: str) -> dict:
    ck = S.unfinished_checkin(S.engine(be), checkout_id)
    if ck is None:
        return {"unfinished_checkin": None, "reading": "No check-in is pending on this checkout."}
    return {"unfinished_checkin": W.checkin_state(be, checkout_id, ck["id"]),
            "reading": "A check-in is pending on this checkout; it may be this call's. Read it before "
                       "starting another."}
