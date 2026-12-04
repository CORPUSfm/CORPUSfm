"""Generate a self-contained HTML Explorer for a stored FM snapshot.

Public API:
    generate_explorer_html(inputs: list[Artifact]) -> Path

The returned Path is a temp file; caller opens it with webbrowser.open().
All rendering happens in Python at export time — the HTML is pure display.
"""

from __future__ import annotations

import html as _html  # aliased: `html` is used as a local var name in generate_explorer_html
import hashlib
import json
import tempfile
from collections import defaultdict
from corpusfm.core.instants import browser_time_js, utc_iso
from corpusfm.core import safe_xml as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import corpusfm
from corpusfm.app.sections import SECTION_ORDER
from corpusfm.core import file_settings as _file_settings
from corpusfm.core.compare_body import compare_body as _compare_body, context_for as _compare_context_for

#: Catalogs whose Explorer text is read from the retained source with the current renderer.
_SOURCE_READ_SECTIONS = frozenset({"CustomMenuCatalog", "ThemeCatalog"})
# Custom menu sets get an Explorer page so the references to them can be followed. Explorer-only:
# Diff and the app keep SECTION_ORDER.
_EXPLORER_SECTION_ORDER = [
    *[e for e in SECTION_ORDER if e[0] <= "CustomMenuCatalog"],
    ("CustomMenuSetCatalog", "Custom Menu Sets"),
    *[e for e in SECTION_ORDER if e[0] > "CustomMenuCatalog"],
]
from corpusfm.core.assets import EDGE_TYPE as ASSET_EDGE
from corpusfm.core.assets import SECTION as _ASSET_SECTION
from corpusfm.core.assets import asset_identity_from_xml, asset_metadata
from corpusfm.core.assets import summary_lines as asset_summary_lines
from corpusfm.extensions.export import asset_usage as _asset_usage
from corpusfm.extensions.export import occurrence_usage as _occurrence_usage
from corpusfm.extensions.export import reference_usage as _reference_usage
from corpusfm.extensions.export import theme_usage as _theme_usage
from corpusfm.core.filenames import ensure_fmp12
from corpusfm.core.occurrence_titles import artifact_occurrence_titles
from corpusfm.core.graph_notes import css_color as _note_css_color, read_note  # noqa: F401
from corpusfm.extensions.export.script_embed import script_json
from corpusfm.core.git_formatter._renderer import DEFAULT_LARGE_THRESHOLD, large_marker
from corpusfm.core.layout_objects import extract_layout_objects
from corpusfm.extensions.export.statistics import explorer_statistics, step_facts

if TYPE_CHECKING:
    from corpusfm.artifact import Artifact

_VENDOR_DIR = Path(__file__).parent / "vendor"
_ASSETS_DIR = Path(__file__).parent / "assets"
_LONG_PARAMETER_CHARS = 2000


# ── Data builder ───────────────────────────────────────────────────────────────

def _load_vendor(name: str) -> str:
    p = _VENDOR_DIR / name
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _load_asset(name: str) -> str:
    p = _ASSETS_DIR / name
    content = p.read_text(encoding="utf-8") if p.exists() else ""
    if content.startswith("<?xml"):
        content = content[content.index("?>") + 2:].lstrip()
    return content


def _fmt_ts(ts: str) -> str:
    try:
        d, t = ts.split("_", 1)
        return f"{d} {t[:2]}:{t[2:4]}"
    except Exception:
        return ts


def _render_script_steps(
    step_xml: str,
    schema_version: str,
    *,
    include_display_parts: bool = False,
    _catalogs=None,
) -> tuple[list[dict], str]:
    """Return (steps_list, body_string) for a script.

    steps_list — structured step dicts for interactive rendering in the Explorer.
    body_string — plain text fallback for search indexing and step counting.
    """
    if not step_xml:
        return [], "(no steps)"
    try:
        from corpusfm.core.rendering.step_renderer import render_script
        from corpusfm.core.rendering.catalog import load_catalog
        catalog, _ = (_catalogs.load(schema_version) if _catalogs is not None
                      else load_catalog(schema_version))
        elem = ET.fromstring(step_xml)
        rendered = render_script(elem, catalog, show_hidden=False)
        steps = [
            {
                "one_line":   rs.one_line,
                "full_text":  rs.full_text,
                "depth":      rs.depth,
                "block_id":   rs.block_id,
                "block_role": rs.block_role,
                "disabled":   rs.disabled,
                "partial":    rs.partial,
                "step_id":    rs.step_id,
                "step_name":  rs.step_name,
                **({"display_parts": rs.display_parts} if include_display_parts else {}),
            }
            for rs in rendered
        ]
        body = "\n".join(("// " if rs.disabled else "   ") + rs.full_text for rs in rendered)
        return steps, body
    except Exception as exc:
        return [], f"(render error: {exc})"


_COMMENT_STEP_ID = 89


def _script_search_sources(steps: list[dict], lines: list[str]) -> dict:
    """Split a script's bounded step lines into the two separately searchable sources (packet 1440):
    comment steps (step id 89, enabled or disabled) and every other step with its parameters and
    calculations. Classified by the step's own id — never by the rendered ``#`` or ``//`` prefix.
    An empty comment is a blank line in FileMaker and contributes nothing."""
    comments, other = [], []
    for step, line in zip(steps, lines):
        if step.get("step_id") == _COMMENT_STEP_ID:
            if line.strip() not in ("", "#", "// #"):
                comments.append(line.strip())
        else:
            other.append(line.strip())
    return {"comments": "\n".join(comments), "steps": "\n".join(other)}


def _long_search_refs(steps: list[dict]) -> list[list[str]]:
    """[marker, pool ref] for each pooled long value in a script (packet 1478-05).

    The bounded search sources hold the marker, so the page never carries a second copy of the value;
    the page swaps each marker for its pooled value in memory when it builds the search index, so
    every token of a long parameter is searchable."""
    refs: dict[str, str] = {}
    for step in steps:
        for part in step.get("display_parts") or []:
            if part.get("kind") == "long":
                refs.setdefault(part["marker"], part["ref"])
    return [[m, r] for m, r in refs.items()]


def _without_leading_name(rendered: str, name: str) -> str:
    """Rendered text usually opens with the object's own name; that line is the ``name`` source."""
    first, sep, rest = (rendered or "").partition("\n")
    return rest.strip() if sep and first.strip() == name else (rendered or "").strip()


def _search_entry(section_key: str, item, rendered: str, summary: str, sources: "dict | None",
                  is_folder: bool, name: str = "", title: str = "") -> dict:
    """One header-search entry, with each searchable source in its own field (packet 1440).

    ``name`` is always searched; ``text`` holds the ordinary rendered text of non-script objects
    (field calculations, custom-function formulas and the like) and is searched by default too.
    A script's step body never goes into ``text``: comments and steps are separate opt-in-able
    fields. A script without structured steps keeps its rendered body under ``steps`` with
    ``steps_unclassified`` set — it cannot be split truthfully, so it stays behind the steps switch."""
    entry = {"section": section_key, "item": item.item_id, "display_name": title or item.name,
             "name": name or title or item.name, "text": "", "summary": summary}
    if section_key == "ScriptCatalog" and not is_folder:
        if sources is not None:
            entry.update(sources)
        else:
            entry.update(comments="", steps=_without_leading_name(rendered, item.name),
                         steps_unclassified=True)
    else:
        entry["text"] = _without_leading_name(rendered, item.name)
    return entry


def _format_value_size(byte_count: int) -> str:
    if byte_count < 1024:
        return f"{byte_count} B"
    if byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.1f} KB"
    return f"{byte_count / (1024 * 1024):.1f} MB"


def _pool_long_step_parameters(steps: list[dict], pool: dict[str, str],
                               lines_out: "list[str] | None" = None) -> str:
    """Replace proven long parameter values with references and return bounded body text.

    ``lines_out`` receives the bounded line of each step in order (one per step; a line may hold
    newlines), so search can classify lines by the step that produced them (packet 1440)."""
    body_lines: list[str] = []
    for step in steps:
        parts = step.get("display_parts") or []
        if not parts or "".join(p.get("text", "") for p in parts) != step.get("full_text", ""):
            step.pop("display_parts", None)
            text = step.get("full_text", "")
            body_lines.append(("// " if step.get("disabled") else "   ") + text)
            continue

        pooled_parts: list[dict] = []
        bounded_parts: list[str] = []
        has_long = False
        for part in parts:
            text = part.get("text", "")
            if part.get("kind") == "parameter" and len(text) > _LONG_PARAMETER_CHARS:
                raw = text.encode("utf-8")
                digest = hashlib.sha256(raw).hexdigest()
                pool.setdefault(digest, text)
                marker = f"[Long text · {_format_value_size(len(raw))} · SHA256: {digest[:16]}]"
                pooled_parts.append({
                    "kind": "long", "name": part.get("name", ""), "ref": digest,
                    "marker": marker, "bytes": len(raw), "chars": len(text),
                })
                bounded_parts.append(marker)
                has_long = True
            else:
                pooled_parts.append(part)
                bounded_parts.append(text)

        if has_long:
            step["display_parts"] = pooled_parts
            step["has_long_values"] = True
            step.pop("full_text", None)
            body_text = "".join(bounded_parts)
        else:
            # Ordinary steps remain byte-for-byte compatible and need no structured payload.
            step.pop("display_parts", None)
            step["parameter_safe_inline"] = True
            body_text = step.get("full_text", "")
        body_lines.append(("// " if step.get("disabled") else "   ") + body_text)
    if lines_out is not None:
        lines_out.extend(body_lines)
    return "\n".join(body_lines)


def _pretty_xml(xml_str: str) -> str:
    """Return indented XML, XML declaration stripped.

    Parsed through safe_xml (entity-expansion/XXE blocked) — a reabsorbed artifact's baked
    xml_sources reach here un-re-parsed, so a raw minidom parse would be a billion-laughs vector.
    """
    if not xml_str:
        return ""
    try:
        elem = ET.fromstring(xml_str)
        ET.indent(elem, space="  ")
        # ET.indent adds no blank lines of its own, so any blank or whitespace-only line here is the
        # source's own text (a blank line in a layout text, a calculation) and is kept as it is.
        return ET.tostring(elem, encoding="unicode")
    except Exception:
        return xml_str


def _find_cross_file_calls(step_xml_str: str, this_fm_key: str) -> list:
    """Return [{file, script}] for cross-file Perform Script calls.

    In FMSaveAsXML, a cross-file Perform Script step contains a DataSourceReference
    element with the external file's name and a ScriptReference with the script name.
    Intra-file calls have only a ScriptReference with no DataSourceReference sibling.
    """
    if not step_xml_str:
        return []
    calls: list = []
    seen: set = set()
    try:
        root = ET.fromstring(step_xml_str)
        for step in root.iter("Step"):
            ds_ref = step.find(".//DataSourceReference")
            if ds_ref is None:
                continue
            file_name = ds_ref.get("name", "")
            if not file_name:
                continue
            # A cross-file Perform Script target is a known FM file → canonical .fmp12 form,
            # so it matches this file's key and the loaded-file list regardless of FM looseness.
            file_name = ensure_fmp12(file_name)
            if file_name == ensure_fmp12(this_fm_key):
                continue
            for sr in step.findall(".//ScriptReference"):
                script_name = sr.get("name", "")
                if script_name:
                    key = (file_name, script_name)
                    if key not in seen:
                        seen.add(key)
                        calls.append({"file": file_name, "script": script_name})
    except Exception:
        pass
    return calls


# ── Combined-view cross-file script overlay (packet 1408) ──────────────────────
#
# Runs once, after EVERY loaded artifact's Explorer dictionary exists, and only when more than one
# artifact is loaded. File identity is resolved before script identity: the caller's DataSourceReference
# goes through core.crossfile's id+name authority, its derived file must match exactly one loaded file,
# and only then is the target script matched — by UUID, or by an exact name that is unique in that file
# when the reference carries no UUID. Anything else stays visibly unresolved. Nothing here touches the
# artifacts, their baked xref/dead_end, sidecars or catalog data: it edits the serialized view only.

XCALL_RESOLVED = "resolved"
XCALL_REFERENCE_UNRESOLVED = "reference_unresolved"   # data-source id/name not uniquely resolvable
XCALL_FILE_NOT_LOADED = "file_not_loaded"
XCALL_FILE_AMBIGUOUS = "file_ambiguous"               # >1 loaded artifact carries the derived file name
XCALL_TARGET_MISSING = "target_missing"
XCALL_TARGET_AMBIGUOUS = "target_ambiguous"


def _script_step_source(item, section_key: str = "ScriptCatalog"):
    src = next((s for s in item.xml_sources if s.catalog != section_key), None)
    if src is None and item.xml_sources:
        src = item.xml_sources[0]
    return src


def _external_script_references(step_xml_str: str) -> list[dict]:
    """Every (DataSourceReference, ScriptReference) pair in a script's steps, with the ids and UUID the
    export carries. Extraction only — resolution is the crossfile authority's job."""
    out: list[dict] = []
    if not step_xml_str:
        return out
    try:
        root = ET.fromstring(step_xml_str)
    except ET.ParseError:
        return out
    for step in root.iter("Step"):
        ds_ref = step.find(".//DataSourceReference")
        if ds_ref is None:
            continue
        for sr in step.findall(".//ScriptReference"):
            out.append({"ds_id": ds_ref.get("id", ""), "ds_name": ds_ref.get("name", ""),
                        "script_id": sr.get("id", ""), "script": sr.get("name", ""),
                        "uuid": (sr.get("UUID", "") or "").strip()})
    return out


def _apply_combined_cross_file_overlay(files: list[dict], artifacts: list) -> None:  # noqa: C901
    if len(files) < 2:
        return
    from corpusfm.core.crossfile import build_external_data_source_index
    from corpusfm.core.crossfile._reconstruct import _norm_file

    loaded: dict[str, list[int]] = defaultdict(list)
    for idx, art in enumerate(artifacts):
        loaded[_norm_file(art.identity.file_name)].append(idx)

    scripts_by_file: list[list] = [
        [i for i in art.items.values() if i.section == "ScriptCatalog" and not i.is_folder
         and not getattr(i, "is_separator", False)]
        for art in artifacts
    ]
    callers: dict[tuple[int, str], list[dict]] = defaultdict(list)

    for si, art in enumerate(artifacts):
        sc = files[si]["sections"].get("ScriptCatalog")
        if not sc:
            continue
        own = _norm_file(art.identity.file_name)
        ds_index = build_external_data_source_index(art)
        search_by_item = {e["item"]: e for e in files[si]["search_index"] if e.get("section") == "ScriptCatalog"}
        for item in scripts_by_file[si]:
            entry = sc["item_data"].get(item.item_id)
            src = _script_step_source(item)
            if entry is None or src is None:
                continue
            rows: list[dict] = []
            seen: set = set()
            for ref in _external_script_references(src.xml):
                if ref["ds_id"] == "0" or not ref["script"] and not ref["uuid"]:
                    continue
                res = ds_index.resolve(ref["ds_id"], ref["ds_name"])
                row = {"file": ensure_fmp12(ref["ds_name"]) if ref["ds_name"] else "", "script": ref["script"],
                       "uuid": ref["uuid"], "data_source": ref["ds_name"], "status": XCALL_REFERENCE_UNRESOLVED}
                if not res.resolved:
                    row["detail"] = res.detail
                else:
                    target_norm = _norm_file(res.derived_target_file)
                    row["file"] = ensure_fmp12(res.derived_target_file)
                    if target_norm == own:
                        continue
                    cands = [j for j in loaded.get(target_norm, []) if j != si]
                    if not cands:
                        row["status"] = XCALL_FILE_NOT_LOADED
                    elif len(cands) > 1:
                        row["status"] = XCALL_FILE_AMBIGUOUS
                    else:
                        ti = cands[0]
                        if ref["uuid"]:
                            hits = [t for t in scripts_by_file[ti] if (t.fm_uuid or "").upper() == ref["uuid"].upper()]
                            how = "uuid"
                        else:
                            hits = [t for t in scripts_by_file[ti] if t.name == ref["script"]]
                            how = "unique_name"
                        if not hits:
                            row["status"] = XCALL_TARGET_MISSING
                        elif len(hits) > 1:
                            row["status"] = XCALL_TARGET_AMBIGUOUS
                        else:
                            tgt = hits[0]
                            row.update(status=XCALL_RESOLVED, matched_by=how, file_idx=ti,
                                       file_key=files[ti]["file_key"], section="ScriptCatalog",
                                       item_id=tgt.item_id, script=tgt.name)
                key = (row["status"], row.get("file_idx"), row.get("item_id"), row["file"], row["script"], row["uuid"])
                if key in seen:
                    continue
                seen.add(key)
                rows.append(row)
                if row["status"] == XCALL_RESOLVED:
                    callers[(row["file_idx"], row["item_id"])].append(
                        {"file_idx": si, "file_key": files[si]["file_key"], "file": files[si]["file_key"],
                         "section": "ScriptCatalog", "item_id": item.item_id, "name": item.name})
            if not rows:
                entry["xref"].pop("cross_calls", None)   # a legacy name-keyed row has no place here
            else:
                entry["xref"]["cross_calls"] = rows
                doc = search_by_item.get(item.item_id)
                if doc is not None:
                    doc["ext_refs"] = [{"file": r["file"], "script": r["script"], "uuid": r["uuid"],
                                        "status": r["status"]} for r in rows]

    for (ti, item_id), rows in callers.items():
        sc = files[ti]["sections"]["ScriptCatalog"]
        entry = sc["item_data"][item_id]
        uniq = {(r["file_idx"], r["item_id"]): r for r in rows}
        entry["xref"]["cross_called_by"] = sorted(uniq.values(), key=lambda r: (r["file_key"], r["name"], r["item_id"]))
        if entry.get("dead_end"):
            entry["dead_end"] = False
            entry["dead_end_file_local"] = True
            for so in files[ti]["section_order"]:
                if so[0] == "ScriptCatalog" and so[3] > 0:
                    so[3] -= 1


import re as _re

# Matches FM addon UUID keys in two forms:
#   com.fmi.<segments>.<32hexUUID>                       — script, layout, etc.
#   com.fmi.<segments>.<32hexUUID>::<32hexUUID>           — basetable field (hex::hex)
#   com.fmi.<segments>.<readable_name>::<32hexUUID>       — tableoccurrence field (name::hex)
_FM_UUID_KEY_PAT = _re.compile(
    r'com\.fmi\.'           # prefix
    r'(?:[a-zA-Z]+\.)*'     # category segments, e.g. "script." or "basetable.field."
    r'(?:'
        r'[0-9A-Fa-f]{32}(?:::[0-9A-Fa-f]{32})?'          # 32-hex UUID, optionally ::32-hex
        r'|[A-Za-z0-9_|!.]+::(?:text\.)?[0-9A-Fa-f]{32}'  # readable-name(::text.)?::32-hex
    r')'
)


def _resolve_uuids(text: str, name_map: dict[str, str]) -> str:
    """Replace FM addon UUID keys in rendered text with their resolved names."""
    if not name_map or not text:
        return text

    def _sub(m: _re.Match) -> str:
        key = m.group(0)
        resolved = name_map.get(key)
        if resolved is not None:
            return resolved
        # Comment/text refs use compound form TABLE::text.UUID; name_map stores
        # the text as com.fmi.calculation.text.UUID
        if "::text." in key:
            text_uuid = key.rsplit("::text.", 1)[-1]
            resolved = name_map.get(f"com.fmi.calculation.text.{text_uuid}")
            if resolved is not None:
                return resolved
        return key

    return _FM_UUID_KEY_PAT.sub(_sub, text)


def _split_rendered_text(rendered_text: str, fallback_name: str) -> tuple[str, str]:
    """Return (summary_line, body) from rendered_text. Summary = first non-empty line."""
    if not rendered_text:
        return fallback_name, ""
    lines = rendered_text.split("\n")
    for i, line in enumerate(lines):
        if line.strip():
            rest = "\n".join(lines[i + 1:]).strip()
            return line.strip(), rest
    return fallback_name, ""


# ── Sidebar sort keys (precomputed at export; the client only reorders) ─────────

def _created_key(attrs: dict):
    """FM creation order = the numeric item id. None when absent (sorts last)."""
    _id = attrs.get("id", "")
    return int(_id) if isinstance(_id, str) and _id.isdigit() else None


def _field_type_group(attrs: dict) -> str:
    """Group label for the field-type sort — mirrors FM's Manage Database labels
    (Text / Number / Calculation - Text / Summary …)."""
    dt = attrs.get("dataType") or attrs.get("datatype") or ""
    ft = attrs.get("fieldType") or attrs.get("fieldtype") or "Normal"
    if ft == "Normal":
        return dt or "—"
    if ft == "Calculated":
        return f"Calculation - {dt}" if dt else "Calculation"
    if ft == "Summary":
        return "Summary"
    return ft


def _vl_source_group(xml: str) -> str:
    """Value-list source group: Custom Values vs From Field (FM's <Source value>)."""
    try:
        src = ET.fromstring(xml).find("Source")
    except ET.ParseError:
        return "—"
    v = src.get("value", "") if src is not None else ""
    return {"Custom": "Custom Values", "FromField": "From Field"}.get(v, v or "—")


def _cf_signature(xml: str, base: str) -> str:
    """Render a custom function as its signature: Func ( param ; param )."""
    try:
        params = [p.get("name", "") for p in ET.fromstring(xml).findall(".//Parameter")]
    except ET.ParseError:
        return base
    params = [p for p in params if p]
    return f"{base} ( {' ; '.join(params)} )" if params else base


def _cf_avail_group(xml: str) -> str:
    """Custom-function availability group from the <CustomFunction access=…> attr."""
    try:
        acc = ET.fromstring(xml).get("access", "")
    except ET.ParseError:
        return "All accounts"
    return {"All": "All accounts", "Private": "Full access only"}.get(acc, acc or "All accounts")


def _cf_formula_text(xml_sources, name_map: dict | None = None) -> str:
    """The custom-function formula, from its CalcsForCustomFunctions source —
    isolated so it can render as a line-numbered block (line 1 = calc start)."""
    src = next((s for s in xml_sources if s.catalog == "CalcsForCustomFunctions"), None)
    if src is None:
        return ""
    try:
        t = ET.fromstring(src.xml).findtext(".//Calculation/Text") or ""
    except ET.ParseError:
        return ""
    t = t.strip()
    if t and name_map:
        t = _resolve_uuids(t, name_map)
    return t


_FIELD_CALC_HEADER_LABELS = {"Formula:", "Auto-enter formula:", "Validation formula:"}


def _strip_calc_lines(body: str) -> str:
    """Remove the formula blocks (Formula / Auto-enter formula / Validation formula)
    from a rendered field body — they move into line-numbered field_calcs blocks, so
    keeping them in the body would duplicate. Each is a `  X:` header followed by
    4-space-indented continuation lines; a blank line precedes the calc/auto-enter ones.
    Matched strip-insensitively since _split_rendered_text de-indents the first body line."""
    lines = body.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        if lines[i].strip() in _FIELD_CALC_HEADER_LABELS:
            if out and out[-1] == "":
                out.pop()  # drop the blank line render_field put before the header
            i += 1
            while i < n and lines[i].startswith("    "):  # formula continuation lines
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out).strip()


def _build_folder_children_from_artifact(
    section_items: list,
    item_data: dict,
) -> dict[str, list[str]]:
    """Reconstruct folder_children from artifact item.folder_path data.

    Folders are identified by (name, tuple(folder_path)) — unambiguous even
    when two folders share the same name at different nesting depths.
    """
    folder_key_to_id: dict = {}
    for item in section_items:
        if item.is_folder:
            key = (item.name, tuple(item.folder_path))
            folder_key_to_id[key] = item.item_id

    result: dict[str, list[str]] = {}
    for item in section_items:
        if item.is_folder:
            result.setdefault(item.item_id, [])
        if item_data.get(item.item_id, {}).get("is_marker"):
            continue
        if item.folder_path:
            parent_name = item.folder_path[-1]
            parent_fp = tuple(item.folder_path[:-1])
            parent_id = folder_key_to_id.get((parent_name, parent_fp))
            if parent_id is not None:
                result.setdefault(parent_id, []).append(item.item_id)
    return result


_GRAPH_PALETTE = [
    "#4e9eff", "#50c878", "#ff6b6b", "#ffd700",
    "#da70d6", "#40e0d0", "#ff9500", "#87ceeb",
    "#ff69b4", "#7fffd4", "#ffa07a", "#b0c4de",
    "#98fb98", "#dda0dd", "#f0e68c", "#7ec8e3",
]


_TO_COLLAPSED_HEIGHT = 18
_TO_HEADER_HEIGHT = 26
_TO_ROW_HEIGHT = 12


def _relationship_side_settings(side, name_map: dict | None) -> dict:
    """One endpoint's settings, for that endpoint's card. A setting absent from the XML stays None."""
    def flag(attr):
        value = side.get(attr)
        return None if value is None else value == "True"

    def named(name):
        return name_map.get(name, name) if name_map else name

    sort: list = []
    spec = side.find("SortSpecification")
    if spec is not None and spec.get("value", "False") == "True":
        for s in spec.findall("SortList/Sort"):
            field = s.find("./PrimaryField/FieldReference")
            value_list = s.find("ValueListReference")
            sort.append({"field": named(field.get("name", "")) if field is not None else None,
                         "order": s.get("type", ""),
                         "value_list": named(value_list.get("name", "")) if value_list is not None else None})
    return {"cascade_create": flag("cascadeCreate"), "cascade_delete": flag("cascadeDelete"), "sort": sort,
            "maintain_sort": spec is not None and spec.get("maintain", "False") == "True"}


def _graph_note(xml: str) -> dict | None:
    """A captured note for the map. One with no readable position can't be drawn."""
    note = read_note(xml)
    if note["x"] is None:
        return None
    return {k: note[k] for k in ("id", "text", "x", "y", "w", "h", "options", "collapsed", "background", "color")}


def _as_built_height(view: str | None, captured: int, fields: int, identity_gap: bool) -> tuple[int, str]:
    """The drawn height of an occurrence on As Built, and what that height rests on.

    In a current capture CoordRect is the occurrence's full-view rectangle whatever its View, so a
    collapsed or related-only occurrence can't be drawn from it. The constants below are estimates
    from paired FileMaker screenshots (packet 1448), not format facts. What the XML itself confirms
    is the row count, distinct field ids across every predicate including Cartesian ones: for all 148
    Related occurrences in the reference capture, CoordRect height minus the `height` attribute is
    12 per row plus 29-34. A smaller captured rectangle always wins.
    """
    if view == "Collapse":
        return min(_TO_COLLAPSED_HEIGHT, captured), "collapse"
    if view == "Related" and fields and not identity_gap:
        return min(_TO_HEADER_HEIGHT + _TO_ROW_HEIGHT * fields, captured), "related"
    return captured, "captured" if view != "Full" else "full"


def _build_graph_data_from_artifact(artifact: "Artifact") -> dict:
    """Extract TO positions and relationship edges from artifact items."""
    name_map: dict = getattr(artifact, "_name_map", None) or getattr(artifact, "name_map", None) or {}

    def named(name):
        return name_map.get(name, name) if name else name

    to_items = [
        (key, item) for key, item in artifact.items.items()
        if item.section == "TableOccurrenceCatalog" and not item.is_folder and item.xml_sources
    ]
    rel_items = [
        (key, item) for key, item in artifact.items.items()
        if item.section == "RelationshipCatalog" and not item.is_folder and item.xml_sources
    ]
    notes_state = "absent" if artifact.graph_notes is None else "captured"
    notes = [n for n in (_graph_note(x) for x in artifact.graph_notes or []) if n]
    if not to_items:
        return {"nodes": [], "edges": [], "notes": notes, "notes_state": notes_state}

    # Each base table's fields, in the order the retained catalog holds them.
    catalog_fields: dict = {}
    for item in artifact.items.values():
        if item.section != "FieldsForTables" or item.is_folder or not item.xml_sources or "::" not in item.name:
            continue
        try:
            field_elem = ET.fromstring(item.xml_sources[0].xml)
        except ET.ParseError:
            continue
        catalog_fields.setdefault(item.name.split("::", 1)[0], []).append(
            {"id": field_elem.get("id"), "name": named(field_elem.get("name", ""))})

    nodes: list = []
    node_id_map: dict = {}
    titles = artifact_occurrence_titles(artifact)
    id_count: dict = defaultdict(int)
    for _key, _item in to_items:
        try:
            id_count[ET.fromstring(_item.xml_sources[0].xml).get("id", "")] += 1
        except ET.ParseError:
            pass
    node_key_by_item: dict = {}

    for item_key, item in to_items:
        try:
            elem = ET.fromstring(item.xml_sources[0].xml)
        except ET.ParseError:
            continue
        to_id   = elem.get("id", "")
        to_name = item.name
        # Map keys are XML ids; where several occurrences share one, each gets its own key so none is
        # drawn over another. Relationship ends reach a node only through `titles` below.
        if id_count[to_id] > 1:
            to_id = f"{to_id}-shared{len(nodes)}"
        node_key_by_item[item_key] = to_id
        # An occurrence with no usable rectangle stays in the payload with no position: its cards
        # still work, and As Built leaves it off the map rather than inventing a place for it.
        coord = elem.find("CoordRect")
        rect = None
        if coord is not None:
            try:
                rect = tuple(int(float(coord.get(k))) for k in ("top", "left", "bottom", "right"))
            except (TypeError, ValueError, OverflowError):
                rect = None
        src_ref    = elem.find("BaseTableSourceReference")
        external   = False
        base_table = to_name
        source: dict = {"kind": "unknown"}
        if src_ref is not None:
            ref_type = src_ref.get("type", "")
            if ref_type == "BaseTableReference":
                bt_ref = src_ref.find("BaseTableReference")
                source = {"kind": "local", "table": named(bt_ref.get("name")) if bt_ref is not None else None}
                if bt_ref is not None:
                    base_table = bt_ref.get("name", to_name)
            elif ref_type == "ExternalDataSourceReference":
                external = True
                ds_ref = src_ref.find("DataSourceReference")
                bt_ref = src_ref.find("BaseTableReference")
                source = {"kind": "external",
                          "data_source": named(ds_ref.get("name")) if ds_ref is not None else None,
                          "table": named(bt_ref.get("name")) if bt_ref is not None else None}
                if ds_ref is not None:
                    base_table = ds_ref.get("name", to_name)
            elif ref_type == "ODBCDataSourceReference":   # External SQL Source (ESS) — SQL table target
                external = True
                sql_src = src_ref.find("Source")
                odbc = src_ref.find("ODBCDataSourceReference")
                target = ".".join(v for v in (sql_src.get(k) for k in ("catalogName", "schemaName", "tableName")) if v) if sql_src is not None else ""
                source = {"kind": "sql", "table": target or None,
                          "data_source": named(odbc.get("name")) if odbc is not None else None,
                          "dsn": odbc.get("dsn") if odbc is not None else None}
                if sql_src is not None and sql_src.get("tableName"):
                    base_table = sql_src.get("tableName")
        col_elem = elem.find("Color")
        source_color = source_alpha = None
        r = g = b = 120
        fm_color = "#787878"
        if col_elem is not None:
            try:
                r, g, b = (min(255, max(0, int(float(col_elem.get(c))))) for c in ("red", "green", "blue"))
                fm_color = source_color = f"#{r:02x}{g:02x}{b:02x}"
                source_alpha = min(1.0, max(0.0, float(col_elem.get("alpha", "1"))))
            except (TypeError, ValueError, OverflowError):
                r = g = b = 120
                fm_color, source_color, source_alpha = "#787878", None, None
        # `color` is By Table's grouping palette. As Built draws source_color, gray included.
        if r == g == b:
            color = _GRAPH_PALETTE[hash(base_table) % len(_GRAPH_PALETTE)]
        else:
            color = fm_color
        top, left, bottom, right = rect if rect else (None, None, None, None)
        node = {
            "id": to_id, "item": item_key, "name": to_name, "base_table": base_table,
            "external": external, "source": source,
            "x": left, "y": top,
            "w": max(1, right - left) if rect else None, "h": max(1, bottom - top) if rect else None,
            "color": color,
            "view": elem.get("View"), "height_attr": elem.get("height"),
            "captured_h": max(1, bottom - top) if rect else None,
            "source_color": source_color, "source_alpha": source_alpha,
            "shared_id": to_id != elem.get("id", ""),
        }
        nodes.append(node)
        node_id_map[to_id] = node

    edges: list = []
    # What each occurrence displays in Related view, by field identity: a field used by several
    # relationships is one row. A missing reference or predicate leaves the count unknown.
    shown_fields: dict = {}
    identity_gaps: set = set()

    def note_field(to_key, field_elem):
        field_id = field_elem.get("id") if field_elem is not None else None
        if not field_id or field_id == "0":
            identity_gaps.add(to_key)
            return None
        shown_fields.setdefault(to_key, {}).setdefault(field_id, named(field_elem.get("name", "")))
        return field_id

    for item_key, item in rel_items:
        try:
            elem = ET.fromstring(item.xml_sources[0].xml)
        except ET.ParseError:
            continue
        left_elem  = elem.find("LeftTable")
        right_elem = elem.find("RightTable")
        if left_elem is None or right_elem is None:
            continue
        lt_ref = left_elem.find("TableOccurrenceReference")
        rt_ref = right_elem.find("TableOccurrenceReference")
        if lt_ref is None or rt_ref is None:
            continue
        # Each end joins the node its reference identifies (the catalog's identity rule); an end it
        # cannot identify gets a key no node carries, so the map draws no line and attaches no field.
        from_id   = node_key_by_item.get(titles.resolve(lt_ref)[0]) or f"?{item_key}:left"
        to_id     = node_key_by_item.get(titles.resolve(rt_ref)[0]) or f"?{item_key}:right"
        jp_list    = elem.find("JoinPredicateList")
        edge_type  = "equal"
        join_predicates = jp_list.findall("JoinPredicate") if jp_list is not None else []
        if not join_predicates:
            identity_gaps.update((from_id, to_id))
        pairs: list = []
        for jp in join_predicates:
            pred_type = jp.get("type", "")
            lf = jp.find(".//LeftField/FieldReference")
            rf = jp.find(".//RightField/FieldReference")
            pairs.append({"lf": note_field(from_id, lf), "rf": note_field(to_id, rf), "op": pred_type})
            if pred_type == "CartesianProduct":
                edge_type = "cartesian"
        # An endpoint missing from the catalog keeps the edge: the cards name it and the map leaves it off.
        edges.append({
            "item": item_key, "from_id": from_id, "to_id": to_id,
            "type": edge_type, "pairs": pairs,
        })

    # Degree = relationships touching each TO; drives hub emphasis in the graph.
    degree: dict = {}
    for e in edges:
        degree[e["from_id"]] = degree.get(e["from_id"], 0) + 1
        if e["to_id"] != e["from_id"]:
            degree[e["to_id"]] = degree.get(e["to_id"], 0) + 1
    for n in nodes:
        n["degree"] = degree.get(n["id"], 0)
        if n["captured_h"] is not None:
            n["h"], n["h_basis"] = _as_built_height(n["view"], n["captured_h"], len(shown_fields.get(n["id"], ())),
                                                    n["id"] in identity_gaps)
        table = (n["source"].get("table") if n["source"].get("kind") == "local" else None)
        catalog = catalog_fields.get(table) if table else None
        shown = shown_fields.get(n["id"], {})
        # Catalog order where the field is in the catalog, then any the catalog doesn't hold, first-seen.
        order = {f["id"]: i for i, f in enumerate(catalog or [])}
        n["rows"] = [{"id": fid, "name": name} for fid, name in
                     sorted(shown.items(), key=lambda kv: order.get(kv[0], len(order)))]
        n["rows_incomplete"] = n["id"] in identity_gaps
        if n["view"] == "Full":
            n["fields"] = catalog or []
            n["fields_state"] = "captured" if catalog else "unavailable"

    return {"nodes": nodes, "edges": edges, "notes": notes, "notes_state": notes_state}


# A field's inbound reference is categorised by the SOURCE object's section, NOT by
# the edge-type name.  A script step that reads a field emits a "FieldReference"-typed
# edge (as does a field's own calc), so grouping by type mislabels scripts and field
# calcs as custom functions and drops layouts entirely.  from_id is "<Section>/<id>".
_FIELD_XREF_SECTIONS: dict = {
    "ScriptCatalog":          "used_in_scripts",
    "CustomFunctionsCatalog": "used_in_cfs",
    "LayoutCatalog":          "used_in_layouts",
    "RelationshipCatalog":    "used_in_relationships",
    "FieldsForTables":        "used_in_field_calcs",
    "ValueListCatalog":       "used_in_value_lists",   # source fields, derived at export (reference_usage.py)
    "PrivilegeSetsCatalog":   "privilege_access",      # field access grants, derived at export
}


def _field_inbound_xref(records: list) -> dict:
    """Group a field's inbound xref edges into panel buckets by source section,
    one entry per source object (a field hit in many steps lists its script once)."""
    buckets: dict = {}
    seen: set = set()
    for r in records:
        if r.from_id in seen:
            continue
        seen.add(r.from_id)
        key = _FIELD_XREF_SECTIONS.get(r.from_id.split("/", 1)[0])
        if key is not None:
            entry = {"id": r.from_id, "name": r.from_name}
            if key == "privilege_access" and getattr(r, "via", ""):
                entry["via"] = r.via            # the grant as recorded
            buckets.setdefault(key, []).append(entry)
    return buckets


def _uniq_refs(refs: list, by_site: bool = False) -> list:
    """Order-preserving dedup of xref panel entries by (id, name). The xref graph
    emits one edge per reference site, so a field used in several steps repeats.
    ``by_site`` keeps each distinct site (`via`) — for panels that list placements."""
    seen: set = set()
    out: list = []
    for r in refs:
        k = (r.get("id"), r.get("name")) + ((r.get("via"),) if by_site else ())
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


# ── Object xref panel — dispatch by (owner section, edge type, direction) (packet 1132) ──
# The object xref panel used to hand-pick a few edge types per section in a big if/elif,
# silently dropping the rest — a `.type` could be surfaced for one object family/direction
# and vanish for another (e.g. a layout showed the scripts it *calls* but not the scripts
# that *open* it). This table makes coverage explicit and per-(section, type, direction):
# direction "from" = this object is the edge SOURCE (other end = edge target, r.to);
# "to" = this object is the edge TARGET (other end = edge source, r.from_id).
# EVERY (owner section, type, direction) that can reach a handled object is either given a
# surfaced group here OR listed in _XREF_HIDDEN with a reason — the coverage guard
# (tests/test_explorer_xref_coverage.py) fails the build on any unaccounted combo, so a new
# edge type can never again silently disappear per-family/per-direction. (Field objects use
# the separate section-keyed _field_inbound_xref path.)
_XREF_DISPATCH: dict[tuple, tuple] = {
    ("ScriptCatalog", "ScriptReference", "from"):        ("calls", "Calls"),
    ("ScriptCatalog", "ScriptReference", "to"):          ("called_by", "Called by"),
    ("ScriptCatalog", "FieldReference", "from"):         ("uses_fields", "Uses fields"),
    ("CustomFunctionsCatalog", "CustomFunctionField", "from"): ("uses_fields", "Uses fields"),
    # CF callers + outbound CF calls (packet 1283). Packet 1132 parked these in _XREF_HIDDEN as
    # "surfaced via evidence", but evidence tools are MCP-only — the human panel showed a CF as
    # used (the unused badge reads these same edges) while refusing to show by what. Group keys
    # reuse the existing panel blocks (used_in_* vocabulary matches the field panel's buckets);
    # only used_in_menus is a new block in the template.
    ("CustomFunctionsCatalog", "CustomFunctionReference", "to"):   ("used_in_cfs", "Used in custom functions"),
    ("CustomFunctionsCatalog", "CustomFunctionReference", "from"): ("calls_cfs", "Calls custom functions"),
    ("ScriptCatalog", "ScriptCFCall", "from"):           ("calls_cfs", "Calls custom functions"),
    ("CustomFunctionsCatalog", "ScriptCFCall", "to"):    ("used_in_scripts", "Used in scripts"),
    ("CustomFunctionsCatalog", "FieldCFCall", "to"):     ("used_in_field_calcs", "Used in field calculations"),
    ("CustomFunctionsCatalog", "LayoutCFCall", "to"):    ("used_in_layouts", "Used in layouts"),
    ("CustomFunctionsCatalog", "MenuCFCall", "to"):      ("used_in_menus", "Used in custom menus"),
    ("TableOccurrenceCatalog", "RelationshipTO", "from"): ("related_tos", "Related table occurrences"),
    ("LayoutCatalog", "LayoutScript", "from"):           ("calls_scripts", "Calls scripts"),
    ("LayoutCatalog", "LayoutField", "from"):            ("uses_fields", "Uses fields"),
    ("LayoutCatalog", "LayoutCalculation", "from"):      ("uses_fields", "Uses fields"),
    ("LayoutCatalog", "LayoutValueList", "from"):        ("uses_value_lists", "Uses value lists"),
    ("LayoutCatalog", "LayoutCFCall", "from"):           ("calls_cfs", "Calls custom functions"),
    ("LayoutCatalog", "ScriptNavigate", "to"):           ("opened_by_scripts", "Opened by scripts"),
    # Packet 1347 — a layout reached only through a BUTTON on another layout was the
    # case that opened 1340: it looked unreferenced because nothing surfaced it.
    ("LayoutCatalog", "LayoutNavigation", "from"):       ("navigates_to_layouts", "Navigates to layouts"),
    ("LayoutCatalog", "LayoutNavigation", "to"):         ("opened_by_layouts", "Opened by layouts"),
    ("LayoutCatalog", "LayoutContextTO", "from"):        ("shows_records_from", "Shows records from"),
    ("TableOccurrenceCatalog", "LayoutContextTO", "to"): ("used_in_layouts", "Used in layouts"),
    ("ValueListCatalog", "LayoutValueList", "to"):       ("used_in_layouts", "Used in layouts"),
    ("ValueListCatalog", "FieldValidation", "to"):       ("validates_fields", "Validates fields"),
    ("ValueListCatalog", "RelationshipSort", "to"):      ("used_in_relationships", "Used in relationships"),
    ("ValueListCatalog", "ScriptSort", "to"):            ("used_in_scripts", "Used in scripts"),
    # File Settings (packet 1478): the file's own startup/shutdown/window triggers, both directions.
    ("FileSettings", "FileScript", "from"):              ("runs_scripts", "Runs scripts"),
    ("ScriptCatalog", "FileScript", "to"):               ("file_triggers", "Run by file script triggers"),
    # Asset Catalog (packet 1478): one entry per reference SITE — `via` names the layout object.
    ("LayoutCatalog", "LayoutAsset", "from"):            ("uses_assets", "Uses assets"),
    ("LibraryCatalog", "LayoutAsset", "to"):             ("used_by_layout_objects", "Used by layout objects"),
    # Layout theme (packet 1478): derived at export from the layout's own reference, exact UUID/id only.
    ("LayoutCatalog", "LayoutTheme", "from"):            ("uses_theme", "Uses theme"),
    ("ThemeCatalog", "LayoutTheme", "to"):               ("used_by_layouts", "Used by layouts"),
    # Script ↔ table occurrence. Field use is derived at export from the steps' own field operands
    # (occurrence_usage.py); navigation is the stored edge. A pair can be in both.
    ("ScriptCatalog", "ScriptFieldTO", "from"):          ("uses_tos", "Uses table occurrences"),
    ("TableOccurrenceCatalog", "ScriptFieldTO", "to"):   ("used_in_scripts", "Used in scripts"),
    ("ScriptCatalog", "ScriptNavigateTO", "from"):       ("navigates_to_tos", "Navigates to table occurrences"),
    ("TableOccurrenceCatalog", "ScriptNavigateTO", "to"): ("navigated_to_by_scripts", "Navigated to by scripts"),
    # Explicit references read from retained XML at export, by identity only (reference_usage.py).
    ("ExternalDataSourceCatalog", "OccurrenceDataSource", "to"): ("used_by_tos", "Used by table occurrences"),
    ("TableOccurrenceCatalog", "RelationshipSide", "to"):   ("in_relationships", "In relationships"),
    ("ValueListCatalog", "ValueListField", "from"):         ("uses_fields", "Uses fields"),
    ("ValueListCatalog", "ValueListTO", "from"):            ("uses_tos", "Uses table occurrences"),
    ("TableOccurrenceCatalog", "ValueListTO", "to"):        ("used_in_value_lists", "Used in value lists"),
    ("ValueListCatalog", "ValueListDataSource", "from"):    ("uses_data_sources", "Uses external data sources"),
    ("ExternalDataSourceCatalog", "ValueListDataSource", "to"): ("used_in_value_lists", "Used in value lists"),
    ("ScriptCatalog", "ScriptDataSource", "from"):          ("uses_data_sources", "Uses external data sources"),
    ("ExternalDataSourceCatalog", "ScriptDataSource", "to"): ("used_in_scripts", "Used in scripts"),
    ("ScriptCatalog", "ScriptPrivilegeSet", "from"):        ("uses_privilege_sets", "Uses privilege sets"),
    ("PrivilegeSetsCatalog", "ScriptPrivilegeSet", "to"):   ("used_in_scripts", "Used in scripts"),
    ("AccountsCatalog", "AccountPrivilege", "from"):        ("privilege_set", "Privilege set"),
    ("PrivilegeSetsCatalog", "AccountPrivilege", "to"):     ("assigned_to_accounts", "Assigned to accounts"),
    ("ExtendedPrivilegesCatalog", "ExtendedPrivilegeSet", "from"): ("enabled_for_privilege_sets", "Enabled for privilege sets"),
    ("PrivilegeSetsCatalog", "ExtendedPrivilegeSet", "to"): ("extended_privileges", "Extended privileges"),
    ("ScriptCatalog", "ScriptMenuSet", "from"):             ("installs_menu_sets", "Installs custom menu sets"),
    ("CustomMenuSetCatalog", "ScriptMenuSet", "to"):        ("installed_by_scripts", "Installed by scripts"),
    ("LayoutCatalog", "LayoutMenuSet", "from"):             ("uses_menu_set", "Uses custom menu set"),
    ("CustomMenuSetCatalog", "LayoutMenuSet", "to"):        ("used_by_layouts", "Used by layouts"),
    ("CustomMenuSetCatalog", "MenuSetMenu", "from"):        ("contains_menus", "Menus"),
    ("CustomMenuCatalog", "MenuSetMenu", "to"):             ("in_menu_sets", "In custom menu sets"),
    # Privilege-set access grants, as each custom list records them (`via` = the recorded values).
    ("PrivilegeSetsCatalog", "PrivilegeGrantLayout", "from"):    ("grants_layouts", "Layout access"),
    ("PrivilegeSetsCatalog", "PrivilegeGrantScript", "from"):    ("grants_scripts", "Script access"),
    ("PrivilegeSetsCatalog", "PrivilegeGrantValueList", "from"): ("grants_value_lists", "Value list access"),
    ("PrivilegeSetsCatalog", "PrivilegeGrantTable", "from"):     ("grants_tables", "Record access"),
    ("PrivilegeSetsCatalog", "PrivilegeGrantField", "from"):     ("grants_fields", "Field access"),
    ("LayoutCatalog", "PrivilegeGrantLayout", "to"):             ("privilege_access", "Privilege set access"),
    ("ScriptCatalog", "PrivilegeGrantScript", "to"):             ("privilege_access", "Privilege set access"),
    ("ValueListCatalog", "PrivilegeGrantValueList", "to"):       ("privilege_access", "Privilege set access"),
    ("BaseTableCatalog", "PrivilegeGrantTable", "to"):           ("privilege_access", "Privilege set access"),
}

#: Groups whose entries are reference SITES, not objects: two objects on one layout using one asset
#: are two entries, so these dedup on (id, name, via) instead of (id, name).
_SITE_GROUPS = frozenset({"uses_assets", "used_by_layout_objects"})

# Combinations that reach a handled object but are intentionally NOT shown in its xref panel,
# each with the reason (usually: surfaced on another, more natural surface). Keeping them here —
# rather than dropping them silently — is what lets the coverage guard prove nothing leaks.
_PRIVILEGE_ACCESS_REASON = ("the stored summary edge drops NoAccess, field and unresolved grants; the panel shows "
                            "the PrivilegeGrant* groups read from the privilege set's XML instead (MCP "
                            "get_security_reach still reads these edges)")

_XREF_HIDDEN: dict[tuple, str] = {
    ("ScriptCatalog", "SQLQuery", "from"):          "SQL table refs surfaced via workflows/evidence, not the object panel",
    ("ScriptCatalog", "DynamicDispatch", "from"):   "dynamic dispatch is an honest-limit note with no resolved target to link",
    ("ScriptCatalog", "ScriptNavigate", "from"):    "surfaced on the destination layout as 'Opened by scripts'",
    ("LayoutCatalog", "LayoutNavigateTO", "from"):  "a navigation destination TO is a graph/evidence edge; the panel shows the layout's own context TO",
    ("TableOccurrenceCatalog", "LayoutNavigateTO", "to"): "the inverse of a hidden edge; the TO panel lists the layouts that SHOW its records",
    ("ScriptCatalog", "TriggerCascade", "from"):    "trigger cascade surfaced via workflows",
    ("ScriptCatalog", "TriggerCascade", "to"):      "trigger cascade surfaced via workflows",
    ("ScriptCatalog", "LayoutScript", "to"):        "layout/button trigger surfaced via workflows",
    ("ScriptCatalog", "MenuScript", "to"):          "custom-menu trigger surfaced via workflows",
    ("ScriptCatalog", "PrivilegeAccess", "to"):     _PRIVILEGE_ACCESS_REASON,
    ("ScriptCatalog", "ScriptSort", "from"):        "value list used in a sort step surfaced on that value list",
    ("CustomFunctionsCatalog", "PrivilegeAccess", "to"):         _PRIVILEGE_ACCESS_REASON,
    ("LayoutCatalog", "PrivilegeAccess", "to"):     _PRIVILEGE_ACCESS_REASON,
    ("ValueListCatalog", "PrivilegeAccess", "to"):  _PRIVILEGE_ACCESS_REASON,
    ("RelationshipCatalog", "RelationshipJoin", "from"): "join fields surfaced via structural shortcuts",
    ("RelationshipCatalog", "RelationshipSort", "from"): "value list sort surfaced on that value list",
    # RelationshipTO edges connect two TableOccurrenceCatalog item ids (via = the relationship);
    # they reach the TO object, never the relationship object. The relationship's two-way emission
    # means each neighbour appears once as 'from' (surfaced above) and once as 'to' (its mirror).
    ("TableOccurrenceCatalog", "RelationshipTO", "to"):  "reciprocal duplicate of the surfaced adjacency",
    ("PrivilegeSetsCatalog", "PrivilegeAccess", "from"): _PRIVILEGE_ACCESS_REASON,
    ("BaseTableCatalog", "PrivilegeAccess", "to"):       _PRIVILEGE_ACCESS_REASON,
    ("TableOccurrenceCatalog", "OccurrenceDataSource", "from"): "shown in the occurrence's Structure links",
    ("RelationshipCatalog", "RelationshipSide", "from"): "shown in the relationship's Table occurrences links",
}


def _build_object_xref_groups(owner_section: str, froms: list, tos: list) -> dict:
    """Group a non-field object's xref edges into named panel buckets via _XREF_DISPATCH.
    Generic replacement for the old per-section if/elif: an unaccounted (section, type,
    direction) combo is dropped here and caught by the coverage guard, never silently
    surfaced or lost. Cross-file panels (cross_calls/cross_files, derived from XML rather
    than edges) are handled by the caller, not here."""
    groups: dict = {}
    for direction, records in (("from", froms), ("to", tos)):
        for r in records:
            spec = _XREF_DISPATCH.get((owner_section, r.type, direction))
            if spec is None:
                continue
            ref = ({"id": r.to, "name": r.to_name} if direction == "from"
                   else {"id": r.from_id, "name": r.from_name})
            if getattr(r, "via", ""):   # trigger event / "button" (LayoutScript), nav kind, … — kept for callers
                ref["via"] = r.via
            if getattr(r, "provenance", ""):  # derived asset usage: explicit reference ID vs image content
                ref["provenance"] = r.provenance
            groups.setdefault(spec[0], []).append(ref)
    out = {}
    for k, v in groups.items():
        if k in _SITE_GROUPS:
            for r in v:
                r["site"] = r.get("via", "")
            out[k] = _uniq_refs(v, by_site=True)
        else:
            out[k] = _uniq_refs(v)
    return out


FILE_SETTINGS_AGGREGATE = f"{_file_settings.SECTION}/_settings"


def _aggregate_file_settings(sections: dict) -> None:
    """Present one file's settings as ONE Explorer item (packet 1478, presentation only).

    The artifact keeps one item per setting (ids, Diff, search, xrefs); here the File Settings section of
    THIS file's page becomes a single item holding every setting as a part — its rendered (redacted) body,
    each stored fragment as its own source (Raw shows them whole), and the union of their reference
    panels. ``aliases`` maps each original setting id to its part, so links and search hits to an
    individual setting open the aggregate at that setting. The not-captured placeholder is left alone."""
    sec = sections.get(_file_settings.SECTION)
    if not sec:
        return
    data = sec["item_data"]
    members = [i for i in sec["item_names"]
               if i in data and not data[i].get("coverage_note") and not data[i].get("is_folder")
               and not data[i].get("is_separator") and not data[i].get("is_marker")]
    if not members:
        return
    parts, sources, xref, aliases = [], [], {}, {}
    for idx, iid in enumerate(members):
        d = data[iid]
        srcs = d.get("xml_sources") or []
        title = d.get("display_name") or iid
        parts.append({"id": iid, "title": title, "summary": d.get("summary", ""), "body": d.get("body", ""),
                      "src_first": len(sources), "src_count": len(srcs)})
        for k, src in enumerate(srcs):
            sources.append({"catalog": title if len(srcs) == 1 else f"{title} · {src.get('catalog') or k + 1}",
                            "xml": src["xml"], "part": idx, "origin": src.get("catalog", "")})
        for group, refs in (d.get("xref") or {}).items():
            have = xref.setdefault(group, [])
            for r in refs:
                if r not in have:
                    have.append(r)
        aliases[iid] = idx
    agg = {
        "display_name": "File Settings",
        "summary": "File Settings",
        "fs_count": len(parts),
        "body": "\n\n".join(f"── {p['title']} ──\n{p['body']}" for p in parts),
        "is_folder": False, "is_separator": False, "is_marker": False, "dead_end": False,
        "xref": xref, "xml_sources": sources, "xml": "", "fs_parts": parts,
    }
    sec["item_data"] = {FILE_SETTINGS_AGGREGATE: agg}
    sec["item_names"] = [FILE_SETTINGS_AGGREGATE]
    sec["folder_children"] = {}
    sec["aliases"] = aliases


def _inject_structural_shortcuts(sections: dict, artifact: "Artifact", name_map: dict,
                                 refs: "_reference_usage.ReferenceUsage | None" = None) -> None:  # noqa: C901
    """Bake one-way structural nav shortcuts onto TableOccurrence, BaseTable and Relationship items.

    Every target is resolved by IDENTITY (the catalog's UUID-else-id rule, via
    ``reference_usage``), never by name, and then checked against the structures actually
    generated above (the finished ``sections`` dict). A target that resolves bakes a concrete
    clickable target (item id / field-folder key + its section); a target that does NOT
    resolve bakes an INERT placeholder (``ok: False``, no target, a ``reason``) — the template
    emits no navigate binding for it, so a wrong target can never dead-link to a blank pane.

    An external occurrence's base table and fields live in another file. They are never linked
    to a local table or field, whatever their name; the occurrence links to its external data
    source instead.

    Invariant (asserted in the tests): every ``ok: True`` link points at a real key in its
    section's ``item_data``; everything else is the placeholder.
    """
    to_sec  = sections.get("TableOccurrenceCatalog")
    rel_sec = sections.get("RelationshipCatalog")
    if not to_sec and not rel_sec:
        return
    if refs is None:
        refs = _reference_usage.compute(artifact)

    bt_sec  = sections.get("BaseTableCatalog")
    fld_sec = sections.get("FieldsForTables")
    ds_sec  = sections.get("ExternalDataSourceCatalog")
    items = artifact.items
    occurrences = artifact_occurrence_titles(artifact)
    fld_folder_keys = {k for k, d in (fld_sec or {}).get("item_data", {}).items()
                       if k.startswith("_FLD_") and d.get("is_folder")}

    def _shown(sec, key) -> bool:
        return bool(sec) and key in sec["item_data"]

    def _name(item_id: str) -> str:
        return items[item_id].name if item_id in items else item_id

    def _inert(kind: str, label: str, reason: str) -> dict:
        return {"kind": kind, "label": label, "ok": False, "reason": reason}

    def _folder_link(bt_id: str) -> dict:
        tname = _name(bt_id)
        key = f"_FLD_{tname}"
        if key in fld_folder_keys:
            return {"kind": "fields", "label": f"Fields · {tname}",
                    "ok": True, "target": key, "section": "FieldsForTables"}
        return _inert("fields", f"Fields · {tname}", f"no field folder for base table “{tname}” ({key})")

    def _basetable_link(bt_id: str) -> dict:
        label = f"Base table · {_name(bt_id)}"
        if _shown(bt_sec, bt_id):
            return {"kind": "base_table", "label": label, "ok": True, "target": bt_id,
                    "section": "BaseTableCatalog"}
        return _inert("base_table", label, "the base table is not shown in this Explorer")

    def _to_link(to_id: str) -> dict:
        label = f"Table occurrence · {_name(to_id)}"
        if _shown(to_sec, to_id):
            return {"kind": "table_occurrence", "label": label, "ok": True, "target": to_id,
                    "section": "TableOccurrenceCatalog"}
        return _inert("table_occurrence", label, "the table occurrence is not shown in this Explorer")

    def _ds_link(src) -> dict:
        label = f"External data source · {src.data_source_name or '?'}"
        if src.data_source and _shown(ds_sec, src.data_source):
            return {"kind": "data_source", "label": label, "ok": True, "target": src.data_source,
                    "section": "ExternalDataSourceCatalog"}
        return _inert("data_source", label, src.reason or "the data source is not shown in this Explorer")

    def _table_links(to_label: str, src) -> tuple[list, list]:
        """(field-folder links, base-table links) for one occurrence's source."""
        if src is None:
            reason = f"occurrence “{to_label}” has no resolvable base table"
            return ([_inert("fields", f"Fields · {to_label}", reason)],
                    [_inert("base_table", f"Base table · {to_label}", reason)])
        if src.external:
            where = src.data_source_name or "another file"
            reason = (f"“{src.base_table_name or to_label}” is a table in external data source “{where}”, "
                      "not a table in this file")
            name = src.base_table_name or to_label
            return ([_inert("fields", f"Fields · {name}", reason)],
                    [_inert("base_table", f"Base table · {name}", reason)])
        if src.base_table is None:
            name = src.base_table_name or to_label
            reason = f"base table “{name}” not resolved: {src.reason}"
            return ([_inert("fields", f"Fields · {name}", reason)],
                    [_inert("base_table", f"Base table · {name}", reason)])
        return [_folder_link(src.base_table)], [_basetable_link(src.base_table)]

    # ── #10 — Table occurrence → field folder + base table (local) or data source (external) ──
    tos_by_basetable: dict[str, list[str]] = {}
    if to_sec:
        for to_id, entry in to_sec["item_data"].items():
            if to_id not in items or entry.get("is_folder") or entry.get("is_marker"):
                continue
            src = refs.occurrences.get(to_id)
            folders, bts = _table_links(_name(to_id), src)
            links = folders + bts
            if src is not None and src.external:
                links.append(_ds_link(src))
            elif src is not None and src.base_table:
                tos_by_basetable.setdefault(src.base_table, []).append(to_id)
            entry["struct_links"] = links

    # ── Base table → its table occurrences (packet 1285) — the reverse of #10, by identity ──
    if bt_sec:
        for bt_id, to_ids in tos_by_basetable.items():
            entry = bt_sec["item_data"].get(bt_id)
            if entry is not None:
                entry["struct_links"] = [_to_link(t) for t in sorted(set(to_ids), key=lambda t: (_name(t), t))]

    # ── #11 — Relationship → match keys + per-side field folders + TOs + base tables ─
    if not rel_sec:
        return
    for rel_id, entry in rel_sec["item_data"].items():
        item = items.get(rel_id)
        if item is None or entry.get("is_folder") or not item.xml_sources:
            continue
        try:
            _re = ET.fromstring(item.xml_sources[0].xml)
        except ET.ParseError:
            continue

        to_links: list[dict] = []
        folder_links: list[dict] = []
        bt_links: list[dict] = []
        seen_bt: set = set()
        for tag in ("LeftTable", "RightTable"):
            ref = _re.find(f"{tag}/TableOccurrenceReference")
            if ref is None:
                continue
            to_id, _state = occurrences.resolve(ref)
            label = (name_map.get(ref.get("name", ""), ref.get("name", "")) if name_map else ref.get("name", "")) or "?"
            if to_id is None:
                reason = f"no table occurrence in this file is identified by the reference to “{label}”"
                to_links.append(_inert("table_occurrence", f"Table occurrence · {label}", reason))
                folder_links.append(_inert("fields", f"Fields · {label}", reason))
                bt_links.append(_inert("base_table", f"Base table · {label}", reason))
                continue
            to_links.append(_to_link(to_id))
            src = refs.occurrences.get(to_id)
            key = (src.base_table if src is not None and src.base_table else ("to", to_id))
            if key in seen_bt:
                continue
            seen_bt.add(key)
            folders, bts = _table_links(_name(to_id), src)
            folder_links += folders
            bt_links += bts

        mk_links: list[dict] = []
        for _jp in _re.findall("JoinPredicateList/JoinPredicate"):
            for _ftag in ("LeftField", "RightField"):
                fref = _jp.find(f"{_ftag}/FieldReference")
                if fref is None:
                    continue
                tref = fref.find("TableOccurrenceReference")
                to_id = occurrences.resolve(tref)[0] if tref is not None else None
                fname = fref.get("name", "")
                if name_map:
                    fname = name_map.get(fname, fname)
                tname = _name(to_id) if to_id else (
                    (name_map.get(tref.get("name", ""), tref.get("name", "")) if name_map else tref.get("name", ""))
                    if tref is not None else "")
                if not (fname and tname):
                    continue
                label = f"{tname}::{fname}"
                if to_id is None:
                    mk_links.append(_inert("match_key", label, f"occurrence “{tname}” is not identified in this file"))
                    continue
                f_id, reason = refs.fields.resolve(fref, refs.occurrences.get(to_id))
                if f_id and fld_sec and f_id in fld_sec["item_data"]:
                    mk_links.append({"kind": "match_key", "label": label, "ok": True, "target": f_id,
                                     "section": "FieldsForTables"})
                else:
                    mk_links.append(_inert("match_key", label, reason or "the field is not shown in this Explorer"))

        groups = {}
        if mk_links:     groups["match_keys"]   = _dedup_struct(mk_links)
        if folder_links: groups["field_folders"] = _dedup_struct(folder_links)
        if to_links:     groups["table_occurrences"] = _dedup_struct(to_links)
        if bt_links:     groups["base_tables"]    = _dedup_struct(bt_links)
        if groups:
            entry["struct_groups"] = groups

def _dedup_struct(links: list[dict]) -> list[dict]:
    seen: set = set()
    out: list[dict] = []
    for l in links:
        k = (l.get("kind"), l.get("target"), l.get("label"), l.get("ok"))
        if k not in seen:
            seen.add(k)
            out.append(l)
    return out


def _link_object_field_ids(obj_dicts: list, uses_fields: list) -> None:
    """packet 1156: resolve each layout object's field binding (``TO::field``) to the field's Explorer
    item_id, using the layout's ALREADY-RESOLVED ``uses_fields`` xref (``[{id, name}]`` with name =
    ``TO::field``). Mutates obj_dicts in place, setting ``field_item_id`` on a resolvable binding — so the
    Objects tab links fields by id exactly like the xref panel. An unresolvable binding (external/unknown
    TO, or a layout with no uses_fields) gets no id and the template renders it as plain text, never a
    dead link. Scripts are unaffected (they resolve by their unique name)."""
    uf = {e.get("name"): e.get("id") for e in (uses_fields or []) if e.get("id")}
    if not uf:
        return
    for od in obj_dicts:
        f, fto = od.get("field"), od.get("field_to")
        if f and fto:
            fid = uf.get(f"{fto}::{f}")
            if fid:
                od["field_item_id"] = fid


def _relabel_relationship_xrefs(sections: dict) -> None:
    """packet 1157: FileMaker relationships have no name (keyed by id), so the xref *Used in
    relationships* group listed them by numeric id (``2``, ``3``, ``5``). Remap each entry's display
    name to the relationship item's composed ``Left → Right`` display_name (built during the item pass),
    so the xref reads like a name AND matches the relationship item title it links to. Navigation stays
    by id — display only."""
    rel_sec = sections.get("RelationshipCatalog")
    if not rel_sec:
        return
    name_by_id = {iid: d.get("display_name")
                  for iid, d in (rel_sec.get("item_data") or {}).items()
                  if d.get("display_name") and not d.get("is_folder")}
    if not name_by_id:
        return
    for sec in sections.values():
        if not isinstance(sec, dict):
            continue
        for d in (sec.get("item_data") or {}).values():
            xr = d.get("xref") or {}
            for entry in (xr.get("used_in_relationships") or []) + (xr.get("in_relationships") or []):
                nm = name_by_id.get(entry.get("id"))
                if nm:
                    entry["name"] = nm


def _build_sections_from_artifact(artifact: "Artifact", *, _catalogs=None) -> dict:  # noqa: C901
    """Build per-file Explorer data dict from an Artifact (ingestion-based path)."""
    from corpusfm.core.rendering.catalog import CatalogScope

    if _catalogs is None:
        _catalogs = CatalogScope()
    identity  = artifact.identity
    provenance = artifact.provenance
    # Prefer the server-injected sidecar map, else the self-contained map baked into
    # the artifact at ingest (Artifact.name_map). Without the fallback, addon UUID
    # references (comments, script/field refs) render unresolved when the artifact
    # carries its own map but no sidecar was injected.
    _nm: dict = getattr(artifact, "_name_map", None) or getattr(artifact, "name_map", None) or {}
    _schema_ver: str = provenance.catalog_version
    stat_step_facts: dict = {}
    _to_title = artifact_occurrence_titles(artifact)

    ingested_at = provenance.ingested_at or ""
    generated = datetime.now(timezone.utc)   # ONE instant for both generated_at fields (packet 1418)
    ts_display = ingested_at[:16].replace("T", " ") if ingested_at else ""
    ts_str = ingested_at.replace("-", "").replace(":", "").replace("T", "_")[:15]

    metadata = {
        "fm_key":            identity.file_name,
        "timestamp":         ts_str,
        "timestamp_display": ts_display,
        # Raw instants for the report's browser-local display (packet 1418); the *_display/generated_at
        # strings stay for compatibility and as the no-script fallback.
        "ingested_at_utc":   utc_iso(ingested_at),
        "generated_at_utc":  generated.isoformat(timespec="seconds"),
        "label":             identity.file_name,
        "schema_version":    provenance.catalog_version,
        "fm_version":        identity.fm_version,
        "generated_at":      generated.strftime("%Y-%m-%d %H:%M UTC"),
        "app_version":       corpusfm.__version__,
        # Ingest build = the version that BAKED this artifact's xref + rendered_text
        # (neither fully self-heals — xref not at all). If it lags the app version,
        # the baked layers may be stale → re-import. render_version stamps the heal layer.
        "ingest_build":      provenance.corpusfm_build or "?",
        "render_version":    getattr(artifact, "render_version", ""),
        "is_addon":          artifact.type.value == "AddonXML",
        "has_name_map":      any(
            i.xml_key != i.name
            for i in artifact.items.values()
            if i.section == "ScriptCatalog" and not i.is_folder
        ) if artifact.type.value == "AddonXML" else False,
    }

    # Group items by section in document order (dict preserves insertion order)
    sections_items: dict[str, list] = {}
    for _item in artifact.items.values():
        sections_items.setdefault(_item.section, []).append(_item)

    # External TO map for cross-file link detection
    external_tos_map: dict[str, str] = {}
    external_tos_by_item: dict[str, str] = {}  # a relationship end reaches its occurrence by identity
    for _item in sections_items.get("TableOccurrenceCatalog", []):
        if not _item.is_folder and _item.xml_sources:
            try:
                _te = ET.fromstring(_item.xml_sources[0].xml)
                _src_ref = _te.find("BaseTableSourceReference")
                if _src_ref is not None and _src_ref.get("type") == "ExternalDataSourceReference":
                    _ds_ref = _src_ref.find("DataSourceReference")
                    ext_name = _ds_ref.get("name", _item.name) if _ds_ref is not None else _item.name
                    external_tos_map[_item.name] = ext_name
                    external_tos_by_item[_item.item_id] = ext_name
            except ET.ParseError:
                pass

    sections: dict = {}
    search_index: list = []
    long_values: dict[str, str] = {}
    dead_count_by_section: dict[str, int] = {}

    _is_addon_xml = artifact.type.value == "AddonXML"

    # O(1) xref lookups (packet 1132). artifact.xrefs_from/to linear-scan the whole
    # xref_map on every call; the panel builder calls them once per object, so the old
    # code was O(objects × edges) — ~27 s of pure lookup on a ~10k-object solution.
    # Index once here (single pass), then every per-object lookup is O(1).
    _from_idx: dict = defaultdict(list)
    _to_idx: dict = defaultdict(list)
    # Asset usage (packet 1478) is derived here, per artifact, and lives only in these local indexes:
    # ingested or reconstructed explicit references plus exact image-content matches for inline
    # layout images. The stored xref_map is not modified.
    _usage = _asset_usage.compute(artifact)
    for _r in artifact.xref_map:
        if _r.type == ASSET_EDGE:
            continue
        _from_idx[_r.from_id].append(_r)
        _to_idx[_r.to].append(_r)
    _ref_usage = _reference_usage.compute(artifact)
    for _r in _usage.edges + _theme_usage.compute(artifact) + _occurrence_usage.compute(artifact) + _ref_usage.edges:
        _from_idx[_r.from_id].append(_r)
        _to_idx[_r.to].append(_r)

    # Usage is known when ingestion recorded it (render 17+) or the exporter reconstructed it from the
    # retained layout XML; only an artifact with neither can make no claim.
    _asset_usage_recorded = _usage.explicit_source != "none" or int(getattr(artifact, "render_version", 0) or 0) >= 17
    _asset_id_count: dict = {}
    for _it in artifact.items.values():
        if _it.section == _ASSET_SECTION and _it.xml_sources:
            _aid = asset_identity_from_xml(_it.xml_sources[0].xml)[0]
            if _aid:
                _asset_id_count[_aid] = _asset_id_count.get(_aid, 0) + 1
    # The ingestion diagnostics name each distinct unlinked reference: "LibraryCatalog/id:<id> key:…".
    _asset_unlinked: dict = {}
    for _u in (getattr(artifact.completeness_profile, "unresolved_uuids", None) or []):
        if _u.startswith(f"{_ASSET_SECTION}/id:"):
            _aid = _u[len(f"{_ASSET_SECTION}/id:"):].split(" ", 1)[0]
            _asset_unlinked.setdefault(_aid, []).append(_u.split(" ", 1)[1] if " " in _u else _u)
    for _aid, _forms in _usage.unlinked_by_id.items():
        _asset_unlinked.setdefault(_aid, []).extend(_forms)
    _inline_note = ""
    if _usage.inline_sites:
        _parts = [f"{_usage.inline_matched} linked by exact image-content match"]
        if _usage.inline_ambiguous:
            _parts.append(f"{_usage.inline_ambiguous} matching more than one catalog asset (not linked)")
        if _usage.inline_unmatched:
            _parts.append(f"{_usage.inline_unmatched} matching no catalog asset (not linked)")
        if _usage.inline_unrecognized:
            _parts.append(f"{_usage.inline_unrecognized} with no PNG/JPEG/BMP/SVG rendition to compare (not linked)")
        _inline_note = (f"Layouts embed {_usage.inline_sites} inline image(s) without a catalog ID: "
                        + "; ".join(_parts) + ".")
        if _usage.inline_sites != _usage.inline_matched:
            _inline_note += (" Images that are not linked are not attributed to any asset, so a count "
                             "here does not establish that an asset is unused.")

    _cmp_ctx = _compare_context_for(artifact)
    _fs_captured = _file_settings.captured(artifact) or not _file_settings.applies(artifact)

    for section_key, section_label in _EXPLORER_SECTION_ORDER:
        if section_key == _file_settings.SECTION and not _fs_captured:
            # Ingested before File Settings were captured: say they are unknown, never "none".
            _note_id = "_FILESETTINGS_NOT_CAPTURED"
            sections[section_key] = {
                "label": section_label, "item_names": [_note_id], "folder_children": {},
                "item_data": {_note_id: {
                    "display_name": "File Settings",
                    "summary": "File Settings were not captured for this artifact",
                    "body": _file_settings.not_captured_note(),
                    "is_folder": False, "is_separator": False, "is_marker": False,
                    "xref": {}, "xml_sources": [], "xml": "", "dead_end": False, "attrs": {},
                    "coverage_note": True}},
                "display_count": "?",
            }
            continue
        # BaseDirectoryCatalog is FM's internal package registry — meaningful only
        # in SaveAsXML (host file), not in the addon XML itself.
        if section_key == "BaseDirectoryCatalog" and _is_addon_xml:
            continue
        items_in_section = sections_items.get(section_key, [])

        # ── FieldsForTables: virtual table-folder entries ─────────────────────
        if section_key == "FieldsForTables":
            tables: dict[str, list] = {}
            for _item in items_in_section:
                if not _item.is_folder and _item.attributes.get("isFolder") != "Marker":
                    if _item.folder_path:
                        tname = _item.folder_path[0]
                    elif "::" in _item.xml_key:
                        tname = _item.xml_key.split("::", 1)[0]
                    else:
                        tname = "Unknown"
                    tables.setdefault(tname, []).append(_item)

            total_field_count = sum(len(v) for v in tables.values())
            if not tables or total_field_count == 0:
                continue

            item_data: dict = {}
            folder_children: dict = {}
            item_names_fft: list = []

            for tname in sorted(tables.keys()):
                vkey = f"_FLD_{tname}"
                fc_count = len(tables[tname])
                item_data[vkey] = {
                    "display_name": tname,
                    "summary": f"📁 {tname}",
                    "body": f"{fc_count} field{'s' if fc_count != 1 else ''}",
                    "is_folder": True, "is_separator": False, "is_marker": False,
                    "xref": {}, "xml_sources": [], "xml": "", "dead_end": False,
                }
                item_names_fft.append(vkey)
                children: list = []
                for _item in sorted(tables[tname], key=lambda it: it.name.split("::", 1)[-1].lower()):
                    summary, body = _split_rendered_text(_item.rendered_text, _item.name)
                    xref_f: dict = _field_inbound_xref(_to_idx.get(_item.item_id, ()))
                    xml_srcs = [{"catalog": s.catalog, "xml": _pretty_xml(s.xml)} for s in _item.xml_sources]
                    _fld_entry: dict = {
                        "display_name": _item.name.split("::", 1)[-1],  # bare field name for the sidebar; filter_text keeps TABLE::FIELD
                        "filter_text":  _item.name,
                        "summary": summary, "body": body,
                        "is_folder": False, "is_separator": False, "is_marker": False,
                        "xref": xref_f,
                        "xml_sources": xml_srcs,
                        "xml": xml_srcs[0]["xml"] if xml_srcs else "",
                        "attrs": _item.attributes,
                        "dead_end": _item.dead_end,
                    }
                    _ck = _created_key(_item.attributes)
                    if _ck is not None:
                        _fld_entry["sort_created"] = _ck
                    _fld_entry["sort_type"] = _field_type_group(_item.attributes)
                    if _item.xml_sources:
                        try:
                            _fe = ET.fromstring(_item.xml_sources[0].xml)
                            _ft = _fe.get("fieldType") or _fe.get("fieldtype", "Normal")
                            _field_calcs: list[dict] = []

                            def _xcalc(el: ET.Element) -> str:
                                # Descendant search (.//): FM nests auto-enter calcs as
                                # AutoEnter/Calculated/Calculation/Text, not a direct child.
                                # Mirrors render_field's _calc_text — no _ADDON_CMT_LF_PAT:
                                # the resolved comment fragment carries its own trailing
                                # newline, so re-inserting one double-spaced the line.
                                t = el.find(".//Calculation/Text")
                                if t is not None and t.text:
                                    return t.text.strip()
                                c = el.find(".//Calculation")
                                if c is not None and c.text:
                                    return c.text.strip()
                                return ""

                            if _ft == "Calculated":
                                _f = _xcalc(_fe)
                                if _f:
                                    if _nm: _f = _resolve_uuids(_f, _nm)
                                    _field_calcs.append({"label": "Formula", "text": _f})

                            # FM encodes the auto-enter kind in AutoEnter@type (the old
                            # `calculation="True"` read was dead — see render_field).
                            _auto = _fe.find("AutoEnter")
                            if _auto is not None and _auto.get("type") == "Calculated" and _ft != "Calculated":
                                _f = _xcalc(_auto)
                                if _f:
                                    if _nm: _f = _resolve_uuids(_f, _nm)
                                    _field_calcs.append({"label": "Auto-enter formula", "text": _f})

                            _val = _fe.find("Validation")
                            if _val is not None:
                                _f = _xcalc(_val)
                                if _f:
                                    if _nm: _f = _resolve_uuids(_f, _nm)
                                    _field_calcs.append({"label": "Validation formula", "text": _f})

                            if _field_calcs:
                                _fld_entry["field_calcs"] = _field_calcs
                                # Formulas now live in line-numbered blocks — drop them
                                # from the body so they aren't shown twice.
                                _fld_entry["body"] = _strip_calc_lines(_fld_entry["body"])
                        except ET.ParseError:
                            pass
                    item_data[_item.item_id] = _fld_entry
                    item_names_fft.append(_item.item_id)
                    children.append(_item.item_id)
                    search_index.append(_search_entry(section_key, _item, _item.rendered_text, summary,
                                                      None, False, name=f"{tname}::{_item.name}"))
                    if _item.dead_end:
                        dead_count_by_section[section_key] = dead_count_by_section.get(section_key, 0) + 1
                folder_children[vkey] = children

            sections[section_key] = {
                "label": section_label,
                "item_names": item_names_fft,
                "item_data": item_data,
                "folder_children": folder_children,
                "default_collapsed": True,
                "display_count": total_field_count,
            }
            continue

        if not items_in_section:
            continue

        item_data = {}

        for _item in items_in_section:
            is_marker    = _item.attributes.get("isFolder") == "Marker"
            is_separator = _item.attributes.get("isSeparatorItem") == "True"
            is_fldr      = _item.is_folder

            if is_marker:
                item_data[_item.item_id] = {
                    "display_name": _item.name, "summary": "", "body": "",
                    "is_folder": False, "is_separator": False, "is_marker": True,
                    "xref": {}, "xml_sources": [], "xml": "", "dead_end": False,
                }
                continue

            summary, body = _split_rendered_text(_item.rendered_text, _item.name)
            search_rendered = _item.rendered_text
            if section_key in _SOURCE_READ_SECTIONS and not is_fldr and not is_separator and _item.xml_sources:
                # Read from the STORED source with the current renderer (packet 1478), so an artifact
                # ingested before the menu/theme detail renderer shows it too, exactly as Diff compares.
                search_rendered = _compare_body(_item, _cmp_ctx)
                summary, body = _split_rendered_text(search_rendered, _item.name)
            search_sources = None
            xml_srcs = [{"catalog": s.catalog, "xml": _pretty_xml(s.xml)} for s in _item.xml_sources]
            primary_xml = xml_srcs[0]["xml"] if xml_srcs else ""

            xref_item: dict = {}
            if not is_fldr and not is_separator:
                froms = _from_idx.get(_item.item_id, ())
                tos   = _to_idx.get(_item.item_id, ())

                # Generic, dispatch-driven grouping (packet 1132) — replaces the old
                # per-section if/elif cherry-pick; coverage is pinned per (section, type,
                # direction) by _XREF_DISPATCH + the coverage guard.
                xref_item.update(_build_object_xref_groups(section_key, froms, tos))

                # Cross-file panels are derived from XML (not xref edges), so they stay as
                # per-section special cases alongside the generic groups.
                if section_key == "ScriptCatalog":
                    step_src = next((s for s in _item.xml_sources if s.catalog != section_key), None)
                    if step_src is None and _item.xml_sources:
                        step_src = _item.xml_sources[0]
                    if step_src:
                        cross = _find_cross_file_calls(step_src.xml, identity.file_name)
                        if cross:
                            xref_item["cross_calls"] = cross

                elif section_key == "RelationshipCatalog":
                    if external_tos_map and _item.xml_sources:
                        try:
                            _cross: list[dict] = []
                            _seen_ext: set[str] = set()
                            _xml_e = ET.fromstring(_item.xml_sources[0].xml)
                            for _side_tag in ("LeftTable", "RightTable"):
                                _side = _xml_e.find(_side_tag)
                                if _side is not None:
                                    _to_key = _to_title.resolve(_side.find("TableOccurrenceReference"))[0]
                                    if _to_key in external_tos_by_item:
                                        _ef = external_tos_by_item[_to_key]
                                        if _ef not in _seen_ext:
                                            _seen_ext.add(_ef)
                                            _cross.append({"file": _ef})
                            if _cross:
                                xref_item["cross_files"] = _cross
                        except ET.ParseError:
                            pass

                elif section_key == "ValueListCatalog":
                    # A source field on an external occurrence: the file named by that occurrence's own
                    # data source, reached by occurrence identity (never by occurrence name).
                    if external_tos_by_item and _item.xml_sources:
                        _cross: list[dict] = []
                        _seen_ext: set[str] = set()
                        for _src in _item.xml_sources:
                            try:
                                _opts_e = ET.fromstring(_src.xml)
                            except ET.ParseError:
                                continue
                            for _fref in _opts_e.iter("FieldReference"):
                                _to_key2 = _to_title.resolve(_fref.find("TableOccurrenceReference"))[0]
                                _ef2 = external_tos_by_item.get(_to_key2)
                                if _ef2 and _ef2 not in _seen_ext:
                                    _seen_ext.add(_ef2)
                                    _cross.append({"file": _ef2})
                        if _cross:
                            xref_item["cross_files"] = _cross

            entry: dict = {
                "display_name": _item.name,
                "summary": summary, "body": body,
                "is_folder": is_fldr, "is_separator": is_separator, "is_marker": False,
                "xref": xref_item,
                **({"ref_unresolved": _ref_usage.unresolved[_item.item_id]}
                   if _item.item_id in _ref_usage.unresolved else {}),
                **({"grant_folders": _ref_usage.folder_grants[_item.item_id]}
                   if _item.item_id in _ref_usage.folder_grants else {}),
                "xml_sources": xml_srcs,
                "xml": primary_xml,
                "attrs": _item.attributes,
                "dead_end": _item.dead_end,
            }
            _ck = _created_key(_item.attributes)
            if _ck is not None:
                entry["sort_created"] = _ck
            if section_key == "LayoutCatalog" and not is_fldr and not is_separator:
                _layout_xml = _item.xml_sources[0].xml if _item.xml_sources else ""
                # The Layout view is built in the browser, for the selected layout only, from this
                # source and its own referenced theme — never precomputed here (no cross-theme merge).
                objs = extract_layout_objects(_layout_xml)
                if objs:
                    obj_dicts = [o.to_dict() for o in objs]
                    _link_object_field_ids(obj_dicts, xref_item.get("uses_fields"))
                    # Objects that hold their own inline image: a count only; the browser decodes the
                    # selected one from this layout's source on an explicit "Show image" click.
                    _oimg = _usage.object_images.get(_item.item_id, {})
                    for _od in obj_dicts:
                        _z = _od.get("z", 0)         # to_dict drops a zero z
                        if _oimg.get(_z):
                            _od["inline_images"] = _oimg[_z]
                    entry["objects"] = obj_dicts

            if section_key == "ScriptCatalog" and not is_fldr and not is_separator:
                step_src = next((s for s in _item.xml_sources if s.catalog == "StepsForScripts"), None)
                if step_src:
                    # Parse the UNRESOLVED step XML — resolving addon UUIDs into the XML
                    # first can inject XML-special chars (a calc like " <= ?" has a raw
                    # '<'), breaking ET.fromstring and silently dropping the whole steps
                    # list (no line numbers, no highlighting). Resolve the rendered
                    # strings instead, mirroring the pipeline's rendered_text path.
                    steps_list, _ = _render_script_steps(
                        step_src.xml, _schema_ver, include_display_parts=True,
                        _catalogs=_catalogs,
                    )
                    if _nm:
                        for _s in steps_list:
                            _s["full_text"] = _resolve_uuids(_s["full_text"], _nm)
                            for _part in _s.get("display_parts") or []:
                                _part["text"] = _resolve_uuids(_part["text"], _nm)
                            ol = _resolve_uuids(_s["one_line"], _nm)
                            # one_line truncates each param at 100 chars BEFORE resolution,
                            # which can cut an addon UUID in half (it then won't resolve).
                            # When that happened, collapse the resolved full_text instead.
                            if "com.fmi." in ol:
                                ol = _s["full_text"].replace("\r\n", "\n").replace("\r", "\n").replace("\n", "¶")
                            _s["one_line"] = ol
                    stat_step_facts[_item.item_id] = step_facts(steps_list)
                    step_lines: list[str] = []
                    bounded_steps_body = _pool_long_step_parameters(steps_list, long_values, step_lines)
                    # Oversize presentation cap (packet 1282) — annotated AFTER every full_text
                    # transformation, so the marker's size/SHA describe the exact bytes the
                    # "Show anyway" control reveals. The template's oversize branch renders the
                    # marker and never hands this text to the highlighter.
                    for _s in steps_list:
                        _ft_bytes = _s.get("full_text", "").encode("utf-8")
                        if len(_ft_bytes) > DEFAULT_LARGE_THRESHOLD:
                            _s["oversize"] = large_marker(_ft_bytes)
                    if steps_list:
                        entry["steps"] = steps_list
                        entry["body"] = bounded_steps_body
                        search_sources = _script_search_sources(steps_list, step_lines)
                        _refs = _long_search_refs(steps_list)
                        if _refs:
                            search_sources["long_refs"] = _refs

            if section_key == "RelationshipCatalog" and not is_fldr and not is_separator and _item.xml_sources:
                try:
                    _rel_elem = ET.fromstring(_item.xml_sources[0].xml)
                    _lt = _rel_elem.find("LeftTable/TableOccurrenceReference")
                    _rt = _rel_elem.find("RightTable/TableOccurrenceReference")
                    if _lt is not None and _rt is not None:
                        _ln, _lstate = _to_title.endpoint(_lt, _nm)
                        _rn, _rstate = _to_title.endpoint(_rt, _nm)
                        entry["display_name"] = f"{_ln} → {_rn}"
                        entry["sort_left"]  = _ln   # sort-by-left-side-name
                        entry["sort_right"] = _rn   # sort-by-right-side-name
                        # Structured predicates so the sidebar/header can flip a
                        # relationship's sides client-side (op inverted for non-=).
                        _preds = []
                        _jpl = _rel_elem.find("JoinPredicateList")
                        if _jpl is not None:
                            for _jp in _jpl.findall("JoinPredicate"):
                                _pt = _jp.get("type", "")
                                _lf = _jp.find("./LeftField/FieldReference")
                                _rf = _jp.find("./RightField/FieldReference")
                                _lfn = _lf.get("name", "") if _lf is not None else ""
                                _rfn = _rf.get("name", "") if _rf is not None else ""
                                if _nm:
                                    _lfn = _nm.get(_lfn, _lfn)
                                    _rfn = _nm.get(_rfn, _rfn)
                                _preds.append({"lf": _lfn,
                                               "op": "=" if _pt == "Equal" else _pt,
                                               "rf": _rfn})
                        entry["rel"] = {"l": _ln, "r": _rn, "lstate": _lstate, "rstate": _rstate, "preds": _preds,
                                        "lset": _relationship_side_settings(_rel_elem.find("LeftTable"), _nm),
                                        "rset": _relationship_side_settings(_rel_elem.find("RightTable"), _nm)}
                except ET.ParseError:
                    pass

            if section_key == "ThemeCatalog" and not is_fldr and not is_separator and _item.xml_sources:
                try:
                    _disp = ET.fromstring(_item.xml_sources[0].xml).get("Display", "")
                    if _disp:
                        entry["display_name"] = _disp  # FileMaker's theme name; internal id stays in the body
                except ET.ParseError:
                    pass

            if section_key == "ValueListCatalog" and not is_fldr and not is_separator and _item.xml_sources:
                entry["sort_source"] = _vl_source_group(_item.xml_sources[0].xml)

            if section_key == "CustomFunctionsCatalog" and not is_fldr and not is_separator and _item.xml_sources:
                entry["display_name"] = _cf_signature(_item.xml_sources[0].xml, _item.name)  # Func ( param ; param )
                entry["sort_avail"]   = _cf_avail_group(_item.xml_sources[0].xml)
                _cf_f = _cf_formula_text(_item.xml_sources, _nm)
                if _cf_f:
                    # Isolate the formula into a line-numbered block; the body keeps
                    # the Parameters/Access header (everything before the blank line).
                    entry["field_calcs"] = [{"label": "Formula", "text": _cf_f}]
                    entry["body"] = (body or "").split("\n\n", 1)[0]

            if section_key == _ASSET_SECTION and _item.xml_sources:
                # Asset Catalog (packet 1478): metadata from the STORED source, so an artifact
                # ingested before the asset renderer reads truthfully too. The payload stays only in
                # xml_sources (one copy); the preview decodes it in the browser on explicit request.
                _am = asset_metadata(_item.xml_sources[0].xml)
                _alines = asset_summary_lines(_am)
                entry["display_name"] = _am.label
                entry["summary"] = summary = _am.label
                entry["body"] = "\n".join(_alines)
                entry["xml"] = ""
                _ad = _am.to_dict()
                _ad["usage_recorded"] = _asset_usage_recorded
                # A count of resolved reference SITES, not of distinct objects.
                _uses = _to_idx.get(_item.item_id, ())
                _ad["use_count"] = len(_uses)
                _ad["use_explicit"] = sum(1 for _r in _uses if getattr(_r, "kind", "") == _asset_usage.EXPLICIT)
                _ad["use_content"] = sum(1 for _r in _uses if getattr(_r, "kind", "") == _asset_usage.CONTENT)
                if not _am.id:
                    _ad["usage_unknown"] = ("This asset carries no ID, so no layout reference or image-content "
                                            "match can be linked to it; its usage cannot be determined.")
                elif _asset_id_count.get(_am.id, 0) > 1:
                    _ad["usage_unknown"] = (f"{_asset_id_count[_am.id]} catalog assets carry ID {_am.id}, "
                                            "so references to that ID are ambiguous and none is linked; "
                                            "this asset's usage cannot be determined.")
                if _usage.ambiguous_by_item.get(_item.item_id):
                    _ad["content_ambiguous"] = (
                        f"{_usage.ambiguous_by_item[_item.item_id]} inline layout image(s) hold exactly this "
                        "asset's image but also another catalog asset's (or one without a unique ID); "
                        "they are not linked.")
                if _inline_note:
                    _ad["inline_note"] = _inline_note
                _unl = _asset_unlinked.get(_am.id, [])
                if _unl:
                    _ad["unlinked"] = (f"{len(_unl)} distinct layout reference form(s) name ID {_am.id} "
                                       "but were not linked: " + "; ".join(_unl[:3])
                                       + ("…" if len(_unl) > 3 else ""))
                entry["asset"] = _ad
                search_rendered = _am.label + "\n" + "\n".join(_alines)

            item_data[_item.item_id] = entry

            if not is_separator:
                search_index.append(_search_entry(section_key, _item, search_rendered, summary,
                                                  search_sources, is_fldr, title=entry.get("display_name", "") if section_key in ("RelationshipCatalog", _ASSET_SECTION) else ""))
                if _item.dead_end and not is_fldr:
                    dead_count_by_section[section_key] = dead_count_by_section.get(section_key, 0) + 1

        fc = _build_folder_children_from_artifact(items_in_section, item_data)
        item_names = [
            _item.item_id for _item in items_in_section
            if not item_data.get(_item.item_id, {}).get("is_marker")
        ]
        sections[section_key] = {
            "label": section_label,
            "item_names": item_names,
            "item_data": item_data,
            "folder_children": fc,
        }

    _aggregate_file_settings(sections)

    # Structural nav shortcuts (#10/#11) — resolved here against the FINISHED sections
    # so every clickable target provably exists; unresolvable targets become inert
    # placeholders (no nav binding). One-way only; no new canonical xref edges.
    _inject_structural_shortcuts(sections, artifact, _nm, _ref_usage)
    _relabel_relationship_xrefs(sections)   # packet 1157: xref lists relationships by NAME, not id

    section_order = [
        [k, v["label"], v.get("display_count", len(v["item_names"])),
         dead_count_by_section.get(k, 0)]
        for k, v in sections.items()
    ]

    # The derived AI-oriented perspectives (workflows / security / structure / ai_usage)
    # are NO LONGER injected into the Explorer data blob — their human-UI overlays were
    # removed (inbox packet 002, Batch 2). Explorer is the human artifact-inspection lens;
    # those compressed perspectives are reachable over MCP instead. The builder functions
    # (core.workflows / core.structure_intent / core.ai_usage and the local
    # _build_security_from_artifact) are intentionally kept for MCP + Diff + tests.

    # About data = the baked completeness profile, but recompute the deterministic
    # render diagnostics FRESH so an artifact stored before this existed still shows
    # them (rendered_text self-heals; the profile's lists do not).
    _about = artifact.completeness_profile.to_dict()
    try:
        from corpusfm.core.render_diagnostics import scan as _scan_render
        _fresh = _scan_render(artifact.items.values(), bool(_nm), _schema_ver,
                              _catalogs=_catalogs)
        _about["unresolved_in_render"] = _fresh["unresolved_in_render"]
        _about["empty_renders"] = _fresh["empty_renders"]
    except Exception:
        pass

    return {
        "file_key":       identity.file_name,
        "metadata":       metadata,
        "sections":       sections,
        "section_order":  section_order,
        "search_index":   search_index,
        "long_values":    long_values,
        "xref_available":  len(artifact.xref_map) > 0,
        "graph":           _build_graph_data_from_artifact(artifact),
        "artifact_type":   artifact.type.value,
        "about":           _about,
        "statistics":      explorer_statistics(artifact, stat_step_facts),
    }


def _build_security_from_artifact(artifact) -> dict:
    """Per privilege set, the objects it can reach (from PrivilegeAccess edges) + the
    accounts assigned to it (AccountPrivilege) — the security graph, browseable. The
    same edges the AI reads; nothing rendered, just regrouped for the human."""
    _SECMAP = {"LayoutCatalog": "layouts", "ScriptCatalog": "scripts",
               "ValueListCatalog": "value_lists", "BaseTableCatalog": "tables"}
    sets: dict = {}

    def _slot(name, item_id=""):
        slot = sets.setdefault(name, {
            "name": name, "item_id": "", "layouts": [], "scripts": [], "value_lists": [],
            "tables": [], "write_tables": [], "accounts": []})
        if item_id and not slot["item_id"]:
            slot["item_id"] = item_id      # the privilege set's own stable id, for agent drill-down
        return slot

    for r in artifact.xref_map:
        if r.type == "PrivilegeAccess":
            tgt = artifact.items.get(r.to)
            bucket = _SECMAP.get(tgt.section if tgt else "", "")
            if bucket:
                _slot(r.from_name, r.from_id)[bucket].append(r.to_name)
                if bucket == "tables" and r.mode == "write":
                    _slot(r.from_name, r.from_id)["write_tables"].append(r.to_name)
        elif r.type == "AccountPrivilege":
            _slot(r.to_name, r.to)["accounts"].append(r.from_name)

    for s in sets.values():
        for k in ("layouts", "scripts", "value_lists", "tables", "write_tables", "accounts"):
            s[k] = sorted(set(s[k]))
        s["reach"] = len(s["layouts"]) + len(s["scripts"]) + len(s["value_lists"]) + len(s["tables"])
    items = sorted(sets.values(), key=lambda s: (-s["reach"], s["name"]))
    return {"items": items}


# ── Template loader ───────────────────────────────────────────────────────────

_TEMPLATES_DIR = Path(__file__).parent / "templates"


def _load_template(name: str) -> str:
    return (_TEMPLATES_DIR / name).read_text(encoding="utf-8")


# The save-time marker (template line ~648): deliberately left literal in the output so the
# in-browser _savePage() can find `var appData = __CORPUSFM_APPDATA__;` inside the base64'd save
# template and re-inject the live data. It is NEVER a render kwarg — exempt from the strict check.
_APPDATA_MARKER = "__CORPUSFM_APPDATA__"


def _render_template(template: str, **kwargs: str) -> str:
    # Fail-loud (packet 073-G): every __CORPUSFM_<KEY>__ placeholder in the template must have a
    # matching kwarg — EXCEPT the APPDATA save marker. A renamed/typo'd/new placeholder with no
    # value would otherwise ship as a literal sentinel and silently corrupt the standalone HTML.
    present = set(_re.findall(r"__CORPUSFM_[A-Z0-9_]+__", template))
    provided = {f"__CORPUSFM_{k.upper()}__" for k in kwargs}
    unfilled = present - provided - {_APPDATA_MARKER}
    if unfilled:
        raise AssertionError(f"Explorer template placeholder(s) with no value: {sorted(unfilled)}")
    # One pass: captured text inside a value may look like a placeholder, and must stay as it is.
    return _re.sub(r"__CORPUSFM_[A-Z0-9_]+__",
                   lambda m: kwargs.get(m.group(0)[len("__CORPUSFM_"):-2].lower(), m.group(0)), template)



# ── Public API ─────────────────────────────────────────────────────────────────

def generate_explorer_html(inputs: "list[Artifact]", syntax_palettes: object = None) -> Path:
    """Build a self-contained Explorer HTML for one or more artifacts.

    inputs: list[Artifact] — produced by the ingestion pipeline.
    Returns a Path to a file in a system temp directory.
    Caller is responsible for opening it (e.g. webbrowser.open(str(path))).
    """
    from corpusfm.artifact import Artifact as _ArtifactCls
    if not inputs or not all(isinstance(a, _ArtifactCls) for a in inputs):
        raise TypeError("generate_explorer_html requires a non-empty list of Artifact objects")
    from corpusfm.core.rendering.catalog import CatalogScope
    catalogs = CatalogScope()
    files = [_build_sections_from_artifact(art, _catalogs=catalogs) for art in inputs]
    _apply_combined_cross_file_overlay(files, list(inputs))
    data = {"files": files, "multi_file": len(files) > 1}
    first_meta = data["files"][0]["metadata"]

    if data["multi_file"]:
        keys = "_".join(f["file_key"] for f in data["files"])
        out_name = f"{keys}_{first_meta['timestamp']}_explorer.html"
        title = "CorpusFM Explorer — " + " + ".join(f["file_key"] for f in data["files"])
    else:
        out_name = f"{first_meta['fm_key']}_{first_meta['timestamp']}_explorer.html"
        title = f"CorpusFM Explorer — {first_meta['fm_key']}"

    import base64 as _base64
    data_json_str = script_json(data)

    # Build a save template: full HTML with appData replaced by a sentinel.
    # _savePage decodes this and re-injects JSON.stringify(appData) at save time,
    # avoiding the outerHTML approach which bakes in Alpine's runtime DOM mutations.
    from corpusfm.extensions.export.syntax_palettes import palette_css, resolve_selection
    selected = resolve_selection(syntax_palettes)
    _tpl      = _load_template("explorer.html")
    _css      = _load_template("explorer.css") + "\n" + palette_css(selected)
    _fmhl_js  = _load_template("explorer_highlight.js")
    _graph_js = _load_template("explorer_graph.js")
    _layout_js = _load_template("explorer_layout.js")
    _common = dict(
        # title lands in <title>…</title> (HTML), filename in `var filename = …;` (JS in <script>).
        # Both derive from the FM `File=` attribute — escape per-context or a crafted name is stored XSS.
        # _savePage replaces the first `var appData = <marker>;`, and the title comes before the real one,
        # so a file name holding that text must not carry the marker literally. It decodes the same.
        title=_html.escape(title).replace("__CORPUSFM_", "&#95;_CORPUSFM_"),
        css=_css,
        alpine_js=_load_vendor("alpine.min.js"),
        fuse_js=_load_vendor("fuse.min.cjs"),
        filename=script_json(out_name),
        fmhl_js=_fmhl_js,
        graph_js=_graph_js,
        layout_js=_layout_js,
        time_js=browser_time_js(),
        node_icon=_load_asset("corpusfm-wordmark-darkmode.svg"),
        hdr_wm_light=_load_asset("corpusfm-wordmark-lightmode.svg"),
        wordmark=_load_asset("wordmark.svg"),
        calc_palette=selected.calculation,
        script_palette=selected.script,
        palette_version=str(selected.as_dict()["version"]),
    )

    html_no_data = _render_template(_tpl, **_common, data_json=_APPDATA_MARKER, save_tpl_b64="")
    save_tpl_b64 = _base64.b64encode(html_no_data.encode("utf-8")).decode("ascii")

    html = _render_template(_tpl, **_common, data_json=data_json_str, save_tpl_b64=save_tpl_b64)

    # Fail-loud (packet 073-G): the "save as HTML" feature depends on the APPDATA marker surviving —
    # the save template (post-base64) must still carry the exact re-injection target, and the marker
    # must remain in the final HTML. A renamed sentinel would break save silently; catch it here.
    if f"var appData = {_APPDATA_MARKER};" not in html_no_data:
        raise AssertionError("Explorer save template lost its appData re-injection marker")
    if _APPDATA_MARKER not in html:
        raise AssertionError("Explorer save marker missing from rendered HTML")

    tmp_dir = Path(tempfile.mkdtemp(prefix="corpusfm_explorer_"))
    # Slugify the ON-DISK name only (packet 082): fm_key derives from the untrusted FM `File=`
    # attribute — a `/` or other path metacharacter must not steer the write outside tmp_dir.
    # The value embedded in the HTML (filename=…) is escaped separately above.
    from corpusfm.core.git_formatter._renderer import slugify as _slugify
    out_path = tmp_dir / _slugify(out_name)
    out_path.write_text(html, encoding="utf-8")
    return out_path
