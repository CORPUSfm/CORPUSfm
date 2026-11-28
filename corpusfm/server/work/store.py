"""WORK records (packet 1423) — checkouts, check-in waypoints, recorded Diffs and explanations.

One Type-discriminated table (logical ``WORK``). Artifacts are referenced by their catalog UUID plus a
saved label snapshot, never copied: catalog pruning, deletion and re-ingestion act on the artifact,
and these records keep what was observed when they were written. A recorded Diff's saved comparison
and its selectable object index ride the record's own containers; ordinary list reads never load them.
"""
from __future__ import annotations

import gzip
import json
import re
import uuid as _uuidlib
from datetime import datetime, timezone
from typing import Optional

TBL = "WORK"

CHECKOUT, CHECKIN, DIFF, EXPLANATION = "checkout", "checkin", "diff", "explanation"

OPEN, COMPLETE = "open", "complete"                       # checkout status (COMPLETE is shown as "Closed")
PENDING, COMPARING, FAILED = "pending", "comparing", "failed"   # check-in status (+ COMPLETE)
UNFINISHED = (PENDING, COMPARING, FAILED)
# A checkout or waypoint being deleted (packet 1470). Set before any of its records are removed, so an
# interrupted deletion leaves it hidden from history and search; the owner finishes it from the page.
DELETING = "deleting"

COMPARISON = "ComparisonData"
OBJECT_INDEX = "ObjectIndex"

BUNDLE_FORMAT = 1


class WorkUnavailable(RuntimeError):
    """No storage engine — work records cannot be read or written."""


def engine(backend=None):
    if backend is None:
        from corpusfm.storage import get_backend
        backend = get_backend()
    eng = getattr(backend, "engine", None)
    if eng is None:
        raise WorkUnavailable("Work records need a storage engine.")
    return eng


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id() -> str:
    return str(_uuidlib.uuid4())


def search_text(*parts) -> str:
    """Compact normalized text for the approved search (lowercase, single spaces)."""
    flat: list = []
    for p in parts:
        if isinstance(p, (list, tuple, set)):
            flat.extend(str(x) for x in p if x)
        elif p:
            flat.append(str(p))
    return re.sub(r"\s+", " ", " ".join(flat)).strip().lower()


def artifact_ref(meta) -> dict:
    """What a work record keeps about a catalog artifact: its address plus the labels and provenance
    needed to describe it after it is gone. Never the artifact itself."""
    return {
        "uuid": getattr(meta, "uuid", "") or "",
        "file_name": getattr(meta, "file_name", "") or "",
        "name": getattr(meta, "name", "") or "",
        "timestamp": getattr(meta, "timestamp", "") or "",
        "root_uuid": getattr(meta, "root_uuid", "") or "",
        "job_uuid": getattr(meta, "job_uuid", "") or "",
        "run_uuid": getattr(meta, "run_uuid", "") or "",
        "origin": getattr(meta, "origin", "") or "",
        "artifact_type": getattr(meta, "artifact_type", "") or "",
    }


# ── reads ─────────────────────────────────────────────────────────────────────

def get(eng, key: str, kind: Optional[str] = None) -> Optional[dict]:
    if not key:
        return None
    rows = eng.get_by_keys(TBL, [key])
    for r in rows:
        if kind is None or r.jor.get("Type") == kind:
            return {**r.jor, "id": r.key}
    return None


def _rows(eng, **eq) -> list[dict]:
    return [{**r.jor, "id": r.key} for r in eng.list_where(TBL, eq=eq)]


def checkouts(eng, *, owner: str = "", status: str = "") -> list[dict]:
    eq = {"Type": CHECKOUT}
    if owner:
        eq["Owner"] = owner
    if status:
        eq["Status"] = status
    out = _rows(eng, **eq)
    out.sort(key=lambda r: r.get("UpdatedAt", ""), reverse=True)
    return out


def checkins(eng, checkout_id: str) -> list[dict]:
    out = _rows(eng, Type=CHECKIN, CheckoutId=checkout_id)
    out.sort(key=lambda r: (r.get("Sequence") or 0, r.get("CreatedAt", "")))
    return out


def waypoints(eng, checkout_id: str) -> list[dict]:
    return [c for c in checkins(eng, checkout_id) if c.get("Status") == COMPLETE]


def deleting_waypoints(eng, checkout_id: str) -> list[dict]:
    return [c for c in checkins(eng, checkout_id) if c.get("Status") == DELETING]


def records_of(eng, checkout_id: str) -> list[dict]:
    """Every WORK record of one checkout, the checkout itself included."""
    return _rows(eng, CheckoutId=checkout_id) if checkout_id else []


def unfinished_checkin(eng, checkout_id: str) -> Optional[dict]:
    for c in checkins(eng, checkout_id):
        if c.get("Status") in UNFINISHED:
            return c
    return None


def diffs(eng, *, checkout_id: str = "", waypoint_id: str = "") -> list[dict]:
    eq = {"Type": DIFF}
    if waypoint_id:
        eq["WaypointId"] = waypoint_id
    elif checkout_id:
        eq["CheckoutId"] = checkout_id
    return _rows(eng, **eq)


def explanations(eng, *, checkout_id: str = "", waypoint_id: str = "") -> list[dict]:
    eq = {"Type": EXPLANATION}
    if waypoint_id:
        eq["WaypointId"] = waypoint_id
    elif checkout_id:
        eq["CheckoutId"] = checkout_id
    out = _rows(eng, **eq)
    out.sort(key=lambda r: r.get("CreatedAt", ""))
    return out


# ── writes ────────────────────────────────────────────────────────────────────

def _jor(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "id"}


def create(eng, key: str, row: dict) -> dict:
    written = eng.create(TBL, key, _jor(row))
    if written is None:
        raise RuntimeError("Storage did not return the written work record.")
    return {**_jor(row), "id": key}


def update(eng, row: dict) -> dict:
    written = eng.update(TBL, row["id"], _jor(row))
    if written is None:
        raise RuntimeError("The work record no longer exists.")
    return row


def delete(eng, key: str) -> None:
    eng.delete(TBL, key)


def delete_owner(eng, owner_id: str) -> int:
    """Remove every work record an account owns (the account-deletion cascade). Containers go with
    their records. Artifacts, Jobs and other owners' records are untouched."""
    if not owner_id:
        return 0
    n = 0
    for r in eng.list_where(TBL, eq={"Owner": owner_id}):
        eng.delete(TBL, r.key)
        n += 1
    return n


# ── saved comparison containers ───────────────────────────────────────────────

def _encrypt_on() -> bool:
    try:
        from corpusfm.app.app_config import load_app_config
        return bool(load_app_config().encrypt_blobs)
    except Exception:
        return False


def put_json_blob(eng, key: str, field: str, payload) -> None:
    from corpusfm.core.crypto import encode_blob
    raw = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"), compresslevel=6)
    eng.blob_put(TBL, key, field, encode_blob(raw, encrypt_on=_encrypt_on()))


def get_json_blob(eng, key: str, field: str):
    """The saved payload, or ``None`` when the container is empty. Callers report ``None`` as missing
    evidence; nothing here regenerates it."""
    from corpusfm.core.crypto import decode_blob
    raw = eng.blob_get(TBL, key, field)
    if not raw:
        return None
    data = decode_blob(raw)
    if data[:2] != b"\x1f\x8b":
        return None
    return json.loads(gzip.decompress(data).decode("utf-8"))
