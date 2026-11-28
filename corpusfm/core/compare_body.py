"""The text two snapshots of one item are compared by (packet 1478).

For the catalogs whose readable projection changed or depends on render version, the text is derived
from the item's RETAINED source with the CURRENT code, on both sides — so an artifact stored by an
older renderer compares exactly like a fresh one, and only a change in the source shows:

* LibraryCatalog — every stream digest and metadata line (`assets.compare_text`).
* ScriptCatalog — the script re-rendered from its ScriptCatalog + StepsForScripts source (stored
  text when no step source is retained), plus a
  "Script options" block from the Script element's <Options> (every attribute and its value).
* CustomMenuCatalog / ThemeCatalog — re-rendered from source by the current renderer.
* FileSettings — re-rendered from source; a secret carries a per-process comparison fingerprint.

Every other catalog compares its stored rendered_text. Nothing here is stored.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from corpusfm.core import safe_xml as ET

_SOURCE_RENDERED = frozenset({"CustomMenuCatalog", "ThemeCatalog"})


@dataclass(frozen=True)
class CompareContext:
    schema_version: str = ""
    is_addon: bool = False
    name_map: dict = field(default_factory=dict, hash=False, compare=False)


def context_for(artifact) -> CompareContext:
    if artifact is None:
        return CompareContext()
    t = getattr(getattr(artifact, "type", None), "value", getattr(artifact, "type", ""))
    nm = getattr(artifact, "_name_map", None) or getattr(artifact, "name_map", None) or {}
    return CompareContext(schema_version=getattr(artifact.provenance, "catalog_version", "") or "",
                          is_addon=(t == "AddonXML"), name_map=dict(nm))


_OPTION_LABELS = {
    "runwithfullaccess": "Run with full access privileges",
    "hidden": "Hidden from Scripts menu",
    "access": "Access",
    "SiriShortcutVisible": "Siri shortcut visible",
    "compatibility": "Compatibility",
}


def script_option_lines(script_xml: str) -> list[str]:
    """Every attribute and the value of a Script element's <Options>, labelled where known and
    verbatim otherwise. Absent <Options> is said, so its appearance is a visible change too."""
    try:
        el = ET.fromstring(script_xml)
    except ET.ParseError:
        return ["--- Script options ---", "(source XML does not parse)"]
    opts = el.find("Options")
    out = ["--- Script options ---"]
    if opts is None:
        out.append("(no Options element)")
        return out
    for k, v in opts.attrib.items():
        label = _OPTION_LABELS.get(k, k)
        shown = {"True": "Yes", "False": "No"}.get(v, v) if k in _OPTION_LABELS else v
        out.append(f"{label}: {shown}")
    text = (opts.text or "").strip()
    if text:
        out.append(f"Options value: {text}")
    from corpusfm.core.file_settings import xml_lines
    for c in opts:
        out.extend(xml_lines(c, ""))
    return out


def _is_object(item) -> bool:
    from corpusfm.core.comparator import item_kind
    return not item.is_folder and item_kind(item) == "object"


def _source(item, catalog: str) -> str:
    for s in getattr(item, "xml_sources", None) or []:
        if s.catalog == catalog:
            return s.xml
    return ""


def compare_body(item, ctx: "CompareContext | None" = None) -> str:
    ctx = ctx or CompareContext()
    sec = item.section
    if sec == "LibraryCatalog":
        from corpusfm.core.assets import compare_text
        return compare_text(item)
    if sec == "FileSettings":
        from corpusfm.core import file_settings as fs
        text = fs.item_text(item, for_compare=True)
        return _named(text, ctx)
    srcs = getattr(item, "xml_sources", None) or []
    if not srcs or not _is_object(item):
        return item.rendered_text or ""
    if sec == "ScriptCatalog":
        primary = _source(item, "ScriptCatalog") or srcs[0].xml
        steps = _source(item, "StepsForScripts")
        if steps:
            from corpusfm.ingestion.pipeline import assemble_rendered_text
            text = assemble_rendered_text(
                sec, item.name, primary, steps_xml=steps,
                is_addon=ctx.is_addon, name_map=ctx.name_map or None, schema_version=ctx.schema_version)
        else:
            # No step source retained (a script without steps): its stored text is just its label.
            text = item.rendered_text or ""
        return text + "\n" + "\n".join(script_option_lines(primary))
    if sec in _SOURCE_RENDERED:
        from corpusfm.ingestion.pipeline import assemble_rendered_text
        return assemble_rendered_text(sec, item.name, srcs[0].xml, is_addon=ctx.is_addon,
                                      name_map=ctx.name_map or None, schema_version=ctx.schema_version)
    return item.rendered_text or ""


def _named(text: str, ctx: CompareContext) -> str:
    if ctx.is_addon and ctx.name_map:
        from corpusfm.ingestion.pipeline import _apply_name_map
        return _apply_name_map(text, ctx.name_map)
    return text
