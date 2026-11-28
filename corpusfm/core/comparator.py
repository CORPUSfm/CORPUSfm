"""Comparison logic for parsed FM XML results.

Public API:
    compare_dicts(a, b, section_label)               -> SectionResult
    compare_fields(fields_a, fields_b)               -> {table: SectionResult}
    compare_steps(steps_a, steps_b)                  -> SectionResult
    compare_calcs(calcs_a, calcs_b)                  -> SectionResult
    compare_options(opts_a, opts_b)                  -> SectionResult
    compare_all(result_a, result_b)                  -> CompareResult
    inline_diff(text_a, text_b, label_a, label_b)    -> str
"""

from __future__ import annotations

import difflib
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from corpusfm.core.parser import ParseResult


@dataclass
class SectionResult:
    label: str
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    changed: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.added) + len(self.removed) + len(self.changed)

    @property
    def has_diff(self) -> bool:
        return self.total > 0


@dataclass
class CompareResult:
    label_a: str
    label_b: str
    sections: dict          # {section_key: SectionResult}
    fields: dict            # {table_name: SectionResult}
    steps: SectionResult
    calcs: SectionResult
    options: SectionResult  # value list content (OptionsForValueLists)
    # Apart from `sections`: patch building and verification walk those, and a note can't be patched.
    graph_notes: SectionResult = field(default_factory=lambda: SectionResult(label="Relationship Graph Notes"))
    graph_notes_incomplete: "str | None" = None   # why they could not be compared; not a "no differences"
    # {section: why it was not compared} — e.g. File Settings when one side predates their capture.
    section_coverage: dict = field(default_factory=dict)

    @property
    def total_real(self) -> int:
        total = sum(s.total for s in self.sections.values())
        total += sum(s.total for s in self.fields.values())
        total += self.steps.total
        total += self.calcs.total
        total += self.options.total
        total += self.graph_notes.total
        return total


def inline_diff(text_a: str, text_b: str, label_a: str = "A", label_b: str = "B") -> str:
    """Return a unified diff string between two fingerprint strings."""
    lines_a = text_a.splitlines(keepends=True)
    lines_b = text_b.splitlines(keepends=True)
    diff = difflib.unified_diff(
        lines_a, lines_b,
        fromfile=label_a, tofile=label_b,
        lineterm="",
    )
    return "".join(diff)


def compare_dicts(a: dict, b: dict, section_label: str) -> SectionResult:
    """Compare two flat {name: fingerprint_or_name} dicts.

    Returns a SectionResult with sorted added / removed / changed lists.
    """
    added   = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    return SectionResult(label=section_label, added=added, removed=removed, changed=changed)


def compare_fields(fields_a: dict, fields_b: dict) -> dict:
    """Compare fields grouped by table.

    Returns {table_name: SectionResult} for tables that have any difference.
    Tables with no differences are omitted.
    """
    results: dict[str, SectionResult] = {}
    all_tables = sorted(set(fields_a) | set(fields_b))
    for table in all_tables:
        fa = fields_a.get(table, {})
        fb = fields_b.get(table, {})
        sr = compare_dicts(fa, fb, f"Fields/{table}")
        if sr.has_diff:
            results[table] = sr
    return results


def compare_steps(steps_a: dict, steps_b: dict) -> SectionResult:
    """Compare script step bodies keyed by script name."""
    return compare_dicts(steps_a, steps_b, "Script Steps (body)")


def compare_calcs(calcs_a: dict, calcs_b: dict) -> SectionResult:
    """Compare custom function formula bodies keyed by function name."""
    return compare_dicts(calcs_a, calcs_b, "Custom Function Bodies")


def compare_options(opts_a: dict, opts_b: dict) -> SectionResult:
    """Compare value list option bodies (OptionsForValueLists) keyed by VL name."""
    return compare_dicts(opts_a, opts_b, "Value List Options")


def serialize_compare_result(cr: "CompareResult") -> dict:
    """Serialize a CompareResult to a plain JSON-safe dict."""
    def _sr(s: SectionResult) -> dict:
        return {"label": s.label, "added": s.added, "removed": s.removed, "changed": s.changed}
    return {
        "label_a": cr.label_a,
        "label_b": cr.label_b,
        "sections": {k: _sr(v) for k, v in cr.sections.items()},
        "fields":   {k: _sr(v) for k, v in cr.fields.items()},
        "steps":    _sr(cr.steps),
        "calcs":    _sr(cr.calcs),
        "options":  _sr(cr.options),
        "graph_notes": _sr(cr.graph_notes),
        "graph_notes_incomplete": cr.graph_notes_incomplete,
        "section_coverage": dict(cr.section_coverage),
    }


def deserialize_compare_result(data: dict) -> "CompareResult":
    """Reconstruct a CompareResult from a dict produced by serialize_compare_result."""
    def _sr(d: dict) -> SectionResult:
        return SectionResult(
            label=d["label"], added=d["added"], removed=d["removed"], changed=d["changed"]
        )
    return CompareResult(
        label_a=data["label_a"],
        label_b=data["label_b"],
        sections={k: _sr(v) for k, v in data["sections"].items()},
        fields={k:   _sr(v) for k, v in data["fields"].items()},
        steps=_sr(data["steps"]),
        calcs=_sr(data["calcs"]),
        options=_sr(data["options"]),
        graph_notes=_sr(data["graph_notes"]) if "graph_notes" in data else SectionResult(label="Relationship Graph Notes"),
        graph_notes_incomplete=data.get("graph_notes_incomplete"),
        section_coverage=dict(data.get("section_coverage") or {}),
    )


_SCHEMA_TYPES = frozenset({"SaveAsXML", "AddonXML", "MergedXML"})


def _note_section(graph_a, graph_b) -> "tuple[SectionResult, str | None]":
    from corpusfm.core.graph_notes import compare_notes
    notes = compare_notes(graph_a, graph_b)
    return SectionResult(label="Relationship Graph Notes", added=[n.label for n in notes.added],
                         removed=[n.label for n in notes.removed],
                         changed=[n.label for n in notes.changed]), notes.incomplete


def compare_artifacts(art_a: "object", art_b: "object") -> CompareResult:
    """Compare two Artifact objects and return a CompareResult.

    Uses rendered_text as the change fingerprint — no XML re-parse required.
    FieldsForTables is excluded from sections (handled via cr.fields, same as compare_all).
    """
    _FIELDS_SECTION = "FieldsForTables"

    from corpusfm.core.compare_body import compare_body, context_for
    from corpusfm.core import file_settings as _fs
    ctx = {id(art_a): context_for(art_a), id(art_b): context_for(art_b)}

    def _section_names(art, section: str) -> dict:
        # Source-derived on both sides where the projection depends on the renderer (packet 1478).
        return {
            item.name: compare_body(item, ctx[id(art)])
            for item in art.items.values()
            if item.section == section
        }

    def _fields_by_table(art) -> dict:
        tables: dict = {}
        for item in art.items.values():
            if item.section != _FIELDS_SECTION or item.is_folder:
                continue
            name = item.name
            if "::" in name:
                table, field = name.split("::", 1)
            elif item.folder_path:
                table, field = item.folder_path[0], name
            else:
                continue
            tables.setdefault(table, {})[field] = item.rendered_text or ""
        return tables

    all_sections = sorted(
        {item.section for item in art_a.items.values()}
        | {item.section for item in art_b.items.values()}
    )
    sections: dict = {}
    coverage: dict = {}
    fs_note = _fs.coverage_note(art_a, art_b)
    if fs_note:
        coverage[_fs.SECTION] = fs_note
    for key in all_sections:
        if key == _FIELDS_SECTION:
            continue  # handled via cr.fields
        if key in coverage:
            continue  # one side never captured it: unknown, not added/removed
        if key == _ASSET_SECTION:
            sections[key] = _asset_section_result(art_a, art_b)
            continue
        a = _section_names(art_a, key)
        b = _section_names(art_b, key)
        sections[key] = compare_dicts(a, b, key)

    fields = compare_fields(_fields_by_table(art_a), _fields_by_table(art_b))
    # A clip or other deliverable has no relationship graph, so its None isn't a coverage gap.
    if all(getattr(art.type, "value", art.type) in _SCHEMA_TYPES for art in (art_a, art_b)):
        notes, incomplete = _note_section(art_a.graph_notes, art_b.graph_notes)
    else:
        notes, incomplete = SectionResult(label="Relationship Graph Notes"), None

    return CompareResult(
        label_a=art_a.identity.file_name or "",
        label_b=art_b.identity.file_name or "",
        sections=sections,
        fields=fields,
        steps=SectionResult(label="Script Steps (body)"),
        calcs=SectionResult(label="Custom Function Bodies"),
        options=SectionResult(label="Value List Options"),
        graph_notes=notes,
        graph_notes_incomplete=incomplete,
        section_coverage=coverage,
    )


def _asset_section_result(art_a, art_b) -> SectionResult:
    """Asset Catalog in the legacy name-list contract (MCP compare, patch build/verify), on the SAME
    rule as the human Diff: assets pair only by their nested LibraryReference id — never by key,
    never by item id. Labels are id-addressed (`Asset ID 7`). An asset that cannot pair (its id is
    shared on a side, or it has none) is still listed once, on its own side, under a label that says
    it is not aligned — it is not claimed added or removed as an object."""
    from corpusfm.core.assets import compare_text
    buckets: dict = {}
    unaligned_a: list = []
    unaligned_b: list = []
    for side, art in ((0, art_a), (1, art_b)):
        for item in art.items.values():
            if item.section != _ASSET_SECTION:
                continue
            aid, _why = _asset_id(item)
            if not aid:
                (unaligned_a, unaligned_b)[side].append(
                    f"Asset without ID [{item.item_id}] — not aligned")
                continue
            buckets.setdefault(aid, ([], []))[side].append(item)
    added, removed, changed = list(unaligned_b), list(unaligned_a), []
    for aid, (la, lb) in buckets.items():
        if len(la) == 1 and len(lb) == 1:
            if compare_text(la[0]) != compare_text(lb[0]):
                changed.append(f"Asset ID {aid}")
        elif len(la) <= 1 and len(lb) <= 1:
            (removed if la else added).append(f"Asset ID {aid}")
        else:
            removed.extend(f"Asset ID {aid} [{i.item_id}] — not aligned, ID shared" for i in la)
            added.extend(f"Asset ID {aid} [{i.item_id}] — not aligned, ID shared" for i in lb)
    return SectionResult(label=_ASSET_SECTION, added=sorted(added), removed=sorted(removed),
                         changed=sorted(changed))


def compare_all(result_a: ParseResult, result_b: ParseResult) -> CompareResult:
    """Run all comparisons and return a structured CompareResult."""
    all_sections = sorted(
        set(result_a.sections) | set(result_b.sections)
    )
    sections: dict[str, SectionResult] = {}
    for key in all_sections:
        a = result_a.sections.get(key, {})
        b = result_b.sections.get(key, {})
        sections[key] = compare_dicts(a, b, key)

    fields   = compare_fields(result_a.fields, result_b.fields)
    steps    = compare_steps(result_a.steps, result_b.steps)
    calcs    = compare_calcs(result_a.calcs, result_b.calcs)
    options  = compare_options(result_a.options, result_b.options)

    notes, incomplete = _note_section(result_a.graph_notes_xml, result_b.graph_notes_xml)
    return CompareResult(
        label_a=result_a.label,
        label_b=result_b.label,
        sections=sections,
        fields=fields,
        steps=steps,
        calcs=calcs,
        options=options,
        graph_notes=notes,
        graph_notes_incomplete=incomplete,
    )


# ── Report alignment (packet 1425) ────────────────────────────────────────────
#
# The human HTML Diff pairs objects through ONE authority per mode, and every source item survives
# into exactly one entry. `compare_artifacts` above is deliberately left name-keyed: patch build /
# verification and the MCP compare tools depend on its legacy name-list contract.

ALIGN_ID = "id"
ALIGN_NAME = "name"
ALIGNMENTS = (ALIGN_ID, ALIGN_NAME)

PAIRED = "paired"
ONLY_A = "only_a"
ONLY_B = "only_b"
AMBIGUOUS = "ambiguous"
MISSING_KEY = "missing_key"

_FIELDS_SECTION = "FieldsForTables"
_TABLE_SECTION = "BaseTableCatalog"


@dataclass(frozen=True)
class AlignedEntry:
    """One report entry. PAIRED holds one item per side; every other status holds exactly one item,
    on the side named by ``side``. ``key`` is the matching key the item asserted (None when it has
    none); ``reason`` says why an item is not aligned."""
    section: str
    status: str
    a: Optional[object] = None
    b: Optional[object] = None
    key: Optional[tuple] = None
    reason: str = ""

    @property
    def side(self) -> str:
        return "a" if self.a is not None and self.b is None else ("b" if self.b is not None and self.a is None else "")

    @property
    def item(self):
        return self.b if self.b is not None else self.a


def _primary_el(item):
    from corpusfm.core import safe_xml as ET
    xml = item.xml_sources[0].xml if getattr(item, "xml_sources", None) else ""
    if not xml:
        return None
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        return None


def _asserted(item, el, attr: str) -> str:
    return (el.get(attr) if el is not None else None) or (item.attributes or {}).get(attr) or ""


def item_kind(item) -> str:
    """The structural kind the source ASSERTS, in ingestion's order (`pipeline._folder_type`):
    `isFolder` "True" is a folder and "Marker" its `--` end marker; otherwise `isSeparatorItem`
    "True" is a separator. Any other asserted `isFolder` value is kept distinct, never guessed."""
    el = _primary_el(item)
    v = _asserted(item, el, "isFolder")
    if v == "True":
        return "folder"
    if v == "Marker":
        return "marker"
    if _asserted(item, el, "isSeparatorItem") == "True":
        return "separator"
    if v and v != "False":
        return f"isFolder={v}"
    return "folder" if item.is_folder else "object"


def item_serial_id(item) -> "tuple[str, str]":
    """(serial id, reason). The id comes from the stored root attributes and the primary XML's
    owner identity (ID kind only — never the UUID, item_id or name). Disagreeing evidence is
    unresolved, not guessed."""
    from corpusfm.core.identity import ID_KIND, owner_identities
    if item.section == _ASSET_SECTION:
        return _asset_id(item)
    found = set()
    attr = str((item.attributes or {}).get("id") or "").strip()
    if attr:
        found.add(attr)
    el = _primary_el(item)
    if el is not None:
        found.update(i.value for i in owner_identities(item.section, el) if i.kind == ID_KIND)
    if not found:
        return "", "no serial ID in the stored item"
    if len(found) > 1:
        return "", "conflicting serial IDs (" + ", ".join(sorted(found)) + ")"
    return next(iter(found)), ""


def field_context(item) -> "tuple[str, str]":
    """(table name, field name) from the stored field item, or ("", name) without table context."""
    name = item.name or ""
    if "::" in name:
        t, f = name.split("::", 1)
        return t, f
    if item.folder_path:
        return item.folder_path[0], name
    return "", name


def _table_ids(art) -> dict:
    """{table name: (serial id, reason)} for ONE snapshot. The parent scope must be owned uniquely
    both ways: exactly one BaseTable with that name, carrying an id no other BaseTable carries.
    Anything else yields an empty id and the reason the field cannot be scoped."""
    tables = [it for it in art.items.values()
              if it.section == _TABLE_SECTION and item_kind(it) == "object"]
    ids = [(it.name, *item_serial_id(it)) for it in tables]
    id_count = Counter(i for _, i, _ in ids if i)
    by_name: dict = {}
    for name, sid, _why in ids:
        by_name.setdefault(name, []).append(sid)
    out: dict = {}
    for name, sids in by_name.items():
        if len(sids) > 1:
            out[name] = ("", f"parent table '{name}' is ambiguous in this snapshot")
        elif not sids[0]:
            why = next(w for n, _i, w in ids if n == name)
            detail = f" ({why})" if why.startswith("conflicting") else ""
            out[name] = ("", f"parent table '{name}' has no serial ID{detail}")
        elif id_count[sids[0]] > 1:
            out[name] = ("", f"parent table '{name}' ID {sids[0]} is shared by another table in this snapshot")
        else:
            out[name] = (sids[0], "")
    return out


def _id_named_sections(art) -> frozenset:
    """Catalogs whose stored display label IS the serial id (`name_attr: id` in the artifact's own
    schema mapping — relationships and file-access authorizations carry no name). Such a label is not
    a name, so By Name must not match on it."""
    from corpusfm.core.schemas.registry import load_mapping_config
    cfg, _warn = load_mapping_config(getattr(art.provenance, "catalog_version", "") or "")
    return frozenset(c["key"] for c in cfg.get("catalogs", []) if c.get("name_attr") == "id")


_ASSET_SECTION = "LibraryCatalog"
_FILE_SETTINGS_SECTION = "FileSettings"


def _asset_id(item) -> "tuple[str, str]":
    """An Asset Catalog item's id is its nested LibraryReference id — the only key assets align
    on, in EVERY mode. The key is the exported reference key, which FileMaker repeats across assets
    whose streams differ, so it is never a fallback; the `__N`-suffixed item id is an ingestion
    artifact, never a key."""
    from corpusfm.core.assets import asset_identity_from_xml
    xml = item.xml_sources[0].xml if getattr(item, "xml_sources", None) else ""
    aid, _key = asset_identity_from_xml(xml)
    return (aid, "") if aid else ("", "no LibraryReference id in the stored asset")


def _alignment_key(item, mode: str, table_ids: dict,
                   unnamed: frozenset = frozenset()) -> "tuple[Optional[tuple], str]":
    kind = item_kind(item)
    sec = item.section
    if sec == _FILE_SETTINGS_SECTION:
        # A file setting is identified by its tag in every mode — it has no id and no name of its
        # own, and one item holds every same-tag fragment, so the key is unique per side.
        from corpusfm.core.file_settings import setting_tag
        tag = setting_tag(item)
        return ((sec, "setting", tag), "") if tag else (None, "no setting tag in the stored item")
    if sec == _ASSET_SECTION:
        aid, why = _asset_id(item)
        return ((sec, "asset", aid), "") if aid else (None, why)
    if sec == _FIELDS_SECTION and kind == "object":
        table, fname = field_context(item)
        if mode == ALIGN_NAME:
            if not table:
                return None, "missing table context"
            if not fname:
                return None, "missing name"
            return (sec, kind, table, fname), ""
        fid, why = item_serial_id(item)
        if not fid:
            return None, why
        if not table:
            return None, "missing table context"
        if table not in table_ids:
            return None, f"parent table '{table}' not found in this snapshot"
        parent, why = table_ids[table]
        if not parent:
            return None, why
        return (sec, kind, parent, fid), ""
    if mode == ALIGN_NAME:
        if sec in unnamed:
            return None, "no object name (this catalog's label is its serial ID)"
        if not item.name:
            return None, "missing name"
        return (sec, kind, item.name), ""
    sid, why = item_serial_id(item)
    if not sid:
        return None, why
    return (sec, kind, sid), ""


def align_artifacts(art_a, art_b, mode: str = ALIGN_ID) -> "list[AlignedEntry]":
    """Pair the items of two artifacts by exactly one authority (`mode`), losslessly.

    A key pairs only when exactly one item on each side asserts it. A key asserted on one side only
    is ONLY_A / ONLY_B. Several candidates on either side pair nothing: each candidate becomes its
    own AMBIGUOUS entry. An item asserting no key is MISSING_KEY. No fallback between modes, no
    case-folding, no tie-breaking."""
    if mode not in ALIGNMENTS:
        raise ValueError(f"unknown alignment {mode!r}")
    buckets: dict = {}
    entries: list[AlignedEntry] = []
    for side, art in (("a", art_a), ("b", art_b)):
        tids = _table_ids(art)
        unnamed = _id_named_sections(art) if mode == ALIGN_NAME else frozenset()
        for item in art.items.values():
            key, why = _alignment_key(item, mode, tids, unnamed)
            if key is None:
                entries.append(AlignedEntry(item.section, MISSING_KEY,
                                            a=item if side == "a" else None,
                                            b=item if side == "b" else None, reason=why))
                continue
            buckets.setdefault(key, ([], []))[0 if side == "a" else 1].append(item)
    for key, (la, lb) in buckets.items():
        sec = key[0]
        if len(la) == 1 and len(lb) == 1:
            entries.append(AlignedEntry(sec, PAIRED, a=la[0], b=lb[0], key=key))
        elif len(la) <= 1 and len(lb) <= 1:
            if la:
                entries.append(AlignedEntry(sec, ONLY_A, a=la[0], key=key))
            else:
                entries.append(AlignedEntry(sec, ONLY_B, b=lb[0], key=key))
        else:
            why = (f"{len(la)} in A and {len(lb)} in B share this "
                   + ("name" if mode == ALIGN_NAME and sec != _ASSET_SECTION else "ID"))
            entries.extend(AlignedEntry(sec, AMBIGUOUS, a=i, key=key, reason=why) for i in la)
            entries.extend(AlignedEntry(sec, AMBIGUOUS, b=i, key=key, reason=why) for i in lb)
    entries.sort(key=lambda e: (e.section, (e.item.name or "").lower(), e.item.name or "",
                                e.a.item_id if e.a is not None else "",
                                e.b.item_id if e.b is not None else ""))
    return entries
