"""Search-index format upgrade: startup removal of an incompatible index + deliberate re-index (packet 1478).

A format change (schema 3/4 → 5) changes object identity and the embedded text. Developer decision
(2026-11-20, superseding the earlier automatic queue handoff): rather than convert old vectors, startup
REMOVES an actually incompatible index through the index's own supported schema reset and
QUEUES NOTHING. A dismissible toast then offers one deliberate action, *Re-index all artifacts*, which
queues every eligible library artifact from its stored ArtifactData; the user may instead dismiss it and
select artifacts in Artifacts as usual.

Durable state, box-shared, beside the index (``index_upgrade.json``)::

    {v: 2, event, from_schema, to_schema, detected_at, state, error, removed_at, acked,
     reindex: {state, submitted: [uuid], queued, already_queued, skipped, error, at} | null}

``state``: ``removing`` (intent written BEFORE the reset) · ``removed`` (the reset is confirmed — the only
state the toast reports) · ``failed`` (the reset refused; the old vectors may remain, nothing is claimed).
A ``removing``/``failed`` record is settled at the next startup from the store itself. A record without
``v: 2`` was written by the automatic-handoff build and is never shown or acted on.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid as uuidlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("corpusfm.index_upgrade")

_STATE_FILE = "index_upgrade.json"
_LOCK_FILE = "index_upgrade.lock"
_VERSION = 2
_lock = threading.Lock()
_reindex_busy = threading.Lock()


class UpgradeStateError(Exception):
    """The upgrade record could not be read or written — unknown, never 'nothing to report'."""


class ReindexRefused(Exception):
    """The re-index action does not apply (stale event, busy, no provider). ``status`` is the HTTP code."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_config():
    from corpusfm.app.app_config import load_app_config
    return load_app_config()


def _open_index(cfg):
    # The live singleton when a provider is configured (so no other cached handle goes stale), else the
    # stored store opened without an embedder. Neither makes an inference call.
    from corpusfm.server.ai.vector_index import get_stored_index
    return get_stored_index(cfg)


def _read(index_dir: Path) -> Optional[dict]:
    try:
        raw = (index_dir / _STATE_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise UpgradeStateError(f"the index upgrade record could not be read: {exc}") from exc
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise UpgradeStateError("the index upgrade record is malformed") from exc
    if not isinstance(value, dict) or not value.get("event"):
        raise UpgradeStateError("the index upgrade record is malformed")
    return value


def _current(record: Optional[dict]) -> bool:
    return bool(record) and record.get("v") == _VERSION


def _write(index_dir: Path, record: dict) -> None:
    from corpusfm.server.ai.vector_index import _write_json_atomic
    _write_json_atomic(index_dir / _STATE_FILE, record)


def _file_lock(index_dir: Path):
    from filelock import FileLock
    return FileLock(str(index_dir / _LOCK_FILE), timeout=30)


def _event(prior: Optional[str], state: str) -> dict:
    from corpusfm.server.ai.vector_index import _INDEX_SCHEMA_VERSION
    return {"v": _VERSION, "event": uuidlib.uuid4().hex, "from_schema": prior,
            "to_schema": _INDEX_SCHEMA_VERSION, "detected_at": _now(), "state": state, "error": None,
            "removed_at": None, "acked": False, "reindex": None}


def _covers(record: Optional[dict], crumb: dict) -> bool:
    """Whether an existing record (of either build) already accounts for this format reset."""
    return bool(record) and record.get("from_schema") == crumb.get("from_schema") \
        and record.get("to_schema") == crumb.get("to_schema")


def reconcile(backend=None) -> dict:
    """Remove an actually incompatible index, or settle an earlier attempt. NEVER writes a queue record.

    A current-format store is never reset — whatever old record, owed ledger or breadcrumb sits beside
    it. ``backend`` is accepted for the startup call shape and unused: nothing here touches storage.
    Returns the current v2 record, or ``{}``."""
    from corpusfm.server.ai.vector_index import _INDEX_SCHEMA_VERSION
    cfg = _load_config()
    idx = _open_index(cfg)
    if idx is None:
        _publish(None)
        return {}                                           # no stored index at all (fresh install)
    index_dir = idx.index_dir
    with _lock, _file_lock(index_dir):
        record = _read(index_dir)
        if idx.rebuild_pending():
            prior = idx.stored_schema()
            if not (_current(record) and record["state"] in ("removing", "failed")
                    and record.get("from_schema") == prior):
                record = _event(prior, "removing")
            else:
                record.update(state="removing", error=None)
            _write(index_dir, record)                       # intent durable BEFORE destruction
            try:
                idx.drop_incompatible()
                confirmed = not idx.rebuild_pending() and idx.stored_schema() == _INDEX_SCHEMA_VERSION
            except Exception as exc:
                log.warning("index upgrade: the incompatible search index could not be removed",
                            exc_info=True)
                record.update(state="failed", error=str(exc) or type(exc).__name__)
                _try_write(index_dir, record)
                _publish(None)
                return record
            if not confirmed:
                record.update(state="failed", error="the search index still holds an incompatible format")
                _try_write(index_dir, record)
                _publish(None)
                return record
            record.update(state="removed", removed_at=_now(), error=None)
            _write(index_dir, record)    # a failure here leaves "removing": settled at the next startup
        elif _current(record) and record["state"] in ("removing", "failed"):
            # The store is no longer incompatible: an interrupted removal, or another writer's own
            # schema reset, already removed the old vectors. Report that — destroy nothing.
            record.update(state="removed", removed_at=record.get("removed_at") or _now(), error=None)
            _write(index_dir, record)
        elif not _current(record):
            crumb = idx.format_reset_breadcrumb()
            if not crumb or crumb.get("to_schema") != _INDEX_SCHEMA_VERSION or _covers(record, crumb):
                # Fresh, current, or already accounted for (the automatic-handoff build's own record
                # is acknowledged by never being shown). Nothing to report, nothing written — and
                # no stale in-memory hint may keep the poll asking.
                _publish(None)
                return {}
            # A queue worker reached the index's own schema reset before this ran: the old index IS
            # removed, by its reset, and what it has since published is kept.
            record = _event(crumb.get("from_schema"), "removed")
            record.update(removed_at=crumb.get("at") or _now(), cause="worker_reset")
            _write(index_dir, record)
        _publish(record)
        return record


def _try_write(index_dir: Path, record: dict) -> None:
    try:
        _write(index_dir, record)
    except Exception:
        log.warning("index upgrade: the outcome could not be recorded", exc_info=True)


def reconcile_at_startup(backend) -> None:
    """Startup edge entry: never raises, never enqueues, never calls a provider."""
    try:
        record = reconcile(backend)
        if record:
            log.info("index upgrade: %s", record.get("state"))
    except Exception:
        log.warning("index upgrade reconciliation failed; it will be retried at the next startup",
                    exc_info=True)


# ── read-only notice ─────────────────────────────────────────────────────────────────────────────────

def notice() -> dict:
    """The toast payload, or ``{}``. READ-ONLY: one record read and a configuration predicate; never
    opens the index, resets, deletes, enqueues or writes. Only a CONFIRMED removal is reported."""
    cfg = _load_config()
    from corpusfm.server.ai.vector_index import has_embedding_configured, resolve_index_dir
    record = _read(resolve_index_dir(cfg))
    if not _current(record) or record.get("acked") or record.get("state") != "removed":
        return {}
    can = bool(has_embedding_configured(cfg))
    r = record.get("reindex") or {}
    return {"event": record["event"], "state": "removed", "from_schema": record.get("from_schema"),
            "to_schema": record.get("to_schema"), "can_reindex": can,
            "reindex": r or None, "text": notice_text(r, can)}


def notice_text(r: dict, can_reindex: bool) -> str:
    text = ("The previous search index was removed because its format was incompatible with this update. "
            "Previously indexed content needs indexing again to be searchable. This update queued no "
            "re-index of its own.")
    if r.get("state") == "partial":
        accepted = (r.get("queued") or 0) + (r.get("already_queued") or 0)
        text += (f" Re-indexing stopped partway ({accepted} accepted: {r.get('error') or 'storage error'});"
                 " running it again submits only what was not accepted.")
    elif can_reindex:
        text += " Re-index all artifacts now, or dismiss this and choose artifacts to index in Artifacts."
    else:
        text += " Configure an embedding provider in Settings, then index artifacts from Artifacts."
    return text


# The unacknowledged event id, published by reconcile/acknowledge/reindex in this ONE web process
# (deployment invariant 3), so the notification poll learns of it with no file or storage read.
_pending: dict = {"event": None}


def _publish(record: Optional[dict]) -> None:
    show = _current(record) and record.get("state") == "removed" and not record.get("acked")
    _pending["event"] = record["event"] if show else None


def pending_event() -> Optional[str]:
    return _pending["event"]


def acknowledge(event: str) -> bool:
    """Acknowledge ONE event, box-wide. Returns whether the named event was the current one."""
    cfg = _load_config()
    from corpusfm.server.ai.vector_index import resolve_index_dir
    index_dir = resolve_index_dir(cfg)
    with _lock, _file_lock(index_dir):
        record = _read(index_dir)
        if not _current(record) or record.get("event") != event:
            return False
        if not record.get("acked"):
            record["acked"] = True
            _write(index_dir, record)
        _publish(record)
        return True


# ── the deliberate re-index (explicit click only) ──────────────────────────────────────────────────

def _eligible(backend) -> tuple[list, int]:
    """(indexable library uuids, ineligible count) from ONE strict STORAGE read — every visible
    artifact, whether or not it was ever indexed and whether or not it kept its source XML. Deleted
    records are absent. Raises when storage cannot be read (never an empty guess)."""
    from corpusfm.artifact.capabilities import VISIBLE_TYPES, is_indexable_type
    from corpusfm.storage.artifact_record import meta_from_jor
    eng = getattr(backend, "engine", None)
    if eng is None:
        raise ReindexRefused("This storage backend cannot enumerate the library.", 503)
    targets, skipped = [], 0
    for row in eng.list_where("STORAGE", isin={"Type": sorted(VISIBLE_TYPES)}):
        meta = meta_from_jor(row.jor, uuid=row.key)
        if meta.artifact_type not in VISIBLE_TYPES:
            continue                                        # the Python fence is the authority
        if is_indexable_type(meta.artifact_type):
            targets.append(row.key)
        else:
            skipped += 1
    return sorted(set(targets)), skipped


def reindex_all(backend, event: str, *, owner: str = "") -> dict:
    """Queue a raw INDEX for every eligible library artifact, for the named (current) event only.

    Uses the existing enqueue helper (dedup against waiting/running work + worker poke). A repeat
    after a partial failure submits only what was not accepted before — never a job the user has since
    cancelled. Success acknowledges the event. Raises :class:`ReindexRefused` when the action does not
    apply and re-raises a storage failure after recording what was accepted."""
    from corpusfm.server import queue_handlers
    from corpusfm.storage.queue_record import INDEX
    cfg = _load_config()
    from corpusfm.server.ai.vector_index import has_embedding_configured, resolve_index_dir
    index_dir = resolve_index_dir(cfg)
    if not _reindex_busy.acquire(blocking=False):
        raise ReindexRefused("Re-indexing is already being queued.")
    try:
        with _lock, _file_lock(index_dir):
            record = _read(index_dir)
        if not (_current(record) and record.get("event") == event and record.get("state") == "removed"):
            raise ReindexRefused("This notice is out of date; reload the page.")
        prev = record.get("reindex") or {}
        if prev.get("state") == "queued" or record.get("acked"):
            raise ReindexRefused("Re-indexing was already queued for this update; see Queue.")
        if not has_embedding_configured(cfg):
            raise ReindexRefused("No embedding provider is configured.", 400)
        submitted = list(prev.get("submitted") or [])
        done = set(submitted)
        counts = {"queued": 0, "already_queued": 0, "skipped": 0}
        error = None
        try:
            targets, counts["skipped"] = _eligible(backend)
            for u in targets:
                if u in done:
                    continue
                if queue_handlers.enqueue_enrichment_steps(backend, u, [INDEX], owner=owner or "system"):
                    counts["queued"] += 1
                else:
                    counts["already_queued"] += 1
                submitted.append(u)
        except ReindexRefused:
            raise
        except Exception as exc:
            log.warning("index upgrade: re-index queuing stopped", exc_info=True)
            error = str(exc) or type(exc).__name__
        result = {"state": "partial" if error else "queued", "submitted": submitted, **counts,
                  "error": error, "at": _now()}
        with _lock, _file_lock(index_dir):
            latest = _read(index_dir)
            if _current(latest) and latest.get("event") == event:
                latest["reindex"] = result
                if not error:
                    latest["acked"] = True
                _write(index_dir, latest)
                _publish(latest)
        return {k: v for k, v in result.items() if k != "submitted"}
    finally:
        _reindex_busy.release()


def reindex_text(result: dict) -> str:
    parts = [f"{result.get('queued', 0)} queued"]
    if result.get("already_queued"):
        parts.append(f"{result['already_queued']} already queued")
    if result.get("skipped"):
        parts.append(f"{result['skipped']} not indexable")
    return "Re-index all artifacts: " + ", ".join(parts) + " — see Queue."
