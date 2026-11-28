"""Library API — artifact listing, deletion, and icon serving."""

from __future__ import annotations

import logging
import threading

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from corpusfm.app.web.auth import require_auth, require_auth_or_mcp_token
from corpusfm.app.web.deps import get_ctx
from corpusfm.artifact.capabilities import capabilities_for, is_indexable_type
from corpusfm.artifact.types import ArtifactType
from corpusfm.runtime import AppContext

router = APIRouter()


# `_latest_map()` is GONE (packet 1361-01): it enumerated `list_fm_artifact_records()` per request
# to answer a question the persistent catalog's own records already answer (`is_latest` rides the
# projection). One row source, one answer.


def _csv(s: str) -> list[str]:
    return [p.strip() for p in (s or "").split(",") if p.strip()]


def _xml_type_rec(rec: dict) -> str:
    """Normalized XML type from a STORAGE *lineage* record, which carries `artifact_type`
    directly (e.g. "AddonXML") but no `is_addon` flag — so trust the stored type."""
    at = rec.get("artifact_type") or ""
    return at if at in ("fmClip", "MergedXML", "AddonXML") else "SaveAsXML"


def _inject_signals(system_tags, *, gap_issues, analyzer_failed, acceptance_state,
                    reingest_status: str = "") -> list[str]:
    """Append the packet-1121 COMPUTED signal tags (never stored): `has-gaps` when the warning badge is
    nonzero (schema OR clip — the clip badge now counts clip_gaps too), `analysis-incomplete` when a
    forward-compat analyzer crashed (visible even at gap_issues==0, so a fail-open can't read as clean), and
    `acceptance:<state>` for an fmClip carrying a paste-acceptance observation. No `clean` tag: analyzer
    coverage can be partial."""
    from corpusfm.core.acceptance import SYSTEM_TAG
    tags = list(system_tags or [])
    if gap_issues and int(gap_issues) > 0:
        tags.append("has-gaps")
    if analyzer_failed:
        tags.append("analysis-incomplete")
    at = SYSTEM_TAG.get(acceptance_state or "")
    if at:
        tags.append(at)
    if reingest_status:
        # Packet 1467: derived from the mark the requiring update wrote on the record, so the
        # Artifacts filter and its count are the durable "find them" surface.
        tags.append(NEEDS_REINGEST_TAG)
    return tags


NEEDS_REINGEST_TAG = "needs-reingest"


def _reingest_status(meta) -> str:
    """``"required"`` while an update's mark is outstanding on a schema artifact that CAN be re-ingested
    (packet 1467; actionable-only since 1478). A source-less artifact keeps its stored mark — that is
    provenance, never rewritten — but nothing user-facing calls it Needs re-ingestion."""
    from corpusfm.artifact.capabilities import is_schema_type
    from corpusfm.server.queue_handlers import reingest_eligible
    if (getattr(meta, "reingest_required", "") and is_schema_type(getattr(meta, "artifact_type", "") or "")
            and reingest_eligible(meta)):
        return "required"
    return ""


def _inject_type(system_tags, type_value: str) -> list[str]:
    """Set THIS artifact's canonical `type:<token>` system tag, REPLACING any existing
    type:* — type is a per-artifact property. Starting from an empty base and setting the
    row's own type keeps type per-row (a SaveAsXML host + its AddonXML companion each carry
    only their own type) so the facet counts and the (single) system-tag filter are correct
    for companions (packet 085 U3e — computed at read time)."""
    from corpusfm.server.tags_store import type_tag
    base = [s for s in (system_tags or []) if not s.startswith("type:")]
    tt = type_tag(type_value)
    return [*base, tt] if tt else base


def _inject_origin(system_tags, origin_value: str) -> list[str]:
    """Set THIS artifact's canonical `origin:<token>` system tag, REPLACING any existing
    origin:* — origin is a per-artifact property. Mirrors ``_inject_type`` so the Origin
    facet falls out of the generic system-tag faceting (count/filter for free)."""
    from corpusfm.server.tags_store import origin_tag
    base = [s for s in (system_tags or []) if not s.startswith("origin:")]
    ot = origin_tag(origin_value)
    return [*base, ot] if ot else base


def _inject_fm(system_tags, fm_version: str) -> list[str]:
    """Set THIS artifact's canonical `fm:<major>` system tag, REPLACING any existing fm:* —
    the FileMaker major version, computed from the stored FMVersion. Packet 085 U3e: system
    tags are computed at read time, never stored; no tag when the version is blank/non-numeric."""
    from corpusfm.server.tags_store import fm_tag
    base = [s for s in (system_tags or []) if not s.startswith("fm:")]
    ft = fm_tag(fm_version)
    return [*base, ft] if ft else base


# The Artifacts list needs only WHICH record UUIDs have raw indexed content. That set comes from one
# ids-only vector-index read (packet 1416 — no metadata, no counts), and is cached under the vector
# store's persistent membership generation, which every raw-membership mutation advances (packet 1415).
# Valid across processes; never expires merely because an Artifacts page remains open.
#
# The generation alone does not name a STORE (packet 1478 review): a copied index directory carries the
# same native epoch token as its source. So every entry is also qualified by the configuration context it
# was read under — the resolved index root plus the embedding endpoint/model settings, never a secret —
# and an entry answers only a request made under that same context.


class _MembershipCache:
    """One immutable ``(uuids, generation, context)`` tuple, replaced whole, so a lock-free reader can never
    pair one refresh's set with another refresh's generation. Item access and ``update`` are the long-standing
    test seam (``_indexed_cache["generation"]``, ``_indexed_cache.update(uuids=…)``); equality compares the
    two public fields only."""

    __slots__ = ("_state",)

    def __init__(self) -> None:
        self._state = (None, None, None)

    def snapshot(self) -> tuple:
        return self._state

    def publish(self, uuids, generation, context) -> None:
        self._state = (uuids, generation, context)

    def __getitem__(self, key):
        uuids, generation, context = self._state
        return {"uuids": uuids, "generation": generation, "context": context}[key]

    def update(self, **fields) -> None:
        uuids, generation, context = self._state
        self._state = (fields.get("uuids", uuids), fields.get("generation", generation),
                       fields.get("context", context))

    def _public(self) -> dict:
        uuids, generation, _context = self._state
        return {"uuids": uuids, "generation": generation}

    def __eq__(self, other) -> bool:
        return self._public() == other

    def __repr__(self) -> str:
        return f"_MembershipCache({self._public()!r})"


_indexed_cache = _MembershipCache()
# A failed refresh is never trusted, but retrying it on every poll would turn a broken index into the
# per-request pressure this cache removes. Retry at most once per window for an unchanged generation —
# the same failure cadence the retired 60 s TTL gave.
_INDEXED_FAILURE_RETRY_S = 60.0
_indexed_failure: dict = {"at": None, "generation": None, "context": None}
# Single-flight: one request per process scans for a generation; requests that miss meanwhile wait and
# reuse its result (packet 1415 live gate: overlapping misses each ran a full scan).
_indexed_refresh_lock = threading.Lock()
# The context most recently observed by any membership read. A refresh started under an older settings
# read may still RETURN its set to its own caller, but it may not install it over the newer context.
_latest_context: dict = {"value": None}


def _membership_context(cfg):
    """The configuration a membership read is valid for: resolved index root + embedding endpoint/model
    settings. No credential is part of it. ``None`` when the root cannot be resolved — such a read is
    served to its caller but never cached."""
    try:
        from corpusfm.server.ai.vector_index import resolve_index_dir
        root = str(resolve_index_dir(cfg))
    except Exception:
        return None
    return (root,) + tuple(str(getattr(cfg, name, "") or "") for name in (
        "ai_embedding_provider", "ai_embedding_base_url", "ai_summary_base_url",
        "ai_embedding_model", "ai_embedding_api_version"))


def _observe_context(context) -> None:
    if context is not None:
        _latest_context["value"] = context


def _may_install(context) -> bool:
    return context is not None and context == _latest_context["value"]


def invalidate_indexed_cache() -> None:
    """Forget the cached membership. A test and process-reset helper only: product mutations never
    call it, because the persistent generation already invalidates — and a trailing in-process clear
    could discard a result a concurrent request had just stamped with the new generation."""
    _indexed_cache.publish(None, None, None)
    _indexed_failure["at"] = None
    _indexed_failure["generation"] = None
    _indexed_failure["context"] = None
    _latest_context["value"] = None
    from corpusfm.server import metrics
    metrics.icache_invalidated()


def _cached_for(generation, context):
    """The cached set when it was read under ``context`` and stamped ``generation``; else ``None``."""
    uuids, cached_generation, cached_context = _indexed_cache.snapshot()
    if (uuids is not None and generation is not None and generation == cached_generation
            and context is not None and context == cached_context):
        return uuids
    return None


def _in_failure_window(generation, context, now: float) -> bool:
    failed_at = _indexed_failure["at"]
    return (failed_at is not None and generation == _indexed_failure["generation"]
            and context == _indexed_failure["context"] and now - failed_at < _INDEXED_FAILURE_RETRY_S)


def _indexed_served_without_scan(generation, now: float, context=None):
    """The cached UUID set when it is stamped with ``generation`` under ``context``; an empty set inside a
    failed refresh's retry window for that generation; ``None`` when a read is owed."""
    from corpusfm.server import metrics
    uuids = _cached_for(generation, context)
    if uuids is not None:
        metrics.icache_hit()
        return uuids
    if _in_failure_window(generation, context, now):
        return frozenset()
    return None


def _indexed_uuids(cfg) -> frozenset:
    """Generation-cached raw-indexed record UUIDs (packet 1416: membership only, no counts).

    ONE ids-only read serves the process until a raw-membership mutation advances the persistent
    generation, and at most one request reads at a time: the others wait, re-check, and reuse its
    result. A stable generation is checked before and after a refresh, so a writer racing the read can
    never make a stale set trusted under its newer generation.

    `cfg` is the caller's already-loaded `AppConfig` (packet 1361-01). Loading one here made a cache
    MISS cost a second settings read on top of the two the request already owed — the cache existed
    to make the miss rare, not to make it expensive."""
    import time
    from corpusfm.server import metrics
    from corpusfm.server.ai.vector_index import (
        get_vector_index, has_embedding_configured, read_membership_generation,
    )

    if not has_embedding_configured(cfg):
        return frozenset()

    context = _membership_context(cfg)
    _observe_context(context)
    served = _indexed_served_without_scan(read_membership_generation(cfg), time.monotonic(), context)
    if served is not None:
        return served

    with _indexed_refresh_lock:
        # The scan this request waited on may already serve it — re-read before scanning again.
        started = time.monotonic()
        generation = read_membership_generation(cfg)
        served = _indexed_served_without_scan(generation, started, context)
        if served is not None:
            return served

        refreshed_ok = False
        last_uuids: frozenset = frozenset()
        try:
            idx = get_vector_index(cfg)
            if idx is None:
                raise RuntimeError("vector index unavailable")

            # A legacy/missing/malformed sidecar is repaired before the scan. Two attempts are enough
            # to turn an ordinary one-writer race into a stable snapshot; continuous writers leave the
            # result untrusted so the next request tries again rather than certifying stale membership.
            if generation is None:
                generation = idx.membership_generation()
            for _attempt in range(2):
                before = generation
                last_uuids = frozenset(idx.raw_member_uuids())
                after = read_membership_generation(cfg)
                if before is not None and after == before:
                    if _may_install(context):
                        _indexed_cache.publish(last_uuids, after, context)
                    refreshed_ok = True
                    break
                generation = after if after is not None else idx.membership_generation()
        except Exception:
            last_uuids = frozenset()
            _indexed_failure["at"] = started
            _indexed_failure["generation"] = read_membership_generation(cfg)
            _indexed_failure["context"] = context
        metrics.icache_refreshed(time.monotonic() - started, refreshed_ok)
        return last_uuids


def refresh_indexed_membership(cfg, *, may_publish=lambda: True) -> str:
    """The background prewarm's refresh (`corpusfm.app.web.index_prewarm`): bring the cache to the store's
    CURRENT generation for THIS configuration context if, and only if, that generation is known and not
    already cached.

    Differs from the request path on purpose. One attempt, never two: a generation moving under the read
    is left for the next cycle, so sustained index work cannot make this spin. A failure stamps nothing —
    `_indexed_failure` belongs to the request path, whose strict refresh and backoff must not be decided by
    a background read — and clears nothing, because the cached set is stamped with its own generation and
    context and can never answer for another. ``may_publish`` is re-asked under the refresh lock just
    before the publication, so a stopped worker never installs a result. Returns what happened."""
    import time
    from corpusfm.server.ai.vector_index import (
        get_vector_index, has_embedding_configured, read_membership_generation,
    )

    if not may_publish():
        return "stopped"
    if not has_embedding_configured(cfg):
        return "off"
    context = _membership_context(cfg)
    if context is None:
        return "unknown"
    _observe_context(context)

    def _settled(generation, now):
        if generation is None:
            return "unknown"          # no published store, or unreadable: nothing to warm
        if _cached_for(generation, context) is not None:
            return "current"
        if _in_failure_window(generation, context, now):
            return "backoff"          # the request path's retry window is not shortened by a warm
        return None

    settled = _settled(read_membership_generation(cfg), time.monotonic())
    if settled is not None:
        return settled
    with _indexed_refresh_lock:
        if not may_publish():
            return "stopped"      # stopped while waiting for the lock: no further store read
        before = read_membership_generation(cfg)
        settled = _settled(before, time.monotonic())
        if settled is not None:
            return settled
        if not may_publish():
            return "stopped"
        try:
            idx = get_vector_index(cfg)
            if idx is None:
                return "failed"
            uuids = frozenset(idx.raw_member_uuids())
            after = read_membership_generation(cfg)
        except Exception:
            logging.getLogger(__name__).debug("background membership refresh failed", exc_info=True)
            return "failed"
        if after != before:
            return "unstable"
        if not may_publish():
            return "stopped"
        if not _may_install(context):
            return "superseded"       # settings moved on while this read ran
        _indexed_cache.publish(uuids, after, context)
        return "refreshed"


def published_index_status(cfg) -> tuple:
    """``(state, uuids, generation)`` from the PUBLISHED membership cache only — never the vector index.

    ``state`` is ``"off"`` (no embedding endpoint: nothing is indexed, ``uuids`` is empty), ``"known"``
    (a snapshot the background worker confirmed under this configuration context) or ``"unknown"``
    (nothing confirmed yet; ``uuids`` is ``None``). An unknown answer wakes the worker and returns at
    once: the Artifacts list and its status poll never open, scan or wait on the index. A refresh that
    fails later leaves the last confirmed snapshot in place, so its badges survive a temporary failure."""
    from corpusfm.server.ai.vector_index import has_embedding_configured

    if not has_embedding_configured(cfg):
        return "off", frozenset(), None
    context = _membership_context(cfg)
    _observe_context(context)
    uuids, generation, cached_context = _indexed_cache.snapshot()
    if uuids is not None and context is not None and cached_context == context:
        return "known", uuids, generation
    from corpusfm.app.web import index_prewarm
    index_prewarm.wake()
    return "unknown", None, None


def _indexed_keys(cfg) -> "frozenset | None":
    """{uuid} in the last PUBLISHED membership snapshot — drives the derived `indexed` system tag, or
    ``None`` while no snapshot is confirmed (the row then carries neither `indexed` nor `unindexed`).
    PER-ARTIFACT (keyed by the FM record UUID). Never materialized into TAGASSIGN; membership is
    mutable. Cache-only: the strict scan is `_indexed_uuids`, run off the request path."""
    return published_index_status(cfg)[1]


def indexed_status(uuid: str, cfg) -> tuple:
    """(indexed: bool, count: int) for ONE artifact, counted on demand from that UUID's raw ids
    (packet 1416) — used by /indexed/check (the detail pop-over). Never served from the list cache, so
    the list never needs counts. Raises IndexMembershipUnavailable when the count cannot be established
    (never reported as "not indexed")."""
    from corpusfm.server.ai.vector_index import IndexMembershipUnavailable, get_vector_index
    idx = get_vector_index(cfg)
    if idx is None:
        raise IndexMembershipUnavailable("the search index is unavailable")
    count = int(idx.index_status(uuid)["raw"])
    return (count > 0, count)


def _embedder_on(cfg) -> bool:
    """True when a semantic-search embedder is configured (so the indexed/unindexed split is
    meaningful). Reads no index and, since packet 1361-01, no settings: it is handed the request's
    `AppConfig`. It used to load one, which is why every list cost a settings read it did not need."""
    try:
        from corpusfm.server.ai.vector_index import embedding_ready
        return embedding_ready(cfg)
    except Exception:
        return False


def _with_indexed(system_tags: list[str], uuid: str, indexed_keys,
                  embedder_on: bool = False) -> list[str]:
    """Append the `indexed` system tag when THIS artifact (its record uuid) is in the vector index
    (per-artifact — only the indexed snapshot reads indexed); when an embedder is configured, an
    un-indexed artifact gets `unindexed` (the complement, so 'what still needs indexing' is filterable).
    Matched on the record uuid. Idempotent. ``indexed_keys=None`` (no confirmed snapshot) adds neither:
    an unknown status is blank, never "unindexed"."""
    if indexed_keys is None:
        return system_tags
    if uuid in indexed_keys:
        return system_tags if "indexed" in system_tags else [*system_tags, "indexed"]
    if embedder_on:
        return system_tags if "unindexed" in system_tags else [*system_tags, "unindexed"]
    return system_tags


_INDEX_FACETS = ("indexed", "unindexed")


def _ensure_index_facets(facets, embedder_on, known: bool = True):
    """Keep Indexed + Unindexed as persistent System-facet options when an embedder is
    configured — even at count 0 — so 'find what still needs indexing' is always reachable.
    Until a membership snapshot is confirmed (``known=False``) both are marked ``unavailable``:
    a count of 0 there would be a claim nobody established."""
    if not (embedder_on and facets):
        return facets
    sys = facets.get("system_tags") or []
    names = {s["name"] for s in sys}
    for n in _INDEX_FACETS:
        if n not in names:
            sys.append({"name": n, "count": 0})
    if not known:
        for s in sys:
            if s["name"] in _INDEX_FACETS:
                s["unavailable"] = True
    facets["system_tags"] = sorted(sys, key=lambda s: s["name"])
    return facets


# ── AI-summary membership (packet 051; per-record since packet 1021 A1) ─────────
# Membership is the per-record HasSummaries slot (both backends' store_summaries set it, and
# meta.has_summaries projects it — collision-free, per uuid). No archive glob / TTL cache: the
# flag rides each record, so nothing to scan or invalidate.


def _summarizer_on(cfg) -> bool:
    """True when an AI summary (chat) provider is configured — so the summarized/unsummarized
    split is meaningful. Handed the request's `AppConfig` (packet 1361-01); reads no settings."""
    try:
        from corpusfm.server.ai import summary_provider_ready
        return summary_provider_ready(cfg)
    except Exception:
        return False


def _with_summarized(system_tags: list[str], has_summaries: bool,
                     summarizer_on: bool = False) -> list[str]:
    """Append `summarized` when THIS artifact's record carries HasSummaries (the per-record slot,
    collision-free — no (file_name, timestamp) archive glob); when a chat provider is configured,
    an un-summarized artifact gets `unsummarized` (the complement). Idempotent."""
    if has_summaries:
        return system_tags if "summarized" in system_tags else [*system_tags, "summarized"]
    if summarizer_on:
        return system_tags if "unsummarized" in system_tags else [*system_tags, "unsummarized"]
    return system_tags


def _ensure_summary_facets(facets, summarizer_on):
    """Keep Summarized + Unsummarized as persistent System-facet options when a chat provider is
    configured — even at count 0 — so 'what still needs summaries' is always reachable."""
    if not (summarizer_on and facets):
        return facets
    sys = facets.get("system_tags") or []
    names = {s["name"] for s in sys}
    for n in ("summarized", "unsummarized"):
        if n not in names:
            sys.append({"name": n, "count": 0})
    facets["system_tags"] = sorted(sys, key=lambda s: s["name"])
    return facets


def _rec_has_summaries(rec) -> bool:
    """The per-record HasSummaries flag off a STORAGE lineage record. Prefer a projected top-level
    slot; else read it from the canonical ``meta`` the record carries (record_from_jor)."""
    if "has_summaries" in rec:
        return bool(rec["has_summaries"])
    return bool(getattr(rec.get("meta"), "has_summaries", False))


# `facets_from_records()` is GONE (packet 1361-01). It computed the facet block from the cheap
# lineage records so the retired direct-FileMaker pager (`_try_db_page`) could answer without a
# pull-all. That pager went with the read model, taking the only production caller with it — and a
# facet computation nothing renders is a second answer waiting to disagree with the one that does.
# `apply_facets_and_page` computes the block from the enriched rows, and is the single path now.


def apply_facets_and_page(
    rows: list[dict],
    *,
    search: str = "",
    tags: list[str] | None = None,
    tag_mode: str = "any",
    untagged: bool = False,
    sys_tags: list[str] | None = None,
    from_date: str = "",
    to_date: str = "",
    from_utc=None,
    before_utc=None,
    latest_only: bool = False,
    latest_tracked: bool = False,
    sort: str = "timestamp",
    direction: str = "desc",
    page: int = 1,
    per_page: int = 25,
    want_facets: bool = True,
) -> dict:
    """Pure faceted filter + sort + paginate over enriched artifact rows.

    Every row here comes from ONE complete persistent catalog (packet 1361-01), so an empty tag list
    means the record carries no tags — never "the tag view could not be read". The partial
    tag-degradation vocabulary this function used to carry is gone with the partial fold that
    produced it: the catalog retains every STORAGE, TAG and STORAGELINK record.

    Facet counts are computed over the *base set* (search + date + latest applied;
    tag / system-tag selections NOT applied) so the pop-over always shows the full
    available vocabulary with stable counts. Returns one page of rows plus the
    facets block and pagination metadata. No backend access — unit-testable.
    """
    from collections import Counter
    from datetime import date

    tags = [t for t in (tags or []) if t]
    sys_tags = [t for t in (sys_tags or []) if t]
    search_l = (search or "").strip().lower()

    def _in_date(r) -> bool:
        if from_utc is not None or before_utc is not None:
            # Instant bounds (packet 1418): [from_utc, before_utc) against the strictly parsed compact
            # UTC timestamp — the browser sends its LOCAL calendar days as these instants.
            from corpusfm.core.instants import parse_compact_utc
            try:
                ts = parse_compact_utc(str(r.get("timestamp", "")))
            except ValueError:
                return True  # undated/malformed rows are never excluded (unchanged behaviour)
            if from_utc is not None and ts < from_utc:
                return False
            if before_utc is not None and ts >= before_utc:
                return False
            return True
        if not (from_date or to_date):
            return True
        try:
            d = date.fromisoformat(str(r.get("timestamp", ""))[:10])
        except Exception:
            return True  # undated rows are never excluded by a date filter
        if from_date and d < date.fromisoformat(from_date):
            return False
        if to_date and d > date.fromisoformat(to_date):
            return False
        return True

    # Base set: search + date + latest. Drives facet counts.
    base = []
    for r in rows:
        if search_l and not any(
            search_l in str(r.get(k, "")).lower()
            for k in ("fm_file", "name", "description", "memory")
        ):
            continue
        if not _in_date(r):
            continue
        if latest_only and latest_tracked and not r.get("is_latest", True):
            continue
        base.append(r)

    facets = {}
    if want_facets:
        tag_c, sys_c = Counter(), Counter()
        untagged_n = 0
        for r in base:
            rtags = r.get("tags") or []
            if rtags:
                tag_c.update(set(rtags))
            else:
                untagged_n += 1
            # type:* is folded in as a system tag (no separate Type facet).
            sys_c.update(r.get("system_tags") or [])
        facets = {
            "tags":         [{"name": n, "count": c} for n, c in sorted(tag_c.items())],
            "system_tags":  [{"name": n, "count": c} for n, c in sorted(sys_c.items())],
            "untagged":     untagged_n,
            "base_total":   len(base),
        }

    # Apply the narrowing facet selections.
    tag_set = set(tags)
    sys_set = set(sys_tags)
    filtered = []
    for r in base:
        rtags = set(r.get("tags") or [])
        if untagged and rtags:
            continue
        if tag_set:
            if tag_mode == "all":
                if not tag_set.issubset(rtags):
                    continue
            elif not (tag_set & rtags):
                continue
        if sys_set and not (sys_set & set(r.get("system_tags") or [])):
            continue
        filtered.append(r)

    # Sort.
    def _key(r):
        v = r.get(sort, "")
        if isinstance(v, list):
            return ", ".join(v)
        return v if v is not None else ""
    filtered.sort(key=_key, reverse=(direction != "asc"))

    total = len(filtered)
    per_page = max(1, min(int(per_page or 25), 200))
    page = max(1, int(page or 1))
    start = (page - 1) * per_page
    page_rows = filtered[start:start + per_page]

    return {
        "rows":     page_rows,
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "has_more": start + per_page < total,
        "facets":   facets,
    }


def _refresh_gap_badges(backend, rows: list[dict]) -> list[dict]:
    """Correct a STALE stored gap_issues on the card badge — and stamp it so we never reload again.

    Artifacts whose count was computed under an older actionable_gaps() logic (pre-stamp, or an
    earlier GAP_COUNT_VERSION) carry an inflated count; for such a flagged row we recompute from the
    stored profile, write the corrected count + the current stamp back, and skip it forever after.
    Bounded to flagged AND stale rows — current rows (the overwhelming majority, born stamped) and
    unflagged rows cost nothing (no body load). packet 014 #5."""
    from corpusfm.artifact.types import GAP_COUNT_VERSION
    for r in rows:
        if (r.get("gap_issues", 0) and r.get("is_schema") and r.get("uuid")
                and int(r.get("gap_count_version", 0) or 0) < GAP_COUNT_VERSION):
            try:
                prof = getattr(backend.load_artifact(r["uuid"]), "completeness_profile", None)
                if prof is not None:
                    fresh = prof.actionable_gaps()["issues"]
                    r["gap_issues"] = fresh
                    r["gap_count_version"] = GAP_COUNT_VERSION
                    # Persist so this row is never reloaded again (best-effort; the gate self-heals
                    # next listing if the write-back fails).
                    try:
                        backend.update_record(r["uuid"],
                                              {"gap_issues": fresh, "gap_count_version": GAP_COUNT_VERSION})
                    except Exception:
                        pass
            except Exception:
                pass
    # No bust needed (packet 1361-01): `update_record` publishes the record it committed, so the
    # corrected count is in the catalog and the heal cannot re-trigger on the next read. The
    # `healed` flag that used to drive that bust has no reader left, and is gone with it (review N8).
    return rows


def _enrich_meta(fm_file, meta, tags_map, is_latest, indexed_keys=frozenset(),
                 embedder_on=False, summarizer_on=False) -> dict:
    enc_kb = round(meta.enc_bytes / 1024) if meta.enc_bytes > 0 else 0
    pct = int(100 - meta.enc_bytes / meta.xml_bytes * 100) if meta.xml_bytes > 0 else 0
    has_icon = getattr(meta, "has_icon", False)
    needs = _reingest_status(meta)
    return {
        "fm_file":       fm_file,
        "timestamp":     meta.timestamp,
        "uuid":          meta.uuid,        # canonical record address (packet 085 U3f)
        "name":          meta.name or "",
        "origin":        meta.origin,
        "description":   meta.description,
        "memory":        meta.memory,
        "enc_kb":        enc_kb,
        "pct":           pct,
        "gap_issues":    meta.gap_issues,
        "gap_count_version": getattr(meta, "gap_count_version", 0),
        "is_addon":      meta.is_addon,
        "has_icon":      has_icon,
        # Provenance: whether a job produced this artifact (packet 033, #7 "Job" card badge).
        # Just the uuid presence — NO per-row name lookup (that'd be N store hits); the detail
        # pane resolves the name. "" for manual uploads → no badge.
        "job_uuid":      getattr(meta, "job_uuid", "") or "",
        # The server a Job acquired this from (packet 1438), frozen on the record — {} = not recorded.
        "source_server": dict(getattr(meta, "source_server", None) or {}),
        "root_uuid":     meta.root_uuid,
        "artifact_type": meta.artifact_type,
        # Server-authored per-artifact capabilities (packet 040): the front-end gates
        # affordances on these flags, never re-deriving a type→capability rule.
        "capabilities":  sorted(capabilities_for(meta.artifact_type)),
        "is_schema":     getattr(meta, "is_schema", False),
        # Vector-index eligibility (packet 1042) — schema + fmClip/fmScript/fmCalc, NOT PatchXML. The UI
        # gates Index/Reindex/De-index on THIS, computed from the same helper as the enqueue guard.
        "indexable":     is_indexable_type(meta.artifact_type),
        # Packet 059: whether the compressed source XML is retained (deletable to reclaim space) + its
        # original size, so the detail can show "Source XML — N MB" + a Delete-source action.
        "has_source":    getattr(meta, "has_source", False),
        "xml_bytes":     getattr(meta, "xml_bytes", 0),
        # Per-record (packet 1021 A1): the HasSummaries slot, projected onto meta.has_summaries by
        # both backends — collision-free (per uuid), unlike the retired (file_name, timestamp) glob.
        # Drives the Summarized badge + the contextual Summaries/Re-summarize button.
        "has_summaries": getattr(meta, "has_summaries", False),
        # Tags are PER-RECORD: keyed by this record's UUID (packet 085 U3f), never a root_uuid
        # union, so a version / companion / clone sharing the root never inherits this row's tags.
        "tags":          tags_map.get(meta.uuid, []),
        # System tags are COMPUTED from this record (packet 085 U3e — never stored): type:* /
        # origin:* / fm:* from the canonical artifact_type / origin / fm_version, plus the live
        # `indexed`/`summarized` membership. Derive type from artifact_type (NOT an is_addon
        # path) so a row can never carry two type tags.
        "system_tags":   _inject_signals(
            _with_summarized(
                _with_indexed(
                    _inject_fm(
                        _inject_origin(
                            _inject_type([], meta.artifact_type),
                            meta.origin),
                        getattr(meta, "fm_version", "")),
                    meta.uuid, indexed_keys, embedder_on),
                getattr(meta, "has_summaries", False), summarizer_on),
            gap_issues=meta.gap_issues, analyzer_failed=getattr(meta, "analyzer_failed", []),
            acceptance_state=getattr(meta, "acceptance_state", ""), reingest_status=needs),
        # Packet 1467: "" | "required" — actionable marks only; nothing here enqueues.
        "reingest_status": needs,
        # packet 1121 — the acceptance OBSERVATION is a separate axis from format gaps; the card shows its
        # badge, the detail links batch/case/source/return. Both may coexist on one artifact.
        "acceptance_state": getattr(meta, "acceptance_state", ""),
        "acceptance_batch": getattr(meta, "acceptance_batch", ""),
        "analysis_incomplete": bool(getattr(meta, "analyzer_failed", [])),
        "is_latest":     is_latest,
    }


def _enriched_rows(tags_map, latest_map, indexed_keys=frozenset(),
                   embedder_on=False, summarizer_on=False, art_records=()) -> list[dict]:
    """Enrich every catalog record with tags / system tags / latest / size.

    ``art_records`` are the catalog's projections; each already carries the canonical ``meta``
    from the same JSONOfRecord parse, so this costs no read at all. The old ``_snapshot_metas``
    fallback to ``backend.iter_artifact_metas()`` is GONE (packet 1361-01) — the catalog is the
    sole row source for this surface, and a fallback that enumerates FileMaker per request is the
    second refreshing view approved invariant 13 forbids."""
    rows: list[dict] = []
    for r in art_records:
        meta = r.get("meta") if isinstance(r, dict) else None
        if meta is None or not meta.file_name:
            continue
        # Defensive skip-on-load (packet 040): a single un-loadable record (e.g. a stored
        # artifact carrying a retired type value → ArtifactType() ValueError) is logged and
        # omitted so it can never blank the whole catalog listing. The is_latest lookup (on the
        # record uuid — A2) is inside the guard too, so a record raising on attribute access is
        # skipped, not fatal.
        try:
            is_latest = latest_map.get(meta.uuid, True)
            rows.append(_enrich_meta(meta.file_name, meta, tags_map, is_latest, indexed_keys,
                                     embedder_on, summarizer_on))
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "skipping un-loadable artifact record %s/%s: %s",
                meta.file_name, getattr(meta, "timestamp", "?"), exc)
    return rows


# `_try_db_page` is GONE (packet 1361-01). It was the "huge-scale drop-in": one bounded indexed
# `ArtifactsRepo.page_metas` straight at FileMaker, per list request, with the facets still coming
# from the folded lineage records. Two reasons it does not survive the read model:
#
#   * the catalog is now the SOLE row source for this surface, and a second path that pages the
#     database directly is exactly the "two independently refreshing views" approved invariant 13
#     forbids — it could disagree with the facets rendered beside it; and
#   * its whole purpose was to avoid a full STORAGE enumeration per request. There is no per-request
#     enumeration left to avoid: the rows are already resident, and paging them is a slice.
#
# FileMaker reads now happen during synchronization or an explicitly authoritative direct lookup —
# never per search request or keystroke (developer ruling, 2026-09-01).


@router.get("/library/artifact-types", dependencies=[Depends(require_auth)])
def artifact_types() -> JSONResponse:
    """The artifact type registry (packet 040): the single server-authored source for the
    type filter dropdown and any type-aware UI. value == display (no separate label map);
    each carries its capability set so the front-end never re-derives a type→capability rule."""
    from corpusfm.artifact.capabilities import capability_matrix
    matrix = capability_matrix()
    return JSONResponse({
        "types": [{"value": t, "label": t, "capabilities": caps} for t, caps in matrix.items()],
    })


@router.get("/library/resolve", dependencies=[Depends(require_auth)])
def resolve_artifact(ref: str = "") -> JSONResponse:
    """Resolve a human alias (PrimaryName / FileName / tag) OR a UUID to the canonical record
    UUID (packet 085 U3f). A single match → {ok, uuid}; several → {ok:False, ambiguous:true,
    candidates:[…]} (409); none → 404. Lets a caller holding only a name reach the UUID-addressed
    routes."""
    from corpusfm.storage import get_backend
    from corpusfm.storage import resolve as _resolve
    r = _resolve.resolve(get_backend(), ref)
    if r.found:
        return JSONResponse({"ok": True, "uuid": r.uuid})
    if r.ambiguous:
        return JSONResponse({"ok": False, "ambiguous": True, "candidates": r.candidates},
                            status_code=409)
    return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)


@router.get("/library/artifacts", dependencies=[Depends(require_auth)])
def list_artifacts(
    search: str = "",
    q: str = "",
    file: str = "All",
    tags: str = "",
    tag_mode: str = "any",
    untagged: bool = False,
    sys_tags: str = "",
    from_date: str = "",
    to_date: str = "",
    from_utc: str = "",
    before_utc: str = "",
    latest_only: bool = False,
    job_uuid: str = "",
    page: int = 1,
    per_page: int = 25,
    sort: str = "timestamp",
    dir: str = "desc",
    facets: bool = True,
    ctx: AppContext = Depends(get_ctx),
) -> JSONResponse:
    # Storage via the composed runtime context (packet 006, S4); ctx.storage() is get_backend()
    # under the hood, so behaviour is unchanged and a test can override get_ctx to point elsewhere.
    # Guarded: a backend/archive-dir/installation-authority failure degrades to the approved
    # `unavailable` response, never an HTTP 500 (independent review N1).
    # Date filter (packet 1418): from_date/to_date stay inclusive UTC calendar dates for API callers;
    # the browser sends its local calendar days as instant bounds from_utc (inclusive) / before_utc
    # (exclusive). Mixing the families, or a malformed value, is refused — never silently intersected.
    from corpusfm.core.instants import date_filter_bounds
    try:
        _fd, _td, lo_utc, hi_utc = date_filter_bounds(from_date, to_date, from_utc, before_utc)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    backend, view = read_catalog(ctx.storage)
    if view.failed:
        return JSONResponse(_catalog_failure_response(page, per_page))
    try:
        # ONE settings read for the whole request, asked of the CONTEXT — which reads it through the
        # backend it already retains (packet 1361-01). The three capability checks below used to
        # resolve a backend and read settings EACH: three handshakes for one answer that cannot
        # change mid-request. This handler resolves nothing itself; composition is the context's job.
        cfg = ctx.app_config()
        return _list_artifacts_result(
            backend, view, cfg=cfg, search=(q or search).strip(), file=file, tags=tags, tag_mode=tag_mode,
            untagged=untagged, sys_tags=sys_tags, from_date=from_date, to_date=to_date,
            from_utc=lo_utc, before_utc=hi_utc,
            latest_only=latest_only, job_uuid=job_uuid, page=page, per_page=per_page,
            sort=sort, dir=dir, facets=facets)
    except Exception:
        # The catalog answered, so this is a failure BELOW it — the gap-badge self-heal's blob
        # load, or an un-projectable row reaching the enrichment. Signal `unavailable` so the
        # page shows a
        # "storage unreachable — retrying" banner instead of a blank "no artifacts" grid that
        # reads as data loss. The traceback stays in the log so a real bug is still diagnosable.
        logging.getLogger(__name__).warning("catalog list read failed — storage unavailable",
                                             exc_info=True)
        return JSONResponse(_catalog_failure_response(page, per_page))


@router.get("/library/index-status", dependencies=[Depends(require_auth)])
def library_index_status(uuids: str = "", refresh: bool = False,
                         ctx: AppContext = Depends(get_ctx)) -> JSONResponse:
    """The published search-index membership for the Artifacts badges — cache-only, never the index.

    ``uuids`` (comma-separated record UUIDs) scopes the answer to the rows on screen: ``indexed`` lists
    which of them the snapshot holds. ``state`` is ``known`` · ``unknown`` · ``off``; ``generation``
    lets the page tell a newer snapshot from the one its filtered rows were built against.
    ``refresh=1`` asks the background worker for a prompt check (queue work just finished) and still
    answers immediately from what is published now."""
    try:
        cfg = ctx.app_config()
        if refresh:
            from corpusfm.app.web import index_prewarm
            index_prewarm.wake()
        state, members, generation = published_index_status(cfg)
    except Exception:
        logging.getLogger(__name__).debug("index status read failed", exc_info=True)
        return JSONResponse({"state": "unknown", "generation": None, "indexed": [],
                             "error": "unavailable"}, status_code=503)
    asked = _csv(uuids)
    indexed = [u for u in asked if members and u in members] if state == "known" else []
    return JSONResponse({"state": state, "generation": generation, "indexed": indexed,
                         "embedder_on": _embedder_on(cfg)})


def read_catalog(resolve_backend):
    """``(backend | None, CatalogView)`` — backend resolution AND the catalog read INSIDE the routes'
    honest-degradation boundary.

    Packet 071's contract on these routes is that a storage read which cannot answer returns the
    `unavailable` response, never an HTTP 500 that the browser then mislabels as "the app is
    unreachable". The catalog itself never raises, but its store-identity resolution is not inside
    that guard: `store_key()` reads `backend.archive_dir`, which on the FM backend resolves the
    published installation layout and RAISES `InstallationStateUnclear` when that authority is
    missing or disputed — and `getattr(..., default)` suppresses only `AttributeError`.

    `resolve_backend` is passed as a CALLABLE so the acquisition is inside the guard too: the same
    installation-authority failure reaches these routes through `ctx.storage()` / `get_backend()` as
    readily as through the store-key read. `backend` is `None` exactly when the read is not servable,
    so no caller can use one that was never obtained.
    """
    from corpusfm.server import catalog
    try:
        backend = resolve_backend()
        return backend, catalog.view(backend)
    except Exception:
        logging.getLogger(__name__).warning(
            "catalog read failed before the model could be consulted — storage unavailable",
            exc_info=True)
        return None, catalog.failed_view()


def _catalog_failure_keys(view) -> dict:
    """The ONE catalog condition a response carries (packet 1361-01, final rulings).

    Ordinary synchronization is invisible: there is no `catalog_state`, no age, no `stale`, no
    `initializing` and no `refreshing`. The persistent model is always the same model, so the only
    thing a consumer is entitled to be told is that a database read genuinely FAILED — which freezes
    the catalog-dependent UI and explains itself, rather than rendering rows nobody can vouch for or
    an emptiness nobody established."""
    if not view.failed:
        return {}
    return {"catalog_failed": True, "unavailable": True, "reason": "storage"}


def _catalog_failure_response(page: int, per_page: int) -> dict:
    """The response for a catalog whose database read failed. It is never an empty result: "we
    cannot read storage" and "you have nothing" are different claims and the page renders them
    differently."""
    return {
        "rows": [], "total": 0, "page": page, "per_page": per_page,
        "facets": {}, "fm_files": [], "latest_tracked": False,
        "catalog_failed": True, "unavailable": True, "reason": "storage",
    }


def _list_artifacts_result(
    backend, view, *, cfg, search, file, tags, tag_mode, untagged, sys_tags, from_date, to_date,
    latest_only, page, per_page, sort, dir, facets, job_uuid="", from_utc=None, before_utc=None,
) -> JSONResponse:
    """The catalog list, built ENTIRELY from the ONE persistent catalog (packet 1361-01).

    There is no direct-FileMaker paging and no ``iter_artifact_metas()`` fallback left on this
    surface. The catalog is the sole row source: it carries the visible STORAGE records (each with
    the canonical ``meta`` from the same parse), the user-tag membership map, and the promotion index
    every lineage decision reads.

    **Identities are intersected before anything is copied.** The catalog's keyed indexes
    (file · job · type · origin · root · latest · normalized search) answer the narrowing as sets of
    UUIDs; only the survivors are projected, copied and enriched. A filtered request therefore costs
    what its result costs, not what the catalog costs — which is what makes removing the old
    direct-FileMaker pager affordable rather than merely tidy.

    ``view`` is not under the failure latch by construction — the route returns the failure response
    before reaching here — so an empty result here means the catalog genuinely holds nothing
    matching."""
    # All three read `cfg` — the request's single settings read. _indexed_keys reads only the
    # published snapshot: None (not yet confirmed) leaves every index badge blank, never "unindexed".
    indexed_keys = _indexed_keys(cfg)   # {uuid} in the vector index → per-artifact `indexed` system tag
    embedder_on = _embedder_on(cfg)     # when configured, the complement gets `unindexed` (filterable)
    summarizer_on = _summarizer_on(cfg)  # when configured, the un-summarized complement gets `unsummarized`

    tags_map = view.tags
    # The file dropdown is derived from the file/job narrowing ONLY — the same set the incumbent
    # computed `fm_files` from, before search/date/latest/tag narrowed it further.
    scoped = view.candidate_uuids(file=("" if file == "All" else file), job_uuid=job_uuid)
    scoped = set() if scoped is None else scoped
    fm_files = view.files_of(scoped)
    # Then the cheap index narrowings the facet base set shares. `apply_facets_and_page` re-applies
    # search and latest over the enriched rows, which is a no-op on an already-narrowed set and
    # keeps the two paths' semantics literally identical.
    narrowed = view.candidate_uuids(file=("" if file == "All" else file), job_uuid=job_uuid,
                                    search=search, latest_only=latest_only)
    art_records = view.projections_of(set() if narrowed is None else narrowed)
    latest_map = {r.get("uuid"): bool(r.get("is_latest", False)) for r in art_records}
    rows = _enriched_rows(tags_map, latest_map, indexed_keys, embedder_on, summarizer_on,
                          art_records)

    result = apply_facets_and_page(
        rows,
        search=search,
        tags=_csv(tags),
        tag_mode=tag_mode,
        untagged=untagged,
        sys_tags=_csv(sys_tags),
        from_date=from_date,
        to_date=to_date,
        from_utc=from_utc,
        before_utc=before_utc,
        latest_only=latest_only,
        latest_tracked=view.has_records,
        sort=sort,
        direction=dir,
        page=page,
        per_page=per_page,
        want_facets=facets,
    )
    result["fm_files"] = fm_files
    result["latest_tracked"] = view.has_records
    index_known = indexed_keys is not None
    result["index_status"] = "known" if index_known else "unknown"
    if not index_known and any(t in _INDEX_FACETS for t in _csv(sys_tags)):
        # Filtering on a membership nobody has confirmed would return a false page; say so instead,
        # and let the caller keep the last valid filtered result.
        result.update(rows=[], total=0, has_more=False, index_filter_unavailable=True)
    _ensure_index_facets(result.get("facets"), embedder_on, known=index_known)
    _ensure_summary_facets(result.get("facets"), summarizer_on)
    _refresh_gap_badges(backend, result.get("rows", []))
    result.update(_catalog_failure_keys(view))
    return JSONResponse(result)


def _picker_item(fm_file: str, meta, tags_map: dict) -> dict:
    """One artifact-picker result row — the shape the picker dialog expects. Shared by the
    server-side page and the scan fallback so both produce byte-identical rows."""
    art_type = (meta.artifact_type if getattr(meta, "artifact_type", None)
                else ("AddonXML" if meta.is_addon else "SaveAsXML"))
    # Naming doctrine: list rows show the PRIMARY name (meta.name — an addon's PrimaryName is
    # its title, packet 085), falling back to the internal-derived dir name for legacy rows.
    display_name = meta.name or fm_file
    return {
        "uuid":          meta.uuid,        # canonical record address (packet 085 U3f)
        "name":          display_name,
        "fm_file":       fm_file,
        "timestamp":     meta.timestamp,
        "artifact_type": art_type,
        "capabilities":  sorted(capabilities_for(art_type)),
        "origin":        getattr(meta, "origin", "Import"),
        "is_addon":      meta.is_addon,
        "root_uuid":     meta.root_uuid or "",
        "tags":          tags_map.get(meta.uuid, []),
        "is_schema":     getattr(meta, "is_schema", False),
        "indexable":     is_indexable_type(art_type),
        "has_source":    getattr(meta, "has_source", False),
        "xml_bytes":     getattr(meta, "xml_bytes", 0),
    }


@router.get("/library/artifacts/search", dependencies=[Depends(require_auth)])
def search_artifacts(
    q: str = "",
    type: str = "",
    origin: str = "",
    tag: str = "",
    root_uuid: str = "",
    exclude: str = "",
    requires_artifact: bool = False,
    page: int = 1,
    per_page: int = 20,
) -> JSONResponse:
    """Paginated artifact search used by the Artifact Picker dialog, the Explorer session modal and
    the Patch (ISV) page's "Recent ISV patches" strip.

    `origin` filters by creation flow ({WebUI, Job, Merge, Patch (ISV), MCP, Reabsorb, Seed}; `Import`
    remains a recognized legacy value — packet 1169) — e.g. the Patch (ISV) page lists recent ISV
    patches via origin="Patch (ISV)".

    Served ENTIRELY from the persistent catalog (packet 1361-01). The two FileMaker paths this route
    used to carry — a bounded ``ArtifactsRepo.page_metas`` when the projection backfill was complete,
    and an ``iter_artifact_metas()`` scan otherwise — are both gone. A picker keystroke no longer
    reaches the database at all: the rows are resident, and every narrowing below is a slice over
    them. This route carries the same four-state contract as the list route (ruling D3), because a
    picker that silently shows no artifacts during an outage is the defect class packet 1369 closed
    on the Jobs side."""
    from corpusfm.storage import get_backend

    per_page = max(1, min(per_page, 100))
    page = max(1, page)

    _backend, view = read_catalog(get_backend)
    if view.failed:
        return JSONResponse({
            "rows": [], "total": 0, "page": page, "per_page": per_page, "has_more": False,
            "catalog_failed": True, "unavailable": True, "reason": "storage",
        })
    tags_map = view.tags

    # Index-narrowed BEFORE anything is projected or copied: type / origin / root / tag / exclude
    # are keyed lookups, and the picker's own substring surface (primary name + file name) is
    # matched on the catalog's normalized name text. A keystroke touches neither the database
    # nor the whole catalog.
    ids = view.candidate_uuids(type=type, origin=origin, root_uuid=root_uuid,
                               tag=("" if tag == "__untagged__" else tag),
                               exclude_uuid=exclude)
    ids = set() if ids is None else ids
    q_lower = q.strip().lower()
    if q_lower:
        ids = {u for u in ids if view.matches_name(u, q_lower)}
    if tag == "__untagged__":
        ids = {u for u in ids if not tags_map.get(u)}

    filtered: list[dict] = []
    for rec in view.projections_of(ids):
        meta = rec.get("meta")
        if meta is None or not meta.file_name:
            continue
        item = _picker_item(meta.file_name, meta, tags_map)
        if requires_artifact and not item["is_schema"]:
            continue
        filtered.append(item)

    total = len(filtered)
    start = (page - 1) * per_page
    page_items = filtered[start:start + per_page]

    return JSONResponse({
        "rows":     page_items,
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "has_more": start + per_page < total,
        **_catalog_failure_keys(view),
    })


from corpusfm.artifact.capabilities import DELIVERABLE_EXT as _DELIVERABLE_EXT


# `_meta_sidecar` is gone (packet 1226). It ferried the record fields an Artifact does not carry —
# name/description/memory/tags/origin — beside the payload as a separate `meta.json` member, because
# the download had no single document to put them in. It has one now, and those fields live INSIDE the
# externalized artifact: `corpusfm.artifact.document`.


def require_download_access(request: Request) -> None:
    """Auth for the download route: session OR MCP bearer (existing) OR a the Machine Key-signed expiring URL
    (packet 1166 A3-auth). The signed path lets the AI `curl` a container's bytes with NO standing
    credential — the signature carries no secret. `container=` is the SOLE selector bound into the
    signature (no `form`), so the signed path uses `container=` only. The VISIBLE_TYPES fence runs AFTER
    the signature check (a valid sig to a non-visible/typeless record is still refused)."""
    q = request.query_params
    sig = q.get("sig")
    if sig:
        from corpusfm.app.web.artifact_ref import resolve_ref
        from corpusfm.app.web.container_download import is_visible
        from corpusfm.core import crypto
        from corpusfm.storage import get_backend
        container = q.get("container") or ""
        exp = q.get("exp") or ""
        ref = request.path_params.get("ref") or ""
        backend = get_backend()
        uuid, err = resolve_ref(backend, ref)
        if err is None and crypto.verify_download(uuid, container, exp, sig):
            if is_visible(backend.get_artifact_meta(uuid)):
                return
        raise HTTPException(status_code=403, detail="Invalid or expired download signature")
    # No signature → the standing session/bearer path (unchanged), gated by library_mcp.
    require_auth_or_mcp_token(request)


@router.get("/artifact-download/{ref:path}", dependencies=[Depends(require_download_access)])
def artifact_download(ref: str, form: str = None, container: str = None):
    """Download an artifact — never the original ingested XML unless it was retained (packet 1034).

    `container` (packet 1166) selects a RAW retained container directly, reaching all four blobs + icon:
      • SourceXML → `.xml`; ArtifactData → the deliverable file (deliverable) or `.artifact`
        (schema); SummariesData / NameMapData → `.json`; icon → `.png`.
      An absent slot 404s with a "slot not present" reason (never a 500). This is the SOLE addressing
      scheme on the Machine Key-signed path (no `form=` on a signed URL — two schemes for the same bytes make
      the signature ambiguous). The legacy `form=` below stays on the session/bearer path.

    `form` (session/bearer only) selects the packaged shape:
      • form="artifact"  → the portable envelope, downloaded as a plain **.zip** (`meta.json`
        sidecar + payload). Re-import recognises it by content, not by name.
      • form="raw"       → the simple file (deliverable XML, or a schema's retained source), zipped
        like every download (packet 1226). The Raw tab reads clip text from `/clip-xml`, not here.
      • default (no form / no container) → back-compat: raw for a deliverable, envelope for a schema.

    ``ref`` is the record UUID (or a human alias, resolved here — packet 085 U3f); the served
    filename derives from the artifact's PrimaryName."""
    from fastapi.responses import Response
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.artifact.capabilities import DELIVERABLE_TYPES
    from corpusfm.storage import get_backend
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        raise HTTPException(status_code=err.status_code, detail="Not found")
    meta = backend.get_artifact_meta(uuid)
    if meta is None:
        raise HTTPException(status_code=404, detail="Not found")
    atype = getattr(meta, "artifact_type", "")
    is_deliverable = atype in DELIVERABLE_TYPES

    # container= : raw single-container download (packet 1166 A2). VISIBLE_TYPES-fenced; an absent slot
    # 404s with a reason (the has_* flags decide presence — an empty slot is normal, not an error).
    if container:
        from corpusfm.app.web import container_download as _cd
        if container not in _cd.CONTAINER_NAMES:
            raise HTTPException(status_code=400,
                                detail=f"Unknown container '{container}'. One of: {', '.join(_cd.CONTAINER_NAMES)}")
        if not _cd.is_visible(meta):
            raise HTTPException(status_code=404, detail="Not found")
        if not _cd.present(meta, container):
            raise HTTPException(status_code=404,
                                detail=f"Container '{container}' not present — {_cd.absent_reason(container)}.")
        payload = _cd.load_container(backend, uuid, container, meta=meta)
        if payload is None:
            raise HTTPException(status_code=404,
                                detail=f"Container '{container}' has no content for this record.")
        media_type, ext = _cd.content_type_and_ext(container, meta)
        _cbase = _envelope_base(meta)
        if _cd.is_zipped(container, meta):
            return _zipped(f"{_cbase}.{ext}", payload)
        return Response(content=payload, media_type=media_type,
                        headers={"Content-Disposition": f'attachment; filename="{_cbase}.{ext}"'})
    # Naming doctrine (packet 036): the download is named with the PRIMARY name (the headline shown
    # in the catalog) so the round-trip holds — download → filename = primary → reimport reads the
    # stem back as the primary. Sanitize for a filesystem-safe filename; fall back to the FileName
    # (or a generic) when no primary is stored.
    _primary = (meta.name or "").strip()
    base = "".join(c if c.isalnum() or c in " ._-" else "_" for c in _primary).strip(" ._-") \
        or (meta.file_name or "artifact")

    form = (form or "").lower()
    if not form:
        form = "raw" if is_deliverable else "artifact"

    if form == "raw":
        if is_deliverable:
            xml = backend.load_deliverable_xml(uuid)
            if xml is None:
                raise HTTPException(status_code=404, detail="No deliverable XML for this artifact")
            ext = _DELIVERABLE_EXT.get(atype, "xml")
            return _zipped(f"{base}.{ext}", xml)
        # Schema raw = the retained source XML, only when the user chose to keep it.
        if not getattr(meta, "has_source", False):
            raise HTTPException(status_code=404,
                                detail="Raw source XML was not retained for this artifact.")
        xml = backend.load_raw_xml(uuid)
        if xml is None:
            raise HTTPException(status_code=404, detail="No source XML stored for this artifact")
        # Zipped, always (packet 1226): a retained SaveAsXML export runs to tens or hundreds of MB and
        # compresses enormously. Deliverable raw above is zipped too (developer ruling, 2026-07-31:
        # no exceptions to the compression rule).
        return _zipped(f"{base}.xml", xml)

    # form == "artifact": the portable .artifact envelope (zip = meta.json sidecar + one payload).
    # ONE view of the persistent catalog for the tag round-trip; never a database read.
    built = _build_artifact_envelope(backend, uuid, meta, tags_map=download_tag_map(backend))
    if built is None:
        raise HTTPException(status_code=404, detail="No artifact to download")
    _base, blob = built
    # `<name>.artifact.zip` (packet 1226) — this REVERSES the earlier `.artifact` → `.zip` rename,
    # deliberately. That rename argued a bespoke extension "told nothing downstream what to do with
    # it". Under the current frame the extension's job is to say THIS IS A CORPUSFM ARTIFACT, which is
    # exactly what a user handing the file to an AI needs it to say. Keeping `.zip` on the end means it
    # still double-clicks open on Windows and macOS with nothing installed. Re-import continues to
    # recognise the envelope by CONTENT, so every older download still imports.
    return Response(content=blob, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{_base}.artifact.zip"'})


def _zipped(inner_name: str, payload: bytes):
    """Serve `payload` as a single-member zip named `<inner_name>.zip`.

    ZIP rather than gzip on purpose: a `.zip` opens by double-click on Windows and macOS with nothing
    installed and `.gz` does not, and the whole point is handing the file to a person or an AI with no
    tooling to hand.
    """
    import io
    import zipfile
    from fastapi.responses import Response
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(inner_name, payload)
    return Response(content=buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{inner_name}.zip"'})


def _envelope_base(meta) -> str:
    """Filesystem-safe base name for an artifact's `.artifact` envelope (the PrimaryName, sanitized)."""
    primary = (getattr(meta, "name", "") or "").strip()
    return "".join(c if c.isalnum() or c in " ._-" else "_" for c in primary).strip(" ._-") \
        or (getattr(meta, "file_name", "") or "artifact")


def download_tag_map(backend) -> dict:
    """The tag map ONE download or bundle reuses — taken from the persistent catalog ONCE.

    A download is not a catalog surface. It is a best-effort portable-metadata round-trip riding
    beside one, so it must never provoke a database read and must never fall back to FileMaker for
    tags (developer ruling): it uses `catalog.peek`, which cannot construct or validate anything, and
    with no usable model it simply ships without tags. Taken ONCE per download/bundle, so an
    N-artifact bundle costs one lookup rather than N."""
    from corpusfm.server import catalog
    try:
        view = catalog.peek(backend)
        return view.tags if view.servable else {}
    except Exception:
        return {}


def _build_artifact_envelope(backend, uuid: str, meta, *, tags_map: dict):
    """Build the externalized artifact — ONE document, zipped (packet 1226).

    Returns (base, zip_bytes), or None when the payload can't be read. Shared by the single-artifact
    download route and the multi-item bundle (packet 1063).

    Every artifact type produces the same top-level key set; only the payload's content differs. The
    document is ASSEMBLED here from the stored artifact plus the record row — nothing is stored in this
    form, so no record is reingested and no stored blob is rewritten.
    """
    import base64
    import io
    import json
    import zipfile
    from corpusfm.artifact.capabilities import DELIVERABLE_TYPES
    from corpusfm.artifact.document import build_document
    base = _envelope_base(meta)
    atype = getattr(meta, "artifact_type", "")
    if atype in DELIVERABLE_TYPES:
        # A deliverable's stored bytes ARE its content, not its source — they travel inside the
        # document. (The fence is on the retained SourceXML CONTAINER, which never travels; there is
        # a separate button for that.)
        payload = backend.load_deliverable_xml(uuid)
        if payload is None:
            return None
    else:
        try:
            payload = backend.load_artifact(uuid).to_dict()
        except Exception:
            return None
    record_tags = list(tags_map.get(uuid) or [])
    # The icon travels base64 (packet 1254). Read through the storage protocol's `load_icon` rather
    # than the jor's already-base64 `icon_b64`: the protocol method exists on both backends, raw jor
    # access does not, and one decode+encode of a few KB does not justify a backend-specific path.
    icon = getattr(backend, "load_icon", lambda _u: None)(uuid)
    icon_b64 = base64.b64encode(icon).decode("ascii") if icon else ""
    doc = build_document(meta, payload, record_tags, icon_b64)
    blob = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{base}.artifact", blob)
    return base, buf.getvalue()


@router.post("/artifacts/download-bundle", dependencies=[Depends(require_auth_or_mcp_token)])
async def artifacts_download_bundle(request: Request):
    """Stream ONE `.zip` bundle of several selected artifacts (packet 1063; extended packet 1166).

    A deliberate single-download: browsers block/prompt on multiple simultaneous downloads, so firing
    N `<a download>` clicks is unreliable — this bundles the selection server-side instead.

    Body: ``{"refs": [<ref>, …], "form": "artifact", "containers": [<name>, …]}``.
      • `containers` (packet 1166) → RAW container mode: each selected container of each record is laid
        out ``<artifact_type>/<sanitized_name>__<uuid8>.<ext>`` plus a top-level ``MANIFEST.json`` that
        carries the provenance filenames can't (per record: uuid · type · name · file_name · timestamp ·
        origin · fm_version · description · memory · containers saved · skipped-with-reason). An absent
        slot / non-VISIBLE ref is SKIPPED with a reason, never failing the whole bundle.
      • else `form` (default "artifact") → each record's `.artifact` envelope, as before.

    An unreadable/not-found ref is skipped (never fails the whole bundle); 400 on empty refs; 404 when
    nothing was served. Auth: session or MCP token, then the router's `library_mcp` gate."""
    import io
    import json as _json
    import zipfile
    from fastapi.responses import Response
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.app.web import container_download as _cd
    from corpusfm.storage import get_backend
    try:
        body = await request.json()
    except Exception:
        body = {}
    refs = [r for r in (body.get("refs") or []) if isinstance(r, str) and r.strip()]
    if not refs:
        raise HTTPException(status_code=400, detail="No artifacts selected.")
    containers = [c for c in (body.get("containers") or []) if isinstance(c, str) and c in _cd.CONTAINER_NAMES]
    backend = get_backend()
    # ONE view for the whole bundle (packet 1361-01): never a database read, never
    # a per-member lookup.
    tag_map = download_tag_map(backend)
    outer = io.BytesIO()
    used: dict = {}
    n_added = 0

    with zipfile.ZipFile(outer, "w", zipfile.ZIP_DEFLATED) as z:
        if containers:
            manifest = []
            for ref in refs:
                uuid, err = resolve_ref(backend, ref)
                meta = backend.get_artifact_meta(uuid) if err is None else None
                if not _cd.is_visible(meta):
                    manifest.append({"ref": ref, "skipped": "not a visible catalog record"})
                    continue
                atype = getattr(meta, "artifact_type", "") or "Unknown"
                base = _envelope_base(meta)
                saved, skipped = [], {}
                for c in containers:
                    if not _cd.present(meta, c):
                        skipped[c] = _cd.absent_reason(c)
                        continue
                    payload = _cd.load_container(backend, uuid, c, meta=meta)
                    if payload is None:
                        skipped[c] = "container has no readable content"
                        continue
                    _mt, ext = _cd.content_type_and_ext(c, meta)
                    member = f"{atype}/{base}__{uuid[:8]}.{ext}"
                    if member in used:            # de-collide equal (type,name,uuid8,ext)
                        used[member] += 1
                        member = f"{atype}/{base}__{uuid[:8]} ({used[member]}).{ext}"
                    else:
                        used[member] = 0
                    z.writestr(member, payload)
                    saved.append(c)
                    n_added += 1
                manifest.append({
                    "uuid": uuid, "artifact_type": atype, "name": getattr(meta, "name", ""),
                    "file_name": getattr(meta, "file_name", ""), "timestamp": getattr(meta, "timestamp", ""),
                    "origin": getattr(meta, "origin", ""), "fm_version": getattr(meta, "fm_version", ""),
                    "description": getattr(meta, "description", ""), "memory": getattr(meta, "memory", ""),
                    "containers_saved": saved, "skipped": skipped,
                })
            z.writestr("MANIFEST.json", _json.dumps(manifest, ensure_ascii=False, indent=2))
        else:
            for ref in refs:
                uuid, err = resolve_ref(backend, ref)
                if err is not None:
                    continue
                meta = backend.get_artifact_meta(uuid)
                if meta is None:
                    continue
                built = _build_artifact_envelope(backend, uuid, meta, tags_map=tag_map)
                if built is None:
                    continue
                base, blob = built
                # De-collide equal PrimaryNames so a member isn't silently overwritten in the zip.
                name = f"{base}.artifact.zip"
                if name in used:
                    used[name] += 1
                    name = f"{base} ({used[name]}).artifact.zip"
                else:
                    used[name] = 0
                z.writestr(name, blob)
                n_added += 1

    if n_added == 0:
        raise HTTPException(status_code=404, detail="None of the selected artifacts could be read.")
    return Response(content=outer.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="corpusfm-artifacts-{n_added}.zip"'})


@router.get("/artifact-icon/{ref:path}", dependencies=[Depends(require_auth)])
def artifact_icon(ref: str) -> Response:
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        raise HTTPException(status_code=404, detail="Icon not found")
    # The icon rides in the record (icon_b64) on both backends — record-keyed, no filesystem path.
    icon = getattr(backend, "load_icon", lambda _u: None)(uuid)
    if not icon:
        raise HTTPException(status_code=404, detail="Icon not found")
    return Response(content=icon, media_type="image/png")


def _raw_record(backend, uuid: str) -> dict:
    """The raw stored record dict (jor) — cheap (no artifact-blob download); carries fields
    not on ArtifactMeta. Both backends expose load_record_jor (addressed by record UUID)."""
    try:
        return backend.load_record_jor(uuid) or {}
    except Exception:
        return {}


def _provenance_from_record(raw: dict) -> dict:
    """Best-effort {created_at, corpusfm_build, catalog_version} from the raw stored record.
    These provenance fields are not on ArtifactMeta, so the detail reads them off the record."""
    out = {}
    for canon, keys in (
        ("created_at", ("created_at", "CreatedAt")),
        ("corpusfm_build", ("corpusfm_build", "CorpusfmBuild", "build")),
        ("catalog_version", ("catalog_version", "CatalogVersion")),
    ):
        for k in keys:
            if raw.get(k):
                out[canon] = raw[k]
                break
    return out


@router.get("/library/git-registrations", dependencies=[Depends(require_auth)])
def library_git_registrations() -> JSONResponse:
    """Registered git credentials for the Export-tab picker. cred_type + repo_locked let the UI
    follow the credential's character: a PAT exposes an editable repo, a deploy key a fixed one."""
    try:
        from corpusfm.core.git_formatter import list_registrations
        regs = [{"name": r.name, "cred_type": getattr(r, "cred_type", "pat"),
                 "repo": getattr(r, "repo", ""), "branch": getattr(r, "branch", ""),
                 "repo_locked": getattr(r, "cred_type", "pat") == "deploy_key"}
                for r in list_registrations()]
    except Exception:
        regs = []
    return JSONResponse({"registrations": regs})


# NOTE: defined BEFORE the greedy {rel_path:path} detail route so the suffix matches here.
@router.get("/library/artifacts/{ref:path}/git-target", dependencies=[Depends(require_auth)])
def get_artifact_git_target(ref: str) -> JSONResponse:
    """The artifact's OWN git target — {registration, repo}, inherited from its job at ingest
    then independently editable. Empty when none set. ``ref`` = record UUID (or alias, 085 U3f)."""
    try:
        from corpusfm.app.web.artifact_ref import resolve_ref
        from corpusfm.server import git_targets
        from corpusfm.storage import get_backend
        uuid, err = resolve_ref(get_backend(), ref)
        if err is not None:
            return JSONResponse({"registration": "", "repo": ""})
        return JSONResponse(git_targets.get_target(uuid))
    except Exception:
        return JSONResponse({"registration": "", "repo": ""})


@router.put("/library/artifacts/{ref:path}/git-target", dependencies=[Depends(require_auth)])
def set_artifact_git_target(ref: str, body: dict) -> JSONResponse:
    """Set the artifact's git target (decoupled from its job). A deploy-key credential's repo
    is fixed — the stored repo is forced to the registration's bound repo regardless of input."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.server import git_targets
    from corpusfm.storage import get_backend
    uuid, err = resolve_ref(get_backend(), ref)
    if err is not None:
        return err
    registration = "" if body is None else (body.get("registration") or "").strip()
    repo = "" if body is None else (body.get("repo") or "").strip()
    if registration:
        try:
            from corpusfm.core.git_formatter import get_registration
            reg = get_registration(registration)
            if getattr(reg, "cred_type", "pat") == "deploy_key":
                repo = reg.repo  # bound — ignore any caller override
        except Exception:
            pass
    return JSONResponse(git_targets.set_target(uuid, registration, repo))


# NOTE: defined BEFORE the greedy {rel_path:path} detail route so "/…/history" matches here.
@router.get("/library/artifacts/{ref:path}/history", dependencies=[Depends(require_auth)])
def artifact_history(ref: str) -> JSONResponse:
    """This artifact's HISTORY event mentions (diffs/patches/merges/arrival/enrichment) —
    the same HISTORY source the Logs panel reads, scoped to one record (085 U3c). An indexed
    two-slot read (UUIDStorage OR UUIDRelatedStorage) newest-first. ``ref`` = record UUID (085 U3f)."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    from corpusfm.server.history import list_history_for
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        return err
    return JSONResponse({"events": list_history_for(backend, uuid)})


def _related_row(rec: dict) -> dict:
    """One `same_root` row, from a persistent-catalog projection (packet 1361-01)."""
    return {"uuid": rec.get("uuid", ""), "file_name": rec.get("file_name", ""),
            "name": rec.get("name", ""), "type": rec.get("artifact_type", ""),
            "origin": rec.get("origin", ""), "timestamp": rec.get("timestamp", ""),
            "is_latest": bool(rec.get("is_latest", False))}


@router.get("/library/artifacts/{ref:path}/related", dependencies=[Depends(require_auth)])
def artifact_related(ref: str) -> JSONResponse:
    """The detail pop-over's Related tab — two neutral relationship sections, the viewed artifact
    excluded. Lazy: fetched only when the tab is opened. Duplicates are surfaced, never prevented
    (packet 077-D principle).

    - ``same_root``: the same FM file lineage (same RootUUID) — other snapshots of the file, the
      addon companion, merged children.
    - ``built_from_this``: the merges built FROM this artifact (HISTORY reverse lookup on the
      parent's record UUID; a child no longer in the catalog renders inert from its snapshot).

    **Where each half comes from, and why they differ (developer ruling, 2026-09-01).** The rows are
    STORAGE records, so they come from ONE persistent catalog: `same_root` off its root-UUID index,
    and each merge child hydrated from the same catalog. The old path ran
    `ArtifactsRepo.same_root()` plus a `repo.get()` per child straight at FileMaker — a per-request
    STORAGE query and N keyed reads on a tab the user opens casually, and a second view of the same
    catalog that could disagree with the page around it.

    **HISTORY stays a direct indexed read**, deliberately: it is outside the synchronized catalog,
    it is the AUTHORITY on which merges were built from this record, and the catalog cannot answer
    it. That asymmetry is the point — the relationship comes from HISTORY, the rows come from the
    catalog.

    A catalog whose database read FAILED is reported as such rather than as an empty relationship
    set: "this artifact is related to nothing" and "we cannot tell you" are different claims, and the
    second must not be rendered as the first.

    Packet 1216 removed a third section, ``same_source`` ("byte-identical stored source"). It
    answered "these are the same snapshot", a distinction that only mattered to dedup — and dedup
    was retired by packet 085. Two exports of one file still find each other here, through the
    file's own identity."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    from corpusfm.server.history import list_merges_built_from

    backend, view = read_catalog(get_backend)
    if view.failed:
        return JSONResponse({
            "same_root": [], "built_from_this": [],
            "catalog_failed": True, "unavailable": True, "reason": "storage",
        })
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        return err
    viewed = view.projection(uuid)
    if viewed is None:
        return JSONResponse({"error": "artifact not found"}, status_code=404)

    # Newest-first, the order this tab has always presented — the catalog's root index is a
    # membership index, not an ordering, so the surface sorts its own rows.
    same_root = [_related_row(r)
                 for r in sorted(view.same_root(viewed.get("root_uuid", ""), exclude_uuid=uuid),
                                 key=lambda r: r.get("timestamp", ""), reverse=True)]
    built: list = []
    for m in list_merges_built_from(backend, uuid):
        child = m.get("child_ref", "")   # the merge child's record UUID (085 U3f)
        cv = view.projection(child) if child else None
        if cv is not None:
            built.append({"uuid": cv.get("uuid", child),
                          "name": cv.get("name") or cv.get("file_name", ""),
                          "type": cv.get("artifact_type", ""),
                          "timestamp": cv.get("timestamp", ""), "exists": True})
        else:
            # The child left the catalog. The HISTORY event's own snapshot is the only record of
            # what it was, and rendering it inert is how a deleted merge child stays visible.
            snap = m.get("snapshot") or {}
            built.append({"uuid": child, "name": snap.get("label") or child or "(removed)",
                          "type": "MergedXML", "timestamp": m.get("ts", ""), "exists": False})
    return JSONResponse({"same_root": same_root, "built_from_this": built,
                         **_catalog_failure_keys(view)})


# ── Object evidence (detail pop-over Evidence tab) ────────────────────────────────
# The browser arm of the evidence workflow — same neutral, query-time core logic the MCP tools
# use (corpusfm/core/evidence.py), nothing computed in the browser, nothing stored. Registered
# BEFORE the catch-all /library/artifacts/{ref:path} so the literal suffix wins.

def _evidence_artifact(ref: str):
    """(artifact, uuid, error_response) for an evidence request. ``ref`` is a record UUID (or an
    alias, resolved here — packet 085 U3f); error_response is a JSONResponse to return as-is or None."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        return None, "", err
    meta = backend.get_artifact_meta(uuid)
    if meta is None:
        return None, "", JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    if not getattr(meta, "is_schema", False):
        return None, "", JSONResponse(
            {"ok": False, "error": "This artifact carries no parsed schema — nothing to inspect."},
            status_code=400)
    try:
        return backend.load_artifact(uuid), uuid, None
    except Exception as exc:  # noqa: BLE001
        return None, "", JSONResponse({"ok": False, "error": f"Could not load artifact: {exc}"}, status_code=500)


@router.get("/library/artifacts/{ref:path}/clip-xml", dependencies=[Depends(require_auth)])
def artifact_clip_xml(ref: str) -> JSONResponse:
    """The stored fmClip XML as JSON text, for the Raw tab's view and Copy XML (packet 1420).

    Separate from `/artifact-download` on purpose: every download is a ZIP (packet 1226), and the Raw
    tab once read that response with `r.text()`, putting decoded ZIP bytes on the clipboard."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        raise HTTPException(status_code=err.status_code, detail="Not found")
    meta = backend.get_artifact_meta(uuid)
    if meta is None:
        raise HTTPException(status_code=404, detail="Not found")
    if getattr(meta, "artifact_type", "") != ArtifactType.CLIPBOARD_XML.value:
        raise HTTPException(status_code=400, detail="Not an fmClip artifact")
    xml = backend.load_deliverable_xml(uuid)
    if xml is None:
        raise HTTPException(status_code=404, detail="No clip XML stored for this artifact")
    try:
        text = xml.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=422, detail="Stored clip XML is not valid UTF-8")
    return JSONResponse({"ok": True, "uuid": uuid, "xml": text})


@router.get("/library/artifacts/{ref:path}/objects", dependencies=[Depends(require_auth)])
def artifact_objects(ref: str, q: str = "", limit: int = 30) -> JSONResponse:
    """Search schema objects in one artifact (the Evidence-tab object picker). Case-insensitive
    substring on name / item_id; folders excluded; query-time only."""
    art, _uuid, err = _evidence_artifact(ref)
    if err is not None:
        return err
    ql = (q or "").strip().lower()
    limit = max(1, min(100, int(limit)))
    matches = []
    for it in art.items.values():
        if getattr(it, "is_folder", False):
            continue
        name = it.name or ""
        if ql and ql not in name.lower() and ql not in it.item_id.lower():
            continue
        matches.append({"item_id": it.item_id, "section": it.section, "name": name})
    matches.sort(key=lambda o: (o["section"], (o["name"] or o["item_id"]).lower()))
    return JSONResponse({"ok": True, "objects": matches[:limit],
                         "truncated": len(matches) > limit, "match_count": len(matches)})


@router.get("/library/artifacts/{ref:path}/evidence", dependencies=[Depends(require_auth)])
def artifact_object_evidence(ref: str, object: str = "", section: str = "",
                             limit: int = 20) -> JSONResponse:
    """Neutral, query-time evidence for ONE object — object_evidence + change_impact_evidence + a
    copy-ready markdown brief. Reuses core/evidence.py (no browser logic). Never a verdict."""
    from corpusfm.core import evidence as ev
    obj = (object or "").strip()
    if not obj:
        return JSONResponse({"ok": False, "error": "Select an object first."}, status_code=400)
    art, uuid, err = _evidence_artifact(ref)
    if err is not None:
        return err
    item = ev.find_artifact_item(art, obj, section=(section or None))
    if item is None:
        return JSONResponse({"ok": False, "error": f"No object matched {obj!r}."}, status_code=404)
    lim = max(1, min(50, int(limit)))
    obj_ev = ev.object_evidence(art, item, limit=lim)
    impact = ev.change_impact_evidence(art, item, limit=lim)
    label = art.identity.file_name if getattr(art, "identity", None) else uuid
    brief = (ev.format_object_markdown(label, obj_ev) + "\n\n---\n\n"
             + ev.format_change_impact_markdown(label, impact))
    return JSONResponse({"ok": True, "object": obj_ev.to_dict(),
                         "impact": impact.to_dict(), "brief": brief})


@router.get("/library/artifacts/{ref:path}/attention-signals", dependencies=[Depends(require_auth)])
def artifact_attention(ref: str, section: str = "", limit: int = 8) -> JSONResponse:
    """Neutral artifact-WIDE triage signals (same core as the get_artifact_attention_signals MCP
    tool) for the Evidence tab's "what to look at first" section — objects grouped under neutral
    signal kinds, each pointing back to concrete objects + their counts. A reason to look, never a
    verdict. Query-time only, nothing stored."""
    from corpusfm.core import evidence as ev
    art, _uuid, err = _evidence_artifact(ref)
    if err is not None:
        return err
    lim = max(1, min(25, int(limit)))
    res = ev.artifact_attention_signals(art, limit=lim, section=(section or None))
    return JSONResponse({"ok": True, **res.to_dict()})


def _display_file_name(meta) -> str:
    """The real FM file name for display. meta.file_name is the archive DIRECTORY name,
    and addon snapshots carry an internal '_addon' storage suffix to keep them separate
    from the SaveAsXML dir — that suffix is NOT part of the file name, so strip it for
    AddonXML. The .fmp12 suffix (the actual file extension) is always kept."""
    fn = meta.file_name or ""
    if getattr(meta, "artifact_type", "") == "AddonXML" and fn.endswith("_addon"):
        fn = fn[:-len("_addon")]
    return fn


def _resolve_job_name(job_uuid: str) -> str:
    """The current name of the job with this uuid, for DISPLAY only. '' if none (deleted/none)."""
    if not job_uuid:
        return ""
    try:
        from corpusfm.server.jobs.store import find_job_by_id
        job = find_job_by_id(job_uuid)
        return job.name if job is not None else ""
    except Exception:
        return ""


@router.get("/library/artifacts/{ref:path}", dependencies=[Depends(require_auth)])
def artifact_detail(ref: str) -> JSONResponse:
    """Full artifact-record/1 for one artifact (no usage/action history). ``ref`` is a record
    UUID (or a human alias, resolved here — packet 085 U3f).

    ONE record read serves the whole payload (audit #1 FETCH-ONCE): meta, provenance,
    merge-parent refs, and the projected analyzer status all ride the same jor — the
    same-record re-fetches and the common-case blob download are gone."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    from corpusfm.storage.artifact_record import meta_from_jor
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        return err
    record = _raw_record(backend, uuid)
    if record:
        meta = meta_from_jor(record, uuid=uuid)
    else:
        meta = backend.get_artifact_meta(uuid)   # test doubles without load_record_jor
    if meta is None or not meta.file_name:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    return JSONResponse({
        "uuid":        meta.uuid,
        "name":        meta.name or "",
        "type":        meta.artifact_type,
        # Server-authored, as on list rows (packet 1472): the detail's Check out gates on `diff`.
        "capabilities": sorted(capabilities_for(meta.artifact_type)),
        "origin":      meta.origin,
        "description": meta.description,
        "memory":      meta.memory,
        # Artifact→Job is a UUID link; the name is resolved live for DISPLAY only (never stored
        # or matched on). Empty if the job was renamed-away/deleted — the uuid link still holds.
        "job_uuid":    getattr(meta, "job_uuid", "") or "",
        "run_uuid":    getattr(meta, "run_uuid", "") or "",
        "job_name":    _resolve_job_name(getattr(meta, "job_uuid", "") or ""),
        "source_server": dict(getattr(meta, "source_server", None) or {}),
        "identity": {
            "file_name":  _display_file_name(meta),
            "root_uuid":  meta.root_uuid,
            "fm_version": meta.fm_version,
            "timestamp":  meta.timestamp,
        },
        "provenance":  _provenance_from_record(record),
        "content": {
            "artifact_type": getattr(meta, "artifact_type", ""),   # drives the raw-download button (packet 1034)
            "is_schema":     getattr(meta, "is_schema", False),
            "indexable":     is_indexable_type(getattr(meta, "artifact_type", "")),  # packet 1042
            "has_name_map":  getattr(meta, "has_name_map", False),
            "has_summaries": getattr(meta, "has_summaries", False),
            "summarizable_count": getattr(meta, "summarizable_count", 0),
            "has_source":    getattr(meta, "has_source", False),   # (packet 059)
            "xml_bytes":     getattr(meta, "xml_bytes", 0),
            # Packet 1467: an outstanding mark from the update that changed what ingestion stores.
            "reingest_status": _reingest_status(meta),
            "reingest_required": getattr(meta, "reingest_required", ""),
        },
        "merge_parents": _merge_parents(backend, uuid, meta, record=record),
        "analysis": _gap_analysis(backend, uuid, meta, record=record),
    })


def _merge_parent_refs(backend, uuid: str, record: "dict | None" = None) -> list:
    """The two source parents of a MergedXML as [{uuid}] — read from the CHEAP record key stamped
    at merge time. [] if the record carries none.

    Packet 1216 removed the blob fallback: parent identity used to be duplicated into the merged
    artifact as MergeProvenance so it could be recovered from a downloaded blob. A parent link is a
    fact about a record in THIS catalog, and an artifact travels — so the link now lives only on the
    record, for the life of the record. A pre-1216 merge whose record was never stamped shows no
    parents rather than inventing them from a hash."""
    raw = record if record is not None else _raw_record(backend, uuid)
    # One canonical stored key: MergeParentRefs (the PascalCase jor schema; update_record maps the
    # app-side `merge_parent_refs` onto it). Packet 085 U3d retired the lowercase/`MergeParents`
    # dual reads — a fresh-install-only build carries no legacy-shaped records.
    refs = raw.get("MergeParentRefs")
    if isinstance(refs, str):
        import json
        try:
            refs = json.loads(refs)
        except Exception:
            refs = None
    if refs:
        return [r for r in refs if isinstance(r, dict)]
    return []


def _merge_parents(backend, uuid: str, meta, record: "dict | None" = None) -> list:
    """For a MergedXML record, its two source artifacts as {uuid, name, type, exists}, so the
    detail can link back. Each parent is addressed by its RECORD UUID. A parent no longer in the
    catalog comes back exists=False and the link renders inert — including the case where the
    parent was REIMPORTED, which makes it a new record with a new UUID. That is the honest outcome
    of packet 1216's rule, not a regression to work around. [] for non-merged records."""
    if getattr(meta, "artifact_type", "") != "MergedXML":
        return []
    refs = _merge_parent_refs(backend, uuid, record=record)
    if not refs:
        return []

    out = []
    for ref in refs:
        pu = (ref.get("uuid") or "").strip()
        pm = None
        if pu:
            try:
                pm = backend.get_artifact_meta(pu)
            except Exception:
                pm = None
        out.append({
            "uuid":     pu,
            "name":     (pm.name or pm.file_name) if pm else "(unknown)",
            "type":     pm.artifact_type if pm else "",
            "exists":   pm is not None,
        })
    return out


def _gap_analysis(backend, uuid: str, meta, record: "dict | None" = None) -> dict:
    """Gap analysis for the Health tab. The analyzer status (packet 072-D: "analyzed clean" vs
    "analyzer crashed") is PROJECTED into the record at ingest (`analyzer_failed`, audit #1
    NO-BLOB) — so the common clean case (`gap_issues == 0`) never downloads the artifact blob.
    Only a FLAGGED record loads the profile, to recount fresh (absent sections suppressed; the
    real unmapped step IDs / reference types / sections listed).

    Packet 1476: the schema-compatibility notice and the projection limits are read from the same
    record, so a newer-than-validated schema with zero gaps still reaches the view without a blob
    load, and the view does not call it simply "Clean"."""
    out = {"gap_issues": meta.gap_issues, "gap_unmapped": list(meta.gap_unmapped or []),
           "gap_step_ids": [], "gap_ref_types": [],
           "clip_gaps": [], "clip_elements_checked_ids": [], "clip_inferred_fm_form": "",
           "is_clip": False,
           "analyzer_incomplete": [], "analysis_ok": True,
           "schema_compatibility": dict(getattr(meta, "schema_compatibility", None) or {}),
           "projection_limits": list(getattr(meta, "projection_limits", None) or [])}
    if not getattr(meta, "is_schema", False):
        # packet 1080 §4 — a stored clip carries its OWN gap signal (packet 1079), and an incoming clip
        # is the only FMXML that comes toward us, so it is the first place clip-format drift is
        # observable. It was populated at ingest but only validate_clip ever showed it; someone browsing
        # the catalog met a blank Health tab. Same 072-D honesty as the schema path below: a crashed
        # analyzer must read "couldn't analyze", never a false "Clean".
        if getattr(meta, "artifact_type", "") == ArtifactType.CLIPBOARD_XML.value:
            from corpusfm.artifact.types import GAP_COUNT_VERSION
            out["is_clip"] = True
            stale = int(getattr(meta, "gap_count_version", 0) or 0) < GAP_COUNT_VERSION
            try:
                _art = backend.load_artifact(uuid)
                prof = getattr(_art, "completeness_profile", None)
                if prof is None:
                    raise ValueError("no profile")
                failed = list(getattr(prof, "analyzer_failed", []) or [])
                out["clip_gaps"] = list(getattr(prof, "clip_gaps", []) or [])
                out["clip_elements_checked_ids"] = list(getattr(prof, "clip_elements_checked_ids", []) or [])
                out["clip_inferred_fm_form"] = getattr(prof, "clip_inferred_fm_form", "") or ""
                out["gap_step_ids"] = list(getattr(prof, "unknown_step_ids", []) or [])
                # packet 1121 — a clip record stored BEFORE clip_gaps was persisted reloads with
                # clip_gaps==[]. For a stale-versioned clip whose reloaded profile carries no clip_gaps,
                # re-analyze the raw clip bytes so the Health tab + the healed badge are authoritative — a
                # BOUNDED per-open correction (one blob), not a list-time scan. A profile that DOES carry
                # clip_gaps (new-format) is trusted as-is; only the badge version is re-stamped below.
                if stale and not out["clip_gaps"]:
                    try:
                        from corpusfm.ingestion.clip import _analyze_clip_gaps
                        raw = backend.load_deliverable_xml(uuid)
                        if not raw:
                            # uploaded clips are stored as full Artifacts (store_artifact) — reconstruct the
                            # clip body from the loaded items rather than a deliverable blob.
                            raw = ('<fmxmlsnippet type="FMObjectList">'
                                   + "".join(s.xml for it in _art.items.values() for s in it.xml_sources)
                                   + "</fmxmlsnippet>").encode("utf-8")
                        g = _analyze_clip_gaps(raw)
                        failed = list(g.failed)
                        out["clip_gaps"] = list(g.unknown_enum_values) + list(g.unknown_elements)
                        out["clip_elements_checked_ids"] = [str(i) for i in g.elements_checked_ids]
                        out["clip_inferred_fm_form"] = g.inferred_fm_form or ""
                        out["gap_step_ids"] = list(g.unknown_step_ids)
                    except Exception:
                        pass
                out["analyzer_incomplete"] = failed
                out["analysis_ok"] = not failed
                out["gap_issues"] = len(out["clip_gaps"]) + len(out["gap_step_ids"])
                if stale:
                    # self-heal + stamp the version so re-opening does not reload/re-analyze this blob again.
                    try:
                        backend.update_record(uuid, {"gap_issues": out["gap_issues"],
                                                     "gap_count_version": GAP_COUNT_VERSION})
                    except Exception:
                        pass
            except Exception:
                # Can't read the profile ⇒ we do NOT know it's clean. Say so rather than imply health.
                out["analyzer_incomplete"] = ["clip_gap_profile_unreadable"]
                out["analysis_ok"] = False
        return out
    raw = record if record is not None else _raw_record(backend, uuid)
    failed = list(raw.get("analyzer_failed", []) or [])
    out["analyzer_incomplete"] = failed
    out["analysis_ok"] = not failed
    if not meta.gap_issues:
        return out
    try:
        prof = getattr(backend.load_artifact(uuid), "completeness_profile", None)
        if prof is not None:
            failed = list(getattr(prof, "analyzer_failed", []) or [])
            out["analyzer_incomplete"] = failed
            out["analysis_ok"] = not failed
            g = prof.actionable_gaps()
            out.update(gap_issues=g["issues"], gap_unmapped=g["sections"],
                       gap_step_ids=g["step_ids"], gap_ref_types=g["reference_types"])
    except Exception:
        pass   # fall back to the stored meta count if the artifact can't be loaded
    return out


@router.patch("/library/artifacts/{ref:path}/name", dependencies=[Depends(require_auth)])
def edit_artifact_name(ref: str, body: dict) -> JSONResponse:
    return _edit_field(ref, "name", body)


@router.patch("/library/artifacts/{ref:path}/description", dependencies=[Depends(require_auth)])
def edit_artifact_description(ref: str, body: dict) -> JSONResponse:
    return _edit_field(ref, "description", body)


@router.patch("/library/artifacts/{ref:path}/memory", dependencies=[Depends(require_auth)])
def edit_artifact_memory(ref: str, body: dict) -> JSONResponse:
    # Memory is normally tool-written (set_artifact_memory / MCP); the detail pop-over lets a
    # human edit it behind an explicit Edit gate.
    return _edit_field(ref, "memory", body)


def _edit_field(ref: str, field: str, body: dict) -> JSONResponse:
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        return err
    if backend.get_artifact_meta(uuid) is None:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    value = "" if body is None else body.get(field, "")
    backend.update_record(uuid, {field: value})   # publishes the edited record (packet 1361-01)
    return JSONResponse({"ok": True})


@router.post("/artifact/{ref:path}/reingest", dependencies=[Depends(require_auth)])
async def reingest_artifact_route(ref: str, request: Request) -> JSONResponse:
    """Queue an atomic re-ingest-and-replace for ONE artifact (packet 1062): re-run the canonical
    pipeline on its retained source XML and replace the record IN PLACE (same identity), preserving the
    enrichment it originally had. Eligible only for a SCHEMA artifact WITH retained source; a
    deliverable or a `delete_source`d artifact is refused (re-upload to refresh). Non-blocking — the
    QUEUE drains it."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    from corpusfm.server.queue_handlers import enqueue_reingest, reingest_eligible
    from corpusfm.app.web.auth import current_user
    from corpusfm.app.web.routes.api.upload import _offload
    backend = get_backend()
    uuid, err = resolve_ref(backend, ref)
    if err is not None:
        return err
    meta = backend.get_artifact_meta(uuid)
    if meta is None:
        return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
    if not reingest_eligible(meta):
        return JSONResponse({"ok": False, "error": (
            "This artifact can't be re-ingested — re-ingest needs a schema artifact with retained "
            "source XML. Re-upload the file to refresh it."
        )}, status_code=409)
    me = current_user(request)
    owner = f"user:{me.username}" if me else "reingest"
    qid = await _offload(enqueue_reingest, backend, uuid, owner=owner)
    if not qid:
        return JSONResponse({"ok": True, "queued": False,
                             "message": "A re-ingest for this artifact is already in the queue."})
    return JSONResponse({"ok": True, "queued": True, "id": qid,
                         "message": "Re-ingest queued — see Queue."})


def _needs_reingest_metas(view) -> list:
    """Every stored artifact still carrying an update's re-ingestion mark (packet 1467)."""
    out = []
    for rec in view.projections_of(view.candidate_uuids()):
        meta = rec.get("meta") if isinstance(rec, dict) else None
        if meta is not None and getattr(meta, "uuid", "") and _reingest_status(meta):
            out.append(meta)
    return out


@router.get("/artifacts/needs-reingest", dependencies=[Depends(require_auth)])
def needs_reingest_summary(ctx: AppContext = Depends(get_ctx)) -> JSONResponse:
    """Read-only count of artifacts needing re-ingestion (packet 1467). Only artifacts that can be
    queued are counted, so ``count == eligible``; ``no_source`` stays 0 for response-shape stability."""
    _backend, view = read_catalog(ctx.storage)
    if view.failed:
        return JSONResponse({"ok": False, "unavailable": True, "count": 0})
    n = len(_needs_reingest_metas(view))
    return JSONResponse({"ok": True, "count": n, "eligible": n, "no_source": 0})


@router.post("/artifacts/reingest-bulk", dependencies=[Depends(require_auth)])
async def reingest_bulk_route(request: Request) -> JSONResponse:
    """Queue an atomic re-ingest for each ELIGIBLE artifact in a selection (packet 1062). Body:
    ``{"refs": [<ref>, …]}``. Only schema artifacts with retained source are enqueued; deliverables and
    `delete_source`d artifacts are skipped and reported. Returns ``{queued, skipped, already}``. No
    browser wall (server-side enqueue, not a download).

    ``{"scope": "needs_reingest"}`` (packet 1467) selects, server-side, every stored artifact an update
    marked Needs re-ingestion — the post-update notice's action. It reuses the same eligibility and the
    same deduplicated Queue enqueue. The catalog snapshot offers only actionable artifacts; each is
    re-read before enqueueing, and one whose source XML was deleted since is reported in ``skipped`` /
    ``no_source``, not queued."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    from corpusfm.server.queue_handlers import enqueue_reingest, reingest_eligible
    from corpusfm.app.web.auth import current_user
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    scope = str(body.get("scope") or "")
    if scope and scope != "needs_reingest":
        return JSONResponse({"ok": False, "error": "Unknown re-ingest scope."}, status_code=400)
    refs = [r for r in (body.get("refs") or []) if isinstance(r, str) and r.strip()]
    if not scope and not refs:
        return JSONResponse({"ok": False, "error": "No artifacts selected."}, status_code=400)
    me = current_user(request)
    owner = f"user:{me.username}" if me else "reingest"

    if scope:
        backend, view = read_catalog(get_backend)
        if view.failed:
            return JSONResponse({"ok": False, "unavailable": True,
                                 "error": "Storage is unavailable; nothing was queued."}, status_code=503)

        def _affected():
            queued, already, no_source = [], [], []
            for meta in _needs_reingest_metas(view):
                try:
                    now = backend.get_artifact_meta(meta.uuid)
                except Exception:   # unreadable is not "source gone": the worker re-checks at run time
                    now = meta
                if not reingest_eligible(now):
                    no_source.append({"uuid": meta.uuid, "name": meta.name or meta.file_name})
                    continue
                qid = enqueue_reingest(backend, meta.uuid, owner=owner)
                (queued if qid else already).append(meta.uuid)
            from corpusfm.server.update_notice import dismiss_notice
            dismiss_notice()
            return {"ok": True, "scope": scope, "queued": len(queued), "already": len(already),
                    "skipped": len(no_source), "no_source": no_source}

        from corpusfm.app.web.routes.api.upload import _offload
        return JSONResponse(await _offload(_affected))

    backend = get_backend()

    def _work():
        queued, skipped, already = [], [], []
        for ref in refs:
            uuid, err = resolve_ref(backend, ref)
            if err is not None:
                skipped.append(ref)
                continue
            meta = backend.get_artifact_meta(uuid)
            if not reingest_eligible(meta):
                skipped.append(uuid)
                continue
            qid = enqueue_reingest(backend, uuid, owner=owner)
            (queued if qid else already).append(uuid)
        return {"ok": True, "queued": len(queued), "skipped": len(skipped),
                "already": len(already)}

    from corpusfm.app.web.routes.api.upload import _offload
    return JSONResponse(await _offload(_work))


@router.post("/library/artifacts/{ref:path}/git-export", dependencies=[Depends(require_auth)])
def git_export_artifact(ref: str, body: dict) -> JSONResponse:
    """Per-artifact git export — the Export tab's action. Exports into the credential's per-repo
    local history and pushes to the (possibly overridden) repo. The chosen {registration, repo}
    is persisted as the artifact's own git target so the next export defaults to it."""
    registration_name = "" if body is None else (body.get("registration_name") or "").strip()
    repo = "" if body is None else (body.get("repo") or "").strip()
    if not registration_name:
        return JSONResponse({"ok": False, "error": "registration_name required"}, status_code=400)
    try:
        from corpusfm.app.web.artifact_ref import resolve_ref
        from corpusfm.storage import get_backend
        from corpusfm.core.git_formatter import export_artifact_to_registration, get_registration
        from corpusfm.server import git_targets
        backend = get_backend()
        uuid, err = resolve_ref(backend, ref)
        if err is not None:
            return err
        artifact = backend.load_artifact(uuid)
        # A deploy-key credential's repo is fixed — never honour a caller override.
        try:
            reg = get_registration(registration_name)
            if getattr(reg, "cred_type", "pat") == "deploy_key":
                repo = reg.repo
        except Exception:
            pass
        result = export_artifact_to_registration(artifact, registration_name, repo=repo, push=True)
        git_targets.set_target(uuid, registration_name, repo)
        return JSONResponse({"ok": True, "commit_sha": result.commit_sha,
                             "files_written": result.files_written,
                             "files_deleted": result.files_deleted,
                             "push_ok": result.push_ok, "push_msg": result.push_msg})
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@router.delete("/library/artifacts/{ref:path}", dependencies=[Depends(require_auth)])
def delete_artifact(ref: str) -> JSONResponse:
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    try:
        backend = get_backend()
        uuid, err = resolve_ref(backend, ref)
        if err is not None:
            return err
        # The full removal cascade (record + history, tag/lineage cache-bust, vector deindex,
        # latest repromotion) lives in ONE place so retention pruning can't drift from it (pkt 1054).
        from corpusfm.server.artifact_delete import delete_artifact_fully
        if not delete_artifact_fully(backend, uuid):
            return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
        return JSONResponse({"ok": True})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@router.post("/library/artifacts/{ref:path}/delete-source",
             dependencies=[Depends(require_auth)])
def delete_artifact_source(ref: str) -> JSONResponse:
    """Packet 059 — the User election: drop the retained compressed source XML to reclaim space. The
    derived artifact is untouched; this is irreversible (no re-upload recovery)."""
    from corpusfm.app.web.artifact_ref import resolve_ref
    from corpusfm.storage import get_backend
    try:
        backend = get_backend()
        uuid, err = resolve_ref(backend, ref)
        if err is not None:
            return err
        meta = backend.get_artifact_meta(uuid)
        if meta is None:
            return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
        # has_source rides the catalog rows; delete_source publishes the record it committed.
        removed = bool(backend.delete_source(uuid))
        return JSONResponse({"ok": True, "removed": removed})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
