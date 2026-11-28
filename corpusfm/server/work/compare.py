"""Record a check-in's Diffs once, then publish its waypoint (packet 1423).

Each track compares its offered artifact with its artifact at the immediately preceding waypoint, using
the same prepared comparison the standalone Diff builds (``diff.prepare_diff``). The complete prepared
views, the rendered self-contained Diff page and a whole-object index are saved on the Diff record's own
containers. Reading a recorded Diff later never loads an artifact or recomputes anything.

``compare_checkin_job`` is self-contained so it can run in the generation process pool: it reads the
check-in, writes the Diff records, verifies them, and only then marks the check-in complete. Any failure
leaves the check-in failed with the actual error and removes the Diff records it wrote; no partial set
of Diffs is ever published as a waypoint.
"""
from __future__ import annotations

import logging

from corpusfm.server.work import store as S

log = logging.getLogger("corpusfm.work")

_BUCKETS = ("added", "removed", "changed", "unaligned")
_ENTRY_KEYS = ("name", "kind", "table", "table_a", "context", "side", "reason", "id_a", "id_b",
               "addr_a", "addr_b", "renamed")


class MissingEvidence(RuntimeError):
    """A comparison input is no longer in the catalog."""


def object_index(views: dict) -> list[dict]:
    """Every whole object a recorded Diff shows, across its prepared alignment views. Keys are assigned
    once, here, and are unique within this Diff: ``<mode>:<n>``. They are not identities across Diffs."""
    out: list[dict] = []
    for mode, data in views.items():
        n = 0
        for sec in data.get("sections", []):
            groups = [(None, sec)] + [(t.get("name", ""), t) for t in sec.get("tables", []) or []]
            for table_name, holder in groups:
                for bucket in _BUCKETS:
                    for e in holder.get(bucket, []) or []:
                        n += 1
                        entry = {"key": f"{mode}:{n}", "mode": mode, "section": sec.get("key", ""),
                                 "section_label": sec.get("label", ""), "bucket": bucket}
                        entry.update({k: e[k] for k in _ENTRY_KEYS if e.get(k) not in (None, "", False)})
                        if table_name is not None and "table" not in entry:
                            entry["table"] = table_name
                        out.append(entry)
    return out


def counts(views: dict) -> dict:
    return {mode: {"total": int(d["metadata"].get("total", 0)),
                   "unaligned": int(d["metadata"].get("unaligned", 0))}
            for mode, d in views.items()}


def _meta_or_missing(backend, ref: dict, role: str, track_label: str):
    meta = backend.get_artifact_meta(ref.get("uuid", "")) if ref.get("uuid") else None
    if meta is None:
        raise MissingEvidence(
            f"{track_label}: the {role} artifact {describe(ref)} is no longer in the catalog.")
    if not getattr(meta, "is_schema", False):
        raise MissingEvidence(f"{track_label}: the {role} artifact {describe(ref)} is not a comparable "
                              "schema artifact.")
    return meta


def describe(ref: dict) -> str:
    label = ref.get("file_name") or ref.get("name") or "(unnamed)"
    ts = ref.get("timestamp") or ""
    return f"{label} {ts} ({ref.get('uuid', '')})".replace("  ", " ")


def check_inputs(backend, tracks: list[dict]) -> list[str]:
    """Missing comparison inputs, named. Empty means every non-carried track can be compared."""
    problems: list[str] = []
    for t in tracks:
        if t.get("mode") == "carry":
            continue
        for role, ref in (("predecessor", t.get("previous") or {}), ("offered", t.get("offered") or {})):
            try:
                _meta_or_missing(backend, ref, role, t.get("label", t.get("track_id", "")))
            except MissingEvidence as exc:
                problems.append(str(exc))
    return problems


def record_track_diff(backend, eng, checkin: dict, track: dict, syntax_palettes=None) -> dict:
    """Build and save one track's recorded Diff. Returns the written Diff row."""
    from corpusfm.core.comparator import ALIGN_ID
    from corpusfm.extensions.export.contracts import ArtifactDiffInput
    from corpusfm.extensions.export.diff import prepare_diff, render_prepared_diff

    label = track.get("label", track.get("track_id", ""))
    prev, off = track.get("previous") or {}, track.get("offered") or {}
    diff_id = S.new_id()
    row = {"Type": S.DIFF, "Owner": checkin["Owner"], "CheckoutId": checkin["CheckoutId"],
           "WaypointId": checkin["id"], "TrackId": track["track_id"], "TrackLabel": label,
           "A": prev, "B": off, "Carried": track.get("mode") == "carry",
           "Format": S.BUNDLE_FORMAT, "ComparedAt": S.now(), "OrderKey": S.now()}
    if row["Carried"]:
        row.update({"Counts": {}, "ObjectCount": 0,
                    "SearchText": S.search_text(prev.get("file_name"), prev.get("name"))})
        return S.create(eng, diff_id, row)
    meta_a = _meta_or_missing(backend, prev, "predecessor", label)
    meta_b = _meta_or_missing(backend, off, "offered", label)
    art_a = backend.load_artifact(prev["uuid"])
    art_b = backend.load_artifact(off["uuid"])
    prepared = prepare_diff(ArtifactDiffInput(artifact_a=art_a, artifact_b=art_b, meta_a=meta_a,
                                              meta_b=meta_b, alignment=ALIGN_ID))
    html = render_prepared_diff(prepared, syntax_palettes=syntax_palettes)
    index = object_index(prepared["views"])
    import corpusfm
    names = sorted({e.get("name", "") for e in index} - {""})
    row.update({
        "Counts": counts(prepared["views"]), "ObjectCount": len(index), "ObjectNames": names,
        "Build": {"a": art_a.provenance.corpusfm_build or "", "b": art_b.provenance.corpusfm_build or "",
                  "app": corpusfm.__version__},
        "SearchText": S.search_text(prev.get("file_name"), off.get("file_name"),
                                    prev.get("name"), off.get("name"), names),
    })
    S.create(eng, diff_id, row)
    try:
        S.put_json_blob(eng, diff_id, S.COMPARISON,
                        {"format": S.BUNDLE_FORMAT, "initial": prepared["initial"],
                         "filenames": prepared["filenames"], "views": prepared["views"], "html": html})
        S.put_json_blob(eng, diff_id, S.OBJECT_INDEX, index)
        # Verify before the waypoint can advertise it: a saved Diff that cannot be read back is not saved.
        if S.get_json_blob(eng, diff_id, S.OBJECT_INDEX) is None or not eng.blob_exists(S.TBL, diff_id, S.COMPARISON):
            raise RuntimeError(f"{label}: the recorded Diff could not be read back after writing.")
    except Exception:
        # The caller can only track completed Diff records. If either container write fails after
        # record creation, remove this record here rather than leaving an orphan on retry.
        try:
            S.delete(eng, diff_id)
        except Exception:
            log.warning("work: could not remove incomplete Diff record %s", diff_id, exc_info=True)
        raise
    return {**row, "id": diff_id}


def compare_checkin(backend, checkin_id: str, claim: str, syntax_palettes=None) -> dict:
    """Record every track's Diff, then publish the waypoint. Returns ``{"ok", "error"}``."""
    eng = S.engine(backend)
    ck = S.get(eng, checkin_id, S.CHECKIN)
    if ck is None or ck.get("Status") != S.COMPARING or ck.get("Claim") != claim:
        return {"ok": False, "error": "This check-in is no longer waiting for its comparison."}
    written: list[str] = []
    try:
        # An interrupted earlier attempt (restart mid-comparison, or a failed cleanup) can leave Diffs
        # under this check-in. This claim is the only one allowed to publish, so they are stale by
        # definition — and every one must be gone before anything new is recorded.
        for d in S.diffs(eng, waypoint_id=checkin_id):
            try:
                S.delete(eng, d["id"])
            except Exception as exc:
                raise RuntimeError(f"A Diff left by an earlier attempt ({d['id']}) could not be removed, "
                                   f"so this check-in was not compared: {exc}") from exc
        problems = check_inputs(backend, ck["Tracks"])
        if problems:
            raise MissingEvidence(" ".join(problems))
        diff_ids = {}
        for t in ck["Tracks"]:
            d = record_track_diff(backend, eng, ck, t, syntax_palettes=syntax_palettes)
            written.append(d["id"])
            diff_ids[t["track_id"]] = d["id"]
        # Publish only if nothing moved underneath: the same claim, the same predecessor.
        fresh = S.get(eng, checkin_id, S.CHECKIN)
        if fresh is None or fresh.get("Claim") != claim or fresh.get("Status") != S.COMPARING:
            raise _Superseded("The check-in was cancelled while its Diffs were being recorded.")
        latest = S.waypoints(eng, ck["CheckoutId"])
        latest_id = latest[-1]["id"] if latest else ""
        if latest_id != (ck.get("Predecessor") or ""):
            raise RuntimeError("The checkout's latest waypoint changed while this check-in was being "
                               "compared; it was not published.")
        for t in fresh["Tracks"]:
            t["diff_id"] = diff_ids[t["track_id"]]
        fresh.update({"Status": S.COMPLETE, "CompletedAt": S.now(), "OrderKey": S.now(), "Error": "",
                      "Claim": ""})
        S.update(eng, fresh)
        return {"ok": True, "error": ""}
    except _Superseded as exc:
        _discard(eng, written)
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        log.warning("work: check-in %s comparison failed", checkin_id, exc_info=True)
        _discard(eng, written)
        msg = str(exc) or type(exc).__name__
        try:
            cur = S.get(eng, checkin_id, S.CHECKIN)
            if cur is not None and cur.get("Claim") == claim:
                cur.update({"Status": S.FAILED, "Error": msg, "Claim": ""})
                S.update(eng, cur)
        except Exception:
            log.warning("work: could not record the failure of check-in %s", checkin_id, exc_info=True)
        return {"ok": False, "error": msg}


class _Superseded(RuntimeError):
    pass


def _discard(eng, keys: list[str]) -> None:
    for k in keys:
        try:
            S.delete(eng, k)
        except Exception:
            log.warning("work: could not remove unpublished Diff record %s", k, exc_info=True)


def compare_checkin_job(checkin_id: str, claim: str, syntax_palettes: object = None) -> dict:
    """Process-pool entry point (picklable args; imports nothing from the web app)."""
    try:
        from corpusfm.storage import get_backend
        return compare_checkin(get_backend(), checkin_id, claim, syntax_palettes=syntax_palettes)
    except Exception as exc:
        return {"ok": False, "error": str(exc) or type(exc).__name__}
