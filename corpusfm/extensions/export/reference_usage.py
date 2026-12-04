"""Explicit structural references for the Explorer, derived at export time from retained XML.

Covers the families the stored `xref_map` does not carry, each read from the referencing object's own XML:

* table occurrence → its base table (local only) and its external data source;
* relationship → the occurrences at its two ends;
* value list → its source fields, their occurrence, the "show related" occurrence, and an external file;
* script step → external data source, privilege set, custom menu set;
* layout → its custom menu set; custom menu set → its menus;
* extended privilege → the privilege sets it is enabled for;
* privilege set → the per-object access grants its custom lists record (layouts, scripts, value lists,
  tables, fields), each with its recorded values. Grants are shown as recorded, never combined into
  effective permissions.

Every target resolves by the catalog's identity rule (`CatalogIndex`: a reference's UUID, else its id, never
its name). A reference that does not resolve to exactly one object links nothing; it is recorded with the
evidence that was missing (or, for an occurrence's data source and a relationship's ends, shown as an inert
Structure link), so an absent link never reads as "no reference". FileMaker's own defaults
(`[File Default]`, a Close/Open File on the current file) and file paths (an Import Records source) are not
references to a catalog object and are not recorded.

An external occurrence's base table lives in another file, so it is never a local base table, whatever its
name or UUID. Nothing here is persisted; the stored artifact and its `xref_map` are untouched.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from corpusfm.core import safe_xml as ET
from corpusfm.core.identity import AMBIGUOUS, CatalogIndex
from corpusfm.core.occurrence_titles import artifact_occurrence_titles
from corpusfm.extensions.export.asset_usage import UsageEdge

TO, BT, DS = "TableOccurrenceCatalog", "BaseTableCatalog", "ExternalDataSourceCatalog"
VL, REL, FLD = "ValueListCatalog", "RelationshipCatalog", "FieldsForTables"
SCRIPT, LAYOUT = "ScriptCatalog", "LayoutCatalog"
PRIV, XPRIV = "PrivilegeSetsCatalog", "ExtendedPrivilegesCatalog"
MENU, MENUSET = "CustomMenuCatalog", "CustomMenuSetCatalog"

# Edge types. Each is dispatched (or hidden with a reason) in explorer._XREF_DISPATCH.
OCCURRENCE_DATA_SOURCE = "OccurrenceDataSource"
RELATIONSHIP_SIDE = "RelationshipSide"
VALUE_LIST_FIELD = "ValueListField"
VALUE_LIST_TO = "ValueListTO"
VALUE_LIST_DATA_SOURCE = "ValueListDataSource"
SCRIPT_DATA_SOURCE = "ScriptDataSource"
SCRIPT_PRIVILEGE_SET = "ScriptPrivilegeSet"
SCRIPT_MENU_SET = "ScriptMenuSet"
LAYOUT_MENU_SET = "LayoutMenuSet"
MENU_SET_MENU = "MenuSetMenu"
EXTENDED_PRIVILEGE_SET = "ExtendedPrivilegeSet"
GRANT_LAYOUT = "PrivilegeGrantLayout"
GRANT_SCRIPT = "PrivilegeGrantScript"
GRANT_VALUE_LIST = "PrivilegeGrantValueList"
GRANT_TABLE = "PrivilegeGrantTable"
GRANT_FIELD = "PrivilegeGrantField"

# A custom privilege set's per-object lists: (list element, entry, reference, target section, edge type, label).
_GRANT_LISTS = (
    ("Layouts", "Layout", "LayoutReference", LAYOUT, GRANT_LAYOUT, "Layout access"),
    ("Scripts", "Script", "ScriptReference", SCRIPT, GRANT_SCRIPT, "Script access"),
    ("ValueLists", "ValueList", "ValueListReference", VL, GRANT_VALUE_LIST, "Value list access"),
)
_TABLE_PARTS = ("View", "Edit", "Create", "Delete")


@dataclass(frozen=True)
class OccurrenceSource:
    """Where one table occurrence's records come from, as far as its own XML says."""
    external: bool
    base_table: str | None            # local BaseTableCatalog item id, never set for an external occurrence
    base_table_name: str              # the name the reference offers (display only)
    data_source: str | None           # ExternalDataSourceCatalog item id
    data_source_name: str
    reason: str                       # why base_table (local) or data_source (external) is None


@dataclass
class ReferenceUsage:
    edges: list = field(default_factory=list)
    occurrences: dict = field(default_factory=dict)       # TO item id → OccurrenceSource
    unresolved: dict = field(default_factory=lambda: defaultdict(list))   # item id → [{group, name, reason}]
    # privilege set item id → grants naming a folder or separator line: plain text, never a link
    folder_grants: dict = field(default_factory=lambda: defaultdict(list))
    fields: "FieldIndex | None" = None


def _live(it) -> bool:
    return (not it.is_folder and bool(it.xml_sources)
            and it.attributes.get("isFolder") != "Marker" and it.attributes.get("isSeparatorItem") != "True")


class _Index:
    """One section's items by identity, keyed by item id."""

    def __init__(self, artifact, section: str):
        self.section = section
        self.names = {}
        xml, folders = {}, {}
        self._folder_items = {}
        for it in artifact.items.values():
            if it.section == section and _live(it):
                xml[it.item_id] = it.xml_sources[0].xml
                self.names[it.item_id] = it.name
            elif it.section == section and it.xml_sources:
                folders[it.item_id] = it.xml_sources[0].xml
                self._folder_items[it.item_id] = it
        self.index = CatalogIndex(section, xml)
        self._folders = CatalogIndex(section, folders)

    def folder(self, ref) -> "tuple[str, str] | None":
        """(kind, own name) when the reference names exactly one folder or separator line of this section."""
        if ref is None:
            return None
        res = self._folders.resolve_reference(ref)
        if not res.resolved:
            return None
        item = self._folder_items[list(dict.fromkeys(res.xml_keys))[-1]]
        return ("separator" if item.attributes.get("isFolder") == "Marker" else "folder"), item.name

    def resolve(self, ref) -> tuple[str | None, str]:
        """(item id, reason); the id is None unless the reference names exactly one object."""
        if ref is None:
            return None, "no reference"
        res = self.index.resolve_reference(ref)
        if res.resolved:
            keys = list(dict.fromkeys(res.xml_keys))
            return keys[-1], ""
        if res.kind == AMBIGUOUS:
            return None, f"id {ref.get('id', '')} is carried by more than one object and the reference has no UUID"
        if (ref.get("UUID") or "").strip():
            return None, "no object in this file carries the reference's UUID"
        if (ref.get("id") or "").strip():
            return None, f"the reference has no UUID and no object in this file carries id {ref.get('id')}"
        return None, "the reference carries neither a UUID nor an id"


class FieldIndex:
    """Fields by UUID, and by (local base table item id, field id) — a field id is unique only within its
    table, so an id-only reference resolves only through its own occurrence's local base table."""

    def __init__(self, artifact, base_tables: _Index):
        self.by_uuid: dict = defaultdict(list)
        self.by_table_id: dict = defaultdict(list)
        self.names: dict = {}
        self.table_of: dict = {}             # field item id → its local base table item id, when known
        bt_by_name: dict = defaultdict(list)
        for bt_id, name in base_tables.names.items():
            bt_by_name[name].append(bt_id)
        for it in artifact.items.values():
            if it.section != FLD or not _live(it):
                continue
            self.names[it.item_id] = it.name
            try:
                el = ET.fromstring(it.xml_sources[0].xml)
            except ET.ParseError:
                continue
            u = el.find("UUID")
            uuid = (u.text or "").strip() if u is not None else (el.get("UUID") or "").strip()
            if uuid:
                self.by_uuid[uuid].append(it.item_id)
            fid = (el.get("id") or "").strip()
            table = it.folder_path[0] if it.folder_path else ""
            owners = bt_by_name.get(table, [])
            if len(owners) == 1:
                self.table_of[it.item_id] = owners[0]
                if fid:
                    self.by_table_id[(owners[0], fid)].append(it.item_id)

    def resolve_in_table(self, ref, bt_id: "str | None") -> tuple[str | None, str]:
        """A field named with its base table (a privilege-set field grant), not an occurrence."""
        if bt_id is None:
            return None, "its base table is not identified in this file"
        return self.resolve(ref, OccurrenceSource(False, bt_id, "", None, "", ""))

    def resolve(self, ref, source: "OccurrenceSource | None") -> tuple[str | None, str]:
        if source is not None and source.external:
            return None, f"the field belongs to a table in external data source “{source.data_source_name}”"
        uuid = (ref.get("UUID") or "").strip()
        if uuid:
            hits = self.by_uuid.get(uuid, [])
            if len(hits) == 1:
                owner = self.table_of.get(hits[0])
                if source is not None and source.base_table and owner and owner != source.base_table:
                    return None, "the field's UUID belongs to a table other than the one the reference names"
                return hits[0], ""
            return None, ("several fields carry the reference's UUID" if hits
                          else "no field in this file carries the reference's UUID")
        fid = (ref.get("id") or "").strip()
        if not fid:
            return None, "the reference carries neither a UUID nor an id"
        if source is None or source.base_table is None:
            return None, "the reference has no UUID and its occurrence's local base table is unknown"
        hits = self.by_table_id.get((source.base_table, fid), [])
        if len(hits) == 1:
            return hits[0], ""
        return None, f"the reference has no UUID and its base table has {'several fields' if hits else 'no field'} with id {fid}"


def _not_a_catalog_source(ref) -> bool:
    """A `DataSourceReference` that names no External Data Sources entry: the current file (id 0, no
    UUID), or a file PATH — Import Records' source carries `fileType` and a path list, no id or UUID."""
    rid, uuid = (ref.get("id") or "").strip(), (ref.get("UUID") or "").strip()
    return (rid == "0" and not uuid) or (not rid and not uuid)


def _grant_detail(entry) -> str:
    """The grant's own recorded attributes (`access`, a layout's `records`), as exported."""
    return ", ".join(f"{k} {v}" for k, v in entry.attrib.items() if k != "type") or "no access value recorded"


def _table_detail(table) -> str:
    """View/Edit/Create/Delete/Fields as recorded. A limited grant keeps its calculation as a note; it is
    never evaluated."""
    parts = []
    for part in (*_TABLE_PARTS, "Fields"):
        el = table.find(part)
        if el is None:
            continue
        value = el.get("access", "") or "(none)"
        if el.find(".//Calculation") is not None:
            value += " (calculation)"
        parts.append(f"{part} {value}")
    return ", ".join(parts) or "no access value recorded"


def _is_default_menu_set(ref) -> bool:
    return (ref.get("id") or "").strip() == "0" and not (ref.get("UUID") or "").strip()


def _ref_identity(ref) -> str:
    """The identity a reference offers, as the export wrote it."""
    if ref is None:
        return ""
    parts = [f"{k} {(ref.get(k) or '').strip()}" for k in ("UUID", "id") if (ref.get(k) or "").strip()]
    return ", ".join(parts) or "no UUID or id"


def _ref_name(ref) -> str:
    return (ref.get("name") if ref is not None else "") or "(unnamed)"


def _standard_note(ref, reason: str) -> str:
    """FileMaker's own menus and menu sets ([Format], [Standard FileMaker Menus]) are named in brackets and
    have no definition in the export."""
    name = _ref_name(ref)
    if name.startswith("[") and name.endswith("]"):
        return "a FileMaker standard item; the export carries no definition for it"
    return reason


def compute(artifact) -> ReferenceUsage:
    out = ReferenceUsage()
    items = artifact.items
    bt, ds = _Index(artifact, BT), _Index(artifact, DS)
    priv, menu, menuset = _Index(artifact, PRIV), _Index(artifact, MENU), _Index(artifact, MENUSET)
    occurrences = artifact_occurrence_titles(artifact)
    fields = out.fields = FieldIndex(artifact, bt)
    seen: set = set()

    def edge(src, dst_id, etype, via=""):
        key = (src.item_id, dst_id, etype, via)
        if key not in seen:
            seen.add(key)
            out.edges.append(UsageEdge(src.item_id, src.name, dst_id, items[dst_id].name, etype, via, "", "explicit"))

    def missing(src, group, ref, reason, detail="", name=""):
        entry = {"group": group, "name": name or _ref_name(ref), "reason": reason,
                 "detail": "; ".join(x for x in (detail, _ref_identity(ref)) if x)}
        if entry not in out.unresolved[src.item_id]:
            out.unresolved[src.item_id].append(entry)

    def resolve_to(ref):
        key, state = occurrences.resolve(ref)
        if key is not None:
            return key, ""
        return None, ("several occurrences carry the reference's id and it has no UUID" if state == "ambiguous"
                      else "no table occurrence in this file carries the reference's UUID or id")

    # ── Table occurrences: base table (local) or external data source ────────────────────────────────
    for it in items.values():
        if it.section != TO or not _live(it):
            continue
        try:
            el = ET.fromstring(it.xml_sources[0].xml)
        except ET.ParseError:
            continue
        src = el.find("BaseTableSourceReference")
        bref = src.find("BaseTableReference") if src is not None else None
        dref = src.find("DataSourceReference") if src is not None else None
        external = (el.get("type") == "External" or dref is not None
                    or (src is not None and src.get("type") == "ExternalDataSourceReference"))
        bt_name = _ref_name(bref) if bref is not None else ""
        if external:
            ds_id, reason = ds.resolve(dref) if dref is not None else (None, "the occurrence names no data source")
            if ds_id:
                edge(it, ds_id, OCCURRENCE_DATA_SOURCE)   # unresolved: shown inert in the Structure links
            out.occurrences[it.item_id] = OccurrenceSource(
                True, None, bt_name, ds_id, _ref_name(dref) if dref is not None else "", reason)
        else:
            bt_id, reason = bt.resolve(bref) if bref is not None else (None, "the occurrence names no base table")
            out.occurrences[it.item_id] = OccurrenceSource(False, bt_id, bt_name, None, "", reason)

    # ── Relationships: the occurrences at each end ───────────────────────────────────────────────────
    for it in items.values():
        if it.section != REL or not _live(it):
            continue
        try:
            el = ET.fromstring(it.xml_sources[0].xml)
        except ET.ParseError:
            continue
        for side in ("LeftTable", "RightTable"):
            ref = el.find(f"{side}/TableOccurrenceReference")
            if ref is None:
                continue
            to_id, _reason = resolve_to(ref)
            if to_id:
                edge(it, to_id, RELATIONSHIP_SIDE)   # unresolved: shown inert in the relationship's links

    # ── Value lists: source fields, their occurrences, "show related", another file ─────────────────
    for it in items.values():
        if it.section != VL or not _live(it):
            continue
        for xs in it.xml_sources:
            if "Reference" not in xs.xml:
                continue
            try:
                el = ET.fromstring(xs.xml)
            except ET.ParseError:
                continue
            for role, path in (("primary", "PrimaryField"), ("secondary", "SecondaryField")):
                for holder in el.iter(path):
                    fref = holder.find("FieldReference")
                    if fref is None:
                        continue
                    tref = fref.find("TableOccurrenceReference")
                    source = None
                    if tref is not None:
                        to_id, to_reason = resolve_to(tref)
                        if to_id is None:
                            # The XML names the occurrence explicitly and it is not identified here: the
                            # field belongs to an unknown table, so a matching field UUID is not evidence.
                            missing(it, "Table occurrences", tref, to_reason, f"{role} field source")
                            missing(it, "Fields", fref,
                                    f"its table occurrence “{_ref_name(tref)}” is not identified in this file",
                                    f"{role} field, in occurrence “{_ref_name(tref)}”")
                            continue
                        edge(it, to_id, VALUE_LIST_TO, "field source")
                        source = out.occurrences.get(to_id)
                        if source is not None and source.external and source.data_source:
                            edge(it, source.data_source, VALUE_LIST_DATA_SOURCE, "field source")
                    f_id, f_reason = fields.resolve(fref, source)
                    if f_id:
                        edge(it, f_id, VALUE_LIST_FIELD, role)
                    else:
                        where = f"in occurrence “{_ref_name(tref)}”" if tref is not None else "no occurrence given"
                        missing(it, "Fields", fref, f_reason, f"{role} field, {where}")
            for show in el.iter("ShowRelated"):
                if show.get("value") != "True":
                    continue
                tref = show.find("TableOccurrenceReference")
                to_id, reason = resolve_to(tref) if tref is not None else (None, "no occurrence given")
                if to_id:
                    edge(it, to_id, VALUE_LIST_TO, "show related")
                else:
                    missing(it, "Table occurrences", tref, reason, "show related values from")
            for dref in el.iter("DataSourceReference"):
                if _not_a_catalog_source(dref):
                    continue
                ds_id, reason = ds.resolve(dref)
                if ds_id:
                    edge(it, ds_id, VALUE_LIST_DATA_SOURCE)
                else:
                    missing(it, "External data sources", dref, reason)

    # ── Script steps: data sources, privilege sets, menu sets (disabled steps count) ────────────────
    for it in items.values():
        if it.section != SCRIPT or not _live(it):
            continue
        for xs in it.xml_sources:
            if xs.catalog != "StepsForScripts" or not any(
                    t in xs.xml for t in ("DataSourceReference", "PrivilegeSetReference", "CustomMenuSetReference")):
                continue
            try:
                root = ET.fromstring(xs.xml)
            except ET.ParseError:
                continue
            for step in root.iter("Step"):
                for dref in step.iter("DataSourceReference"):
                    if _not_a_catalog_source(dref):
                        continue
                    ds_id, reason = ds.resolve(dref)
                    if ds_id:
                        edge(it, ds_id, SCRIPT_DATA_SOURCE)
                    else:
                        missing(it, "External data sources", dref, reason)
                for pref in step.iter("PrivilegeSetReference"):
                    ps_id, reason = priv.resolve(pref)
                    if ps_id:
                        edge(it, ps_id, SCRIPT_PRIVILEGE_SET)
                    else:
                        missing(it, "Privilege sets", pref, reason)
                for mref in step.iter("CustomMenuSetReference"):
                    if _is_default_menu_set(mref):
                        continue
                    ms_id, reason = menuset.resolve(mref)
                    if ms_id:
                        edge(it, ms_id, SCRIPT_MENU_SET)
                    else:
                        missing(it, "Custom menu sets", mref, _standard_note(mref, reason))

    # ── Layouts: their own menu set; menu sets: their menus; extended privileges: privilege sets ────
    for it in items.values():
        if not _live(it) or it.section not in (LAYOUT, MENUSET, XPRIV):
            continue
        xml = it.xml_sources[0].xml
        tag = {LAYOUT: "CustomMenuSetReference", MENUSET: "CustomMenuReference",
               XPRIV: "PrivilegeSetReference"}[it.section]
        if tag not in xml:
            continue
        try:
            el = ET.fromstring(xml)
        except ET.ParseError:
            continue
        if it.section == LAYOUT:
            # The layout's own assignment, as FileMaker exports it: Layout/MenuSet/CustomMenuSetReference.
            for mref in el.findall(f"MenuSet/{tag}"):
                if _is_default_menu_set(mref):
                    continue
                ms_id, reason = menuset.resolve(mref)
                if ms_id:
                    edge(it, ms_id, LAYOUT_MENU_SET)
                else:
                    missing(it, "Custom menu set", mref, _standard_note(mref, reason))
        elif it.section == MENUSET:
            for mref in el.iter(tag):
                m_id, reason = menu.resolve(mref)
                if m_id:
                    edge(it, m_id, MENU_SET_MENU)
                else:
                    missing(it, "Menus", mref, _standard_note(mref, reason))
        else:
            for pref in el.iter(tag):
                ps_id, reason = priv.resolve(pref)
                if ps_id:
                    edge(it, ps_id, EXTENDED_PRIVILEGE_SET)
                else:
                    missing(it, "Privilege sets", pref, reason)

    # ── Privilege sets: the per-object access grants their XML records, verbatim ───────────────────
    # Only what a custom list states. Nothing is inferred: no default for unlisted objects, no
    # evaluation of a limited-access calculation, no combination with other sets or extended privileges.
    scripts, layouts, vls = _Index(artifact, SCRIPT), _Index(artifact, LAYOUT), _Index(artifact, VL)
    by_section = {SCRIPT: scripts, LAYOUT: layouts, VL: vls}
    for it in items.values():
        if it.section != PRIV or not _live(it) or "<access" not in it.xml_sources[0].xml:
            continue
        try:
            access = ET.fromstring(it.xml_sources[0].xml).find("access")
        except ET.ParseError:
            continue
        if access is None:
            continue
        for plural, tag, ref_tag, section, etype, label in _GRANT_LISTS:
            for entry in access.findall(f"{plural}/Custom/ObjectList/{tag}"):
                detail = _grant_detail(entry)
                ref = entry.find(ref_tag)
                if ref is None:
                    missing(it, label, None, "the grant names no object (it applies to objects of this kind "
                            f"created later: type “{entry.get('type', '')}”)", detail, name=f"(new {label.split(' access')[0].lower()}s)")
                    continue
                t_id, reason = by_section[section].resolve(ref)
                if t_id:
                    edge(it, t_id, etype, detail)
                elif (fold := by_section[section].folder(ref)) is not None:
                    kind, own = fold
                    recorded = (ref.get("name") or "").strip()
                    out.folder_grants[it.item_id].append({
                        "group": label, "kind": kind,
                        "name": recorded or own or "(unnamed)",
                        # A stale recorded name is kept, and the folder's own current name shown beside it.
                        "current": own if own and own != recorded else "",
                        "detail": "; ".join(x for x in (detail, _ref_identity(ref)) if x)})
                else:
                    missing(it, label, ref, reason, detail)
        for table in access.findall("Records/Custom/ObjectList/Table"):
            bref = table.find("BaseTableReference")
            detail = _table_detail(table)
            if bref is None:
                missing(it, "Record access", None, "the grant names no table (it applies to tables created "
                        f"later: type “{table.get('type', '')}”)", detail, name="(new tables)")
                continue
            bt_id, reason = bt.resolve(bref)
            if bt_id:
                edge(it, bt_id, GRANT_TABLE, detail)
            else:
                missing(it, "Record access", bref, reason, detail)
            for fld in table.findall("Fields/Field"):
                fref = fld.find("FieldReference")
                fdetail = _grant_detail(fld)
                if fref is None:
                    missing(it, "Field access", None, "the grant names no field (it applies to fields created "
                            f"later: type “{fld.get('type', '')}”)", f"{fdetail}; table “{_ref_name(bref)}”",
                            name="(new fields)")
                    continue
                f_id, f_reason = fields.resolve_in_table(fref, bt_id)
                if f_id:
                    edge(it, f_id, GRANT_FIELD, fdetail)
                else:
                    missing(it, "Field access", fref, f_reason, f"{fdetail}; table “{_ref_name(bref)}”")

    out.unresolved = dict(out.unresolved)
    out.folder_grants = dict(out.folder_grants)
    return out
