"""Chroma-backed vector index for CORPUSfm schema items.

Indexing is the search substrate; summaries are optional descriptive enrichment (packet 1006).
The index is built from DETERMINISTIC rendered object text — it never depends on AI summaries, so
semantic search works the moment an artifact is indexed, with or without a summary provider.

Documents live in explicit LAYERS (all in one collection, distinguished by a `layer` metadata field
and a layer-prefixed id):

  - ``object_raw``     — one doc per schema item, embedding its deterministic rendered text. Built by
                         the primary index action; powers search and MCP retrieval immediately.
  - ``object_summary`` — one doc per item that has an AI summary, embedding the summary text. Added by
                         summary-layer indexing when a summary provider AND an embedder are configured.
                         Its failure never touches or stales ``object_raw``. Summary text NEVER replaces
                         a raw object vector — it is an ADDITIONAL layer.

Embeddings use an OpenAI-compatible /embeddings endpoint (same infrastructure as the AI summary
provider). Without a configured embedding provider, the index cannot be built.

Index layout:
  ~/.corpusfm/vector_index/  (or overridden via AppConfig.vector_index_dir)
    chroma.sqlite3 + segment files (Chroma's persistent storage)
    embedding_model.txt   — the embedding model (a same-dim model swap resets the index)
    index_schema.txt      — the layered document-schema version (a bump resets the index)
    rebuild_owed.json     — {uuid: file_name} owed a raw rebuild (intent, written before destruction)
    membership_generation.txt — a cheap reader HINT mirroring the native epoch marker after each commit

Incremental generation publication (packet 1478, evidence/1478-incremental-index-plan.md): a build
starts an ATTEMPT with a unique generation — one small native marker commit withdraws the layer's
complete record (the artifact is unindexed from that moment, also after a failure or cancel) and
records ``{layer}_attempt``. ONE bounded writer thread (queue of one) first deletes the exact ids that
existed at withdrawal, then writes each embedded batch, tagged with the generation, in its own short
native conditional while the next provider request runs. A final small native commit of the state
marker (``_meta/state/{uuid}``) and the epoch (``_meta/epoch``) names the generation and makes it
visible. Every reader serves only a layer whose marker names a complete generation and whose stored
count matches it; the filter is applied before ranking. Marker rows live under layer ``_meta`` and are
excluded from every data read before id parsing. A store without the native transaction refuses every
index write before any provider call or mutation. A legacy v5 store (``index_completion.json``) is
adopted by a marker-only transaction that changes no data row.

Collection: "corpusfm_items"  (single collection, all FM files, all layers)
Metadata:    layer, uuid, file_name, timestamp, item_id, folder_name, item_name, chunk, chunks, retrieval
             (``object`` → get_object(ref, item_id); ``deliverable`` → get_deliverable(ref), for a parsed
             fmClip's objects and whole-deliverable text, which have no persisted Artifact)
Coverage:    every non-folder item with nonempty STORED rendered_text, in any section (packet 1478);
             folder_name is a display label (_CATALOG_TO_FOLDER, else the section key), not a filter.
Doc id:      {layer}/{uuid}/!g/{generation}/{item_id} (packet 1478 generation extension of schema v5;
             metadata ``generation`` + ``generation_format=1``). A legacy v5 id has no ``!g`` segment —
             {layer}/{uuid}/{item_id} — keyed by the artifact's FM record UUID (per-artifact, independent)
             and the item's canonical item_id (schema v5). file_name/timestamp/folder_name/item_name are
             display metadata only, never the key (two files, or two objects, can share a name). An item
             whose text exceeds one embedding input is stored as bounded chunks (packet 1478-05): chunk 0
             has the id above, chunk k>0 inserts ~{k}/ before the item_id. Items are counted, and search
             results deduplicated by (uuid, item_id), per item — never per chunk or per name.

Public API:
    get_vector_index(app_config) -> CORPUSfmVectorIndex | None
    CORPUSfmVectorIndex.index_artifact(uuid, file_name, timestamp, artifact)          # object_raw
    CORPUSfmVectorIndex.index_summaries(uuid, file_name, timestamp, artifact, summaries)  # object_summary
    CORPUSfmVectorIndex.delete_artifact(uuid) -> int          # per-artifact de-index (all layers)
    CORPUSfmVectorIndex.delete_file(file_name) -> int         # whole-file convenience (all matching artifacts)
    CORPUSfmVectorIndex.raw_member_uuids() -> frozenset       # Artifacts-list membership (ids-only, strict)
    CORPUSfmVectorIndex.index_status(uuid) -> dict            # one UUID's counts by layer (ids-only, strict)
    CORPUSfmVectorIndex.search(query, top_k, file_name, include_summaries) -> list[dict]
    CORPUSfmVectorIndex.count() -> int
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import math
import os
import queue
import re
import tempfile
import threading
import time
import uuid as uuidlib
from array import array
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, NamedTuple, Optional

from corpusfm.server.ai.index_telemetry import current as _telemetry

if TYPE_CHECKING:
    from corpusfm.app.app_config import AppConfig
    from corpusfm.artifact import Artifact

logger = logging.getLogger(__name__)

_COLLECTION_NAME = "corpusfm_items"
# Embedding batch size is ENDPOINT-AWARE (packet 1159). A big batch of CPU forward passes on a loaded box
# can exceed the read timeout and park a large file's index as failed — so a LOCAL, CPU-only embedder
# (Ollama, packet 1013) keeps small batches, and the extra localhost round-trips are cheap. A REMOTE
# hosted endpoint (Azure/OpenAI) parallelizes internally and returns fast, but every request pays real
# network + TLS, so batching 16-at-a-time there makes ~1-2 orders of magnitude more round-trips than
# necessary (Azure /embeddings accepts up to 2048 inputs/call). Batch LARGE when remote, small when local.
_EMBED_BATCH_SIZE_LOCAL = 16
_EMBED_BATCH_SIZE_REMOTE = int(os.environ.get("CORPUSFM_EMBED_BATCH_REMOTE", "") or 128)

# Packet 1478-05: every character of an item is embedded — no indexing cutoff — but no single embedding
# input exceeds _CHUNK_CHARS (the per-input bound the index has always used, safe for small local
# embedders). A longer text becomes overlapping chunks; a run of up to _CHUNK_OVERLAP characters that
# straddles a boundary lies whole inside the next chunk. Continuation chunks open with the item name so
# each vector keeps its object's context.
_CHUNK_CHARS = 1500
_CHUNK_OVERLAP = 200
_CHUNK_HEADER_MAX = 199

# Document layers (packet 1006). Raw is the search substrate; summary is optional additive enrichment.
LAYER_RAW = "object_raw"
LAYER_SUMMARY = "object_summary"

_MEMBERSHIP_GENERATION_FILE = "membership_generation.txt"
_MEMBERSHIP_GENERATION_LOCK = "membership_generation.lock"
_MEMBERSHIP_GENERATION_RE = re.compile(r"^[0-9a-f]{32}:[0-9]+$")


class IndexMembershipUnavailable(Exception):
    """Which records the index holds could not be established (packet 1400-05) — never read as "none"."""


class IndexModelMismatch(IndexMembershipUnavailable):
    """The stored vectors were embedded by a different model than the configured one. Chroma checks only
    the dimension, so a same-dimension query would rank across two semantic spaces; it is refused. The
    message is actionable: reindex under the configured model, or restore the configuration."""


class NativeIndexUnavailable(IndexMembershipUnavailable):
    """The installed Chroma has no native conditional transaction. Raised before any provider call or
    index mutation; the store is left exactly as it was."""


# Native limits and marker rows (packet 1478). One upsert call takes at most 5461 records.
_NATIVE_UPSERT_MAX = 5461
# Exact old ids deleted per writer cleanup command (one short native transaction each).
_CLEANUP_BATCH = 512
_META_LAYER = "_meta"
_META_PREFIX = "_meta/"
_EPOCH_ID = "_meta/epoch"
_STATE_PREFIX = "_meta/state/"
_MARKER_FORMAT = 1
# Generation extension of the v5 id (packet 1478): `{layer}/{uuid}/!g/{generation}/[~k/]{item_id}`. `!` is
# reserved — no item_id may start with it — so a generation is recognisable from the id alone. Every new
# document also carries `generation_format=1`, which lets a legacy (uuid-only) clause exclude new rows
# with `$ne` even across processes (a missing field satisfies `$ne`).
_GEN_SEGMENT = "!g"
_GENERATION_FORMAT = 1
_WRITER_QUEUE_MAX = 1
# Planned ids removed per cleanup commit (whole artifacts; one larger artifact forms its own batch).
_SWEEP_COMMIT_IDS = 5000


def _state_id(uuid: str) -> str:
    return f"{_STATE_PREFIX}{uuid}"


# ── Layered document ids: the ONE builder and the ONE parser (packet 1416) ────────────────────────
# Membership is read from document ids alone. Chroma 1.5.9 fails any get() that returns metadatas or
# documents for 32,767+ rows ("too many SQL variables"); an ids-only get() does not, and is ~10x cheaper.
# The parse is valid only for schema versions whose every id is `{layer}/{uuid}/[~k/]{item_id}`:
# v1 ids had no layer prefix and v2 keyed by file_name, and a marker mismatch resets the store before
# any write, so a reader that sees a matching marker sees only layered ids.
_LAYERED_ID_SCHEMA_VERSIONS = frozenset({"5"})
_DOC_LAYERS = (LAYER_RAW, LAYER_SUMMARY)
# The single-document item_id of a deliverable indexed as text (no parsed Artifact, packet 1035).
DELIVERABLE_ITEM_ID = "Deliverable"


def _doc_id(layer: str, uuid: str, item_id: str, chunk: int = 0, generation: Optional[str] = None) -> str:
    """The head (chunk 0) id is ``{layer}/{uuid}/[!g/{generation}/]{item_id}``; a continuation chunk
    inserts ``~{k}/`` before the item_id. An item_id starts with its catalog section, never ``~`` or
    ``!``, so the generation and a continuation are recognisable from the id alone (ids-only membership,
    packet 1416). Without ``generation`` this is the legacy v5 id (read, never written by a build)."""
    if not item_id or item_id[0] in "~!":
        raise ValueError("a search-index item_id must be non-empty and must not start with '~' or '!'")
    gen = f"{_GEN_SEGMENT}/{generation}/" if generation else ""
    mid = f"~{chunk}/" if chunk else ""
    return f"{layer}/{uuid}/{gen}{mid}{item_id}"


def _id_generation(doc_id: str) -> tuple:
    """``(generation or None, rest)`` of a parsed data id: ``rest`` is ``[~k/]item_id``."""
    rest = doc_id.split("/", 2)[2]
    if rest.startswith(_GEN_SEGMENT + "/"):
        gen, _, tail = rest[len(_GEN_SEGMENT) + 1:].partition("/")
        if not gen or not tail:
            raise IndexMembershipUnavailable("a search-index document id is not in the layered form")
        return gen, tail
    return None, rest


def _item_key(key, item) -> str:
    """An item's canonical identity: its ``item_id``, which is also its key in ``Artifact.items``."""
    return str(getattr(item, "item_id", "") or key)


def _result_key(meta: dict) -> tuple:
    return (meta.get("uuid", ""), meta.get("item_id", ""))


def _is_head_id(doc_id: str) -> bool:
    """True for an item's first-chunk document — the one that counts the item (packet 1478-05)."""
    rest = doc_id.split("/", 2)[2] if isinstance(doc_id, str) and doc_id.count("/") >= 2 else ""
    if rest.startswith(_GEN_SEGMENT + "/"):
        rest = rest[len(_GEN_SEGMENT) + 1:].partition("/")[2]
    seg = rest.split("/", 1)[0]
    return not (seg[:1] == "~" and seg[1:].isdigit())


def _text_chunks(text: str) -> list:
    """Split ``text`` into bounded, overlapping chunks covering every character. A text within
    _CHUNK_CHARS is returned whole (its single document is unchanged from before chunking)."""
    text = text or ""
    if len(text) <= _CHUNK_CHARS:
        return [text]
    body = _CHUNK_CHARS - _CHUNK_HEADER_MAX - 1
    out, start, n = [], 0, len(text)
    while True:
        end = min(start + body, n)
        if end < n:
            floor = start + body // 2
            cut = text.rfind("\n", floor, end)
            if cut < 0:
                cut = max(text.rfind(" ", floor, end), text.rfind("\t", floor, end))
            if cut >= 0:
                end = cut + 1
        out.append(text[start:end])
        if end >= n:
            return out
        start = end - _CHUNK_OVERLAP


# The administrative inventory fetches display metadata for ONE representative raw document id per
# artifact (packet 1417), in batches of at most this many ids — under Chroma 1.5.9's 32,767-row
# metadata failure. An exact-id read returns at most the ids it asked for, so growth cannot inflate it.
_INVENTORY_ID_BATCH = 30_000


def _id_batches(ids: list, size: int = None) -> list:
    size = _INVENTORY_ID_BATCH if size is None else size
    return [ids[i:i + size] for i in range(0, len(ids), size)]


def _parse_doc_id(doc_id) -> tuple:
    """``(layer, uuid)`` of a layered document id. The layer and the record UUID precede any
    user-derived text, and a UUID never contains ``/``, so a two-split is unambiguous even when a folder
    or item name contains ``/``. Anything else fails closed — an unparseable id is never skipped, because
    skipping it would certify a membership answer that is missing a document. The message carries no
    part of the id (ids embed object names)."""
    parts = doc_id.split("/", 2) if isinstance(doc_id, str) else ()
    if len(parts) != 3 or parts[0] not in _DOC_LAYERS or not parts[1] or parts[1].strip() != parts[1]:
        raise IndexMembershipUnavailable("a search-index document id is not in the layered form")
    return parts[0], parts[1]


class SummaryLayerDeferred(Exception):
    """Raised when a summary-layer write is deferred because a model/schema change needs a RAW
    reindex first (packet 1008/C). It is NOT a data error — raw is left fully intact — but it must be
    a VISIBLE non-success so the queued job parks (Restartable) instead of being silently dropped.
    The message is operator-facing (it becomes the QUEUE Outcome)."""


def _read_membership_generation_dir(index_dir: Path) -> Optional[str]:
    """Read the cheap cross-process raw-membership generation, or ``None`` when it cannot be
    trusted. Readers never lock: writers publish a complete small file with ``os.replace``."""
    try:
        value = (Path(index_dir) / _MEMBERSHIP_GENERATION_FILE).read_text(
            encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return value if _MEMBERSHIP_GENERATION_RE.fullmatch(value) else None


_EPOCH_READERS: dict = {}           # str(index_dir) -> read-only PersistentClient (no embedding function)
_PERSISTENT_CLIENT_OPEN_LOCK = threading.Lock()


def _open_persistent_client(index_dir: Path):
    """Serialize SDK client construction across startup, membership reads and indexing."""
    import chromadb

    # The SDK publishes its shared System before native startup completes. A second
    # constructor can observe that incomplete System and race its cleanup.
    with _PERSISTENT_CLIENT_OPEN_LOCK:
        return chromadb.PersistentClient(path=str(index_dir.resolve()))


def _native_epoch_dir(index_dir: Path) -> tuple:
    """``(published, epoch)`` from the store's native ``_meta/epoch`` marker — the AUTHORITY for every
    cached read (packet 1478); the sidecar file is only a mirror. Read through the live cached instance
    when there is one, else a read-only client with no embedding function. ``(False, None)`` when the
    store or its epoch marker does not exist yet. Raises when an existing store cannot be read."""
    key = str(index_dir)
    current = _INDEX_CACHE.get(_CURRENT_IDENTITY.get(key))
    got = None
    if current is not None:
        try:
            got = current._col.get(ids=[_EPOCH_ID], include=["documents"])
        except Exception:
            got = None
    if got is None:
        if not (Path(index_dir) / "chroma.sqlite3").exists():
            return False, None
        client = _EPOCH_READERS.get(key)
        if client is None:
            client = _EPOCH_READERS[key] = _open_persistent_client(index_dir)
        try:
            col = client.get_collection(_COLLECTION_NAME, embedding_function=_NoEmbedding())
        except Exception as exc:
            if "does not exist" in str(exc).lower() or type(exc).__name__ == "NotFoundError":
                return False, None
            raise
        got = col.get(ids=[_EPOCH_ID], include=["documents"])
    docs = _got(got, "documents")
    if not docs:
        return False, None
    doc = json.loads(docs[0])
    if not _valid_epoch(doc):
        raise IndexMembershipUnavailable("the search-index epoch marker is malformed")
    return True, doc["epoch"]


def read_membership_generation(app_config: "AppConfig") -> Optional[str]:
    """The membership generation for the configured store: its native epoch marker once one is
    committed, else (a store not yet published, or just reset) the sidecar file. ``None`` — untrusted,
    readers refresh — when it cannot be read. Needs no embedding key and no native transaction."""
    try:
        index_dir = resolve_index_dir(app_config)
        published, epoch = _native_epoch_dir(index_dir)
        return epoch if published else _read_membership_generation_dir(index_dir)
    except Exception:
        return None


def _write_membership_generation(index_dir: Path, value: str) -> None:
    index_dir = Path(index_dir)
    index_dir.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(prefix=".membership-generation-", dir=str(index_dir))
    tmp = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(value + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, index_dir / _MEMBERSHIP_GENERATION_FILE)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _advance_membership_generation(index_dir: Path, *, initialize: bool = False,
                                   floor: Optional[str] = None) -> str:
    """Create or advance the persistent generation under a cross-platform process lock.

    The random store identity makes delete/recreate distinguishable from the old store even when both
    counters are zero. The counter is monotonic within that identity. A writer that cannot publish the
    new value removes the readable signal where possible, making readers refresh conservatively rather
    than certify the old cache generation. ``floor`` (the native epoch a reset is about to destroy)
    makes the advanced value exceed it even when the mirror never caught up — so the file that becomes
    the authority after the reset can never repeat a generation a reader cached.
    """
    from filelock import FileLock

    index_dir = Path(index_dir)
    index_dir.mkdir(parents=True, exist_ok=True)
    generation_path = index_dir / _MEMBERSHIP_GENERATION_FILE
    try:
        with FileLock(str(index_dir / _MEMBERSHIP_GENERATION_LOCK), timeout=30):
            current = _read_membership_generation_dir(index_dir)
            if floor is not None and not initialize and (
                    current is None or current.split(":", 1)[0] != floor.split(":", 1)[0]
                    or int(current.split(":", 1)[1]) < int(floor.split(":", 1)[1])):
                current = floor
            if current is not None:
                if initialize:
                    return current
                identity, raw_counter = current.split(":", 1)
                value = f"{identity}:{int(raw_counter) + 1}"
            else:
                value = f"{uuidlib.uuid4().hex}:{0 if initialize else 1}"
            _write_membership_generation(index_dir, value)
            return value
    except Exception:
        try:
            generation_path.unlink()
        except OSError:
            pass
        raise


# Prior-schema membership (packet 1478-05 migration). A schema reset discards vectors, never the record
# of which artifacts had them: a re-ingest must still plan their refresh. v3 and v4 ids are already
# layered (`{layer}/{uuid}/...`), so a prior store's raw members are read from ids alone before the reset
# and kept here until each is reindexed or de-indexed. Retire once no v3/v4 store can remain.
_REBUILD_OWED_FILE = "rebuild_owed.json"
_PRIOR_LAYERED_SCHEMA_VERSIONS = frozenset({"3", "4"})
_FORMAT_RESET_FILE = "format_reset.json"


def _write_text_atomic(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(prefix=".index-state-", dir=str(path.parent))
    tmp = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _write_json_atomic(path: Path, value) -> None:
    _write_text_atomic(path, json.dumps(value, sort_keys=True))


# LEGACY raw-slice completion file (packet 1478, Part B). Before native publication a raw rewrite recorded
# `pending`, deleted, upserted in batches and then recorded `complete`. It is read ONLY to adopt such a
# store into marker records (and to keep its rebuild intent across a reset); nothing writes it any more.
# One managed writer per store (CLAUDE.md deployment invariants): _WRITE_LOCK serializes this process;
# nothing here claims a cross-process guarantee for a hand-run second writer.
_COMPLETION_FILE = "index_completion.json"
_PENDING = "pending"
_COMPLETE = "complete"
# raw_state() vocabulary: only `complete` is searchable; `pending`/`unverified` owe a rebuild.
RAW_COMPLETE, RAW_EMPTY, RAW_PENDING, RAW_UNVERIFIED, RAW_ABSENT = (
    "complete", "empty", "pending", "unverified", "absent")


def _valid_completion_record(rec) -> bool:
    if not isinstance(rec, dict) or rec.get("state") not in (_PENDING, _COMPLETE):
        return False
    if not isinstance(rec.get("attempt"), str) or not isinstance(rec.get("file_name", ""), str):
        return False
    return all(isinstance(rec.get(k), int) and not isinstance(rec.get(k), bool) and rec[k] >= 0
               for k in ("docs", "items"))


def _valid_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid_layer_record(rec) -> bool:
    return rec is None or (isinstance(rec, dict) and _valid_count(rec.get("docs"))
                           and _valid_count(rec.get("items")) and isinstance(rec.get("attempt"), str)
                           and isinstance(rec.get("generation", ""), str))


_REC_KEY = {LAYER_RAW: "raw", LAYER_SUMMARY: "summary"}                     # complete record
_ATTEMPT_KEY = {LAYER_RAW: "raw_attempt", LAYER_SUMMARY: "summary_attempt"}  # pending attempt generation


def _valid_state(state) -> bool:
    return (isinstance(state, dict) and isinstance(state.get("file_name", ""), str)
            and _valid_layer_record(state.get("raw")) and _valid_layer_record(state.get("summary"))
            and all(isinstance(state.get(k) or "", str) for k in ("raw_attempt", "summary_attempt")))


def _state_empty(state) -> bool:
    return state is None or not any(state.get(k) for k in ("raw", "summary", "raw_attempt", "summary_attempt"))


def _valid_epoch(doc) -> bool:
    return (isinstance(doc, dict) and doc.get("format") == _MARKER_FORMAT
            and isinstance(doc.get("epoch"), str) and bool(_MEMBERSHIP_GENERATION_RE.fullmatch(doc["epoch"]))
            and _valid_count(doc.get("dim")))


def _raw_verdict(record, docs: int, heads: int) -> str:
    """``record`` is a state marker's raw entry (committed with the data it counts) or None."""
    if record is None:
        return RAW_UNVERIFIED if docs else RAW_ABSENT
    if record["docs"] == docs and record["items"] == heads:
        return RAW_COMPLETE if heads else RAW_EMPTY
    return RAW_UNVERIFIED


def _finite_vector(value, dim: Optional[int] = None) -> list:
    """One embedding as float32-rounded Python floats, or ValueError when it is not a usable vector."""
    try:
        arr = array("f", [float(x) for x in value])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("the embedding provider returned a non-numeric vector") from exc
    if not len(arr) or (dim is not None and len(arr) != dim):
        raise ValueError("the embedding provider returned vectors of inconsistent dimension")
    if not all(math.isfinite(x) for x in arr):
        raise ValueError("the embedding provider returned a non-finite vector")
    return list(arr)


def _got(result, key: str) -> list:
    """A Chroma get-result field as a list (a dict result or an attribute result)."""
    value = result.get(key) if isinstance(result, dict) else getattr(result, key, None)
    return [] if value is None else list(value)


# Bumped whenever the document id/metadata shape changes. A stored index stamped with an older schema
# is structurally incompatible (v1 ids had no layer prefix / no `layer` metadata; v2 keyed docs by the
# mutable, non-unique file_name) — the vector index is derived data, so we reset+rebuild rather than carry
# a compat shim (packet 1006 migration stance). v3: docs are keyed by the artifact's FM record UUID
# (per-artifact, independent) — the collision-prone file_name is metadata-only (display), never the key.
# v4 (packet 1478-05): an item's whole text is embedded as bounded chunks; v3 stores embedded only the
# first 1500 characters, so they are reset (Settings shows "rebuild pending") and need a reindex.
# v5 (packet 1478): docs are keyed by the artifact's canonical item_id, not folder/name — v4 gave a second
# same-named item `{name}#1`, which a literal item named `{name}#1` overwrote, and search deduped results
# by name, collapsing same-named items. v4 membership is kept as rebuild intent across the reset.
# The same v5 bump also carries every-object rendered-text coverage and the `retrieval` metadata (packet
# 1478) — one migration for the train. A v5 store raw-indexed by an earlier v5 build covers only seven
# catalogs and has no `retrieval`, so it is NOT current: it needs a raw reindex, not a marker change.
_INDEX_SCHEMA_VERSION = "5"

# Every CORPUSfmVectorIndex in a process writes ONE on-disk Chroma store — get_vector_index()
# builds a fresh PersistentClient per call, not a singleton. Chroma's sqlite backend locks/corrupts
# under concurrent writers, and reset() (delete + recreate the collection) racing a mid-flight upsert
# can drop freshly-written vectors. Interactive ingestion now runs in worker threads (upload.py's
# CapacityLimiter(3)), so these writes genuinely overlap — serialize every mutating op process-wide.
# Reentrant: index_artifact() calls reset() internally on a model/dimension change. Writes are not the
# throughput bottleneck (the offload's goal is loop-responsiveness, not index parallelism).
_WRITE_LOCK = threading.RLock()

# Source freshness (packet 1478). A build captures a ticket BEFORE it loads content and may commit only
# while the ticket is current. All counters live in this process and change under _WRITE_LOCK; there is
# no cross-process guarantee (one managed writer per store).
_SOURCE_EPOCH: dict = {}            # uuid -> bumped on entering and leaving a SOURCE change (content/record)
_SOURCE_BUSY: dict = {}             # uuid -> open source-change guards
_INDEX_EPOCH: dict = {}             # uuid -> bumped by an explicit de-index (index builds only)
_GLOBAL_EPOCH = [0]                 # bumped by reset and whole-file deletion: every in-flight build retries
_CONFIG_EPOCH = [0]                 # bumped by a managed embedding-configuration save
_LIVE_ATTEMPTS: dict = {}           # (uuid, layer) -> the generation of this process's current attempt
# generation -> uuid for every build whose _upsert_layer has not returned. _LIVE_ATTEMPTS keeps a FAILED
# attempt until the next one replaces it, so only this map says which generations may still be written.
_RUNNING_ATTEMPTS: dict = {}
_CURRENT_IDENTITY: dict = {}        # str(index_dir) -> the configuration open_vector_index last resolved
# Per-UUID source locks: held by a source change for its whole duration (blob/JOR swap AND the summary
# clear that follows it) and by a summary persist. NOT the global gate: FM writes run under them, never
# a provider call, and no holder takes them while holding _WRITE_LOCK.
_SOURCE_LOCKS: dict = {}
_SOURCE_LOCKS_GUARD = threading.Lock()


class SourceChanged(RuntimeError):
    """The artifact's source changed (or is changing) after work on it began; the work's result was
    discarded. Visible and retryable."""


class IndexBuildSuperseded(SourceChanged):
    """A private build's source, store or configuration changed before its commit. Nothing was
    published; the step is retryable."""


class IndexTicket(NamedTuple):
    uuid: str
    source: int
    index: int
    global_epoch: int
    config: int
    identity: object
    model: str


class SourceTicket(NamedTuple):
    uuid: str
    source: int


def source_lock(uuid: str) -> "threading.RLock":
    """The per-UUID source lock (reentrant). A re-ingest holds it from before its parse through its
    summary clear, so no summary persist for that UUID can land in between."""
    with _SOURCE_LOCKS_GUARD:
        lock = _SOURCE_LOCKS.get(uuid)
        if lock is None:
            lock = _SOURCE_LOCKS[uuid] = threading.RLock()
        return lock


def capture_source_ticket(uuid: str) -> SourceTicket:
    """Source-only ticket — independent of any embedding configuration or index. Capture BEFORE the
    artifact is loaded. Raises :class:`SourceChanged` while the UUID's source is being replaced."""
    if _SOURCE_BUSY.get(uuid):
        raise SourceChanged("The artifact's content is being replaced; retry once it is done.")
    return SourceTicket(uuid, _SOURCE_EPOCH.get(uuid, 0))


@contextlib.contextmanager
def source_persistence(ticket: SourceTicket):
    """Persist a result derived from ``ticket``'s source: holds the UUID's source lock (never the global
    gate) and raises :class:`SourceChanged` — persisting nothing — when the source changed since capture."""
    with source_lock(ticket.uuid):
        if _SOURCE_BUSY.get(ticket.uuid) or _SOURCE_EPOCH.get(ticket.uuid, 0) != ticket.source:
            raise SourceChanged("The artifact's content changed while this work ran; its result was "
                                "discarded. Retry.")
        yield


def invalidate_embedding_configuration() -> None:
    """Called by the managed Settings save when the embedding configuration changes: every in-flight
    build is superseded at its commit, without waiting for another open_vector_index. A model alias
    whose weights change behind the same name is not detectable and is not claimed.

    Taken under the publication gate (_WRITE_LOCK) for this one increment only, so it linearizes with a
    build's final ticket check + native commit: a Settings save that returns has either preceded a
    commit (which then refuses) or followed it. A build still waiting on its provider holds no gate, so it
    is invalidated at once."""
    with _WRITE_LOCK:
        _CONFIG_EPOCH[0] += 1


def source_change_guard(uuid: str, index=None, *, keep_intent: bool = True, strict: bool = True):
    """Context manager for a real source write of ``uuid`` (re-ingest blob swap, record deletion).

    It holds the UUID's source lock throughout. On entry it invalidates every in-flight build and
    summary for ``uuid``, marks it busy (no build may capture or commit until exit) and withdraws its
    published layers in ONE native transaction, recording rebuild intent first when ``keep_intent``.
    The body's FM blob/JOR writes run WITHOUT the index gate. On exit the UUID is invalidated again and
    released. ``index`` may be an index or a zero-argument callable returning one (or None). A
    withdrawal failure raises when ``strict``; otherwise it is logged and the body still runs."""
    @contextlib.contextmanager
    def _guard():
        with source_lock(uuid):
            with _WRITE_LOCK:
                _SOURCE_EPOCH[uuid] = _SOURCE_EPOCH.get(uuid, 0) + 1
                _SOURCE_BUSY[uuid] = _SOURCE_BUSY.get(uuid, 0) + 1
            try:
                try:
                    idx = index() if callable(index) else index
                    if idx is not None:
                        idx.delete_artifact(uuid, keep_intent=keep_intent)
                except Exception:
                    if strict:
                        raise
                    logger.warning("vector_index: could not withdraw the index of %s before its source "
                                   "changed", uuid, exc_info=True)
                yield
            finally:
                with _WRITE_LOCK:
                    _SOURCE_EPOCH[uuid] = _SOURCE_EPOCH.get(uuid, 0) + 1
                    left = _SOURCE_BUSY.get(uuid, 1) - 1
                    if left > 0:
                        _SOURCE_BUSY[uuid] = left
                    else:
                        _SOURCE_BUSY.pop(uuid, None)
    return _guard()

# get_vector_index() returns a PROCESS-WIDE SINGLETON per resolved config. A fresh instance per call
# means a fresh PersistentClient AND a fresh cached `self._col` handle each time — so when one caller's
# reset() deletes+recreates the collection, every OTHER live instance's cached handle points to a
# deleted collection UUID (chromadb NotFoundError on its next op). One shared instance per store closes
# that: reset() updates the single `self._col` under _WRITE_LOCK, and all writers see it. (Cross-PROCESS
# concurrency — the scheduler vs. the web app — is separate and pre-existing; a singleton can't span
# processes, and Chroma's sqlite WAL is what mediates that case.)
_INDEX_CACHE: dict[tuple, "CORPUSfmVectorIndex"] = {}
_INDEX_CACHE_LOCK = threading.Lock()

# Display labels only (packet 1478 semantic coverage): eligibility is "a non-folder item with nonempty
# STORED rendered_text", whatever its section. The first seven keep the labels earlier stores carried; a
# section absent here is labelled by its own section key.
_CATALOG_TO_FOLDER = {
    "ScriptCatalog":          "scripts",
    "CustomFunctionsCatalog": "custom_functions",
    "BaseTableCatalog":       "tables",
    "LayoutCatalog":          "layouts",
    "ValueListCatalog":       "value_lists",
    "RelationshipCatalog":    "relationships",
    "BaseDirectoryCatalog":   "addons",
    "FieldsForTables":            "fields",
    "TableOccurrenceCatalog":     "table_occurrences",
    "AccountsCatalog":            "accounts",
    "PrivilegeSetsCatalog":       "privilege_sets",
    "ExtendedPrivilegesCatalog":  "extended_privileges",
    "ExternalDataSourceCatalog":  "external_data_sources",
    "ThemeCatalog":               "themes",
    "CustomMenuCatalog":          "custom_menus",
    "CustomMenuSetCatalog":       "custom_menu_sets",
    "LibraryCatalog":             "libraries",
}

# Where a hit is read back from. A parsed fmClip's objects are re-derived from a stored deliverable at
# index time and never persisted as an Artifact, so get_object cannot load them.
RETRIEVAL_OBJECT = "object"
RETRIEVAL_DELIVERABLE = "deliverable"


def _index_label(item) -> str:
    section = getattr(item, "section", "") or ""
    return _CATALOG_TO_FOLDER.get(section) or section or "items"


def _retrieval_kind(artifact) -> str:
    atype = getattr(getattr(artifact, "type", ""), "value", getattr(artifact, "type", ""))
    return RETRIEVAL_DELIVERABLE if atype == "fmClip" else RETRIEVAL_OBJECT


def raw_index_rows(artifact) -> list:
    """The raw-layer rows of an artifact: every non-folder item whose STORED rendered_text is nonempty.
    Only that derived text is embedded — never raw XML, xml_sources or encoded binary streams — so a
    section whose renderer emits only names or metadata is indexed as exactly that."""
    rows = []
    for key, item in artifact.items.items():
        if item.is_folder:
            continue
        text = item.rendered_text or ""
        if not text.strip():
            continue
        rows.append((_item_key(key, item), _index_label(item), item.name, text))
    return rows


def _is_local_endpoint(base_url: str) -> bool:
    """A loopback / ``*.local`` endpoint is a co-located CPU embedder (Ollama); anything else is a remote
    hosted endpoint that pays real network + TLS per request (packet 1159)."""
    try:
        from urllib.parse import urlparse
        host = (urlparse(base_url).hostname or "").lower()
    except Exception:
        return False
    return host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"} or host.endswith(".local")


def _batch_size_for(base_url: str) -> int:
    return _EMBED_BATCH_SIZE_LOCAL if _is_local_endpoint(base_url) else _EMBED_BATCH_SIZE_REMOTE


def _default_index_dir() -> Path:
    from corpusfm.lifecycle import app_paths
    return app_paths.state_dir() / "vector_index"


def resolve_index_dir(app_config) -> Path:
    """Where the index lives for this installation.

    A named function rather than four lines inside `get_vector_index`, so the rule can be tested by
    CALLING it (packet 1246-03-01). The first attempt at that test re-implemented these lines in the
    test file, which is a test-owned mirror: it passed while the production fence was mutated away,
    and the mutation battery caught exactly that.

    DEVELOPMENT ONLY for the configured setting. On a published installation the index is
    machine-owned state under the published state directory; a stored setting that could move it is
    an alternate path authority, and it answered even when the installation's record could not be
    read.
    """
    from corpusfm.lifecycle import app_paths

    configured = app_paths.development_override(
        "the configured vector_index_dir setting",
        lambda: getattr(app_config, "vector_index_dir", "") or "",
        what="the vector index location")
    return Path(configured) if configured else _default_index_dir()


def _embeddings_in_input_order(body, n: int) -> list:
    """The ``/embeddings`` response's vectors in input order, or ValueError unless ``data`` is a list of
    records whose ``index`` values are exact ints forming a permutation of ``0..n-1``. Sorting by a
    duplicated index would otherwise pair a vector with the wrong item at an equal row count."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        raise ValueError("Embedding endpoint response has no 'data' list.")
    # A short response (endpoint dropped/rate-limited some inputs on a big batch)
    # would otherwise surface as a confusing Chroma id/embedding count mismatch.
    if len(data) != n:
        raise ValueError(
            f"Embedding endpoint returned {len(data)} vectors for {n} "
            f"inputs — the model/endpoint dropped some (try a smaller batch).")
    ordered: list = [None] * n
    seen = [False] * n
    for rec in data:
        if not isinstance(rec, dict) or "embedding" not in rec:
            raise ValueError("Embedding endpoint returned a data row that is not an embedding record.")
        i = rec.get("index")
        if type(i) is not int or not 0 <= i < n:
            raise ValueError(f"Embedding endpoint returned an invalid index {i!r} for {n} inputs.")
        if seen[i]:
            raise ValueError(f"Embedding endpoint returned index {i} more than once.")
        seen[i] = True
        ordered[i] = rec["embedding"]
    return ordered


class _OpenAICompatEmbeddingFunction:
    """Minimal OpenAI-compatible embedding function for Chroma."""

    def __init__(self, model: str, api_key: str, base_url: str,
                 provider: str = "openai_compat", api_version: str = ""):
        self._model = model
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        # packet 1151: Azure OpenAI differs only in URL (deployment-in-path + api-version) and the
        # api-key header; the /embeddings body + response are identical. For Azure, `model` is the
        # embedding DEPLOYMENT name (routed in the URL).
        self._provider = provider or "openai_compat"
        self._api_version = api_version
        # packet 1159: a persistent Session (built lazily on first call, reused across every batch) gives
        # HTTP keep-alive, so a long index pass reuses ONE TCP+TLS connection instead of handshaking on
        # every request. The EF is a per-config singleton (_INDEX_CACHE), so one session serves the whole
        # pass; requests.Session is thread-safe for issuing requests (a concurrent search embed_query is
        # fine).
        self._session = None

    def name(self) -> str:
        # chromadb >= 1.x validates EF identity on get_or_create_collection via
        # name(); without it the collection load raises AttributeError and the
        # whole index silently fails to initialize. Any stable non-"default"
        # string works — this EF is re-supplied on every open (see is_legacy()).
        return "corpusfm-openai-compat"

    def is_legacy(self) -> bool:
        # Declared legacy on purpose: this EF carries a secret api_key, and
        # legacy mode keeps Chroma from serializing it into the on-disk
        # collection config. CORPUSfm re-supplies the EF on every
        # get_or_create_collection, so no persisted config is needed.
        return True

    # chromadb's query path embeds query_texts by calling embed_query/embed_documents
    # on the EF (not __call__) in some 1.x builds; provide them so a query never fails
    # with "no attribute 'embed_query'". (The index/search code also passes
    # query_embeddings directly, which is the primary, dispatch-independent path.)
    def embed_documents(self, input: list[str]) -> list[list[float]]:
        return self.__call__(input)

    def embed_query(self, query: str) -> list[float]:
        return self.__call__([query])[0]

    def __call__(self, input: list[str]) -> list[list[float]]:
        import time

        import requests

        from corpusfm.server.ai._endpoints import auth_headers, endpoint_url
        headers = auth_headers(self._provider, self._api_key)
        embed_url = endpoint_url(self._provider, self._base_url, "embeddings",
                                 deployment=self._model, api_version=self._api_version)
        payload = json.dumps({"model": self._model, "input": input})

        session = self._session
        if session is None:
            session = self._session = requests.Session()

        # Hosted endpoints reset connections / rate-limit mid-run on large index
        # passes; one failed batch must not abort a whole file. Retry transient
        # failures (network drops, 429, 5xx) with backoff; surface client errors
        # (400/401/403/404 — bad model/key) immediately.
        from corpusfm.server.ai._watchdog import CallTimeout, call_with_deadline

        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                # Packet 057: a hard wall-clock deadline so a hung embedding call (proxy holds the socket)
                # can't block forever; a CallTimeout is transient → the retry loop below handles it, and
                # after 4 attempts the index job fails cleanly instead of freezing.
                # Timeouts sized for LOCAL CPU embedding (packet 1013 co-located default): a small batch
                # of forward passes on a loaded box legitimately takes tens of seconds, so the old
                # hosted-endpoint numbers (60s read / 90s wall-clock) killed real work mid-inference. The
                # read timeout is the primary limit; the wall-clock deadline sits just above it as the
                # backstop for a genuinely hung socket.
                resp = call_with_deadline(
                    lambda: session.post(
                        embed_url,
                        headers=headers, data=payload, timeout=(10, 300),
                    ),
                    330,
                )
                resp.raise_for_status()
                return _embeddings_in_input_order(resp.json(), len(input))
            except Exception as exc:
                last_exc = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                transient = status is None or status == 429 or status >= 500
                if not transient or attempt == 3:
                    raise
                time.sleep(1.5 * (attempt + 1))
        raise last_exc  # pragma: no cover - loop always returns or raises


class CORPUSfmVectorIndex:
    """Chroma-backed semantic index of FM schema items."""

    def __init__(self, index_dir: Path, embedding_fn, model: str = "",
                 batch_size: int = _EMBED_BATCH_SIZE_LOCAL):
        self._index_dir = Path(index_dir)
        self._client = _open_persistent_client(self._index_dir)
        self._embedding_fn = embedding_fn
        self._model = model or ""
        # packet 1159: endpoint-aware upsert batch size (defaults to the CPU-timeout-safe LOCAL value so
        # a direct construction is unchanged; get_vector_index passes the remote size for hosted endpoints).
        self._batch_size = int(batch_size) or _EMBED_BATCH_SIZE_LOCAL
        self._dim_cache: Optional[int] = None
        # The configuration this instance embeds with; open_vector_index replaces it with its cache key.
        self._identity: object = None
        self._native_col = None             # the collection object already known to carry markers
        self._col = self._client.get_or_create_collection(
            _COLLECTION_NAME,
            embedding_function=embedding_fn,
            metadata={"hnsw:space": "cosine"},
        )
        _advance_membership_generation(self._index_dir, initialize=True)

    def membership_generation(self) -> str:
        """The store's membership generation: the native epoch marker once one is committed (the
        authority), else the sidecar, repaired conservatively when missing or malformed."""
        epoch = self._read_epoch()           # one marker row: an atomic native read, no gate needed
        if epoch is not None:
            return epoch["epoch"]
        return _advance_membership_generation(self._index_dir, initialize=True)

    # ── native transaction, markers and tickets (packet 1478) ──────────────────────────────────────

    def _require_native(self) -> None:
        if not callable(getattr(self._col, "conditional", None)):
            raise NativeIndexUnavailable(
                "this search-index runtime has no native transaction (Collection.conditional); "
                "index writes are refused and the stored index was not changed")

    def _meta_ids(self) -> list:
        try:
            got = self._col.get(where={"layer": {"$eq": _META_LAYER}}, include=[])
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
        return [i for i in _got(got, "ids") if isinstance(i, str) and i.startswith(_META_PREFIX)]

    def _read_marker_docs(self, ids: list, *, embeddings: bool = False) -> dict:
        """{marker id: (parsed document, embedding|None)} for those of ``ids`` that exist. Strict."""
        out: dict = {}
        include = ["documents", "embeddings"] if embeddings else ["documents"]
        for batch in _id_batches(sorted(set(ids))):
            try:
                got = self._col.get(ids=batch, include=include)
            except Exception as exc:
                raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
            docs = _got(got, "documents")
            embs = _got(got, "embeddings") if embeddings else [None] * len(docs)
            for doc_id, doc, emb in zip(_got(got, "ids"), docs, embs):
                if doc_id not in batch:
                    raise IndexMembershipUnavailable("the search index returned an unrequested marker")
                try:
                    out[doc_id] = (json.loads(doc), emb)
                except (TypeError, ValueError) as exc:
                    raise IndexMembershipUnavailable("a search-index marker is malformed") from exc
        return out

    def _read_epoch(self, *, with_vector: bool = False):
        got = self._read_marker_docs([_EPOCH_ID], embeddings=with_vector).get(_EPOCH_ID)
        if got is None:
            return (None, None) if with_vector else None
        if not _valid_epoch(got[0]):
            raise IndexMembershipUnavailable("the search-index epoch marker is malformed")
        return got if with_vector else got[0]

    def _read_states(self, uuids: Optional[Iterable[str]] = None) -> dict:
        """{uuid: state marker} — every one, or only those of ``uuids``. Strict."""
        ids = ([_state_id(u) for u in uuids] if uuids is not None
               else [i for i in self._meta_ids() if i.startswith(_STATE_PREFIX)])
        out = {}
        for doc_id, (doc, _emb) in self._read_marker_docs(ids).items():
            if not _valid_state(doc):
                raise IndexMembershipUnavailable("a search-index state marker is malformed")
            out[doc_id[len(_STATE_PREFIX):]] = doc
        return out

    def _stored_vector(self) -> Optional[list]:
        """An existing stored vector to clone into marker rows: the epoch marker's, else any data row's.
        None only when the store holds no vector at all."""
        _doc, emb = self._read_epoch(with_vector=True)
        if emb is None:
            try:
                got = self._col.get(where={"layer": {"$in": list(_DOC_LAYERS)}}, limit=1, include=["embeddings"])
            except Exception as exc:
                raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
            embs = _got(got, "embeddings")
            emb = embs[0] if embs else None
        if emb is None:
            return None
        try:
            return _finite_vector(emb)
        except ValueError as exc:
            raise IndexMembershipUnavailable("a stored search-index vector is not usable") from exc

    def _stored_dim(self) -> Optional[int]:
        epoch = self._read_epoch()
        if epoch is not None and epoch["dim"]:
            return epoch["dim"]
        vec = self._stored_vector()
        return len(vec) if vec is not None else None

    def _next_epoch(self, epoch: Optional[dict]) -> str:
        current = epoch["epoch"] if epoch is not None else _read_membership_generation_dir(self._index_dir)
        if current is None:
            return f"{uuidlib.uuid4().hex}:1"
        identity, counter = current.split(":", 1)
        return f"{identity}:{int(counter) + 1}"

    def _model_stamp(self) -> str:
        try:
            return self._model_marker.read_text(encoding="utf-8").strip() if self._model_marker.exists() else ""
        except Exception:
            return ""

    def _store_model(self) -> str:
        """The model the stored vectors were embedded with: the native epoch marker's (authoritative,
        written only by a commit), else — no epoch yet — the model stamp file."""
        epoch = self._read_epoch()
        if epoch is not None:
            return str(epoch.get("model") or "").strip()
        return self._model_stamp()

    def _require_model_match(self) -> None:
        """Refuse when stored vectors exist and were embedded by another model than this instance's.
        An empty identity matches only an empty identity — never a default "compatible". Reads the
        store's CURRENT collection by name, not this instance's handle: another configuration's instance
        may have reset and republished it (then this handle is stale, and that is refused too)."""
        try:
            col = self._client.get_collection(_COLLECTION_NAME, embedding_function=self._embedding_fn)
            has_data = col.count() > 0
            got = col.get(ids=[_EPOCH_ID], include=["documents"]) if has_data else None
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
        if has_data:
            docs = _got(got, "documents")
            try:
                stored = str(json.loads(docs[0]).get("model") or "").strip() if docs else self._model_stamp()
            except (TypeError, ValueError, AttributeError) as exc:
                raise IndexMembershipUnavailable("the search-index epoch marker is malformed") from exc
            current = (self._model or "").strip()
            if stored != current:
                raise IndexModelMismatch(
                    f"The search index was built with embedding model {stored or '(unrecorded)'!r}, but the "
                    f"configured model is {current or '(unrecorded)'!r}; it cannot be searched across two "
                    "models. Reindex under the configured model (or restore the previous configuration).")
        if getattr(col, "id", None) != getattr(self._col, "id", None):
            raise IndexMembershipUnavailable("the search index was replaced while this query ran; retry")

    def _ensure_commit_model(self, raw: bool = True) -> None:
        """Caller holds _WRITE_LOCK. The existing model policy, then the native identity: a store whose
        epoch names another model is reset before this build publishes (its vectors are unsearchable
        under the configured model anyway); an instance with no model of its own never publishes into a
        store that has one."""
        self._ensure_model()
        current = (self._model or "").strip()
        try:
            has_data = self._col.count() > 0
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
        if not has_data or self._store_model() == current:
            return
        if not current:
            raise IndexModelMismatch("This index writer has no embedding model identity, and the stored "
                                     "index has one; nothing was published.")
        if not raw:
            raise SummaryLayerDeferred(
                "Summary-layer indexing deferred: the search index was built with another embedding model "
                "and needs a raw reindex first. Reindex this file, then Restart.")
        self.reset()
        self._stamp_model(current)
        self._ensure_schema()

    def capture_ticket(self, uuid: str) -> IndexTicket:
        """Capture the source/config validity of a build of ``uuid``. Call BEFORE loading its content.
        Raises :class:`IndexBuildSuperseded` while the UUID's source is being changed."""
        tel = _telemetry()
        prev = tel.switch("lock_wait_capture")
        with _WRITE_LOCK:
            tel.switch(prev)
            if _SOURCE_BUSY.get(uuid):
                raise IndexBuildSuperseded(
                    "The artifact's content is being replaced; its index was not built. Retry the index step.")
            return IndexTicket(uuid, _SOURCE_EPOCH.get(uuid, 0), _INDEX_EPOCH.get(uuid, 0), _GLOBAL_EPOCH[0],
                               _CONFIG_EPOCH[0], _CURRENT_IDENTITY.get(str(self._index_dir)),
                               self._model_stamp())

    def _check_ticket(self, ticket: IndexTicket) -> None:
        """Caller holds _WRITE_LOCK."""
        current = _CURRENT_IDENTITY.get(str(self._index_dir))
        stamp = self._model_stamp()
        # A stamp written since capture supersedes only when it names a model other than this build's
        # (the first commit into a fresh store stamps the very model a concurrent peer is using).
        model_moved = stamp != ticket.model and stamp != (self._model or "").strip()
        if (_SOURCE_BUSY.get(ticket.uuid) or _SOURCE_EPOCH.get(ticket.uuid, 0) != ticket.source
                or _INDEX_EPOCH.get(ticket.uuid, 0) != ticket.index or _CONFIG_EPOCH[0] != ticket.config
                or _GLOBAL_EPOCH[0] != ticket.global_epoch or current != ticket.identity
                or (current is not None and current != self._identity) or model_moved):
            raise IndexBuildSuperseded(
                "The artifact, the search index or its embedding configuration changed while it was being "
                "indexed; nothing was published. Retry the index step.")

    def _ensure_native_state(self) -> None:
        """Caller holds _WRITE_LOCK. Make sure a layered store with data carries marker records, adopting
        a legacy v5 store (marker-only, nondestructive) the first time. A store without data needs none."""
        if self._native_col is self._col or not self._ids_are_layered():
            return
        if self._read_epoch() is not None:
            self._native_col = self._col
            return
        try:
            has_data = self._col.count() > 0
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
        if not has_data:
            return
        self._require_native()
        self._adopt_legacy()
        self._native_col = self._col

    def _adopt_legacy(self) -> None:
        """Marker-only adoption of a v5 store written before native publication. Its completion file and
        physical ids decide each raw state; untracked summary docs are adopted as ``legacy`` (served as
        before, never verified coverage). Pending intent is recorded BEFORE the transaction. No data row
        is written, deleted or re-embedded."""
        comp = self._read_legacy_completion()
        ids = self._get_ids()
        counts: dict = {}
        for doc_id, (lay, u) in zip(ids, self._parsed_ids(ids)):
            c = counts.setdefault((lay, u), [0, 0])
            c[0] += 1
            c[1] += _is_head_id(doc_id)
        self._record_owed({u: r["file_name"] for u, r in comp.items() if r["state"] == _PENDING})
        states: dict = {}
        for u, r in comp.items():
            docs, heads = counts.get((LAYER_RAW, u), (0, 0))
            if r["state"] == _COMPLETE and r["docs"] == docs and r["items"] == heads:
                states[u] = {"file_name": r["file_name"], "summary": None,
                             "raw": {"docs": docs, "items": heads, "attempt": r["attempt"]}}
        for (lay, u), (docs, heads) in counts.items():
            if lay == LAYER_SUMMARY:
                st = states.setdefault(u, {"file_name": (comp.get(u) or {}).get("file_name", ""), "raw": None})
                st["summary"] = {"docs": docs, "items": heads, "attempt": "legacy", "legacy": True}
        vector = self._stored_vector()
        epoch = self._native_commit(states=states, vector=vector)
        self._after_commit(epoch)
        try:
            self._completion_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("vector_index: the adopted legacy completion file could not be removed", exc_info=True)

    def _native_commit(self, *, states: dict, vector: list, delete_ids: Iterable[str] = (),
                       model: Optional[str] = None) -> str:
        """A MARKER commit point. Caller holds _WRITE_LOCK. In ONE small native transaction: ``delete_ids``,
        each changed state marker ({uuid: state, or None/empty to remove}) and the advanced epoch marker.
        Marker rows carry ``vector`` — a validated vector of the store's dimension. Raises before commit,
        leaving the store unchanged. ``model`` is the embedding model of the vectors being published; only a
        completing build passes it. Every other commit keeps the store's recorded model."""
        epoch = self._read_epoch()
        if model is None:
            model = str(epoch.get("model") or "").strip() if epoch is not None else self._model_stamp()
        existing = set(self._read_states(states.keys())) if states else set()
        nxt = self._next_epoch(epoch)
        dim = len(vector)
        self._require_native()
        tel = _telemetry()
        tx = self._col.conditional()
        seen = _got(tx.get(ids=[_EPOCH_ID], include=["documents"]), "documents")
        try:
            seen_epoch = json.loads(seen[0]) if seen else None
        except (TypeError, ValueError):
            seen_epoch = {}
        if seen_epoch != epoch:
            raise IndexMembershipUnavailable("the search index changed under its transaction; nothing was committed")
        drop = list(delete_ids)
        put_ids, put_docs = [], []
        for u, st in states.items():
            if _state_empty(st):
                if u in existing:
                    drop.append(_state_id(u))
            else:
                put_ids.append(_state_id(u))
                put_docs.append(json.dumps(st, sort_keys=True))
        put_ids.append(_EPOCH_ID)
        put_docs.append(json.dumps({"format": _MARKER_FORMAT, "epoch": nxt, "model": model, "dim": dim},
                                   sort_keys=True))
        for batch in _id_batches(drop, _NATIVE_UPSERT_MAX):
            # The native transaction deletes only ids it has read in this same transaction.
            tel.fine("deletion_reads")
            tx.get(ids=batch, include=[])
            tel.fine("deletions")
            tx.delete(ids=batch)
        tel.fine("marker_upserts")
        for start in range(0, len(put_ids), _NATIVE_UPSERT_MAX):
            ids = put_ids[start:start + _NATIVE_UPSERT_MAX]
            tx.upsert(ids=ids, embeddings=[vector] * len(ids), documents=put_docs[start:start + len(ids)],
                      metadatas=[{"layer": _META_LAYER}] * len(ids))
        tel.fine("tx_commit")
        tx.commit()
        tel.fine("after_commit")
        self._dim_cache = dim
        self._native_col = self._col
        return nxt

    def _after_commit(self, epoch: str) -> None:
        """Mirror the committed epoch into the reader hint. Best-effort: a failure removes the hint (readers
        then refresh conservatively) and never turns the committed result into a failure."""
        from filelock import FileLock
        try:
            with FileLock(str(self._index_dir / _MEMBERSHIP_GENERATION_LOCK), timeout=30):
                _write_membership_generation(self._index_dir, epoch)
        except Exception:
            logger.warning("vector_index: could not mirror the committed index epoch", exc_info=True)
            try:
                (self._index_dir / _MEMBERSHIP_GENERATION_FILE).unlink()
            except OSError:
                pass

    def _membership_changed(self) -> None:
        """Publish one raw-membership change. If publication fails, leave no trusted old signal."""
        try:
            _advance_membership_generation(self._index_dir)
        except Exception:
            logger.warning("vector_index: could not publish membership generation", exc_info=True)

    def _begin_raw_change(self, floor: Optional[str] = None) -> None:
        """Strictly invalidate cached membership BEFORE a destructive raw mutation, so no reader can
        certify the old set under the old generation while the slice is being removed. Callers publish
        the changed completion state (pending/removed) FIRST, then call this, then destroy: a reader
        that cached the old complete set before this call is invalidated by it, and one that reads after
        it already sees the published state. A failure raises before any indexed data is destroyed —
        the completion record may already be withdrawn (the accepted conservative cost: the old slice
        reads pending/unverified, never complete). ``_membership_changed`` is the end signal."""
        try:
            _advance_membership_generation(self._index_dir, floor=floor)
        except Exception as exc:
            raise IndexMembershipUnavailable(
                "the search-index membership change could not be published; no indexed data was removed "
                "(its completion record may already be withdrawn)") from exc

    @property
    def _model_marker(self) -> Path:
        return self._index_dir / "embedding_model.txt"

    @property
    def _schema_marker(self) -> Path:
        return self._index_dir / "index_schema.txt"

    def _ensure_schema(self) -> bool:
        """A stored index built under an older document schema (v1: no `layer` prefix / metadata) is
        structurally incompatible — searching it would silently mix un-layered and layered docs. The
        index is derived data, so on a schema-marker mismatch we reset and rebuild (packet 1006).
        Returns True if a reset happened. A fresh/empty store just gets stamped."""
        try:
            stored = self._schema_marker.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            stored = ""
        except OSError as exc:
            raise IndexMembershipUnavailable("the search-index schema marker could not be read") from exc
        if stored == _INDEX_SCHEMA_VERSION:
            return False
        # Mismatch (or unstamped) with existing content → the old docs are the wrong shape: wipe them.
        reset = False
        try:
            has_content = self._col.count() > 0
        except Exception as exc:
            raise IndexMembershipUnavailable("the search index could not be counted before its schema rebuild") from exc
        if has_content:
            members = None
            if stored in _PRIOR_LAYERED_SCHEMA_VERSIONS:
                # Raises before the reset when the prior membership cannot be kept.
                members = self._prior_raw_members()
                self._record_owed(members)
            # The format-origin breadcrumb (packet 1478): written before destruction, so startup can
            # report truthfully that the old index was removed even when a queue worker reached this
            # reset first. ``members`` None: the prior ids cannot name them.
            self._record_format_reset(stored, members)
            self.reset()
            reset = True
        self._stamp_schema()
        return reset

    @property
    def _format_reset_path(self) -> Path:
        return self._index_dir / _FORMAT_RESET_FILE

    def _record_format_reset(self, prior: str, members: Optional[dict]) -> None:
        """Caller holds _WRITE_LOCK. One atomic file write; raises before the reset if it cannot land."""
        try:
            crumb = self.format_reset_breadcrumb()
        except IndexMembershipUnavailable:
            crumb = None
        if crumb and crumb.get("from_schema") == prior and crumb.get("to_schema") == _INDEX_SCHEMA_VERSION \
                and members is not None and crumb.get("members") is not None:
            members = {**crumb["members"], **members}
        try:
            _write_json_atomic(self._format_reset_path, {
                "from_schema": prior, "to_schema": _INDEX_SCHEMA_VERSION, "members": members,
                "at": datetime.now(timezone.utc).isoformat()})
        except Exception as exc:
            raise IndexMembershipUnavailable("the search-index format reset could not be recorded") from exc

    def format_reset_breadcrumb(self) -> Optional[dict]:
        """The last format reset's {from_schema, to_schema, members, at}, or None. Raises when unreadable."""
        try:
            raw = self._format_reset_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise IndexMembershipUnavailable("the format reset record could not be read") from exc
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise IndexMembershipUnavailable("the format reset record is malformed") from exc
        if not isinstance(value, dict) or not isinstance(value.get("members"), (dict, type(None))):
            raise IndexMembershipUnavailable("the format reset record is malformed")
        return value

    @property
    def _owed_path(self) -> Path:
        return self._index_dir / _REBUILD_OWED_FILE

    def _read_owed(self) -> dict:
        """{uuid: file_name} owed a rebuild. Absent → none; unreadable → unknown (raises)."""
        try:
            raw = self._owed_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise IndexMembershipUnavailable(f"the rebuild record could not be read: {exc}") from exc
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise IndexMembershipUnavailable("the rebuild record is malformed") from exc
        if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                  for k, v in value.items()):
            raise IndexMembershipUnavailable("the rebuild record is malformed")
        return value

    def _record_owed(self, members: dict) -> None:
        if members:
            _write_json_atomic(self._owed_path, {**self._read_owed(), **members})

    def _discard_owed(self, *, uuids: Iterable[str] = (), file_name: Optional[str] = None,
                      everything: bool = False, strict: bool = False) -> None:
        """Completed indexing may over-plan a retry; explicit removal must surface cleanup failure."""
        try:
            owed = self._read_owed()
            keep = {} if everything else {
                u: f for u, f in owed.items()
                if u not in set(uuids) and (file_name is None or f != file_name)}
            if keep != owed:
                if keep:
                    _write_json_atomic(self._owed_path, keep)
                else:
                    self._owed_path.unlink(missing_ok=True)
        except Exception as exc:
            if strict:
                raise IndexMembershipUnavailable("the rebuild intent could not be cleared") from exc
            logger.warning("vector_index: could not update the rebuild record", exc_info=True)

    # ── legacy completion file (read for adoption/reset only) and raw-slice state ──────────────────

    @property
    def _completion_path(self) -> Path:
        return self._index_dir / _COMPLETION_FILE

    def _read_legacy_completion(self) -> dict:
        """{uuid: record}. Absent → none recorded; unreadable or malformed → unknown (raises)."""
        try:
            raw = self._completion_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as exc:
            raise IndexMembershipUnavailable("the index completion record could not be read") from exc
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise IndexMembershipUnavailable("the index completion record is malformed") from exc
        if not isinstance(value, dict) or not all(
                isinstance(k, str) and _valid_completion_record(v) for k, v in value.items()):
            raise IndexMembershipUnavailable("the index completion record is malformed")
        return value

    def _snapshot(self, where: Optional[dict] = None, uuids: Optional[set] = None) -> tuple:
        """``(markers, counts, reps)`` — the state markers and ONE ids-only read, taken by a caller holding
        _WRITE_LOCK. ``counts`` is {(layer, uuid, generation|None): [docs, heads]}; ``reps`` is each
        (uuid, generation)'s smallest raw id (the inventory's representative)."""
        self._ensure_native_state()
        markers = self._read_states(uuids)
        ids = self._get_ids(where)
        counts: dict = {}
        reps: dict = {}
        for doc_id, (lay, u) in zip(ids, self._parsed_ids(ids, uuids=uuids)):
            gen, _rest = _id_generation(doc_id)
            c = counts.setdefault((lay, u, gen), [0, 0])
            c[0] += 1
            c[1] += _is_head_id(doc_id)
            if lay == LAYER_RAW and doc_id < reps.get((u, gen), "\uffff"):
                reps[(u, gen)] = doc_id
        return markers, counts, reps

    @staticmethod
    def _layer_verdict(state: dict, layer: str, counts: dict, present: set, u: str) -> str:
        """THE visibility rule (packet 1478): a pending attempt hides the layer; otherwise its complete
        record must name a generation (or the legacy uuid-only ids) whose stored totals match it."""
        if state.get(_ATTEMPT_KEY[layer]):
            return RAW_PENDING
        rec = state.get(_REC_KEY[layer])
        if rec is None:
            return RAW_UNVERIFIED if (layer, u) in present else RAW_ABSENT
        docs, heads = counts.get((layer, u, rec.get("generation") or None), (0, 0))
        return _raw_verdict(rec, docs, heads)

    def _raw_snapshot(self, where: Optional[dict] = None, uuids: Optional[set] = None) -> tuple:
        """``(states, docs, reps, heads)`` for raw slices; docs/heads/reps count only the generation the
        state names (other generations are pending or stale and never served)."""
        markers, counts, reps = self._snapshot(where, uuids)
        present = {(lay, u) for (lay, u, _g) in counts}
        keys = {u for (lay, u) in present if lay == LAYER_RAW} | {
            u for u, st in markers.items() if st.get("raw") is not None or st.get("raw_attempt")}
        if uuids is not None:
            keys &= set(uuids)
        states, docs, heads, rep = {}, {}, {}, {}
        for u in keys:
            st = markers.get(u) or {}
            states[u] = verdict = self._layer_verdict(st, LAYER_RAW, counts, present, u)
            if verdict in (RAW_COMPLETE, RAW_EMPTY):
                gen = st["raw"].get("generation") or None
                docs[u], heads[u] = counts.get((LAYER_RAW, u, gen), (0, 0))
                if (u, gen) in reps:
                    rep[u] = reps[(u, gen)]
        return states, docs, rep, heads

    def _visible(self, uuids: Optional[set] = None) -> dict:
        """Caller holds _WRITE_LOCK. What every reader may serve: {layer: (generations, legacy uuids,
        docs by uuid, heads by uuid)}. A summary is visible only while its own record is complete AND the
        raw layer has no pending attempt (an artifact being re-indexed is unindexed as a whole)."""
        where = None if uuids is None else {"uuid": {"$in": sorted(uuids)}}
        markers, counts, _reps = self._snapshot(where, uuids)
        present = {(lay, u) for (lay, u, _g) in counts}
        out = {layer: (set(), set(), {}, {}) for layer in _DOC_LAYERS}
        for u, st in markers.items():
            for layer in _DOC_LAYERS:
                if layer == LAYER_SUMMARY and st.get("raw_attempt"):
                    continue
                if self._layer_verdict(st, layer, counts, present, u) != RAW_COMPLETE:
                    continue
                gen = st[_REC_KEY[layer]].get("generation") or None
                gens, legacy, docs, heads = out[layer]
                if gen:
                    gens.add(gen)
                else:
                    legacy.add(u)
                docs[u], heads[u] = counts.get((layer, u, gen), (0, 0))
        return out

    @staticmethod
    def _visible_where(visible: dict, layers: Iterable[str]) -> Optional[dict]:
        """The pre-ranking filter: complete generations by exact generation; legacy complete slices by
        uuid restricted to rows WITHOUT ``generation_format=1`` — so a legacy clause captured before
        another process withdrew it can never match that process's new generation rows."""
        parts = []
        for layer in layers:
            gens, legacy, _d, _h = visible[layer]
            if gens:
                parts.append({"$and": [{"layer": {"$eq": layer}}, {"generation": {"$in": sorted(gens)}}]})
            if legacy:
                parts.append({"$and": [{"layer": {"$eq": layer}}, {"uuid": {"$in": sorted(legacy)}},
                                       {"generation_format": {"$ne": _GENERATION_FORMAT}}]})
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else {"$or": parts}

    def raw_state(self, uuid: str) -> str:
        """One artifact's raw-slice state: ``complete`` (searchable), ``empty`` (committed with no
        items), ``pending`` (an attempt started and has not completed — in progress, failed, cancelled —
        or owed a rebuild), ``unverified`` (raw documents no state marker vouches for) or ``absent``.
        STRICT: raises :class:`IndexMembershipUnavailable` when it cannot be read."""
        if not uuid or not self._ids_are_layered():
            return RAW_ABSENT
        with _WRITE_LOCK:
            states, *_ = self._raw_snapshot({"uuid": uuid}, uuids={uuid})
        state = states.get(uuid, RAW_ABSENT)
        if state == RAW_ABSENT and uuid in self._read_owed():
            return RAW_PENDING
        return state

    def _prior_raw_members(self, uuid: Optional[str] = None) -> dict:
        """{uuid: file_name} with raw docs in a pending prior-layered (v3) store, from ids, then one
        representative's metadata per artifact. Strict: anything unreadable raises."""
        ids = self._get_ids({"uuid": uuid} if uuid else None)
        reps: dict = {}
        for doc_id, (lay, u) in zip(ids, self._parsed_ids(ids, uuids={uuid} if uuid else None)):
            if lay == LAYER_RAW and doc_id < reps.get(u, "￿"):
                reps[u] = doc_id
        if not reps:
            return {}
        display = self._inventory_display(reps)
        if display is None:
            raise IndexMembershipUnavailable("the search index changed while its rebuild was recorded")
        return {u: str(m.get("file_name") or "") for u, m in display.items()}

    def rebuild_owed(self, uuid: str) -> bool:
        """Whether ``uuid`` had a raw index under a previous schema that has not been rebuilt yet — its
        prior intent, kept across the schema reset (packet 1478-05). STRICT: raises
        :class:`IndexMembershipUnavailable` when that cannot be established."""
        if not uuid:
            return False
        if uuid in self._read_owed():
            return True
        # A first build or a source withdrawal records its intent in the owed file before anything is
        # computed or destroyed; raw docs no state marker vouches for owe a rebuild too.
        if self._ids_are_layered():
            return self.raw_state(uuid) in (RAW_PENDING, RAW_UNVERIFIED)
        try:
            stored = self._schema_marker.read_text(encoding="utf-8").strip() \
                if self._schema_marker.exists() else ""
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
        if stored not in _PRIOR_LAYERED_SCHEMA_VERSIONS:
            if not self.rebuild_pending():
                return False
            raise IndexMembershipUnavailable("a search-index schema rebuild is pending")
        return uuid in self._prior_raw_members(uuid)

    @property
    def index_dir(self) -> Path:
        return self._index_dir

    def stored_schema(self) -> str:
        """The stored schema marker ("" when unstamped). Raises when it cannot be read."""
        try:
            return self._schema_marker.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except OSError as exc:
            raise IndexMembershipUnavailable("the search-index schema marker could not be read") from exc

    def drop_incompatible(self) -> bool:
        """Startup removal of an incompatible store (packet 1478): this index's own schema reset — owed
        intent and the format breadcrumb recorded first, every in-flight build invalidated, the
        collection dropped and recreated (no file deletion) — performed ONLY while a reset is still
        pending, decided under the same gate a worker's reset holds. A current store, a blank one, or
        one another writer already reset and republished is left untouched (False). Never embeds."""
        with _WRITE_LOCK:
            if not self.rebuild_pending():
                return False
            return self._ensure_schema()

    def rebuild_owed_count(self) -> int:
        """How many artifacts still owe a raw rebuild: kept across a reset, withdrawn by a source change,
        or a build that has not committed. Raises when unreadable."""
        return len(self._read_owed())

    def _stamp_schema(self) -> None:
        try:
            _write_text_atomic(self._schema_marker, _INDEX_SCHEMA_VERSION)
        except Exception as exc:
            raise IndexMembershipUnavailable("the search-index schema marker could not be committed") from exc

    def _schema_mismatch(self) -> bool:
        """True when the stored schema marker differs from the code version (a reset is pending).
        Non-destructive — used to protect the raw layer from a summary-triggered wipe (see
        _upsert_layer)."""
        try:
            stored = self._schema_marker.read_text(encoding="utf-8").strip() \
                if self._schema_marker.exists() else ""
        except Exception:
            stored = ""
        return stored != _INDEX_SCHEMA_VERSION

    def _ids_are_layered(self) -> bool:
        """True when the stored ids can be parsed: the marker matches this code AND this code's schema
        writes layered ids. False means a reset is pending (or the code's id shape is unknown)."""
        return not self._schema_mismatch() and _INDEX_SCHEMA_VERSION in _LAYERED_ID_SCHEMA_VERSIONS

    def _get_ids(self, where: Optional[dict] = None) -> list:
        """DATA document ids only — never metadatas or documents (packet 1416), and never a ``_meta/``
        marker row, which is dropped here before any caller parses an id. Read failures are strict."""
        try:
            got = self._col.get(where=where, include=[]) if where else self._col.get(include=[])
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
        return [i for i in _got(got, "ids") if not (isinstance(i, str) and i.startswith(_META_PREFIX))]

    def _parsed_ids(self, ids: list, *, uuids: Optional[set] = None, layer: Optional[str] = None) -> list:
        """Parse every id; when the read was filtered by uuid/layer, every id must agree with it."""
        parsed = [_parse_doc_id(i) for i in ids]
        for lay, uid in parsed:
            if (uuids is not None and uid not in uuids) or (layer is not None and lay != layer):
                raise IndexMembershipUnavailable(
                    "a search-index document id disagrees with its stored metadata")
        return parsed

    def raw_member_uuids(self) -> frozenset:
        """Every record UUID with searchable (``object_raw``) content, from ONE ids-only read — the
        Artifacts list's membership. STRICT: an unreadable index or an unparseable id raises
        :class:`IndexMembershipUnavailable`. A pending schema rebuild is a known empty membership. Only
        a VERIFIED-complete raw slice is a member — never a partial one (packet 1478, Part B)."""
        if not self._ids_are_layered():
            return frozenset()
        with _WRITE_LOCK:
            states, *_ = self._raw_snapshot()
        return frozenset(u for u, s in states.items() if s == RAW_COMPLETE)

    def _model_mismatch(self) -> bool:
        """True when the stored model marker names a DIFFERENT embedding model (a reset is pending).
        Non-destructive. An absent marker is NOT a mismatch (nothing to invalidate)."""
        current = (self._model or "").strip()
        if not current:
            return False
        try:
            stored = self._model_marker.read_text(encoding="utf-8").strip() \
                if self._model_marker.exists() else ""
        except Exception:
            stored = ""
        return bool(stored) and stored != current

    def _ensure_model(self) -> bool:
        """Chroma is model-BLIND — it enforces only the vector dimension, so a same-dimension
        swap to a different embedding model is accepted silently and quietly corrupts search
        (old vectors and new queries live in different semantic spaces). We track the model in
        a sidecar marker and reset the index when it changes. Returns True if a reset happened."""
        current = (self._model or "").strip()
        if not current:
            return False  # unknown model — can't track; leave as-is
        try:
            stored = self._model_marker.read_text(encoding="utf-8").strip() \
                if self._model_marker.exists() else ""
        except Exception:
            stored = ""
        if stored and stored != current:
            self.reset()
            self._stamp_model(current)
            return True
        if stored != current:           # absent → stamp it (first run / post-dimension-reset)
            self._stamp_model(current)
        return False

    def _stamp_model(self, model: str) -> None:
        try:
            self._index_dir.mkdir(parents=True, exist_ok=True)
            self._model_marker.write_text(model, encoding="utf-8")
        except Exception:
            pass

    def count(self) -> int:
        """VISIBLE data documents — complete raw slices and visible summaries; pending, failed or stale
        generation rows and marker rows are not counted (packet 1478)."""
        if not self._ids_are_layered():
            return 0
        with _WRITE_LOCK:
            visible = self._visible()
        return sum(sum(v[2].values()) for v in visible.values())

    def _physical_count(self) -> int:
        """Caller holds _WRITE_LOCK. Every stored data row (an upper bound for query sizing only)."""
        return self._col.count() - len(self._meta_ids())

    def reset(self, *, forget_owed: bool = False) -> None:
        """Drop and recreate the collection — used when the embedder's vector DIMENSION
        changes (Chroma bakes the dimension at creation, so a model swap from e.g. 1536-dim
        to 768-dim makes every existing vector incompatible). The old vectors are from the
        prior model and unsearchable against new queries anyway, so discarding them is correct.
        ``forget_owed`` is the deliberate whole-index wipe: no artifact then owes a rebuild.
        Every in-flight build is invalidated (it must not publish into the recreated store)."""
        with _WRITE_LOCK:
            _GLOBAL_EPOCH[0] += 1
            _LIVE_ATTEMPTS.clear()
            try:
                had_content = self._col.count() > 0
            except Exception:
                had_content = True
            # Record the intent FIRST, then invalidate, then destroy.
            if not forget_owed:
                # The wiped vectors still owe a rebuild: every committed raw slice with items, and every
                # legacy record that was pending or had items.
                owed = {u: r["file_name"] for u, r in self._read_legacy_completion().items()
                        if r["state"] == _PENDING or r["items"] > 0}
                owed.update({u: st.get("file_name", "") for u, st in self._read_states().items()
                             if (st.get("raw") or {}).get("items", 0) > 0 or st.get("raw_attempt")})
                self._record_owed(owed)
            if had_content:
                # The native epoch disappears with the collection and the file becomes the authority, so
                # it must first move past the epoch readers may have cached (even an unmirrored one).
                try:
                    epoch = self._read_epoch()
                except IndexMembershipUnavailable:
                    epoch = None
                self._begin_raw_change(floor=epoch["epoch"] if epoch else None)
            try:
                self._client.delete_collection(_COLLECTION_NAME)
            except Exception as exc:
                # The old vectors may still be present: no caller may stamp a new schema/model marker
                # over them. The published pending state stays (conservative, retryable).
                raise IndexMembershipUnavailable("the search-index collection could not be reset") from exc
            self._dim_cache = None
            self._native_col = None
            self._col = self._client.get_or_create_collection(
                _COLLECTION_NAME,
                embedding_function=self._embedding_fn,
                metadata={"hnsw:space": "cosine"},
            )
            try:
                self._completion_path.unlink(missing_ok=True)     # its intent is in the owed file now
            except OSError:
                logger.warning("vector_index: the legacy completion file could not be removed", exc_info=True)
            if had_content:
                self._membership_changed()
            if forget_owed:
                # Only after the wipe landed: a refused wipe keeps the rebuild intent.
                self._discard_owed(everything=True, strict=True)
                # Nor may a later startup resurrect a format upgrade from the wiped index.
                try:
                    self._format_reset_path.unlink(missing_ok=True)
                except OSError as exc:
                    raise IndexMembershipUnavailable("the format reset record could not be cleared") from exc

    def _vector_dim(self) -> int:
        """Embedding dimensionality (queried once from a stored vector)."""
        if self._dim_cache is not None:
            return self._dim_cache
        try:
            got = self._col.get(limit=1, include=["embeddings"])
            embs = got.get("embeddings")
            self._dim_cache = len(embs[0]) if embs is not None and len(embs) else 0
        except Exception:
            self._dim_cache = 0
        return self._dim_cache

    def _est_bytes_per_item(self) -> int:
        """Rough on-disk cost of one indexed item: the float32 vector (+~10% HNSW
        graph overhead) plus the stored document text and metadata. An estimate —
        Chroma shares one sqlite across all files, so exact per-file size isn't
        recoverable, but this scales correctly with item count (so it drops as you
        delete)."""
        dim = self._vector_dim() or 1536
        return int(dim * 4 * 1.1) + 900

    def disk_usage_bytes(self) -> int:
        """Actual bytes on disk for the whole index dir (all files combined)."""
        total = 0
        try:
            for p in self._index_dir.rglob("*"):
                if p.is_file():
                    total += p.stat().st_size
        except Exception:
            pass
        return total

    def index_artifact(
        self,
        uuid: str,
        file_name: str,
        timestamp: str,
        artifact: "Artifact",
        should_cancel: Optional[Callable[[], bool]] = None,
        ticket: Optional[IndexTicket] = None,
    ) -> int:
        """Build/refresh the ``object_raw`` layer for one artifact from DETERMINISTIC rendered text.
        Returns count of items indexed. This is the primary, search-enabling action — it never reads
        AI summaries (packet 1006: indexing is the search substrate, summaries are optional).

        Keyed by the artifact's FM record ``uuid`` (per-artifact, independent — indexing one version never
        touches another; ``file_name``/``timestamp`` are carried as display metadata only). The rebuild is a
        new generation: the old slice is withdrawn when the build starts (the artifact is unindexed until
        the new one completes — also after a failure or cancel) and the new one becomes visible at its
        final marker commit.

        should_cancel: an optional poll checked before each embedding batch AND once more after the last
        provider response; when it returns truthy the build stops, nothing is promoted (the artifact stays
        unindexed, a raw rebuild stays owed) and 0 is returned.
        ticket: from :meth:`capture_ticket`, captured BEFORE ``artifact`` was loaded; captured here when
        omitted (a caller that loaded first then only learns of source changes from this point on)."""
        _telemetry().switch("text_preparation")
        rows, kind = raw_index_rows(artifact), _retrieval_kind(artifact)
        return self._upsert_layer(LAYER_RAW, uuid, file_name, timestamp, rows,
                                  should_cancel=should_cancel, retrieval_kind=kind, ticket=ticket)

    def index_deliverable_text(
        self,
        uuid: str,
        file_name: str,
        timestamp: str,
        name: str,
        text: str,
        should_cancel: Optional[Callable[[], bool]] = None,
        ticket: Optional[IndexTicket] = None,
    ) -> int:
        """Index a STORED DELIVERABLE that has no parsed Artifact — an fmScript/fmCalc text blob, or a
        clip that could not be re-parsed — as ONE raw-layer doc keyed by the record uuid (packet 1035).
        An fmClip that DOES parse is indexed per-step via index_artifact instead. Same layer/store as a
        schema artifact, so semantic_search surfaces deliverables alongside schema objects."""
        _telemetry().switch("text_preparation")
        rows =[(DELIVERABLE_ITEM_ID, "Deliverable", name or uuid, text or name or "")]
        return self._upsert_layer(LAYER_RAW, uuid, file_name, timestamp, rows, should_cancel=should_cancel,
                                  retrieval_kind=RETRIEVAL_DELIVERABLE, ticket=ticket)

    def index_summaries(
        self,
        uuid: str,
        file_name: str,
        timestamp: str,
        artifact: "Artifact",
        summaries: Optional[dict] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
        ticket: Optional[IndexTicket] = None,
    ) -> int:
        """Build/refresh the ``object_summary`` layer from AI summary text (packet 1006). ADDITIVE —
        it writes a separate layer and never touches ``object_raw``, so a summary failure can't stale
        the raw search substrate. Items with no summary are skipped. Returns count of summary docs
        written (0 when there are no summaries).

        Raises ``SummaryLayerDeferred`` when a model/schema change is pending and raw content exists —
        the summary write must not trigger the whole-collection reset that only a RAW reindex can
        repair (packet 1008/C). The caller parks the job Restartable; raw is left intact."""
        if not summaries:
            return 0
        from corpusfm.server.ai.summarize import _summary_folder, ambiguous_summary_aliases, lookup_summary
        candidates = [(k, it) for k, it in artifact.items.items() if not it.is_folder]
        # A legacy folder/name summary shared by same-named items is attributed to neither of them.
        ambiguous = ambiguous_summary_aliases(it for _k, it in candidates)
        rows = []
        for key, item in candidates:
            # Indexes an EXISTING summary for any object; which objects get summarized is unchanged
            # (SUMMARY_SECTIONS). A section with no summary folder resolves by item_id only.
            alias = f"{_summary_folder(item)}/{item.name}"
            text = lookup_summary(summaries, item, legacy_alias=alias not in ambiguous)
            if not text:
                continue
            rows.append((_item_key(key, item), _index_label(item), item.name, text))
        return self._upsert_layer(LAYER_SUMMARY, uuid, file_name, timestamp, rows,
                                  should_cancel=should_cancel, retrieval_kind=_retrieval_kind(artifact),
                                  ticket=ticket)

    def _upsert_layer(
        self,
        layer: str,
        uuid: str,
        file_name: str,
        timestamp: str,
        rows: list,
        should_cancel: Optional[Callable[[], bool]] = None,
        retrieval_kind: str = RETRIEVAL_OBJECT,
        ticket: Optional[IndexTicket] = None,
    ) -> int:
        """Rebuild one (layer, artifact) slice as a NEW generation; each row is
        ``(item_id, folder_name, item_name, text)`` (evidence/1478-incremental-index-plan.md).

        1. Validate ids, require the native transaction, take the ticket (captured by the caller before
           it loaded content, else here) — before any provider call or mutation.
        2. Attempt start under _WRITE_LOCK: the existing schema/model policy, raw rebuild intent, then one
           small marker commit withdrawing the layer (unindexed from here on, also after a failure) and
           naming the attempt; the exact old ids are captured for cleanup.
        3. Provider batches one at a time on this thread; ONE writer thread (queue of one) deletes the old
           ids, then writes each embedded batch while the next request runs. No provider call, queue wait
           or join holds the gate.
        4. Drain, then one small final marker commit naming the generation — the only promotion."""
        tel = _telemetry()
        tel.switch("setup")
        item_ids = [r[0] for r in rows]
        if len(set(item_ids)) != len(item_ids):
            raise ValueError("an artifact listed the same item_id twice; its index was not changed")
        for item_id in item_ids:
            _doc_id(layer, uuid, item_id)              # validates before anything is touched
        raw = layer == LAYER_RAW
        self._require_native()
        if ticket is None:
            ticket = self.capture_ticket(uuid)
        tel.switch("lock_wait_initial")
        with _WRITE_LOCK:
            tel.switch("withdrawal")
            att = self._begin_attempt(layer, uuid, file_name, ticket)
            _RUNNING_ATTEMPTS[att.gen] = uuid
        writer = _Writer(self, att, getattr(tel, "clock", time.monotonic))
        try:
            writer.start()
            # Telemetry switches stay in THIS frame: the _iter_docs generator only runs while this loop
            # pulls from it (text_preparation), never across a switch to another stage.
            tel.switch("text_preparation")
            batch: list = []
            for doc in self._iter_docs(layer, uuid, file_name, timestamp, rows, retrieval_kind, att.gen):
                batch.append(doc)
                if len(batch) >= self._batch_size:
                    tel.switch("other")
                    if should_cancel is not None and should_cancel():
                        return 0
                    self._embed_batch(writer, att, batch)
                    tel.switch("text_preparation")
                    batch = []
            if batch:
                tel.switch("other")
                if should_cancel is not None and should_cancel():
                    return 0
                self._embed_batch(writer, att, batch)
            # A cancel requested DURING the final provider request still wins (outside the gate).
            tel.switch("other")
            if should_cancel is not None and should_cancel():
                return 0
            tel.switch("writer_drain")
            writer.finish()
            tel.switch("lock_wait_final")
            with _WRITE_LOCK:
                tel.switch("publication")
                epoch = self._complete_attempt(att, len(rows))
                tel.fine("after_commit")
                if epoch is not None:
                    self._after_commit(epoch)       # mirrored under the gate: the hint never goes backwards
                    if raw:
                        tel.mark_published()
            tel.switch("publication")
            if raw:
                self._discard_owed(uuids=[uuid])    # best-effort: a stale entry only over-plans a retry
            return len(rows)
        finally:
            tel.switch("writer_drain")          # joining a stopped writer is waiting for it
            try:
                writer.close()
            finally:
                with _WRITE_LOCK:
                    _RUNNING_ATTEMPTS.pop(att.gen, None)
            tel.switch("other")
            tel.writer(writer.stats)

    @staticmethod
    def _iter_docs(layer: str, uuid: str, file_name: str, timestamp: str, rows: list, retrieval_kind: str,
                   generation: str):
        """``(doc id, document, metadata)`` for every chunk of every row, generated lazily."""
        for item_id, folder_name, item_name, text in rows:
            chunks = _text_chunks(text or item_name or item_id)
            header = (item_name or folder_name or "")[:_CHUNK_HEADER_MAX]
            for k, chunk in enumerate(chunks):
                yield (_doc_id(layer, uuid, item_id, k, generation), chunk if k == 0 else f"{header}\n{chunk}", {
                    "layer": layer,
                    "uuid": uuid,
                    "file_name": file_name,
                    "timestamp": timestamp,
                    "item_id": item_id,
                    "folder_name": folder_name,
                    "item_name": item_name,
                    "chunk": k,
                    "chunks": len(chunks),
                    "retrieval": retrieval_kind,
                    "generation": generation,
                    "generation_format": _GENERATION_FORMAT,
                })

    def _embed_batch(self, writer: "_Writer", att: "_Attempt", batch: list) -> None:
        """One provider call for ``batch``, made by this code (never by Chroma) outside _WRITE_LOCK; the
        validated response is handed to the writer (blocking while one batch is already queued)."""
        docs = [d for _i, d, _m in batch]
        tel = _telemetry()
        tel.provider_batch(docs)
        prev = tel.switch("embedding_requests")
        vectors = self._embedding_fn(docs)
        tel.switch("other")
        vectors = list(vectors) if vectors is not None else []
        if len(vectors) != len(batch):
            raise ValueError(f"the embedding provider returned {len(vectors)} vectors for {len(batch)} inputs")
        packed = []
        for vec in vectors:
            arr = array("f", _finite_vector(vec, att.dim))
            if att.dim is None:
                att.dim = len(arr)
            packed.append(arr)
        tel.switch("writer_handoff")
        writer.put(([i for i, _d, _m in batch], docs, [m for _i, _d, m in batch], packed))
        tel.switch(prev)

    def _defer_summary_if_reset_pending(self) -> None:
        # INVARIANT: the additive summary layer must NEVER be the op that wipes the raw substrate
        # (packet 1006). A model/schema change forces a whole-collection rebuild that only the RAW path
        # can repair — so a summary write with a reset pending AND existing content is DEFERRED.
        if self._schema_mismatch() or self._model_mismatch():
            try:
                has_content = self._col.count() > 0
            except Exception:
                has_content = False
            if has_content:
                logger.info("vector_index: deferring the summary-layer write — a model/schema "
                            "change needs a raw reindex first (not wiping raw for a summary write)")
                raise SummaryLayerDeferred(
                    "Summary-layer indexing deferred: the search index needs a raw reindex first "
                    "(its embedding model or schema changed). Reindex this file, then Restart.")

    # ── attempt lifecycle (packet 1478 incremental generations) ────────────────────────────────────

    def _layer_ids(self, layer: str, uuid: str) -> list:
        ids = self._get_ids({"$and": [{"layer": {"$eq": layer}}, {"uuid": {"$eq": uuid}}]})
        self._parsed_ids(ids, uuids={uuid}, layer=layer)
        return ids

    def _begin_attempt(self, layer: str, uuid: str, file_name: str, ticket: IndexTicket) -> "_Attempt":
        """Caller holds _WRITE_LOCK. Start a new generation: guards, existing reset policy, rebuild intent,
        then ONE small marker commit that withdraws the layer's complete record and names the attempt.
        A store holding no vector at all cannot carry a marker yet: the attempt is then registered
        in-process (raw intent already recorded) and its first batch carries the pending marker."""
        raw = layer == LAYER_RAW
        self._check_ticket(ticket)
        if not raw:
            self._defer_summary_if_reset_pending()
        self._ensure_schema()
        self._ensure_commit_model(raw)
        self._ensure_native_state()
        ticket = ticket._replace(global_epoch=_GLOBAL_EPOCH[0])   # only this holder's own reset moved it
        if raw:
            self._record_owed({uuid: file_name or ""})
        att = _Attempt(layer, uuid, file_name or "", uuidlib.uuid4().hex, ticket)
        att.cleanup = self._layer_ids(layer, uuid)
        vector = self._stored_vector()
        if vector is None:
            att.unmarked = True
        else:
            state = dict(self._read_states([uuid]).get(uuid) or {"raw": None, "summary": None})
            state["file_name"] = att.file_name or state.get("file_name", "")
            state[_REC_KEY[layer]] = None
            state[_ATTEMPT_KEY[layer]] = att.gen
            self._after_commit(self._native_commit(states={uuid: state}, vector=vector))
        _LIVE_ATTEMPTS[(uuid, layer)] = att.gen
        return att

    def _check_attempt(self, att: "_Attempt") -> None:
        """Caller holds _WRITE_LOCK: the ticket and this process's live attempt must still be current."""
        self._check_ticket(att.ticket)
        if _LIVE_ATTEMPTS.get((att.uuid, att.layer)) != att.gen:
            raise IndexBuildSuperseded("A newer index attempt, a de-index or a reset replaced this one; "
                                       "nothing was published. Retry the index step.")

    def _tx_attempt_state(self, tx, att: "_Attempt"):
        """Inside a native transaction: the stored state, which must still name this attempt (or, for an
        unmarked attempt, carry no attempt of this layer yet)."""
        seen = _got(tx.get(ids=[_state_id(att.uuid)], include=["documents"]), "documents")
        try:
            state = json.loads(seen[0]) if seen else None
        except (TypeError, ValueError) as exc:
            raise IndexMembershipUnavailable("a search-index state marker is malformed") from exc
        current = (state or {}).get(_ATTEMPT_KEY[att.layer])
        if (current is None and not att.unmarked) or (current is not None and current != att.gen):
            raise IndexBuildSuperseded("The index attempt was withdrawn; nothing more was written.")
        return state

    def _writer_cleanup(self, att: "_Attempt", ids: list) -> None:
        """Caller holds _WRITE_LOCK. Delete exactly ``ids`` (captured at withdrawal) in one short native
        transaction, only while this attempt is still current."""
        self._check_attempt(att)
        tx = self._col.conditional()
        self._tx_attempt_state(tx, att)
        tx.get(ids=ids, include=[])
        tx.delete(ids=ids)
        tx.commit()

    def _writer_batch(self, att: "_Attempt", ids: list, docs: list, metas: list, vectors: list) -> None:
        """Caller holds _WRITE_LOCK. Write one embedded batch of this attempt's generation in one short
        native transaction (plus the pending marker on an unmarked attempt's first batch)."""
        self._check_attempt(att)
        if not att.dim_checked:
            stored = self._stored_dim()
            if stored is not None and stored != att.dim:
                if att.layer != LAYER_RAW:
                    raise SummaryLayerDeferred(
                        "Summary-layer indexing deferred: the search index's vector dimension changed and "
                        "needs a raw reindex first. Reindex this file, then Restart.")
                self.reset()             # a dimension change: every other slice now owes a rebuild
                self._ensure_schema()
                att.ticket = att.ticket._replace(global_epoch=_GLOBAL_EPOCH[0])
                att.unmarked, att.cleanup = True, []
                _LIVE_ATTEMPTS[(att.uuid, att.layer)] = att.gen
            att.dim_checked = True
        embs = [list(v) for v in vectors]
        epoch = self._read_epoch() if att.unmarked else None
        tx = self._col.conditional()
        state = self._tx_attempt_state(tx, att)
        tx.upsert(ids=ids, embeddings=embs, documents=docs, metadatas=metas)
        if att.unmarked:
            state = dict(state or {"raw": None, "summary": None})
            state["file_name"] = att.file_name or state.get("file_name", "")
            state[_REC_KEY[att.layer]] = None
            state[_ATTEMPT_KEY[att.layer]] = att.gen
            put_ids, put_docs = [_state_id(att.uuid)], [json.dumps(state, sort_keys=True)]
            if epoch is None:             # a fresh store: its first rows and its epoch land together
                put_ids.append(_EPOCH_ID)
                put_docs.append(json.dumps({"format": _MARKER_FORMAT, "epoch": self._next_epoch(None),
                                            "model": self._model_stamp(), "dim": len(embs[0])},
                                           sort_keys=True))
            tx.upsert(ids=put_ids, embeddings=[embs[0]] * len(put_ids), documents=put_docs,
                      metadatas=[{"layer": _META_LAYER}] * len(put_ids))
        tx.commit()
        if att.unmarked:
            att.unmarked = False
            self._native_col = self._col
        att.sample = att.sample or embs[0]
        att.written.extend(ids)

    def _complete_attempt(self, att: "_Attempt", items: int) -> Optional[str]:
        """Caller holds _WRITE_LOCK. Promote the attempt: every acknowledged write and nothing else must be
        stored for (uuid, layer); then ONE small marker commit names the generation. Returns the epoch, or
        None when nothing could be published into a store that holds no vector yet."""
        self._check_attempt(att)
        tel = _telemetry()
        tel.fine("final_ids_read")
        stored = self._layer_ids(att.layer, att.uuid)
        tel.fine("planning_reads")
        if len(stored) != len(att.written) or set(stored) != set(att.written):
            raise IndexBuildSuperseded("The index attempt's stored rows do not match its acknowledged writes; "
                                       "nothing was published. Retry the index step.")
        tel.publication_counts(old_ids=len(att.cleanup), new_ids=len(att.written))
        vector = att.sample or self._stored_vector()
        if vector is None:
            _LIVE_ATTEMPTS.pop((att.uuid, att.layer), None)
            return None
        state = self._read_states([att.uuid]).get(att.uuid)
        if not att.unmarked and (state or {}).get(_ATTEMPT_KEY[att.layer]) != att.gen:
            raise IndexBuildSuperseded("The index attempt was withdrawn; nothing was published.")
        state = dict(state or {"raw": None, "summary": None})
        state["file_name"] = att.file_name or state.get("file_name", "")
        state.pop(_ATTEMPT_KEY[att.layer], None)
        raw = att.layer == LAYER_RAW
        state[_REC_KEY[att.layer]] = ({"docs": len(stored), "items": items, "attempt": att.gen,
                                       "generation": att.gen} if raw or stored else None)
        epoch = self._native_commit(states={att.uuid: state}, vector=vector, model=(self._model or "").strip())
        _LIVE_ATTEMPTS.pop((att.uuid, att.layer), None)
        return epoch

    def _delete_unlayered(self, where: dict, *, owed_uuids: Iterable[str] = (),
                          owed_file: Optional[str] = None) -> int:
        """Caller holds _WRITE_LOCK. Deletion from a store whose schema reset is pending: its documents
        are never served, carry no markers, and are removed directly."""
        ids = self._get_ids(where)
        if ids:
            self._begin_raw_change()
            self._col.delete(ids=ids)
        if owed_uuids or owed_file is not None:
            self._discard_owed(uuids=owed_uuids, file_name=owed_file, strict=True)
        if ids:
            self._membership_changed()
        return len(ids)

    def delete_artifact(self, uuid: str, *, keep_intent: bool = False) -> int:
        """De-index ONE artifact — every layer and its state marker for its record ``uuid`` — leaving
        sibling versions (and any other artifact sharing the file name) intact, in ONE native commit.
        Returns count deleted. Any in-flight build of ``uuid`` is invalidated. ``keep_intent`` (a source
        withdrawal) records that a published raw index is owed a rebuild BEFORE removing it; otherwise
        the intent is cleared (explicit de-index, record deletion)."""
        if not uuid:
            return 0
        with _WRITE_LOCK:
            _INDEX_EPOCH[uuid] = _INDEX_EPOCH.get(uuid, 0) + 1     # index builds only; summaries unaffected
            for layer in _DOC_LAYERS:
                _LIVE_ATTEMPTS.pop((uuid, layer), None)
            if not self._ids_are_layered():
                return self._delete_unlayered({"uuid": uuid}, owed_uuids=() if keep_intent else [uuid])
            self._ensure_native_state()
            ids = self._get_ids({"uuid": uuid})
            parsed = self._parsed_ids(ids, uuids={uuid})
            state = self._read_states([uuid]).get(uuid)
            if keep_intent:
                if ((state or {}).get("raw") is not None or (state or {}).get("raw_attempt")
                        or any(lay == LAYER_RAW for lay, _u in parsed)):
                    self._record_owed({uuid: (state or {}).get("file_name", "")})
            else:
                self._discard_owed(uuids=[uuid], strict=True)
            if not ids and state is None:
                return 0
            epoch = self._native_commit(states={uuid: None}, vector=self._stored_vector(), delete_ids=ids)
            self._after_commit(epoch)
            return len(ids)

    def delete_file(self, file_name: str) -> int:
        """Delete EVERY indexed artifact whose display file_name matches — the whole-file admin/scripting
        convenience (drops all versions/records of that name at once), in ONE native commit. Every
        in-flight build is invalidated (conservative: a never-published attempt for that file cannot be
        told apart, so all retry). Per-artifact de-index is delete_artifact(uuid). Returns count deleted."""
        with _WRITE_LOCK:
            _GLOBAL_EPOCH[0] += 1
            _LIVE_ATTEMPTS.clear()
            if not self._ids_are_layered():
                return self._delete_unlayered({"file_name": file_name}, owed_file=file_name)
            self._ensure_native_state()
            named = self._get_ids({"file_name": file_name})
            gone = {u for _lay, u in self._parsed_ids(named)}
            drop = gone | {u for u, st in self._read_states().items() if st.get("file_name") == file_name}
            ids = self._get_ids({"uuid": {"$in": sorted(drop)}}) if drop else []
            self._parsed_ids(ids, uuids=drop)
            self._discard_owed(uuids=drop, file_name=file_name, strict=True)
            if not ids and not drop:
                return 0
            epoch = self._native_commit(states={u: None for u in drop}, vector=self._stored_vector(),
                                        delete_ids=ids)
            self._after_commit(epoch)
            return len(ids)

    # ── periodic cleanup (roadmap: search index cleanup; corpusfm/server/index_cleanup.py) ──────────

    @staticmethod
    def _abandoned_ids(state: Optional[dict], ids: Iterable[str]) -> tuple:
        """``(drop, unmarked)`` for one artifact's data ids. A row is abandoned when its state marker
        exists, the row's generation is not the complete generation of its layer (``None`` for a legacy
        record), and no build in this process can still write that generation. A pending attempt that is
        not running is dead: the marker keeps the artifact pending (owed a rebuild), only its rows go.
        Rows with no state marker are uncertain and are counted, never dropped."""
        ids = list(ids)
        if state is None:
            return set(), len(ids)
        keep = {}
        for layer in _DOC_LAYERS:
            rec = state.get(_REC_KEY[layer])
            keep[layer] = set() if rec is None else {rec.get("generation") or None}
        drop = set()
        for doc_id in ids:
            layer, _u = _parse_doc_id(doc_id)
            gen, _rest = _id_generation(doc_id)
            if gen in keep[layer] or (gen is not None and gen in _RUNNING_ATTEMPTS):
                continue
            drop.add(doc_id)
        return drop, 0

    def sweep_unreferenced(self, storage_present: Callable[[list], set], *,
                           still_open: Callable[[], bool] = lambda: True,
                           commit_ids: Optional[int] = None) -> dict:
        """Remove what no current artifact can reach: every row, state marker and rebuild intent of a
        record UUID FileMaker does not hold (an ORPHAN), and the rows of ABANDONED generations
        (:meth:`_abandoned_ids`) of artifacts it does hold.

        ``storage_present(uuids)`` returns the subset FileMaker AUTHORITATIVELY holds and must RAISE
        rather than answer short. It is asked about every UUID the index names, then again about the
        absent ones; a UUID is an orphan only when both answers omit it. It runs outside the gate.

        Planning is ONE ids-only read plus the marker rows. Removal runs in batches of whole artifacts
        (at most ``commit_ids`` planned ids per batch, one native commit each, the gate released
        between them). Each batch is revalidated under the gate: a UUID whose source is being changed or
        that has a build running is skipped, abandoned ids are re-derived from fresh markers and only
        those also planned are removed, and a reset or store replacement since planning stops the sweep.
        Returns counts and timings; raises :class:`IndexMembershipUnavailable` when the store cannot be
        read (a batch already committed stays committed)."""
        cap = commit_ids or _SWEEP_COMMIT_IDS
        clock = time.monotonic
        t0 = clock()
        out = {"state": "complete", "uuids": 0, "rows": 0, "orphan_uuids": 0, "orphan_rows": 0,
               "abandoned_generations": 0, "abandoned_rows": 0, "skipped_uuids": 0, "unmarked_rows": 0,
               "commits": 0, "plan_s": 0.0, "inventory_s": 0.0, "apply_s": 0.0, "max_gate_s": 0.0}
        if not self._ids_are_layered():
            out["state"] = "rebuild_pending"
            return out
        with _WRITE_LOCK:
            self._ensure_native_state()
            col, epoch0 = self._col, _GLOBAL_EPOCH[0]
            markers = self._read_states()
            ids = self._get_ids()
            owed = self._read_owed()
            source_epochs = dict(_SOURCE_EPOCH)
        held = clock() - t0
        by_uuid: dict = {}
        for doc_id, (_lay, u) in zip(ids, self._parsed_ids(ids)):
            by_uuid.setdefault(u, []).append(doc_id)
        known = sorted(set(by_uuid) | set(markers) | set(owed))
        out.update(uuids=len(known), rows=len(ids), max_gate_s=held)
        out["plan_s"] = clock() - t0
        if not known:
            return out

        t1 = clock()
        present = set(storage_present(known))
        absent = [u for u in known if u not in present]
        orphans: set = set()
        if absent:
            if not still_open():
                out["state"] = "paused"
                return out
            confirmed = set(storage_present(absent))
            orphans = {u for u in absent if u not in confirmed}
        out["inventory_s"] = clock() - t1

        planned: dict = {}
        for u, u_ids in by_uuid.items():
            if u in orphans:
                continue
            drop, unmarked = self._abandoned_ids(markers.get(u), u_ids)
            out["unmarked_rows"] += unmarked
            if drop:
                planned[u] = drop
        work = sorted(orphans | set(planned))
        batches, cur, size = [], [], 0
        for u in work:
            n = len(by_uuid.get(u, ())) if u in orphans else len(planned[u])
            if cur and size + n > cap:
                batches.append(cur)
                cur, size = [], 0
            cur.append(u)
            size += n
        if cur:
            batches.append(cur)

        t2 = clock()
        for batch in batches:
            if not still_open():
                out["state"] = "paused"
                break
            g0 = clock()
            with _WRITE_LOCK:
                if self._col is not col or _GLOBAL_EPOCH[0] != epoch0:
                    out["state"] = "superseded"
                    break
                running = set(_RUNNING_ATTEMPTS.values())
                live = [u for u in batch if not _SOURCE_BUSY.get(u) and u not in running
                        and _SOURCE_EPOCH.get(u, 0) == source_epochs.get(u, 0)]
                out["skipped_uuids"] += len(batch) - len(live)
                fresh_markers = self._read_states(live) if live else {}
                fresh_ids = self._get_ids({"uuid": {"$in": live}}) if live else []
                fresh: dict = {}
                for doc_id, (_lay, u) in zip(fresh_ids, self._parsed_ids(fresh_ids, uuids=set(live))):
                    fresh.setdefault(u, []).append(doc_id)
                delete, clear, gens = [], {}, set()
                for u in live:
                    if u in orphans:
                        delete += fresh.get(u, [])
                        out["orphan_rows"] += len(fresh.get(u, []))
                        if u in fresh_markers:
                            clear[u] = None
                        continue
                    drop, _unmarked = self._abandoned_ids(fresh_markers.get(u), fresh.get(u, []))
                    drop &= planned[u]
                    delete += sorted(drop)
                    out["abandoned_rows"] += len(drop)
                    gens |= {(u, _parse_doc_id(i)[0], _id_generation(i)[0]) for i in drop}
                gone = [u for u in live if u in orphans]
                for u in gone:
                    _INDEX_EPOCH[u] = _INDEX_EPOCH.get(u, 0) + 1
                    for layer in _DOC_LAYERS:
                        _LIVE_ATTEMPTS.pop((u, layer), None)
                vector = self._stored_vector() if (delete or clear) else None
                if vector is not None:
                    epoch = self._native_commit(states=clear, vector=vector, delete_ids=delete)
                    self._after_commit(epoch)
                    out["commits"] += 1
                if gone:
                    self._discard_owed(uuids=gone)       # best-effort: the record no longer exists
                out["orphan_uuids"] += len(gone)
                out["abandoned_generations"] += len(gens)
            out["max_gate_s"] = max(out["max_gate_s"], clock() - g0)
        out["apply_s"] = clock() - t2
        return out

    def rebuild_pending(self) -> bool:
        """True while a schema reset is pending over EXISTING content: membership is then a known
        empty, not an unreadable one. A fresh, never-written store is simply empty (it is stamped on
        its first write). Raises :class:`IndexMembershipUnavailable` if the store cannot be counted."""
        if self._ids_are_layered():
            return False
        try:
            return self._col.count() > 0
        except Exception as exc:
            raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc

    def _inventory_display(self, reps: dict) -> Optional[dict]:
        """{uuid: metadata} for each artifact's representative raw id ``reps`` {uuid: doc_id}, fetched
        by exact id in batches. Strict: a returned id that was not requested, is not raw, belongs to
        another artifact, or repeats raises. ``None`` when a representative is missing (deleted since the
        snapshot) — the caller retries."""
        wanted = {doc_id: uuid for uuid, doc_id in reps.items()}
        out: dict = {}
        for batch in _id_batches(sorted(wanted)):
            requested = set(batch)
            try:
                got = self._col.get(ids=batch, include=["metadatas"])
            except Exception as exc:
                raise IndexMembershipUnavailable(f"the search index could not be read: {exc}") from exc
            for doc_id, meta in zip(got.get("ids") or [], got.get("metadatas") or []):
                if doc_id not in requested:
                    raise IndexMembershipUnavailable("the search index returned an unrequested document")
                layer, uuid = _parse_doc_id(doc_id)
                if layer != LAYER_RAW or uuid != wanted[doc_id] or uuid in out:
                    raise IndexMembershipUnavailable(
                        "the search index returned an invalid representative document id")
                out[uuid] = meta or {}
        return out if out.keys() == reps.keys() else None

    def list_indexed(self) -> list[dict]:
        """Return grouped summary of indexed content — the ``object_raw`` substrate (packet 1006), so
        the count reflects searchable objects, not doubled by an optional summary layer.

        One row PER ARTIFACT (record uuid): keys uuid, file_name, timestamp, count, est_bytes.
        `file_name`/`timestamp` are display fields; `uuid` is the identity. Sorted by file_name, newest
        timestamp first within a file. Empty when a schema rebuild is pending (see `rebuild_pending`).

        STRICT and bounded at any index size (packet 1417): counts and one representative raw id per
        artifact come from ONE ids-only snapshot; display fields from exact-id metadata reads — one row
        per artifact, in batches below Chroma's metadata-row limit. The whole read holds _WRITE_LOCK, so
        no native commit lands inside it; a missing representative raises
        :class:`IndexMembershipUnavailable` — never an empty answer for an unknown one."""
        if not self._ids_are_layered():
            return []
        with _WRITE_LOCK:
            states, all_docs, all_reps, heads = self._raw_snapshot()
            members = {u for u, s in states.items() if s == RAW_COMPLETE}
            counts = {u: heads[u] for u in members}
            docs = {u: all_docs[u] for u in members}
            reps = {u: all_reps[u] for u in members}
            display = self._inventory_display(reps)
            if display is not None:
                return self._inventory_rows(counts, display, docs)
        raise IndexMembershipUnavailable("the search index changed during the inventory — retry")

    def _inventory_rows(self, counts: dict, display: dict, docs: Optional[dict] = None) -> list[dict]:
        """``count`` is items (first-chunk documents); ``est_bytes`` scales with every stored vector."""
        per_doc = self._est_bytes_per_item()
        docs = docs or counts
        rows = [{"uuid": u, "file_name": display[u].get("file_name", ""),
                 "timestamp": display[u].get("timestamp", ""), "count": n,
                 "est_bytes": docs.get(u, n) * per_doc}
                for u, n in counts.items()]
        rows.sort(key=lambda r: (r["file_name"], r["timestamp"]), reverse=False)
        # Newest timestamp first within each file
        from itertools import groupby
        ordered: list[dict] = []
        for _, group in groupby(rows, key=lambda r: r["file_name"]):
            ordered.extend(sorted(group, key=lambda r: r["timestamp"], reverse=True))
        return ordered

    def raw_membership(self, uuids: Iterable[str]) -> set:
        """Which of ``uuids`` have searchable (``object_raw``) content — STRICTLY (packet 1400-05).

        Unlike :meth:`list_indexed`, which answers ``[]`` for both "nothing indexed" and "could not
        tell", this raises :class:`IndexMembershipUnavailable` when membership cannot be established
        (a pending schema rebuild, or a failed read). An empty set is an answer: none are indexed."""
        if not self._ids_are_layered():
            raise IndexMembershipUnavailable("a search-index schema rebuild is pending")
        wanted = sorted({u for u in uuids if u})
        if not wanted:
            return set()
        with _WRITE_LOCK:
            states, *_ = self._raw_snapshot({"uuid": {"$in": wanted}}, uuids=set(wanted))
        return {u for u, s in states.items() if s == RAW_COMPLETE}

    def index_status(self, uuid: str) -> dict:
        """Per-artifact index membership (packet 1036): doc counts by layer for one record ``uuid``,
        counted on demand from its ids alone (packet 1416). Returns {raw, summary, total} — the RAW
        layer is the search substrate, SUMMARY the optional AI-summary layer. All zero when the record
        is not indexed or a schema rebuild is pending. STRICT: an unreadable index or an unparseable id
        raises :class:`IndexMembershipUnavailable` rather than reporting zero."""
        out = {"raw": 0, "summary": 0, "total": 0}
        if not uuid or not self._ids_are_layered():
            return out
        with _WRITE_LOCK:
            visible = self._visible({uuid})
        # `raw` is the COMPLETE searchable count: a pending, partial or unverified slice reports 0
        # (raw_state says why); likewise a summary layer that is not visible.
        out["raw"] = visible[LAYER_RAW][3].get(uuid, 0)
        out["summary"] = visible[LAYER_SUMMARY][3].get(uuid, 0)
        out["total"] = out["raw"] + out["summary"]
        return out

    def search(
        self,
        query: str,
        top_k: int = 5,
        file_name: Optional[str] = None,
        include_summaries: bool = True,
        uuid: Optional[str] = None,
        uuids: Optional[Iterable[str]] = None,
    ) -> list[dict]:
        """Return top_k results for query. Each result has ``uuid`` (the record it came from) and
        ``item_id`` (the object within it) — together the exact address of the hit — plus the readable
        file_name, timestamp, folder_name, item_name, distance, and ``layer`` (``object_raw`` |
        ``object_summary``) so the evidence layer is visible to the caller (packet 1006), and
        ``retrieval`` (``object`` | ``deliverable``) naming how the hit is read back.

        Search works on ``object_raw`` alone — no summaries required. When ``include_summaries`` and a
        summary layer exists, both layers are queried and results are DEDUPED per object — keyed on the
        collision-free ``(uuid, item_id)``, keeping the closer match — so an
        optional summary vector can win when it is the better semantic match without doubling the rows,
        and two distinct same-named artifacts never collapse into one.

        ``uuids`` restricts the query to those records BEFORE ranking (packet 1400-05), so ``top_k`` is
        filled from eligible records rather than trimmed from all of them; an empty set matches nothing.

        Documents are served only from a layer whose state marker names a COMPLETE generation whose stored
        doc/item totals still match it, and is applied as a filter BEFORE ranking, so pending, failed or
        stale generation rows never consume top_k (packet 1478). The marker read, the eligibility read and the query run under _WRITE_LOCK, so they see
        one committed state — wholly before or wholly after any native commit. The query vector is
        embedded BEFORE the lock is taken, so a provider call never holds it."""
        if not self._ids_are_layered():
            return []       # a pending schema rebuild holds only prior-schema vectors: never serve them
        eligible = None if uuids is None else sorted({u for u in uuids if u})
        if eligible is not None and not eligible:
            return []
        # The query vector must come from the model the stored vectors came from (Chroma checks only the
        # dimension). Checked before the provider call, and again under the gate after it, so a model
        # change landing while the query embeds is refused rather than ranked across two spaces.
        self._require_model_match()
        with _WRITE_LOCK:
            if self._physical_count() <= 0:
                return []
        scope = []
        if file_name:
            scope.append({"file_name": {"$eq": file_name}})
        if uuid:
            scope.append({"uuid": {"$eq": uuid}})          # scope to ONE record (packet 1036)
        if eligible is not None:
            scope.append({"uuid": {"$in": eligible}})
        # Embed the query ONCE with our own EF (__call__) and pass query_embeddings — independent of
        # chromadb's query-text→EF dispatch, which varies across 1.x builds.
        qvec = self._embedding_fn([query])
        with _WRITE_LOCK:
            self._require_model_match()      # first: this handle may be stale after another's reset
            count = self._physical_count()
            if count <= 0 or not self._ids_are_layered():
                return []
            wanted = None if eligible is None else set(eligible)
            if uuid:
                wanted = {uuid} if wanted is None else wanted & {uuid}
            if wanted is not None and not wanted:
                return []
            visible = self._visible(wanted)
            layers = _DOC_LAYERS if include_summaries else (LAYER_RAW,)
            layer_clause = self._visible_where(visible, layers)
            if layer_clause is None:
                return []
            clauses = scope + [layer_clause]
            where = clauses[0] if len(clauses) == 1 else {"$and": clauses}
            results = self._query_widening(qvec, where, top_k, include_summaries, count)
        return self._dedupe_results(results, top_k)

    def _query_widening(self, qvec, where, top_k: int, include_summaries: bool, count: int):
        # Over-fetch: one object can contribute several vectors (raw + summary layers, and several
        # chunks of a long text — packet 1478-05), so the nearest documents may name fewer than top_k
        # objects. Widen the fetch until top_k distinct objects are found or the candidates run out.
        n = min((top_k * 2 if include_summaries else top_k) * 2, count)
        while True:
            results = self._col.query(query_embeddings=qvec, n_results=n, where=where)
            got = len(results["metadatas"][0])
            distinct = {_result_key(m) for m in results["metadatas"][0]}
            if len(distinct) >= top_k or got < n or n >= count:
                return results
            n = min(n * 4, count)

    @staticmethod
    def _dedupe_results(results, top_k: int) -> list:
        best: dict[tuple, dict] = {}
        order: list[tuple] = []
        for i, meta in enumerate(results["metadatas"][0]):
            # Dedupe per OBJECT by (record uuid, canonical item_id): the raw + summary layers and every
            # chunk of one object share it, so they collapse, while two same-named objects — in one
            # artifact or in two — never do. Both are surfaced so a caller can address the exact object.
            key = _result_key(meta)
            dist = results["distances"][0][i] if results.get("distances") else None
            row = {
                "uuid":        meta.get("uuid", ""),
                "item_id":     meta.get("item_id", ""),
                "file_name":   meta.get("file_name", ""),
                "timestamp":   meta.get("timestamp", ""),
                "folder_name": meta.get("folder_name", ""),
                "item_name":   meta.get("item_name", ""),
                "layer":       meta.get("layer") or LAYER_RAW,
                "distance":    dist,
                "document":    results["documents"][0][i] if results.get("documents") else "",
                "chunk":       int(meta.get("chunk") or 0),
                "chunks":      int(meta.get("chunks") or 1),
                "retrieval":   (RETRIEVAL_DELIVERABLE
                                if meta.get("item_id") == DELIVERABLE_ITEM_ID
                                else meta.get("retrieval") or RETRIEVAL_OBJECT),
            }
            prev = best.get(key)
            if prev is None:
                best[key] = row
                order.append(key)
            elif dist is not None and (prev.get("distance") is None or dist < prev["distance"]):
                best[key] = row
        return [best[k] for k in order][:top_k]


class _Attempt:
    """One build's generation and its writer bookkeeping (owned by the build; the writer appends acks)."""

    def __init__(self, layer: str, uuid: str, file_name: str, gen: str, ticket: IndexTicket):
        self.layer, self.uuid, self.file_name, self.gen, self.ticket = layer, uuid, file_name, gen, ticket
        self.cleanup: list = []
        self.written: list = []
        self.unmarked = False
        self.dim: Optional[int] = None
        self.dim_checked = False
        self.sample: Optional[list] = None


class WriterStats:
    """Elapsed time of the writer thread, kept apart from the main thread's exclusive stages. Owned by
    the writer while it runs; read by the build only after the join."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.busy: list = []             # (start, end) per command — per batch, never per chunk
        self.lock_wait = 0.0
        self.cleanup = 0.0
        self.batch_writes = 0.0
        self.cleanup_batches = 0
        self.data_batches = 0
        self.peak_retained_batches = 0


class _Writer:
    """THE bounded writer of one build: one thread, a queue of one. Its first command deletes the exact
    old ids; then each queued batch is written. It runs in an EMPTY context (no telemetry collector), so
    it never touches the build's collector; its own stats are merged after the join."""

    def __init__(self, index: "CORPUSfmVectorIndex", att: _Attempt, clock: Callable[[], float]):
        self._index, self._att = index, att
        self._q: queue.Queue = queue.Queue(maxsize=_WRITER_QUEUE_MAX)
        self._stop = threading.Event()
        self._done = threading.Event()
        self._lk = threading.Lock()
        self._outstanding = 0
        self.error: Optional[BaseException] = None
        self.stats = WriterStats(clock)
        self._thread = threading.Thread(target=contextvars.Context().run, args=(self._run,),
                                        name="corpusfm-index-writer", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _raise(self) -> None:
        if self.error is not None:
            raise self.error
        if self._done.is_set():
            raise IndexBuildSuperseded("the index writer stopped; nothing was published")

    def put(self, item) -> None:
        self._raise()
        with self._lk:
            self._outstanding += 1
            self.stats.peak_retained_batches = max(self.stats.peak_retained_batches, self._outstanding)
        while True:
            try:
                self._q.put(item, timeout=0.05)
                return
            except queue.Full:
                self._raise()

    def finish(self) -> None:
        """Hand over the end marker, wait for every queued write, and surface a writer failure."""
        self._raise()
        while True:
            try:
                self._q.put(None, timeout=0.05)
                break
            except queue.Full:
                self._raise()
        self._thread.join()
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        """Stop and join (idempotent). Never called holding _WRITE_LOCK, so a writer waiting on it ends."""
        if not self._thread.is_alive():
            return
        self._stop.set()
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join()

    def _command(self, kind: str, fn, *args) -> None:
        st = self.stats
        t0 = st.clock()
        with _WRITE_LOCK:
            t1 = st.clock()
            fn(self._att, *args)
        t2 = st.clock()
        st.busy.append((t0, t2))
        st.lock_wait += t1 - t0
        if kind == "cleanup":
            st.cleanup += t2 - t1
            st.cleanup_batches += 1
        else:
            st.batch_writes += t2 - t1
            st.data_batches += 1

    def _run(self) -> None:
        try:
            for batch in _id_batches(self._att.cleanup, _CLEANUP_BATCH):
                if self._stop.is_set():
                    return
                self._command("cleanup", self._index._writer_cleanup, batch)
            while True:
                item = self._q.get()
                if item is None or self._stop.is_set():
                    return
                self._command("batch", self._index._writer_batch, *item)
                with self._lk:
                    self._outstanding -= 1
        except BaseException as exc:          # surfaced to the producer at its next hand-off or finish
            self.error = exc
        finally:
            self._done.set()


def has_embedding_configured(app_config: "AppConfig") -> bool:
    """Return True if the embedding endpoint is configured (does not test connectivity)."""
    base_url = getattr(app_config, "ai_embedding_base_url", "") or \
               getattr(app_config, "ai_summary_base_url", "") or ""
    if base_url:
        return True
    return bool(
        os.environ.get("AI_SUMMARY_API_KEY", "") or
        os.environ.get("OPENAI_API_KEY", "")
    )


class _NoEmbedding:
    """Stands in for the embedder when none is configured, so the stored index can still be read and
    pruned (membership and deletion never embed). Any attempt to embed refuses."""

    def name(self) -> str:
        return "corpusfm-openai-compat"   # the identity the stored collection was opened with

    def is_legacy(self) -> bool:
        return True

    def __call__(self, input):
        raise RuntimeError("No embedding provider is configured.")

    embed_documents = __call__

    def embed_query(self, query):
        raise RuntimeError("No embedding provider is configured.")


def get_stored_index(app_config: "AppConfig") -> Optional[CORPUSfmVectorIndex]:
    """The index for membership reads and deletions: the live one when embedding is configured, else the
    stored one opened without an embedder (packet 1460 — an artifact whose index cannot be refreshed
    must not keep stale vectors that would read as current once a provider returns). None ONLY when there
    is no stored index at all; a store that exists but will not open RAISES (packet 1461), so a broken
    store is never mistaken for an absent one."""
    live = get_vector_index(app_config)
    if live is not None:
        return live
    index_dir = resolve_index_dir(app_config)
    if not (index_dir / "chroma.sqlite3").exists():
        return None
    # Opened per call and never cached: a cached handle would outlive a live instance's reset() of the
    # collection (see _INDEX_CACHE). Only reached with no live instance, and only for reads/deletes.
    return CORPUSfmVectorIndex(index_dir=index_dir, embedding_fn=_NoEmbedding())


def embedding_ready(app_config: "AppConfig") -> bool:
    """True only when an embedding endpoint is configured AND tested working.

    This is the gate for user-facing index features — mere presence of a key is
    not enough, because a chat-only endpoint (e.g. a gpt gateway with no
    /embeddings) passes has_embedding_configured() but fails at index time.
    """
    return has_embedding_configured(app_config) and bool(
        getattr(app_config, "ai_embedding_verified", False)
    )


def test_embedding_endpoint(
    base_url: str, model: str = "", api_key: str = "", timeout: int = 20,
    provider: str = "openai_compat", api_version: str = "", *, use_env_key: bool = True
) -> dict:
    """Do a tiny live /embeddings round-trip. Returns {ok, dims?, model?, error?}.

    Resolves the API key from env (AI_SUMMARY_API_KEY → OPENAI_API_KEY) when not
    passed, and falls back to the OpenAI endpoint when no base_url is given but a
    key exists — same precedence as get_vector_index(). For provider=azure_openai,
    `model` is the embedding DEPLOYMENT name and api_version routes the request.
    ``use_env_key=False`` means NO credential is permitted beyond ``api_key`` (packet 1400-02).
    """
    import json as _json
    import requests

    from corpusfm.server.ai._endpoints import auth_headers, endpoint_url, is_azure
    base_url = (base_url or "").rstrip("/")
    model = model or ("" if is_azure(provider) else "text-embedding-3-small")
    if use_env_key:
        api_key = api_key or os.environ.get("AI_SUMMARY_API_KEY", "") or \
            os.environ.get("OPENAI_API_KEY", "")
    if not base_url:
        if is_azure(provider):
            return {"ok": False, "error": "Azure OpenAI needs a resource URL "
                    "(https://<resource>.openai.azure.com)."}
        if not api_key:
            return {"ok": False, "error": "No embedding endpoint or API key configured."}
        base_url = "https://api.openai.com/v1"
    if is_azure(provider) and not model:
        return {"ok": False, "error": "Azure OpenAI needs an embedding deployment name."}

    headers = auth_headers(provider, api_key)
    embed_url = endpoint_url(provider, base_url, "embeddings",
                             deployment=model, api_version=api_version)
    try:
        resp = requests.post(
            embed_url,
            headers=headers,
            data=_json.dumps({"model": model, "input": ["corpusfm embedding test"]}),
            timeout=timeout,
        )
    except Exception as exc:
        return {"ok": False, "error": f"Could not reach {base_url}: {exc}"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:300]}"}
    try:
        dims = len(resp.json()["data"][0]["embedding"])
    except Exception as exc:
        return {"ok": False, "error": f"Endpoint reachable but response was not embeddings: {exc}"}
    return {"ok": True, "dims": dims, "model": model, "endpoint": base_url}


def list_endpoint_models(base_url: str, api_key: str = "", timeout: int = 15,
                         provider: str = "openai_compat", *, use_env_key: bool = True) -> dict:
    """GET {base_url}/models — what the endpoint actually serves. {ok, models?, error?}.

    Azure OpenAI does not enumerate deployments on the data plane like /models, so for
    provider=azure_openai this returns a not-supported result — the user types the
    deployment name (they know it).

    The model a user has is happenstance (whatever they pulled/loaded); the URL is
    stable. So presets set only the URL and this discovers the models from the
    reachable endpoint. Both Ollama and LM Studio serve OpenAI-compatible
    /v1/models, but the list mixes chat + embedding models with no reliable
    capability flag — it's a pick-list, and test_embedding_endpoint remains the
    proof that the chosen one actually embeds. Key/base_url precedence mirrors
    test_embedding_endpoint().
    """
    import requests

    from corpusfm.server.ai._endpoints import is_azure
    if is_azure(provider):
        return {"ok": False, "error": "Azure OpenAI does not list deployments here — "
                "enter the deployment name from the Azure portal."}
    base_url = (base_url or "").rstrip("/")
    if use_env_key:
        api_key = api_key or os.environ.get("AI_SUMMARY_API_KEY", "") or \
            os.environ.get("OPENAI_API_KEY", "")
    if not base_url:
        if not api_key:
            return {"ok": False, "error": "No embedding endpoint or API key configured."}
        base_url = "https://api.openai.com/v1"

    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        resp = requests.get(f"{base_url}/models", headers=headers, timeout=timeout)
    except Exception as exc:
        return {"ok": False, "error": f"Could not reach {base_url}: {exc}"}
    if resp.status_code != 200:
        return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:300]}"}
    try:
        # An empty Ollama returns {"data": null} (not []), so coerce — a reachable
        # endpoint with no models is ok with models=[], not a parse error.
        data = resp.json().get("data") or []
        models = sorted({str(m.get("id", "")) for m in data if m.get("id")})
    except Exception as exc:
        return {"ok": False, "error": f"Endpoint reachable but response was not a model list: {exc}"}
    return {"ok": True, "models": models, "endpoint": base_url}


class IndexUnavailable(RuntimeError):
    """Why no live index could be had (packet 1461-1462): ``category`` is ``no_provider`` (nothing
    configured), ``provider_incomplete`` (configured but missing a required part) or ``open_failed`` (the
    store would not open). The message is safe to show; the cause, if any, is chained for the log."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def get_vector_index(app_config: "AppConfig") -> Optional[CORPUSfmVectorIndex]:
    """Return a ready-to-use index, or None if embedding is not configured (or the store won't open,
    which :func:`open_vector_index` reports by category)."""
    try:
        return open_vector_index(app_config)
    except IndexUnavailable:
        return None


def open_vector_index(app_config: "AppConfig") -> CORPUSfmVectorIndex:
    """The live index, or :class:`IndexUnavailable` saying which of the three reasons applies."""
    from corpusfm.server.ai._endpoints import is_azure
    # packet 1151: the embedding endpoint is a first-class, decoupled provider — it no longer infers
    # its provider/key from the chat side. It keeps the base-url fallback to the chat URL only for a
    # legacy openai_compat install (an Azure embed endpoint always carries its own resource URL).
    provider = getattr(app_config, "ai_embedding_provider", "") or ""
    base_url = getattr(app_config, "ai_embedding_base_url", "") or \
               (getattr(app_config, "ai_summary_base_url", "") if not provider else "") or ""
    api_version = getattr(app_config, "ai_embedding_api_version", "") or ""
    model = getattr(app_config, "ai_embedding_model", "") or \
        ("" if is_azure(provider) else "text-embedding-3-small")
    # UI-settable EMBED key first (packet 1007 container; packet 1151 decoupled chat/embed keys),
    # env var fallback.
    try:
        from corpusfm.server import ai_env
        ui_key = ai_env.read_ai_key("embed")
    except Exception:
        ui_key = ""
    api_key = ui_key or os.environ.get("AI_SUMMARY_API_KEY", "")

    if is_azure(provider) and (not base_url or not model):
        logger.debug("vector_index: azure embedding endpoint incomplete (need resource URL + deployment)")
        raise IndexUnavailable("provider_incomplete", "The embedding provider is configured incompletely "
                                                      "(an Azure endpoint needs its resource URL and deployment).")
    if not base_url:
        # Try OpenAI default if we have a key
        api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        if not api_key:
            logger.debug("vector_index: no embedding endpoint configured")
            raise IndexUnavailable("no_provider", "No embedding provider is configured.")
        base_url = "https://api.openai.com/v1"

    index_dir = resolve_index_dir(app_config)

    # packet 1161: an explicit Settings batch size (1..2048) overrides the endpoint-aware Auto (packet
    # 1159). 0 / unset = Auto. Chunking only — never changes a vector — so it does not affect verification.
    try:
        configured_batch = int(getattr(app_config, "ai_embedding_batch_size", 0) or 0)
    except (TypeError, ValueError):
        configured_batch = 0
    batch_size = min(2048, max(1, configured_batch)) if configured_batch > 0 else _batch_size_for(base_url)

    # One live instance (one PersistentClient + one cached collection) per resolved config — see
    # _INDEX_CACHE. Keyed on everything that defines the store + how we talk to it; a config change
    # (key rotation, model/endpoint swap, relocated dir) yields a new instance.
    cache_key = (str(index_dir), base_url, model, api_key, provider, api_version, batch_size)
    # The configuration resolved now is the one queries embed with; a build captured under an earlier one
    # is superseded at its commit (packet 1478). The registration is one dict store under the publication
    # gate, so it cannot change in the middle of a checked native commit. It is taken BEFORE and never
    # inside _INDEX_CACHE_LOCK (no nesting either way), and nothing else runs under it. A provider alias
    # may still change the weights behind the same name — that is not detectable and is not claimed.
    with _WRITE_LOCK:
        _CURRENT_IDENTITY[str(index_dir)] = cache_key
    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(cache_key)
        if cached is not None:
            return cached

        index_dir.mkdir(parents=True, exist_ok=True)
        embedding_fn = _OpenAICompatEmbeddingFunction(
            model=model, api_key=api_key, base_url=base_url,
            provider=provider or "openai_compat", api_version=api_version
        )
        try:
            idx = CORPUSfmVectorIndex(index_dir=index_dir, embedding_fn=embedding_fn, model=model,
                                      batch_size=batch_size)
        except Exception as exc:
            logger.error("Failed to initialize vector index", exc_info=True)
            raise IndexUnavailable("open_failed", "The search index could not be opened.") from exc
        idx._identity = cache_key
        _INDEX_CACHE[cache_key] = idx
        return idx
