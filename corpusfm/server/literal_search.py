"""Corpus-wide literal search over STORED content (packet 1478 — accepted reduced framing).

A sequential, read-only, query-time scan. The caller selects records from the authoritative catalog;
this module reads each selected record through the existing backend readers, inspects its complete
objects, keeps only bounded result information, and releases the decoded record before reading the
next. Nothing is indexed, cached or written, and no embedding/provider path is consulted.

What is searched, stated exactly:

* a schema record (SaveAsXML / AddonXML / MergedXML): every item of the stored Artifact — every
  parsed section, folders included — on its ``name`` and its ``rendered_text``, separately. The
  semantic index's section whitelist is NOT applied. Content the renderer never put into
  ``rendered_text`` is not searched; this is not a raw-XML search.
* an fmClip: parsed to items (same as the clip indexer); a clip that does not parse, or parses to no
  items, is searched as its stored text and labelled ``stored_text_fallback``.
* fmScript / fmCalc: the stored text (``stored_text``). PatchXML: the stored XML (``stored_xml``).
  A whole stored deliverable is searched on its record title (``meta.name``) and its stored content.

Matching is a contiguous literal: the query is ``re.escape``d, so punctuation has no syntax, and the
default ignores case through Python's ``re.IGNORECASE`` (simple case mapping — not full Unicode
casefolding, no normalization). Line breaks and indentation match only exactly. Offsets are code-point
offsets into the ORIGINAL text; occurrences are non-overlapping and counted by iteration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from corpusfm.artifact.capabilities import SCHEMA_TYPES

#: Highest page size a caller may request; the default is the MCP tool's.
MAX_LIMIT = 50
DEFAULT_LIMIT = 20
#: At most this many excerpts per object result.
MAX_EXCERPTS = 3
#: Characters of context kept either side of a match in an excerpt.
EXCERPT_CONTEXT = 80
#: A matched span longer than this is shown as head + marker + tail (offsets stay exact).
EXCERPT_MATCH_MAX = 200
#: Failures named individually in a response; the count is always complete.
MAX_LISTED_FAILURES = 20

#: The query is matched in full; only its ECHO in a response is bounded to this many characters.
QUERY_ECHO_MAX = 200

COVERAGE_NOTE = (
    "Searched stored item names and rendered text (every parsed section, including those semantic "
    "search omits), parsed fmClip items, and stored deliverable text/XML. Content the renderer does "
    "not put into rendered text (some XML attributes and settings) is not searched; this is not a "
    "raw-XML search.")
OBSERVATION_NOTE = (
    "Each selected record was read once during this call, one at a time. This is not a transactional "
    "snapshot: a concurrent re-ingestion or deletion can affect what was read, and every offset page "
    "is a fresh scan.")


class QueryError(ValueError):
    """The query itself is unusable (empty / whitespace-only)."""


def query_echo(query: str) -> dict:
    """A bounded echo of the query for a response. Matching always uses the full query."""
    shown = query if len(query) <= QUERY_ECHO_MAX else query[:QUERY_ECHO_MAX] + "…"
    return {"preview": shown, "length": len(query), "truncated": len(query) > QUERY_ECHO_MAX}


def compile_query(query: str, case_sensitive: bool = False) -> "re.Pattern":
    if not isinstance(query, str) or not query.strip():
        raise QueryError("query must contain at least one non-whitespace character.")
    return re.compile(re.escape(query), 0 if case_sensitive else re.IGNORECASE)


def _excerpt(text: str, start: int, end: int) -> dict:
    lo = max(0, start - EXCERPT_CONTEXT)
    hi = min(len(text), end + EXCERPT_CONTEXT)
    span = text[start:end]
    shortened = len(span) > EXCERPT_MATCH_MAX
    if shortened:
        half = EXCERPT_MATCH_MAX // 2
        span = (span[:half] + f"…[{end - start - 2 * half} matched chars omitted]…" + span[-half:])
    line = text.count("\n", 0, start) + 1
    column = start - (text.rfind("\n", 0, start) + 1)
    return {
        "start": start, "end": end, "line": line, "column": column,
        "text": text[lo:start] + span + text[end:hi],
        "before_truncated": lo > 0, "after_truncated": hi < len(text),
        "match_shortened": shortened,
    }


def match_field(pattern: "re.Pattern", text: str, excerpt_room: int) -> tuple:
    """(occurrences, excerpts) for one field. Every occurrence is counted by iterating; only the
    first ``excerpt_room`` become excerpts, so a giant repeated literal never materializes."""
    if not text:
        return 0, []
    count = 0
    excerpts: list = []
    for m in pattern.finditer(text):
        count += 1
        if len(excerpts) < excerpt_room:
            excerpts.append(_excerpt(text, m.start(), m.end()))
    return count, excerpts


@dataclass
class _Unit:
    """One searchable object: an artifact item, or a whole stored deliverable (item_id None)."""
    item_id: Optional[str]
    section: str
    name: str
    body: str
    is_folder: bool = False


def match_unit(pattern, unit: _Unit) -> Optional[dict]:
    """One result for one object when its name and/or body matches — never two, and the two fields are
    matched separately so no cross-field match is invented."""
    name_n, name_ex = match_field(pattern, unit.name, MAX_EXCERPTS)
    body_n, body_ex = match_field(pattern, unit.body, MAX_EXCERPTS - len(name_ex))
    if not (name_n or body_n):
        return None
    for e in name_ex:
        e["field"] = "name"
    for e in body_ex:
        e["field"] = "text"
    return {
        "item_id": unit.item_id, "section": unit.section or None, "name": unit.name,
        "is_folder": unit.is_folder,
        "matched_fields": [f for f, n in (("name", name_n), ("text", body_n)) if n],
        "name_occurrences": name_n, "text_occurrences": body_n,
        "excerpts": name_ex + body_ex,
    }


@dataclass
class ScanOutcome:
    selected: int = 0
    scanned: int = 0
    failed: list = field(default_factory=list)       # [{uuid, name, type, error}]
    matched_objects: int = 0
    results: list = field(default_factory=list)      # the requested page only

    @property
    def complete(self) -> bool:
        return self.scanned == self.selected and not self.failed


class _ReadFailure(Exception):
    def __init__(self, error: str):
        super().__init__(error)
        self.error = error


def _strict_text(data: Optional[bytes]) -> str:
    if not data:
        raise _ReadFailure("no_stored_content")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise _ReadFailure("undecodable_text")


def _artifact_units(artifact) -> list:
    items = artifact.items or {}
    return [_Unit(item_id=iid, section=it.section or "", name=it.name or "",
                  body=it.rendered_text or "", is_folder=bool(it.is_folder))
            for iid, it in sorted(items.items())]


def _read_units(backend, meta) -> tuple:
    """(units, content_source) for one record, through the existing backend readers. Raises
    ``_ReadFailure`` with a bounded error class — never an exception message, which can carry a raw
    response or a credential-bearing URL."""
    atype = getattr(meta, "artifact_type", "") or ""
    uuid = meta.uuid
    if atype in SCHEMA_TYPES:
        try:
            artifact = backend.load_artifact(uuid)
        except FileNotFoundError:
            raise _ReadFailure("not_found")
        except Exception as exc:
            raise _ReadFailure(f"read_error:{type(exc).__name__}")
        return _artifact_units(artifact), "rendered_text"
    if atype in ("fmClip", "fmScript", "fmCalc", "PatchXML"):
        try:
            data = backend.load_deliverable_xml(uuid)
        except Exception as exc:
            raise _ReadFailure(f"read_error:{type(exc).__name__}")
        if not data:
            raise _ReadFailure("no_stored_content")
        if atype == "fmClip":
            from corpusfm.ingestion.clip import ingest_clip
            try:
                units = _artifact_units(ingest_clip(data, getattr(meta, "name", "") or "clip"))
            except Exception:
                units = []
            if units:
                return units, "parsed_clip"
        whole = [_Unit(item_id=None, section="", name=getattr(meta, "name", "") or "",
                       body=_strict_text(data))]
        if atype == "fmClip":
            return whole, "stored_text_fallback"
        return whole, ("stored_xml" if atype == "PatchXML" else "stored_text")
    raise _ReadFailure("unsupported_type")


def scan(backend, metas: Iterable, pattern, *, limit: int = DEFAULT_LIMIT, offset: int = 0,
         record_info: Callable = None) -> ScanOutcome:
    """Scan ``metas`` sequentially in record-UUID order, objects in item_id order. Counts every
    matching object across successfully read records; retains only results in
    ``[offset, offset + limit)``. One decoded record is alive at a time."""
    ordered = sorted(metas, key=lambda m: m.uuid or "")
    out = ScanOutcome(selected=len(ordered))
    end = offset + limit
    for meta in ordered:
        try:
            units, source = _read_units(backend, meta)
        except _ReadFailure as f:
            out.failed.append({"uuid": meta.uuid, "name": getattr(meta, "name", "") or None,
                               "type": getattr(meta, "artifact_type", "") or None, "error": f.error})
            continue
        out.scanned += 1
        header = None
        for unit in units:
            hit = match_unit(pattern, unit)
            if hit is None:
                continue
            if offset <= out.matched_objects < end:
                if header is None:
                    header = record_info(meta) if record_info else {"uuid": meta.uuid}
                out.results.append({**header, "content_source": source, **hit})
            out.matched_objects += 1
        units = unit = None
    return out
