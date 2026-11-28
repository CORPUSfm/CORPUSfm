"""Human-readable renderers for FM catalog section items.

Each renderer takes the raw XML string of one catalog element and returns
a RenderedItem with a one-line summary (expander header) and a multi-line
body (detail view).

Public API:
    render_section_item(section_key, name, xml_str, **kwargs) -> RenderedItem
"""

from __future__ import annotations

import re as _re
from collections import Counter

from corpusfm.core import safe_xml as ET
from dataclasses import dataclass, field

# Renderer schema version, stamped into Artifact.render_version at ingestion. BUMP when a
# render change alters rendered_text — a stale stamp marks an artifact whose derived layers a
# explicit re-ingestion will refresh it; packet 1062 retired lazy self-heal.
#   1 — render_field auto-enter/validation/storage fix (the prior code matched 0 fields).
#   2 — addon field calc fidelity: resolve UUID refs before indenting the formula (multi-line
#       block comments align), and drop the now-redundant comment-LF reinsertion (it double-
#       spaced // comments once locale fragments stopped being stripped). FieldsForTables only.
#   3 — Perform Script [on Server [with Callback]]: render a script specified "by name" (a
#       <Calculation>) instead of an empty "", and surface "Wait for completion". ScriptCatalog.
#   4 — empty comment steps render as a blank line (no "# "), matching FileMaker. ScriptCatalog.
#   5 — Go to Layout "by calculation" renders the calc (not ""); Pause/Resume Script renders its
#       duration (the xpath was wrong). Both specify their target by <Calculation>. ScriptCatalog.
#   6 — Set Window Title (title under WindowReference/Rename) and Insert Text (text under
#       Parameter[type=Text], + target) had wrong xpaths → rendered empty. ScriptCatalog.
#   7 — step param xpaths ending in '/@attr' raised KeyError('@') in ElementTree, which the
#       per-script catch turned into a BLANK body for any script containing such a step
#       (e.g. Enable Touch Keyboard / Set Web Viewer / Go to Object — 8 specs). _extract now
#       supports the '/@attr' form and never raises. Surfaced by an FM2026 sample. ScriptCatalog.
#   8 — relationship sort: each side's <SortSpecification> (the order related records are
#       returned through the relationship) was never rendered. Now emits a "sort (left|right
#       TO): field asc/desc[, …]" line, incl. type=Custom "by value list" sorts. RelationshipCatalog.
#   9 — custom function formula: was emitted only from the supplemental CalcsForCustomFunctions
#       source, so when the formula lives in the PRIMARY CustomFunctionsCatalog <Calculation><Text>
#       (the FM2026/SaveAsXML case) the body was signature-only. Now reads the primary first,
#       falls back to the supplemental source. CustomFunctionsCatalog.
#  12 — relationship ends are named by the occurrence their id identifies in the same file (its
#       own title); an id that is missing or shared keeps the reference's supplied name. Identical
#       output wherever a reference's name already equals its occurrence's. RelationshipCatalog.
#  13 — add-on relationship predicate/sort fields resolve by exact name-map key, so a key the text
#       pass cannot tokenise (space / non-ASCII occurrence name) is named too. Add-on only; identical
#       output wherever the text pass already resolved it. RelationshipCatalog.
#  14 — chart calculations exported by FileMaker 26.1.1+ render under a labelled "Chart configuration"
#       block, and a table-view column stays TableViewField whatever control type the exporter
#       declares (packet 1476). Identical output for every export before 26.1.1. LayoutCatalog.
#  15 — a field's non-blank Annotation and any non-default DisplayNames (enabled state + the complete
#       display-name calculation) render under their own labels (packet 1478-10). Identical output
#       for a field with an empty annotation and default disabled display names. FieldsForTables.
#  16 — a layout's object block keeps every unique binding/action line (was the first 20) and every
#       object/target name in full (was cut at 60 characters), including chart and calculated-icon
#       object names (packet 1478). Identical output for a layout with ≤20 such lines and short names.
#       LayoutCatalog.
#  17 — a LibraryCatalog asset renders its id, key, type, decoded file name, pixel size, DPI and a
#       SHA-256 of every stream (name, encoding, declared size, encoded text) plus a content digest,
#       under a "<file name> (ID n)" label (packet 1478 Asset Catalog). Was key/version/type only, so
#       a changed payload was invisible. LibraryCatalog.
#  18 — packet 1478 XML coverage: a CustomMenu renders its install condition, base menu, modes and
#       comment and, per item, its install condition (full formula), shortcut and overrides; a Theme
#       renders every attribute, its metadata (named styles), CSS digest and every style rule with
#       every declaration (preview image as size + SHA-256 only); ingestion captures the file-level
#       Metadata settings as FileSettings items. CustomMenuCatalog, ThemeCatalog, FileSettings.
RENDER_VERSION = 18

@dataclass
class RenderedItem:
    name: str       # original lookup key (e.g. "TemplateTable", or "5" for a relationship)
    summary: str    # one-line human label — used as the expander header
    body: str       # multi-line body text shown inside the expander
    xml_str: str = field(default="", repr=False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bool_flag(value: str) -> str:
    return "Yes" if value == "True" else "No"


# Auto-enter kinds keyed by the <AutoEnter type="..."> value (the FM 2.2.3.0 form,
# verified across all sample exports — FM 22.0.6). Serial/Calculated/Looked_up carry
# extra detail and are handled separately.
_AUTO_ENTER_LABELS = {
    "CreationDate": "creation date", "CreationTime": "creation time",
    "CreationTimestamp": "creation timestamp", "CreationName": "creation account",
    "CreationAccountName": "creation account", "ModificationDate": "mod date",
    "ModificationTime": "mod time", "ModificationTimestamp": "mod timestamp",
    "ModificationName": "mod account", "ModificationAccountName": "mod account",
    "ConstantData": "constant data", "LastVisited": "value from last visited record",
}

# Drift fallback: a hypothetical older/variant form that encoded auto-enter as boolean
# attributes (matched 0 fields across the FM 22.0.6 corpus, but kept so a version that
# DOES use it still renders rather than silently dropping the info).
_AUTO_ENTER_BOOL_FALLBACK = [
    ("creationTimestamp", "creation timestamp"), ("creationDate", "creation date"),
    ("creationAccountName", "creation account"), ("modificationTimestamp", "mod timestamp"),
    ("modificationDate", "mod date"), ("modificationAccountName", "mod account"),
]


def _vflag(validation, attr: str, child: str) -> bool:
    """A validation flag that may be an ATTRIBUTE (FM 2.2.3.0, verified) or a child
    element (a possible older/variant form) — drift-tolerant."""
    if validation.get(attr) == "True":
        return True
    c = validation.find(child)
    return c is not None and c.get("value", "True") != "False"


_FM_UUID_PAT = _re.compile(
    r'com\.fmi\.(?:[a-zA-Z]+\.)*'
    r'(?:[0-9A-Fa-f]{32}(?:::[0-9A-Fa-f]{32})?'
    r'|[A-Za-z0-9_|!.]+::(?:text\.)?[0-9A-Fa-f]{32})'
)


def _resolve_addon_uuids(text: str, name_map: "dict | None") -> str:
    """Resolve FM addon UUID refs in calc text to their locale values.

    The pipeline also resolves UUIDs in a post-pass over the whole item body,
    but a formula must be resolved HERE — before render_field/_cf split it into
    per-line-indented lines — so that a multi-line resolved value (a block
    comment or string fragment) inherits the formula's uniform indent instead of
    landing flush-left. That is what makes an addon calc read as FileMaker shows
    it. No-op for SaveAsXML (name_map is empty).
    """
    if not name_map or not text:
        return text
    def _sub(m: "_re.Match") -> str:
        key = m.group(0)
        r = name_map.get(key)
        if r is None and "::text." in key:
            r = name_map.get("com.fmi.calculation.text." + key.rsplit("::text.", 1)[-1])
        return r if r is not None else key
    return _FM_UUID_PAT.sub(_sub, text)


def _calc_text(root: ET.Element, name_map: "dict | None" = None) -> str:
    """Extract formula text from <Calculation><Text> (DDR_INFO) or <Calculation> text directly.

    For addons, resolve UUID refs against name_map. We do NOT apply
    _ADDON_CMT_LF_PAT here: that pattern re-inserts the newline that ends a
    //comment, but a resolved comment fragment already carries its own trailing
    newline (the locale keeps it), so adding another double-spaced the line and
    ate an indent tab. xref analysis (graph.py) still needs the pattern because
    it parses the UNRESOLVED text, where the fragment newline isn't present yet.
    """
    t = root.find(".//Calculation/Text")
    if t is not None and t.text:
        return _resolve_addon_uuids(t.text, name_map)
    c = root.find(".//Calculation")
    if c is not None and c.text:
        return _resolve_addon_uuids(c.text, name_map)
    return ""


def _field_ref_label(ref_elem: ET.Element, external_tos=None) -> str:
    """Return TO::Field from a FieldReference element, with [ext] if the TO is external."""
    if ref_elem is None:
        return "?"
    to = ref_elem.find("TableOccurrenceReference")
    to_name = to.get("name", "") if to is not None else ""
    fname = ref_elem.get("name", "?")
    ext = external_tos and to_name in external_tos
    to_label = f"{to_name} [ext]" if ext else to_name
    return f"{to_label}::{fname}" if to_name else fname


def _parse(xml_str: str) -> ET.Element:
    if not xml_str:
        raise ET.ParseError("no element found")
    return ET.fromstring(xml_str)


def is_folder(xml_str: str) -> bool:
    """Return True if the XML element represents a FileMaker UI folder (isFolder='True')."""
    if not xml_str:
        return False
    try:
        return _parse(xml_str).attrib.get("isFolder") == "True"
    except ET.ParseError:
        return False


def is_separator(xml_str: str) -> bool:
    """Return True if the element is a layout menu separator (isSeparatorItem='True')."""
    if not xml_str:
        return False
    try:
        return _parse(xml_str).attrib.get("isSeparatorItem") == "True"
    except ET.ParseError:
        return False


# ---------------------------------------------------------------------------
# Folder / separator renderers (shared across catalogs)
# ---------------------------------------------------------------------------

def render_folder(name: str, xml_str: str, **_) -> RenderedItem:
    """Render a FileMaker UI folder item (isFolder='True')."""
    return RenderedItem(
        name=name,
        summary=f"📁 {name}",
        body="  Folder — UI grouping only, not a real asset",
        xml_str=xml_str,
    )


def render_separator(name: str, xml_str: str, **_) -> RenderedItem:
    """Render a layout menu separator item (isSeparatorItem='True')."""
    return RenderedItem(
        name=name,
        summary="── separator ──",
        body="  Separator — layout menu divider, not a real layout",
        xml_str=xml_str,
    )


# ---------------------------------------------------------------------------
# Per-section renderers
# ---------------------------------------------------------------------------

def render_basetable(name: str, xml_str: str, field_names: list = None, **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    comment = elem.attrib.get("comment", "").strip()
    lines = []
    if comment:
        lines.append(f"  Comment: {comment}")

    if field_names:
        lines.append(f"  Fields ({len(field_names)}):")
        for fname in field_names:
            lines.append(f"    {fname}")
    else:
        lines.append("  Fields: (none)")

    body = "\n".join(lines)
    return RenderedItem(name=name, summary=name, body=body, xml_str=xml_str)


def render_custom_function(name: str, xml_str: str, calc_xml_str: str = "", **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    display = elem.findtext("Display") or name
    summary = display

    params = [p.attrib.get("name", "?") for p in elem.findall(".//Parameter")]
    lines = []
    if params:
        lines.append(f"  Parameters: {', '.join(params)}")
    else:
        lines.append("  Parameters: (none)")

    access = elem.attrib.get("access", "")
    if access:
        lines.append(f"  Access: {access}")

    formula = _calc_text(elem).strip()
    if not formula and calc_xml_str:
        try:
            formula = _calc_text(_parse(calc_xml_str)).strip()
        except ET.ParseError:
            formula = ""
    if formula:
        lines.append("")
        for formula_line in formula.splitlines():
            lines.append(f"  {formula_line}")

    body = "\n".join(lines)
    return RenderedItem(name=name, summary=summary, body=body, xml_str=xml_str)


def render_relationship(name: str, xml_str: str, external_tos=None, to_titles=None, name_map=None,
                        **_) -> RenderedItem:
    """``to_titles`` (an ``OccurrenceTitles`` for this file) names each end by its occurrence's own
    title; without it, or for an end it cannot identify, the reference's supplied name stands.

    ``name_map`` (an add-on package's source names) names each predicate and sort FIELD by its exact
    reference key, which already carries its occurrence context (packet 1460); a key the package does not
    name stays as its identifier. Exact lookup, so a key the text pass cannot tokenise (a name with a
    space or a non-ASCII character) still resolves."""
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=f"Relationship {name}", body="(parse error)", xml_str=xml_str)

    def _to_name(side_tag: str) -> str:
        side = elem.find(side_tag)
        if side is None:
            return "?"
        ref = side.find("TableOccurrenceReference")
        if ref is None:
            return "?"
        if to_titles is not None:
            return to_titles.endpoint(ref)[0]
        return ref.attrib.get("name", "?")

    def _to_label(raw: str) -> str:
        return f"{raw} [ext]" if (external_tos and raw in external_tos) else raw

    def _field(fref) -> str:
        if fref is None:
            return "?"
        raw = fref.attrib.get("name", "?")
        return name_map.get(raw, raw) if name_map else raw

    left_raw  = _to_name("LeftTable")
    right_raw = _to_name("RightTable")
    left_to   = _to_label(left_raw)
    right_to  = _to_label(right_raw)

    predicates = []
    jp_list = elem.find("JoinPredicateList")
    if jp_list is not None:
        for jp in jp_list.findall("JoinPredicate"):
            pred_type = jp.attrib.get("type", "")
            lf = jp.find("./LeftField/FieldReference")
            rf = jp.find("./RightField/FieldReference")
            lf_name, rf_name = _field(lf), _field(rf)
            op = "=" if pred_type == "Equal" else pred_type
            predicates.append(f"{left_to}::{lf_name}  {op}  {right_to}::{rf_name}")

    if predicates:
        summary = predicates[0]
        if len(predicates) > 1:
            summary += f"  (+{len(predicates) - 1} more)"
    else:
        summary = f"{left_to}  ↔  {right_to}"

    lines = list(predicates) if predicates else [f"  {left_to}  ↔  {right_to}  (no predicates)"]

    # cascade flags
    left_elem = elem.find("LeftTable")
    right_elem = elem.find("RightTable")
    cascade_parts = []
    if left_elem is not None:
        cc = _bool_flag(left_elem.attrib.get("cascadeCreate", "False"))
        cd = _bool_flag(left_elem.attrib.get("cascadeDelete", "False"))
        cascade_parts.append(f"left  cascade create={cc}  delete={cd}")
    if right_elem is not None:
        cc = _bool_flag(right_elem.attrib.get("cascadeCreate", "False"))
        cd = _bool_flag(right_elem.attrib.get("cascadeDelete", "False"))
        cascade_parts.append(f"right  cascade create={cc}  delete={cd}")
    if cascade_parts:
        lines.append("  " + "  |  ".join(cascade_parts))

    # Relationship sort: each side may carry a SortSpecification that orders the
    # related records of that table occurrence when accessed through this
    # relationship. type Ascending/Descending sort by the field; type Custom
    # sorts the field by a value list's custom order.
    def _sort_line(side_tag: str, side_word: str, side_label: str) -> str | None:
        side = elem.find(side_tag)
        if side is None:
            return None
        spec = side.find("SortSpecification")
        if spec is None or spec.attrib.get("value", "False") != "True":
            return None
        sort_list = spec.find("SortList")
        if sort_list is None:
            return None
        parts = []
        for s in sort_list.findall("Sort"):
            stype = s.attrib.get("type", "")
            fname = _field(s.find("./PrimaryField/FieldReference"))
            vl = s.find("ValueListReference")
            if stype == "Custom" and vl is not None:
                parts.append(f"{fname} by value list {vl.attrib.get('name', '?')}")
            elif stype in ("Ascending", "Descending"):
                parts.append(f"{fname} {stype.lower()}")
            else:
                parts.append(f"{fname} {stype}".strip())
        if not parts:
            return None
        suffix = "  (maintain order)" if spec.attrib.get("maintain", "False") == "True" else ""
        return f"  sort ({side_word} {side_label}): " + ", ".join(parts) + suffix

    for tag, word, label in (("LeftTable", "left", left_to), ("RightTable", "right", right_to)):
        sl = _sort_line(tag, word, label)
        if sl:
            lines.append(sl)

    body = "\n".join(lines)
    return RenderedItem(name=name, summary=summary, body=body, xml_str=xml_str)


def render_table_occurrence(name: str, xml_str: str, **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    to_type = elem.attrib.get("type", "")
    src_ref = elem.find("BaseTableSourceReference")

    if src_ref is None:
        return RenderedItem(name=name, summary=name, body="  (no source reference)", xml_str=xml_str)

    ref_type = src_ref.attrib.get("type", "")
    lines = []

    if ref_type == "BaseTableReference":
        bt_ref = src_ref.find("BaseTableReference")
        bt_name = bt_ref.attrib.get("name", "?") if bt_ref is not None else "?"
        summary = f"{name}  →  {bt_name}"
        lines.append(f"  Base table: {bt_name}  [local]")
    elif ref_type == "ExternalDataSourceReference":
        ds_ref = src_ref.find("DataSourceReference")
        ds_name = ds_ref.attrib.get("name", "?") if ds_ref is not None else "?"
        summary = f"{name}  →  {ds_name}  [external]"
        lines.append(f"  Data source: {ds_name}  [external]")
    elif ref_type == "ODBCDataSourceReference":
        # External SQL Source (ESS/ODBC): the target lives in a SQL database, not an FM file.
        # <Source schemaName catalogName tableName/> names the SQL table; <ODBCDataSourceReference
        # name dsn/> names the DSN (the connection the FM solution defines).
        odbc = src_ref.find("ODBCDataSourceReference")
        src = src_ref.find("Source")
        ds_name = odbc.attrib.get("name") if odbc is not None else None
        dsn = odbc.attrib.get("dsn") if odbc is not None else None
        sql_table = src.attrib.get("tableName") if src is not None else None
        target = ".".join(p for p in (src.attrib.get("catalogName") if src is not None else None,
                                      src.attrib.get("schemaName") if src is not None else None,
                                      sql_table) if p) if src is not None else (sql_table or "?")
        summary = f"{name}  →  {ds_name or target}  [ESS]"
        lines.append(f"  SQL source: {target or '?'}  [ESS]")
        if ds_name:
            lines.append(f"  Data source: {ds_name}" + (f"  (DSN: {dsn})" if dsn and dsn != ds_name else ""))
    else:
        summary = f"{name}  ({to_type})"
        lines.append(f"  Type: {to_type}")

    body = "\n".join(lines) if lines else "  (no detail)"
    return RenderedItem(name=name, summary=summary, body=body, xml_str=xml_str)


def _css_split_declarations(block: str) -> list[str]:
    """Split a rule body on ';' outside parentheses and quotes (a url()/data value may hold ';')."""
    out, buf, depth, quote = [], [], 0, ""
    for ch in block:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
        elif ch == ";" and depth == 0:
            out.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return [d for d in out if d]


_CSS_COMMENT_RE = _re.compile(r"/\*(.*?)\*/", _re.S)
_CSS_RULE_RE = _re.compile(r"([^{}]*)\{([^{}]*)\}")
_FM_STYLE_RE = _re.compile(r"FM-[0-9A-Fa-f-]{36}")


def theme_css_lines(css: str, style_names: "dict | None" = None) -> list[str]:
    """Every rule and every declaration of a theme's CSS, in source order — complete and readable.

    A comment becomes a heading; anything outside a rule that is not whitespace is kept verbatim
    under "Unparsed CSS" so no retained style text is silently dropped. Values are style text and
    are kept whole."""
    style_names = style_names or {}
    out: list[str] = []
    pos = 0
    unparsed: list[str] = []
    text = css or ""
    for m in _CSS_RULE_RE.finditer(text):
        lead = text[pos:m.start()]
        pos = m.end()
        for c in _CSS_COMMENT_RE.finditer(lead):
            out.append(f"  /* {c.group(1).strip()} */")
        stray = _CSS_COMMENT_RE.sub("", lead).strip()
        sel = _CSS_COMMENT_RE.sub("", m.group(1)).strip()
        for c in _CSS_COMMENT_RE.finditer(m.group(1)):
            out.append(f"  /* {c.group(1).strip()} */")
        if stray and stray != sel:
            unparsed.append(stray)
        named = [style_names[u] for u in _FM_STYLE_RE.findall(sel) if u in style_names]
        head = f"  {sel}" + (f"   [style: {', '.join(named)}]" if named else "")
        out.append(head)
        for d in _css_split_declarations(_CSS_COMMENT_RE.sub("", m.group(2))):
            prop, sep, val = d.partition(":")
            val = val.strip()
            out.append(f"      {prop.strip()}: {val}" if sep else f"      {d}")
    tail = _CSS_COMMENT_RE.sub("", text[pos:]).strip()
    for c in _CSS_COMMENT_RE.finditer(text[pos:]):
        out.append(f"  /* {c.group(1).strip()} */")
    if tail:
        unparsed.append(tail)
    if unparsed:
        out.append("  Unparsed CSS:")
        for u in unparsed:
            out.extend(f"    | {ln}" for ln in u.splitlines())
    return out


_THEME_ATTR_LABELS = (("Display", "Display name"), ("name", "Internal name"), ("Group", "Group"),
                      ("version", "Version"), ("locale", "Locale"), ("platform", "Platform"),
                      ("baseName", "Base theme"), ("baseVersion", "Base version"),
                      ("defaultTheme", "Default theme"), ("id", "ID"))


def render_theme(name: str, xml_str: str, **_) -> RenderedItem:
    """A theme's retained detail (packet 1478): every attribute, the preview image as type/size/SHA-256
    only, its Metadata (named styles resolved; other children outlined losslessly), CSS counts and
    digest, then every style rule with every declaration in source order."""
    from corpusfm.core.file_settings import binary_summary, digest, xml_lines
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    summary = elem.attrib.get("Display", name)
    lines = []
    known = {k for k, _ in _THEME_ATTR_LABELS}
    for k, label in _THEME_ATTR_LABELS:
        if k == "name" and not elem.get(k):
            lines.append(f"  Internal name: {name}")
        elif elem.get(k) is not None:
            lines.append(f"  {label}: {elem.get(k)}")
    for k, v in elem.attrib.items():
        if k not in known:
            lines.append(f"  {k}: {v}")

    style_names: dict = {}
    meta = elem.find("Metadata")
    if meta is not None:
        ns = meta.find("namedstyles")
        if ns is not None:
            style_names = {c.tag: (c.text or "").strip() for c in ns}

    css_elem = elem.find("CSS")
    css = (css_elem.text or "") if css_elem is not None else ""
    rule_lines = theme_css_lines(css, style_names) if css else []
    for child in elem:
        if child.tag in ("UUID", "SourceUUID", "CSS", "Metadata"):
            continue
        if child.tag == "Image":
            attrs = " ".join(f"{k}={v}" for k, v in child.attrib.items())
            lines.append(f"  Image{(' ' + attrs) if attrs else ''}: {binary_summary(child.text or '')}")
        elif child.tag == "TagList" and not len(child) and not (child.text or "").strip():
            continue
        else:
            lines.extend(xml_lines(child, "  "))
    if css_elem is not None:
        n_rules = sum(1 for ln in rule_lines if ln.startswith("  ") and not ln.startswith("   ")
                      and not ln.startswith("  /*") and ln.strip() != "Unparsed CSS:")
        n_decl = sum(1 for ln in rule_lines if ln.startswith("      "))
        lines.append(f"  CSS: {n_rules} rules, {n_decl} declarations, {len(css)} characters, "
                     f"SHA-256 {digest(css)}")
    if meta is not None:
        lines.append("")
        lines.append("  Theme metadata:")
        for c in meta:
            if c.tag == "namedstyles":
                lines.append(f"    Named styles ({len(c)}):")
                for s_ in c:
                    lines.append(f"      {s_.tag} = {(s_.text or '').strip()}")
                    for k, v in s_.attrib.items():
                        lines.append(f"        {k}: {v}")
            else:
                lines.extend(xml_lines(c, "    "))
    if rule_lines:
        lines.append("")
        lines.append("  Styles:")
        lines.extend(rule_lines)
    return RenderedItem(name=name, summary=summary, body="\n".join(lines), xml_str=xml_str)


def render_value_list(name: str, xml_str: str, options_xml: str = "", external_tos=None, **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    src = elem.find("Source")
    src_type = src.attrib.get("value", "Unknown") if src is not None else "Unknown"

    source_label = {
        "Custom": "Custom (static values)",
        "FromField": "Field values (dynamic)",
        "FromCalculation": "Calculated values (dynamic)",
    }.get(src_type, src_type)

    lines = [f"  Source: {source_label}"]

    if src_type == "FromCalculation":
        # FileMaker 26.1.1 (packet 1478-01): the formula lives on the ValueList itself. Rendered like
        # every other persisted formula, so it reaches search and the saved Diff.
        from_calc = elem.find("FromCalculation")
        formula = _calc_text(from_calc).strip() if from_calc is not None else ""
        if formula:
            lines.append("")
            lines.append("  Calculation:")
            for fline in formula.splitlines():
                lines.append(f"    {fline}")

    if options_xml:
        try:
            opts = _parse(options_xml)
            if src_type == "Custom":
                cv = opts.find(".//CustomValues/Text")
                if cv is not None and cv.text:
                    values = [v.strip() for v in cv.text.splitlines() if v.strip()]
                    lines.append(f"  Values ({len(values)}):")
                    for v in values:
                        lines.append(f"    {v}")
            elif src_type == "FromField":
                def _field_ref(tag: str) -> str:
                    fref = opts.find(f"./Field/{tag}/FieldReference")
                    if fref is None:
                        return "?"
                    return _field_ref_label(fref, external_tos)

                def _flag(tag: str, attr: str) -> str:
                    el = opts.find(f"./Field/{tag}")
                    return "Yes" if el is not None and el.get(attr) == "True" else "No"

                primary = _field_ref("PrimaryField")
                secondary = _field_ref("SecondaryField")
                lines.append(f"  Primary field:   {primary}")
                if secondary not in ("?", "?::?"):
                    lines.append(f"  Secondary field: {secondary}  show={_flag('SecondaryField', 'show')}  sort={_flag('SecondaryField', 'sort')}")
                show_related = opts.find("./Field/ShowRelated")
                if show_related is not None and show_related.get("value") == "True":
                    sr_to = show_related.find("TableOccurrenceReference")
                    if sr_to is not None:
                        to_name = sr_to.get("name", "?")
                        ext = external_tos and to_name in external_tos
                        label = f"{to_name} [ext]" if ext else to_name
                        lines.append(f"  Show related:    {label}")
        except ET.ParseError:
            pass

    body = "\n".join(lines)
    return RenderedItem(name=name, summary=name, body=body, xml_str=xml_str)


_ACC_SHORT: dict[str, str] = {
    "ReadWrite": "RW",
    "NoAccess":  "—",
    "ReadOnly":  "RO",
}


def _acc(val: str) -> str:
    return _ACC_SHORT.get(val, val or "?")


def _format_pivot(header: list[str], rows: list[list[str]], indent: str = "    ") -> list[str]:
    """Return aligned table lines: header row, separator, then data rows."""
    if not rows:
        return []
    all_rows = [header] + rows
    widths = [max(len(str(r[i])) for r in all_rows) for i in range(len(header))]
    lines: list[str] = []
    for i, row in enumerate(all_rows):
        line = "  ".join(str(cell).ljust(w) for cell, w in zip(row, widths))
        lines.append(indent + line.rstrip())
        if i == 0:
            lines.append(indent + "  ".join("-" * w for w in widths))
    return lines


def _priv_access_summary(child: ET.Element) -> str:
    """Return a short summary string for a Records/Layouts/ValueLists/Scripts element."""
    if child.get("Custom") == "True":
        obj_list = child.find(".//ObjectList")
        count = int(obj_list.get("membercount", "0")) if obj_list is not None else 0
        return f"Custom ({count} items)"
    view = child.get("View")
    if view:
        return view
    c = _bool_flag(child.get("Create", "False"))
    e = _bool_flag(child.get("Edit", "False"))
    d = _bool_flag(child.get("Delete", "False"))
    return f"Create={c}  Edit={e}  Delete={d}"


def _priv_records_pivot(child: ET.Element) -> list[str]:
    """Pivot table for Custom Records access: one row per base table."""
    COLS = ["View", "Edit", "Create", "Delete", "Fields"]
    rows: list[list[str]] = []
    obj_list = child.find(".//ObjectList")
    if obj_list is None:
        return []
    for table in obj_list:
        if table.tag != "Table":
            continue
        if table.get("type") == "New":
            tname = "[Any New Table]"
        else:
            btr = table.find("BaseTableReference")
            tname = btr.get("name", "?") if btr is not None else "?"
        vals = []
        for col in COLS:
            sub = table.find(col)
            vals.append(_acc(sub.get("access", "?") if sub is not None else "?"))
        rows.append([tname] + vals)
    return _format_pivot(["Table"] + COLS, rows)


def _priv_layouts_pivot(child: ET.Element) -> list[str]:
    """Pivot table for Custom Layouts access: one row per layout."""
    rows: list[list[str]] = []
    obj_list = child.find(".//ObjectList")
    if obj_list is None:
        return []
    for layout in obj_list:
        if layout.tag != "Layout":
            continue
        if layout.get("type") == "New":
            lname = "[Any New Layout]"
        else:
            lref = layout.find("LayoutReference")
            lname = lref.get("name", "?") if lref is not None else "?"
        rows.append([lname, _acc(layout.get("access", "?")), _acc(layout.get("records", "?"))])
    return _format_pivot(["Layout", "Design", "Records"], rows)


def _priv_scripts_pivot(child: ET.Element) -> list[str]:
    """Pivot table for Custom Scripts access: one row per script."""
    rows: list[list[str]] = []
    obj_list = child.find(".//ObjectList")
    if obj_list is None:
        return []
    for script in obj_list:
        if script.tag != "Script":
            continue
        if script.get("type") == "New":
            sname = "[Any New Script]"
        else:
            sref = script.find("ScriptReference")
            sname = sref.get("name", "?") if sref is not None else "?"
        rows.append([sname, _acc(script.get("access", "?"))])
    return _format_pivot(["Script", "Access"], rows)


_PRIV_PIVOT: dict = {
    "Records": _priv_records_pivot,
    "Layouts": _priv_layouts_pivot,
    "Scripts": _priv_scripts_pivot,
}


def render_privilege_set(
    name: str,
    xml_str: str,
    ext_privs_xml: dict | None = None,
    **_,
) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    ps_id = elem.get("id", "")
    desc = (elem.findtext("Description") or "").strip()
    access = elem.find("access")

    # ── Phase 1: compact summary block ───────────────────────────────────────
    lines: list[str] = []
    if desc:
        lines.append(f"  {desc}")

    ACCESS_SECTIONS = [
        ("Records",    "Records"),
        ("Layouts",    "Layouts"),
        ("ValueLists", "Value Lists"),
        ("Scripts",    "Scripts"),
    ]

    if access is not None:
        for tag, label in ACCESS_SECTIONS:
            child = access.find(tag)
            if child is not None:
                lines.append(f"  {label:<14}  {_priv_access_summary(child)}")

        other = access.find("Other")
        if other is not None:
            g = other.attrib.get
            print_f    = _bool_flag(g("Print",              "False"))
            export_f   = _bool_flag(g("Export",             "False"))
            cmds       = g("commands", "All")
            manage_db  = _bool_flag(g("manageDatabase",     "False"))
            manage_ac  = _bool_flag(g("manageAccounts",     "False"))
            manage_cm  = _bool_flag(g("manageCustomMenus",  "False"))
            manage_ep  = _bool_flag(g("manageExtPrivs",     "False"))
            override   = _bool_flag(g("allowOverride",      "False"))
            open_quick = _bool_flag(g("allowOpenQuickly",   "False"))
            disconnect = _bool_flag(g("disconnectIdle",     "False"))
            pwd = other.find("Password")
            pwd_note = ""
            if pwd is not None:
                prohibit = pwd.get("prohibitModification", "False") == "True"
                pwd_note = f"  Password change: {'Prohibited' if prohibit else 'Allowed'}"
            lines.append(
                f"  Other          Print={print_f}  Export={export_f}  Commands={cmds}"
            )
            lines.append(
                f"                 ManageDB={manage_db}  ManageAccounts={manage_ac}"
                f"  ManageCustomMenus={manage_cm}  ManageExtPrivs={manage_ep}"
            )
            lines.append(
                f"                 AllowOverride={override}  AllowOpenQuickly={open_quick}"
                f"  DisconnectIdle={disconnect}{pwd_note}"
            )

    # Resolve extended privilege membership for this privilege set.
    ep_rows: list[list[str]] = []
    if ext_privs_xml:
        for ep_name, ep_xml_str in sorted(ext_privs_xml.items()):
            try:
                ep_elem = _parse(ep_xml_str)
            except ET.ParseError:
                continue
            ep_desc = (ep_elem.findtext("Description") or "").strip()
            obj_list = ep_elem.find("ObjectList")
            is_enabled = False
            if obj_list is not None:
                for ref in obj_list.findall("PrivilegeSetReference"):
                    if ref.get("name") == name or (ps_id and ref.get("id") == ps_id):
                        is_enabled = True
                        break
            ep_rows.append([ep_name, ep_desc, "Yes" if is_enabled else "—"])

    # One-line extended privileges summary: just the enabled names.
    if ep_rows:
        enabled_names = [r[0] for r in ep_rows if r[2] == "Yes"]
        if enabled_names:
            lines.append(f"  Extended       {', '.join(enabled_names)}")
        else:
            lines.append("  Extended       (none)")

    # ── Phase 2: detail block (pivot tables + full ext-priv table) ───────────
    custom_tags = [
        tag for tag, _ in ACCESS_SECTIONS
        if access is not None
        and access.find(tag) is not None
        and access.find(tag).get("Custom") == "True"  # type: ignore[union-attr]
        and tag in _PRIV_PIVOT
    ]
    has_detail = bool(custom_tags or ep_rows)

    if has_detail:
        lines.append("")
        lines.append("  " + "─" * 58)

        for tag in custom_tags:
            child = access.find(tag)  # type: ignore[union-attr]
            label = next(lbl for t, lbl in ACCESS_SECTIONS if t == tag)
            ol = child.find(".//ObjectList")  # type: ignore[union-attr]
            count = ol.get("membercount", "?") if ol is not None else "?"
            lines.append("")
            lines.append(f"  {label}  ({count} items)")
            lines.extend(_PRIV_PIVOT[tag](child))  # type: ignore[arg-type]

        if ep_rows:
            lines.append("")
            lines.append("  Extended Privileges")
            name_w = max(len(r[0]) for r in ep_rows)
            desc_w = max(len(r[1]) for r in ep_rows)
            for ep_name, ep_desc, flag in ep_rows:
                lines.append(f"    {ep_name:<{name_w}}  {ep_desc:<{desc_w}}  {flag}")

    body = "\n".join(lines) if lines else "  (no detail)"
    return RenderedItem(name=name, summary=name, body=body, xml_str=xml_str)


def render_extended_privilege(name: str, xml_str: str, **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    desc = (elem.findtext("Description") or "").strip()
    summary = f"{name}  —  {desc}" if desc else name

    obj_list = elem.find("ObjectList")
    ps_refs = obj_list.findall("PrivilegeSetReference") if obj_list is not None else []
    ps_names = [r.get("name", "?") for r in ps_refs]

    lines: list[str] = []
    if desc:
        lines.append(f"  {desc}")
    if ps_names:
        lines.append(f"  Enabled for {len(ps_names)} privilege set{'s' if len(ps_names) != 1 else ''}:")
        for ps_name in ps_names:
            lines.append(f"    {ps_name}")
    else:
        lines.append("  Not enabled for any privilege set")

    return RenderedItem(name=name, summary=summary, body="\n".join(lines), xml_str=xml_str)


_MENU_ITEM_CONSUMED = frozenset({"UUID", "Conditions", "Command", "CustomMenuReference", "Shortcut", "Override"})
_MENU_CONSUMED = frozenset({"UUID", "MenuItemList", "Conditions", "Comment", "Base", "Options"})


def _menu_install(el, indent: str, name_map) -> list[str]:
    """The Install condition, complete (multi-line formulas keep every line). Absent → said."""
    cond = el.find("Conditions")
    if cond is None:
        return []
    out = []
    inst = cond.find("Install")
    if inst is not None:
        calc = _calc_text(inst, name_map) if inst.find(".//Calculation") is not None else ""
        calc_lines = (calc or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if len(calc_lines) > 1:
            out.append(f"{indent}Install when:")
            out.extend(f"{indent}  {ln}" for ln in calc_lines)
        else:
            out.append(f"{indent}Install when: {calc_lines[0] if calc else '(empty)'}")
    for c in cond:
        if c.tag != "Install":
            from corpusfm.core.file_settings import xml_lines
            out.extend(xml_lines(c, indent, skip=frozenset({"DDRREF"})))
    return out


def _shortcut_text(sc) -> str:
    key = sc.get("key", "")
    label = f"key {key}"
    if key.isdigit() and 32 < int(key) < 127:
        label += f" ('{chr(int(key))}')"
    rest = " ".join(f"{k} {v}" for k, v in sc.attrib.items() if k != "key")
    return label + (f" · {rest}" if rest else "")


def render_custom_menu(name: str, xml_str: str, name_map: "dict | None" = None, **_) -> RenderedItem:
    """A custom menu's behaviour from its retained XML (packet 1478): the menu's own install
    condition, base menu, modes and comment, and for every item its kind, command or submenu,
    install condition (full formula), keyboard shortcut and override flags. Any child this renderer
    does not name is outlined losslessly, so a new exported setting is never dropped."""
    from corpusfm.core.file_settings import xml_lines
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    skip = frozenset({"DDRREF"})
    item_list = elem.find("MenuItemList")
    count     = int(item_list.get("membercount", 0) or 0) if item_list is not None else 0
    summary   = f"{name}  ({count} item{'s' if count != 1 else ''})"
    lines: list[str] = []
    lines.extend(_menu_install(elem, "  ", name_map))
    base = elem.find("Base")
    if base is not None:
        extra = " ".join(f"{k}={v}" for k, v in base.attrib.items() if k not in ("name", "value"))
        lines.append(f"  Based on: {base.get('name', '?')} ({base.get('value', '?')})" + (f" {extra}" if extra else ""))
    opts = elem.find("Options")
    if opts is not None:
        modes = {"browseMode": "Browse", "findMode": "Find", "previewMode": "Preview"}
        parts = [f"{modes.get(k, k)} {_bool_flag(v) if v in ('True', 'False') else v}" for k, v in opts.attrib.items()]
        lines.append("  Modes: " + (" · ".join(parts) if parts else "(none)"))
        if (opts.text or "").strip() or len(opts):
            lines.extend(xml_lines(opts, "    ", skip=skip)[1:] or [f"    {(opts.text or '').strip()}"])
    comment = (elem.findtext("Comment") or "").strip()
    if comment:
        lines.append("  Comment:")
        lines.extend(f"    {ln}" for ln in comment.splitlines())
    for c in elem:
        if c.tag in _MENU_CONSUMED:
            continue
        if c.tag == "TagList" and not len(c) and not (c.text or "").strip():
            continue
        lines.extend(xml_lines(c, "  ", skip=skip))

    lines.append(f"  Items ({count}):")
    if item_list is not None:
        for k, v in item_list.attrib.items():
            if k != "membercount":
                lines.append(f"    {k}: {v}")
        for item in item_list:
            if item.tag != "CustomMenuItem":
                lines.extend(xml_lines(item, "    ", skip=skip))
                continue
            idx = item.get("index", "?")
            cmd = item.find("Command")
            ref = item.find("CustomMenuReference")
            if item.get("isSeparatorItem") == "True":
                head = "——  separator"
            elif ref is not None:
                head = f"▶ Submenu: {ref.get('name', '?')}" + (f" (ID {ref.get('id')})" if ref.get("id") else "")
            elif cmd is not None:
                head = f"{cmd.get('name', '?')}" + (f"  [command {cmd.get('id')}]" if cmd.get("id") else "")
            else:
                head = "(no command)"
            lines.append(f"    [{idx}] {head}")
            if cmd is not None and ref is not None:
                lines.append(f"        Command: {cmd.get('name', '?')} [command {cmd.get('id', '?')}]")
            for k, v in item.attrib.items():
                if k in ("hash", "index", "isSeparatorItem"):
                    continue
                if k == "isSubMenuItem" and v == ("True" if ref is not None else "False"):
                    continue
                lines.append(f"        {k}: {v}")
            lines.extend(_menu_install(item, "        ", name_map))
            sc = item.find("Shortcut")
            if sc is not None:
                lines.append(f"        Shortcut: {_shortcut_text(sc)}")
            ov = item.find("Override")
            if ov is not None:
                on = [k for k, v in ov.attrib.items() if v == "True"]
                other = [f"{k}={v}" for k, v in ov.attrib.items() if v not in ("True", "False")]
                if on or other:
                    lines.append("        Overrides: " + ", ".join(on + other))
                for c in ov:
                    lines.extend(xml_lines(c, "          ", skip=skip))
            for c in item:
                if c.tag in _MENU_ITEM_CONSUMED:
                    continue
                lines.extend(xml_lines(c, "        ", skip=skip))

    return RenderedItem(name=name, summary=summary, body="\n".join(lines), xml_str=xml_str)


def render_account(name: str, xml_str: str, **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    acct_type = elem.get("type", "Unknown")
    enabled   = elem.get("enable", "True") == "True"
    desc      = (elem.findtext("Description") or "").strip()
    priv_ref  = elem.find("PrivilegeSetReference")
    priv_name = priv_ref.get("name", "") if priv_ref is not None else ""

    status  = "Enabled" if enabled else "Disabled"
    summary = f"{name}  [{acct_type}]  {status}"

    lines = [
        f"  Type:          {acct_type}",
        f"  Status:        {status}",
    ]
    if priv_name:
        lines.append(f"  Privilege set: {priv_name}")
    if desc:
        lines.append(f"  Description:   {desc}")

    return RenderedItem(name=name, summary=summary, body="\n".join(lines), xml_str=xml_str)


def render_external_data_source(name: str, xml_str: str, **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    src_type = elem.get("type", "Unknown")
    summary  = f"{name}  [{src_type}]"
    lines    = [f"  Type: {src_type}"]

    if src_type == "FileMaker":
        raw_path = (elem.findtext("File/UniversalPathList") or "").strip()
        paths = [p.strip() for p in raw_path.splitlines() if p.strip()]
        if len(paths) == 1:
            lines.append(f"  File: {paths[0]}")
        elif len(paths) > 1:
            lines.append(f"  Files ({len(paths)}):")
            for p in paths:
                lines.append(f"    {p}")

    elif src_type == "ODBC":
        odbc = elem.find("ODBC")
        if odbc is not None:
            auth = odbc.find("Authentication")
            if auth is not None:
                auth_type = auth.get("type", "")
                username  = auth.get("UserName", "").strip('"')
                if auth_type:
                    lines.append(f"  Auth: {auth_type}")
                if username:
                    lines.append(f"  Username: {username}")
                # Password intentionally not shown
            filt = odbc.find("Filter")
            if filt is not None:
                exposed = [
                    label for attr, label in [
                        ("tables",      "Tables"),
                        ("views",       "Views"),
                        ("systemTable", "System tables"),
                    ]
                    if filt.get(attr) == "True"
                ]
                if exposed:
                    lines.append(f"  Expose: {', '.join(exposed)}")
                for attr, label in [
                    ("catalogName", "Catalog filter"),
                    ("schemaName",  "Schema filter"),
                    ("tableName",   "Table filter"),
                ]:
                    val = filt.get(attr, "").strip()
                    if val:
                        lines.append(f"  {label}: {val}")

    return RenderedItem(name=name, summary=summary, body="\n".join(lines), xml_str=xml_str)


_DISPLAY_NAMES_STATE = {"True": "enabled", "False": "disabled"}


def _field_metadata_lines(elem, name_map: "dict | None" = None) -> list:
    """Annotation and display-name calculation, complete (packet 1478-10).

    Nearly every exported field carries an empty `<Annotation>` and `<DisplayNames enable="False">`;
    that default form renders nothing, so the absence of these lines IS the default state and
    unchanged fields keep identical stored text. The display-name `<Calculation>` is read only as a
    direct child of `<DisplayNames>` — it is never the field's own formula."""
    out: list = []
    ann = elem.find("Annotation/Text")
    if ann is not None and (ann.text or "").strip():
        out.append("  Annotation:")
        out.append("    " + _full_formula(ann.text, "    "))
    dn = elem.find("DisplayNames")
    if dn is None:
        return out
    enable = dn.get("enable")
    calc = dn.find("Calculation")
    if enable == "False" and calc is None:
        return out
    out.append("  Display names: " + _DISPLAY_NAMES_STATE.get(enable, f"enable={enable!r}"))
    if calc is not None:
        t = calc.find("Text")
        text = t.text if t is not None else calc.text
        out.append("  Display names formula:")
        out.append("    " + _full_formula(_resolve_addon_uuids(text or "", name_map), "    "))
    return out


def render_field(name: str, xml_str: str, **kwargs) -> RenderedItem:
    name_map = kwargs.get("name_map")
    if not xml_str:
        return RenderedItem(name=name, summary=name, body="(no detail)", xml_str=xml_str)
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    data_type  = elem.attrib.get("dataType", "") or elem.attrib.get("datatype", "")
    field_type = elem.attrib.get("fieldType") or elem.attrib.get("fieldtype", "Normal")
    comment    = elem.attrib.get("comment", "").strip()

    type_label = data_type if field_type == "Normal" else f"{data_type} ({field_type})"
    summary    = f"{name}  [{type_label}]" if type_label else name
    lines      = []

    if type_label:
        lines.append(f"  Type: {type_label}")
    if comment:
        lines.append(f"  Comment: {comment}")

    # Calculated field formula
    if field_type == "Calculated":
        formula = _calc_text(elem, name_map)
        if formula:
            lines.append("")
            lines.append("  Formula:")
            for fline in formula.strip().splitlines():
                lines.append(f"    {fline}")

    # Summary field
    if field_type == "Summary":
        st_elem = elem.find("SummaryType")
        if st_elem is not None:
            stype = st_elem.get("value") or st_elem.get("type", "?")
            fref = st_elem.find("FieldReference")
            if fref is not None:
                src = _field_ref_label(fref)
                lines.append(f"  Summary: {stype} {src}")
            else:
                lines.append(f"  Summary type: {stype}")

    # Auto-enter — driven by AutoEnter@type (the boolean-attr reads were dead code; FM
    # encodes the kind in `type`: SerialNumber / Calculated / Looked_up / Creation* /
    # Modification* / ConstantData …), with serial / calc / lookup detail.
    auto = elem.find("AutoEnter")
    if auto is not None:
        atype = auto.get("type", "")
        if atype == "SerialNumber":
            sn = auto.find("SerialNumber")
            nv = sn.get("nextvalue", "") if sn is not None else ""
            inc = sn.get("increment", "") if sn is not None else ""
            detail = (f" (next {nv}{', increment ' + inc if inc and inc != '1' else ''})"
                      if nv else "")
            lines.append(f"  Auto-enter: serial number{detail}")
        elif atype == "Calculated":
            formula = _calc_text(auto, name_map)
            if formula:
                lines.append("")
                lines.append("  Auto-enter formula:")
                for fline in formula.strip().splitlines():
                    lines.append(f"    {fline}")
            else:
                lines.append("  Auto-enter: calculated")
        elif atype == "Looked_up":
            fref = auto.find(".//FieldReference")
            lines.append(f"  Auto-enter lookup: {_field_ref_label(fref)}"
                         if fref is not None else "  Auto-enter: looked-up value")
        elif atype in _AUTO_ENTER_LABELS:
            lines.append(f"  Auto-enter: {_AUTO_ENTER_LABELS[atype]}")
        else:
            # Drift fallback: a form that used boolean attributes instead of @type.
            parts = [lbl for a, lbl in _AUTO_ENTER_BOOL_FALLBACK if auto.get(a) == "True"]
            if parts:
                lines.append(f"  Auto-enter: {', '.join(parts)}")

    # Validation — notEmpty / unique / existing are ATTRS on <Validation> in FM 2.2.3.0
    # (the child-element reads were dead code); _vflag also accepts the child form so a
    # version difference can't silently drop validation. Value list, max size, strict,
    # and the validation calc are children.
    validation = elem.find("Validation")
    if validation is not None:
        v_parts: list = []
        if _vflag(validation, "notEmpty", "NotEmpty"):
            v_parts.append("not empty")
        if _vflag(validation, "unique", "Unique"):
            v_parts.append("unique")
        if _vflag(validation, "existing", "Existing"):
            v_parts.append("existing value")
        vl_ref = validation.find("ValueListReference")
        if vl_ref is not None:
            v_parts.append(f"in value list '{vl_ref.get('name', '?')}'")
        maxsize = validation.find("MaximumSize")
        if maxsize is not None:
            sz = maxsize.get("value") or (maxsize.text or "").strip() or "?"
            v_parts.append(f"max {sz} chars")
        v_calc = _calc_text(validation, name_map)
        if v_calc:
            v_parts.append("by calculation")
        if v_parts:
            is_strict = validation.find("Strict") is not None or validation.get("strict") == "True"
            strict = " (strict)" if is_strict else ""
            lines.append(f"  Validation: {', '.join(v_parts)}{strict}")
            if v_calc:
                lines.append("  Validation formula:")
                for fline in v_calc.strip().splitlines():
                    lines.append(f"    {fline}")

    # Field storage options — these live on the <Storage> child (not the Field
    # element), with FM's own attribute names. Reading them off Field (the old code)
    # was silently dead, so a field's actual *nature* never rendered. The unstored-
    # calc flag is load-bearing: an unstored calc can't be indexed, found, or used as
    # a relationship match key, and recomputes on every access.
    storage = elem.find("Storage")
    if storage is not None:
        if storage.get("global") == "True":
            lines.append("  Storage: Global (per-session, not stored on disk)")
        if field_type == "Calculated":
            lines.append("  Storage: " + (
                "Stored (indexable)" if storage.get("storeCalculationResults") == "True"
                else "Unstored (recomputed on access — not indexable / can't be a match field)"))
        index = storage.get("index", "")
        if index and index != "None":
            lines.append(f"  Indexing: {index}")
        elif storage.get("autoIndex") == "True":
            lines.append("  Indexing: None (auto-created on demand)")
        reps = storage.get("maxRepetitions", "")
        if reps and reps not in ("", "1"):
            lines.append(f"  Repetitions: {reps}")

    lines.extend(_field_metadata_lines(elem, name_map))

    body = "\n".join(lines) if lines else "  (no detail)"
    return RenderedItem(name=name, summary=summary, body=body, xml_str=xml_str)


#: The object block is PERSISTED in `ArtifactItem.rendered_text`, which search and the saved Diff read,
#: so binding/action lines and names are complete (packet 1478): a line or character cap here was an
#: indexing and change-detection limit. Size is bounded by meaning, not object count — lines are
#: deduplicated, geometry is never rendered. Only the type-count summary is capped; it drops no binding.
_OBJ_MAX_TYPES = 8        # distinct type labels before an `other` remainder


def _one_line(text: str) -> str:
    """Collapse embedded newlines/control whitespace — a calculation must not break the block."""
    return " ".join((text or "").split())


def _layout_object_lines(xml_str: str) -> list:
    """What is ON the layout (packet 1339): every unique meaningful binding/action, in full (1478).

    `render_layout` used to read only layout-LEVEL metadata — context table, width, hidden, parts,
    menu set, theme, triggers, margins — and never `PartsList`. So `(no detail)` did not mean "nothing
    on this layout", it meant "no width or theme", and the 3,060 layouts that DID render said nothing
    about their content either.

    Geometry is deliberately absent: bounds, options, hide/conditional formulas belong to the
    wireframe and the Diff/AI views, and duplicating them here would inflate every stored artifact.
    """
    from corpusfm.core.layout_objects import scan_layout_objects
    scan = scan_layout_objects(xml_str)
    if scan.parse_error:
        return []
    if not scan.objects:
        # An UNKNOWN-ONLY layout is not an empty one. Returning [] here let a layout whose every
        # object is an unrecognised form render "(no detail)" — the exact confident-empty answer this
        # block exists to prevent (found by Codex review, 2026-08-26).
        if scan.unexamined:
            kinds = ", ".join(sorted({u["tag"] for u in scan.unexamined})[:3])
            return [f"  Object analysis incomplete: {len(scan.unexamined)} unrecognized ({kinds})"]
        return []

    lines = ["  Objects: %d" % len(scan.objects)]
    counts = Counter(o.type or "?" for o in scan.objects)
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    shown, remainder = ordered[:_OBJ_MAX_TYPES], ordered[_OBJ_MAX_TYPES:]
    parts = [f"{t} {n}" for t, n in shown]
    if remainder:
        parts.append(f"other {sum(n for _, n in remainder)}")
    lines.append("    " + ", ".join(parts))

    #: Deduplicated by rendered line, first-seen order, so 100 repeated fields render once.
    seen: set = set()
    details: list = []
    for o in scan.objects:
        for text in _object_detail_lines(o):
            if text not in seen:
                seen.add(text)
                details.append(text)
    for text in details:
        lines.append("    " + text)
    if scan.unexamined:
        kinds = ", ".join(sorted({u["tag"] for u in scan.unexamined})[:3])
        lines.append(f"    Object analysis incomplete: {len(scan.unexamined)} unrecognized ({kinds})")
    return lines


def _object_detail_lines(o) -> list:
    """The bindings and actions that carry MEANING for one object. Geometry is not meaning."""
    out: list = []
    if o.field:
        out.append(f"field {_one_line(f'{o.field_to}::{o.field}' if o.field_to else o.field)}")
    if o.to and not o.field:
        out.append(f"{_one_line(o.type)} context {_one_line(o.to)}")
    if o.script:
        out.append(f"{_one_line(o.type)} runs {_one_line(o.script)}")
    for act in (o.actions or []):
        target = act.get("layout") or act.get("to") or act.get("script")
        if act.get("dynamic") or not target:
            out.append(f"{_one_line(act.get('step', '?'))} → (computed)")
        else:
            out.append(f"{_one_line(act.get('step', '?'))} → {_one_line(target)}")
    return out


#: Chart and calculated-icon formulas are rendered COMPLETE — every calculation, every character, its
#: own line breaks (packet 1478-05). This text is what search and the saved Diff read, so a cap here
#: was an indexing and change-detection limit, not a display one; the Explorer bounds display instead.
_CHART_OBJECT_TAGS = ("LayoutObject", "LayoutObjectReference")


def _full_formula(text: str, indent: str) -> str:
    """A formula exactly as exported, its continuation lines indented under the block."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return ("\n" + indent).join(lines)


def _chart_path(calc, chart, parent_of: dict) -> str:
    """Element names from the chart down to this calculation, `Calculation` wrappers dropped.

    Built from the export's own element names rather than a guessed vocabulary: the chart grammar was
    measured only in aggregate (titles, series, axes, labels…), so naming its parts here would be
    inventing them."""
    parts: list = []
    node = parent_of.get(calc)
    while node is not None and node is not chart:
        if node.tag != "Calculation":
            parts.append(node.tag)
        node = parent_of.get(node)
    return " › ".join(reversed(parts)) or "Chart"


def _chart_lines(elem, name_map: "dict | None" = None) -> list:
    """Chart calculations, which FileMaker exports from 26.1.1 on (packet 1476).

    Up to 26.0.x every chart exported as an empty `<Chart />`; 26.1.1 exports the full configuration.
    Its calculations — titles, series, axis and label formulas — are rendered so they reach search and
    the saved Diff. The block is LABELLED as newly exported content, so a cross-version comparison
    reads as an addition, not a change of design. The rest of the configuration (type, formats,
    scales, styles) stays in the layout XML and is reported as a projection limit."""
    lines: list = []
    seen: set = set()
    for obj in elem.iter():
        if obj.tag not in _CHART_OBJECT_TAGS or obj.get("type") != "Chart":
            continue
        chart = next((c for c in obj.iter("Chart") if len(c)), None)
        if chart is None:
            continue
        parent_of = {child: parent for parent in chart.iter() for child in parent}
        formulas: list = []
        for calc in chart.iter("Calculation"):
            text_el = calc.find("Text")
            if text_el is None or not (text_el.text or "").strip():
                continue
            formula = _full_formula(_resolve_addon_uuids(text_el.text, name_map), " " * 8)
            formulas.append(f"{_chart_path(calc, chart, parent_of)}: {formula}")
        label = _one_line(obj.get("name", "")) or "(unnamed)"
        if not lines:
            lines.append("  Chart configuration (exported by FileMaker 26.1.1 or later):")
        lines.append(f"    Chart {label}: {len(formulas)} calculation(s)")
        for text in formulas:
            if text not in seen:
                seen.add(text)
                lines.append(f"      {text}")
    return lines


def _svg_icon_calc_lines(elem, name_map: "dict | None" = None) -> list:
    """Calculated SVG icons, which FileMaker exports from 26.1.1 on (packet 1478-01).

    A button whose icon is computed carries `<IconData><SVGCalc><Calculation><Text>`. Its formula is
    rendered in full, like the chart block, so it reaches search and the saved Diff. A static or
    library icon has no SVGCalc and contributes nothing, so existing layouts render unchanged."""
    lines: list = []
    seen: set = set()
    for obj in elem.iter():
        if obj.tag not in _CHART_OBJECT_TAGS:
            continue
        for svg in obj.findall("./*/IconData/SVGCalc"):
            text_el = svg.find("Calculation/Text")
            if text_el is None or not (text_el.text or "").strip():
                continue
            formula = _full_formula(_resolve_addon_uuids(text_el.text, name_map), " " * 6)
            who = _one_line(obj.get("name", "")) or f"id {obj.get('id', '?')}"
            text = f"{_one_line(obj.get('type', '') or 'Object')} {who}: {formula}"
            if text in seen:
                continue
            seen.add(text)
            if not lines:
                lines.append("  Calculated icons:")
            lines.append(f"    {text}")
    return lines


#: `Field/Options` bit for "show clipped-content indicator", grounded on 26.1.1 by one developer-confirmed
#: positive (the indicator is on for an Edit Box that sets this bit) plus a measured difference: a second
#: Edit Box on the same field clears it and differs by this bit alone. That second box's UI-off state was
#: not confirmed. Scoped to Edit Box (Checkbox Sets also carry the bit, unconfirmed)
#: and to schema 2.3.0.1+ (an older export carrying the bit is unmeasured).
_CLIPPED_INDICATOR_BIT = 0x800000
_CLIPPED_INDICATOR_MIN_SCHEMA = (2, 3, 0, 1)


def _schema_at_least(schema_version: str, floor: tuple) -> bool:
    try:
        return tuple(int(p) for p in (schema_version or "").split(".")) >= floor
    except ValueError:
        return False


def _clipped_indicator_lines(elem) -> list:
    lines: list = []
    for obj in elem.iter("LayoutObject"):
        if obj.get("type") != "Edit Box":
            continue
        field = obj.find("Field")
        opts = field.find("Options") if field is not None else None
        try:
            on = opts is not None and int((opts.text or "").strip()) & _CLIPPED_INDICATOR_BIT
        except ValueError:
            continue
        if not on:
            continue
        fr = field.find("FieldReference")
        to = fr.find("TableOccurrenceReference") if fr is not None else None
        target = ""
        if fr is not None:
            target = f"{to.get('name', '') if to is not None else ''}::{fr.get('name', '')}"
        # Untruncated: this block is what search and the saved Diff read.
        who = obj.get("name", "") or f"id {obj.get('id', '?')}"
        if not lines:
            lines.append("  Clipped-content indicator:")
        lines.append(f"    Edit Box {who}" + (f": {target}" if target else ""))
    return lines


def render_layout(name: str, xml_str: str, name_map: "dict | None" = None,
                  schema_version: str = "", **_) -> RenderedItem:
    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)

    width  = elem.attrib.get("width", "")
    lines  = []

    ctx_ref = elem.find("TableOccurrenceReference")
    if ctx_ref is not None:
        ctx_name = ctx_ref.attrib.get("name", "")
        if ctx_name:
            lines.append(f"  Context table: {ctx_name}")

    if width:
        lines.append(f"  Width: {width} px")

    opts = elem.find("Options")
    if opts is not None and opts.attrib.get("hidden") == "True":
        lines.append("  Hidden: Yes")

    parts = elem.find("PartsList")
    if parts is not None:
        count = parts.attrib.get("membercount", "")
        if count:
            lines.append(f"  Parts: {count}")

    menu_set = elem.find("MenuSet")
    if menu_set is not None:
        ms_name = menu_set.attrib.get("name", "").strip()
        if ms_name:
            lines.append(f"  Menu set: {ms_name}")

    theme_ref = elem.find("LayoutThemeReference")
    if theme_ref is not None:
        t_name = theme_ref.attrib.get("name", "").strip()
        if t_name:
            lines.append(f"  Theme: {t_name}")

    triggers = elem.find("ScriptTriggers")
    if triggers is not None:
        for trig in triggers.findall("ScriptTrigger"):
            event = trig.get("action") or trig.get("name") or trig.get("event", "?")
            active = trig.get("active", trig.get("enable", "True")) != "False"
            sr = trig.find("ScriptReference")
            script_name = sr.get("name", "?") if sr is not None else "?"
            disabled = " (disabled)" if not active else ""
            lines.append(f"  Trigger {event}: {script_name}{disabled}")

    margins = elem.find("FixedMargins")
    if margins is not None:
        t = margins.attrib.get("top", "")
        r = margins.attrib.get("right", "")
        b = margins.attrib.get("bottom", "")
        l = margins.attrib.get("left", "")
        if any([t, r, b, l]):
            lines.append(f"  Fixed margins: top={t}  right={r}  bottom={b}  left={l}")

    lines.extend(_layout_object_lines(xml_str))
    lines.extend(_chart_lines(elem, name_map))
    lines.extend(_svg_icon_calc_lines(elem, name_map))
    if _schema_at_least(schema_version, _CLIPPED_INDICATOR_MIN_SCHEMA):
        lines.extend(_clipped_indicator_lines(elem))

    body = "\n".join(lines) if lines else "  (no detail)"
    return RenderedItem(name=name, summary=name, body=body, xml_str=xml_str)


def render_base_directory(name: str, xml_str: str, **_) -> RenderedItem:
    """Render a BaseDirectoryCatalog / BaseDirectory entry (installed addon / path alias)."""
    import posixpath as _pp
    raw_path = name.rstrip("/")
    # Extract a readable label from the last path component (strip extension)
    last = _pp.basename(raw_path.replace("\\", "/")) or raw_path
    label = last.rsplit(".", 1)[0] if "." in last else last
    summary = label or raw_path

    try:
        elem = _parse(xml_str)
    except ET.ParseError:
        return RenderedItem(name=name, summary=summary, body="(parse error)", xml_str=xml_str)

    source_uuid = elem.findtext("SourceUUID", "").strip()
    lines = [f"  Path: {raw_path}"]
    if source_uuid:
        lines.append(f"  Package UUID: {source_uuid}")

    return RenderedItem(name=name, summary=summary, body="\n".join(lines), xml_str=xml_str)


def render_library(name: str, xml_str: str, **_) -> RenderedItem:
    """Render a LibraryCatalog / BinaryData entry — one Asset Catalog image (packet 1478).

    Metadata and a SHA-256 of every stream's encoded text; the image payload is never decoded here
    and never copied into the text. The summary line is the asset's label (decoded file name + id)."""
    from corpusfm.core.assets import asset_metadata, summary_lines
    meta = asset_metadata(xml_str)
    if any(p.startswith("source XML does not parse") for p in meta.problems):
        return RenderedItem(name=name, summary=name, body="(parse error)", xml_str=xml_str)
    return RenderedItem(name=name, summary=meta.label, body="\n".join(summary_lines(meta)),
                        xml_str=xml_str)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

_FOLDER_SECTIONS = frozenset({
    "ScriptCatalog",
    "LayoutCatalog",
    "CustomFunctionsCatalog",
})

_SEPARATOR_SECTIONS = frozenset({
    "LayoutCatalog",
})

_RENDERERS = {
    "AccountsCatalog":             render_account,
    "BaseDirectoryCatalog":        render_base_directory,
    "LibraryCatalog":              render_library,
    "BaseTableCatalog":            render_basetable,
    "CustomFunctionsCatalog":      render_custom_function,
    "CustomMenuCatalog":           render_custom_menu,
    "ExternalDataSourceCatalog":   render_external_data_source,
    "FieldsForTables":             render_field,
    "LayoutCatalog":               render_layout,
    "RelationshipCatalog":         render_relationship,
    "TableOccurrenceCatalog":      render_table_occurrence,
    "ThemeCatalog":                render_theme,
    "ValueListCatalog":            render_value_list,
    "PrivilegeSetsCatalog":        render_privilege_set,
    "ExtendedPrivilegesCatalog":   render_extended_privilege,
}


def render_section_item(
    section_key: str,
    name: str,
    xml_str: str,
    **kwargs,
) -> RenderedItem:
    """Dispatch to the appropriate renderer for a catalog section item.

    Folder items (isFolder='True') in Script/Layout/CustomFunction catalogs are
    rendered as folders regardless of section. Separator items (isSeparatorItem='True')
    in LayoutCatalog are rendered as separators. Extra kwargs (e.g. calc_xml_str
    for CustomFunctions) are forwarded to the section-specific renderer.
    """
    if section_key in _SEPARATOR_SECTIONS and is_separator(xml_str):
        return render_separator(name, xml_str)
    if section_key in _FOLDER_SECTIONS and is_folder(xml_str):
        return render_folder(name, xml_str)
    renderer = _RENDERERS.get(section_key)
    if renderer is None:
        return RenderedItem(name=name, summary=name, body="", xml_str=xml_str)
    return renderer(name, xml_str, **kwargs)
