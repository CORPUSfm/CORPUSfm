"""Layout → Theme usage for the Explorer, derived at export time (packet 1478).

A layout's own `LayoutThemeReference` is linked to a retained `ThemeCatalog` item only when the
reference supplies a UUID or an id AND every identity part it supplies — `UUID` (the Theme's `<UUID>`
child), `id`, `name` — matches exactly one retained theme. This is the same rule the Layout design view
uses to choose the theme it draws with, minus the name-only case: a reference carrying only a name is
never linked here (the view may still draw with that theme and says it matched by name only).

No match, more than one, a conflict between parts, an empty or repeated reference: no edge. Nothing here
is persisted; the stored artifact and its `xref_map` are untouched.
"""
from __future__ import annotations

from corpusfm.core import safe_xml as ET
from corpusfm.extensions.export.asset_usage import UsageEdge

EDGE_TYPE = "LayoutTheme"
LAYOUT_SECTION = "LayoutCatalog"
THEME_SECTION = "ThemeCatalog"


def _theme_identity(xml: str) -> tuple[str, str, str] | None:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    if root.tag != "Theme":
        return None
    u = root.find("UUID")
    return (((u.text or "").strip() if u is not None else ""), root.get("id") or "", root.get("name") or "")


def _layout_reference(xml: str) -> tuple[str, str, str] | None:
    """(uuid, id, name) of the layout's own theme reference — exactly one DIRECT child of the root
    `Layout`, as the design view reads it. Text inside CDATA or comments, and nested elements, are not
    references. None when absent, repeated or unreadable."""
    if "LayoutThemeReference" not in xml:
        return None
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    if root.tag != "Layout":
        return None
    refs = [c for c in root if c.tag == "LayoutThemeReference"]
    if len(refs) != 1:
        return None
    el = refs[0]
    return el.get("UUID") or "", el.get("id") or "", el.get("name") or ""


def compute(artifact) -> list:
    themes = []
    for it in artifact.items.values():
        if it.section == THEME_SECTION and it.xml_sources:
            ident = _theme_identity(it.xml_sources[0].xml)
            if ident is not None:
                themes.append((it, ident))
    if not themes:
        return []
    edges = []
    for it in artifact.items.values():
        if it.section != LAYOUT_SECTION or not it.xml_sources:
            continue
        ref = _layout_reference(it.xml_sources[0].xml)
        if ref is None:
            continue
        uuid, rid, name = ref
        if not uuid and not rid:
            continue
        hits = [(t, ti) for t, ti in themes
                if (not uuid or ti[0] == uuid) and (not rid or ti[1] == rid) and (not name or ti[2] == name)]
        if len(hits) != 1:
            continue
        t, ti = hits[0]
        basis = f"exact theme UUID {uuid}" if uuid else f"exact theme id {rid} (the reference has no UUID)"
        edges.append(UsageEdge(it.item_id, it.name, t.item_id, t.name, EDGE_TYPE, "", basis, "explicit"))
    return edges
