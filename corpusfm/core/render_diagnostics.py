"""Render-layer diagnostics — the signals the gap analyzer can't see.

The gap analyzer catches INGEST-structure problems (unknown step IDs, unmapped
catalogs). This module catches RENDER problems: an addon reference that didn't
resolve, a known step that rendered empty because its xpath missed, and errors
that were caught-and-degraded rather than surfaced. The results feed the
Explorer About panel (and the CompletenessProfile) so a bad render is VISIBLE
instead of looking fine.

Deterministic from the artifact's own data (rendered_text + step XML), so the
pipeline bakes it at ingest AND the Explorer can recompute it fresh for an
artifact stored before this existed.
"""
from __future__ import annotations

import re as _re
from corpusfm.core import safe_xml as ET

# An addon reference that survived name resolution: com.fmi.<segments>.<32hex>.
# Its presence in RENDERED (post-resolution) text means a name was never found.
_UNRESOLVED_RE = _re.compile(r"com\.fmi\.[A-Za-z.]+\.[0-9A-Fa-f]{32}")

_CAP = 200  # max entries kept per list; the rest are summarised, never silently dropped


def _cap(items: list) -> list:
    if len(items) <= _CAP:
        return items
    return items[:_CAP] + [f"… +{len(items) - _CAP} more"]


def scan_unresolved_in_render(items, is_addon: bool) -> list:
    """Items whose rendered_text still carries an unresolved addon UUID reference.

    Only meaningful for addons (SaveAsXML has no UUID references). Each entry is
    'ItemName — ref1, ref2 …' so the About panel can point at the exact object.
    """
    if not is_addon:
        return []
    out: list = []
    for it in items:
        if getattr(it, "is_folder", False):
            continue
        refs = _UNRESOLVED_RE.findall(it.rendered_text or "")
        if refs:
            uniq = list(dict.fromkeys(refs))
            shown = ", ".join(uniq[:3]) + (" …" if len(uniq) > 3 else "")
            out.append(f"{it.name} — {shown}")
    return _cap(out)


def _step_has_real_content(step: ET.Element) -> bool:
    """True if the step carries param INPUT the renderer should have surfaced:
    a non-empty <Calculation>/<Text> or a *Reference with a name. (Animation /
    empty markers don't count — a blank render of those is legitimate.)"""
    pv = step.find("ParameterValues")
    if pv is None:
        return False
    for t in pv.iter("Text"):
        if (t.text or "").strip():
            return True
    for el in pv.iter():
        if el.tag.endswith("Reference") and (el.get("name") or "").strip():
            return True
    return False


def scan_empty_renders(items, schema_version: str, *, _catalogs=None) -> list:
    """Script steps that HAVE parameter content in the XML but rendered all-empty.

    The signal a renderer xpath missed a target — e.g. a 'Go to Layout' specified
    by calculation rendering 'Go to Layout [ "" ]'. Each entry is
    'ScriptName — step N (StepName)'. Conservative: only fires when the catalog
    expects params, the step XML has real input, and EVERY extracted value is empty.
    """
    from corpusfm.core.rendering.catalog import load_catalog
    from corpusfm.core.rendering.step_renderer import _extract_params
    try:
        catalog, _ = (_catalogs.load(schema_version) if _catalogs is not None
                      else load_catalog(schema_version))
    except Exception:
        return []
    out: list = []
    for it in items:
        if it.section != "ScriptCatalog" or getattr(it, "is_folder", False):
            continue
        steps_xml = next((s.xml for s in it.xml_sources if s.catalog == "StepsForScripts"), "")
        if not steps_xml:
            continue
        try:
            root = ET.fromstring(steps_xml)
        except ET.ParseError:
            continue
        for idx, step in enumerate(root.iter("Step"), start=1):
            try:
                sid = int(step.get("id", "-1"))
            except ValueError:
                continue
            entry = catalog.get(sid)
            if not entry or not entry.get("params"):
                continue
            if not _step_has_real_content(step):
                continue
            vals = _extract_params(step, entry["params"], single_line=False)
            if vals and all(not (v or "").strip() for v in vals.values()):
                out.append(f"{it.name} — step {idx} ({step.get('name', '?')})")
    return _cap(out)


#: A <Chart> that has child content. FileMaker up to 26.0.x exports every chart as an empty
#: `<Chart />`; 26.1.1 exports the full configuration (packet 1476).
_CONFIGURED_CHART_RE = _re.compile(r"<Chart\b[^>]*(?<!/)>\s*<(?!/Chart\b)")
_TABLE_VIEW_RE = _re.compile(r"<TableView\b")
_TYPED_TABLE_VIEW_COLUMN_RE = _re.compile(r"<TableViewLayoutObject\b[^>]*\btype=\"")


def projection_limits(result) -> list:
    """Source surfaces CORPUSfm keeps but does not project into rendered text, search or Diff.

    A capability statement, not a gap: each entry names a surface that is present in THIS file and
    where it still lives. Mapping a surface removes its entry (packet 1476 — partial understanding
    is a bounded, visible limit, never a schema-wide rejection and never a silent omission)."""
    layouts = (getattr(result, "section_xml", None) or {}).get("LayoutCatalog", {}) or {}
    charts = chart_layouts = table_view_layouts = typed_layouts = 0
    for xml in layouts.values():
        if not xml:
            continue
        n = len(_CONFIGURED_CHART_RE.findall(xml))
        if n:
            charts += n
            chart_layouts += 1
        if _TABLE_VIEW_RE.search(xml):
            table_view_layouts += 1
            if _TYPED_TABLE_VIEW_COLUMN_RE.search(xml):
                typed_layouts += 1
    out: list = []
    if charts:
        out.append(
            f"Chart settings: {charts} configured chart(s) on {chart_layouts} layout(s). Chart "
            f"calculations are rendered; chart type, formats, scales, legends and styles are in "
            f"the layout XML only.")
    if table_view_layouts:
        typed = (f"; {typed_layouts} declare column control styles, recorded on each column"
                 if typed_layouts else "")
        out.append(
            f"Table-view settings: {table_view_layouts} layout(s) carry table-view state{typed}. "
            f"Columns are listed as TableViewField objects; column display settings, grid, sort, "
            f"parts and row height are in the layout XML only.")
    return out


def scan(items, is_addon: bool, schema_version: str, *, _catalogs=None) -> dict:
    """Deterministic render diagnostics computed from the artifact's own data.

    Returns {"unresolved_in_render": [...], "empty_renders": [...]}. Render ERRORS
    (caught exceptions) are capture-time, not derivable here — the pipeline collects
    those separately and stores them on the profile.
    """
    items = list(items)
    return {
        "unresolved_in_render": scan_unresolved_in_render(items, is_addon),
        "empty_renders": scan_empty_renders(items, schema_version, _catalogs=_catalogs),
    }
