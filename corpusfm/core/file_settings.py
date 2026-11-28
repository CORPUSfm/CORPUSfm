"""File Settings — the file-level options a SaveAsXML carries outside every catalog (packet 1478).

FileMaker exports them as the children of the root ``<Metadata>`` block (inside an ``AddAction``-style
wrapper, or directly), e.g. ``WindowState``, ``PageSetup``, ``Login``, ``Defaults``, ``IconData`` and
the file-level ``ScriptTriggers``. A root child other than ``Structure``/``DDR_INFO``/``Metadata`` is
captured the same way, so nothing outside the catalogs is silently dropped.

One artifact item per setting TAG (``FileSettings/<tag>``) — the tag is the stable identity, never a
value, a rendered label, or the order of unrelated settings. Every fragment that carries the same tag
is kept, in document order, as its own ``xml_source``: a repeated tag is grouped, never overwritten.

Text exposure is bounded and honest: an embedded binary (the file icon) is summarised by size and
SHA-256; a stored password is never written into text (``Password`` reads ``[redacted]`` in stored
text and a per-process keyed fingerprint in Diff comparison text), while the full source stays in the
item's retained XML.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass

from corpusfm.core import safe_xml as ET

SECTION = "FileSettings"
LABEL = "File Settings"
#: The render version from which ingestion captures File Settings. An artifact stamped below it
#: carries no File Settings items because they were never captured — not because the file had none.
CAPTURED_FROM_RENDER = 18

_SKIP_ROOT = ("Structure", "DDR_INFO", "Metadata")

#: Readable names for the categories FileMaker 21–26.1.1 exports. Unknown tags keep their tag.
TAG_LABELS = {
    "WindowState": "Window State",
    "PageSetup": "Page Setup",
    "HideWebDirectSharing": "Hide from WebDirect launch center",
    "HideClientSharing": "Hide from FileMaker Pro launch center",
    "Encryption": "Encryption",
    "Minimum": "Minimum allowed version",
    "Login": "Log In Using",
    "SavePassword": "Save Password",
    "ShowSignInFields": "Show Sign-In Fields",
    "Defaults": "Open — Switch to Layout",
    "HideToolbars": "Hide Toolbars",
    "UseDefaultFields": "Use Default Fields",
    "IconData": "File Icon",
    "ScriptTriggers": "File Script Triggers",
}


@dataclass(frozen=True)
class Fragment:
    tag: str
    origin: str     # where it sat: "Metadata/AddAction", "Metadata", or "root"
    xml: str


def capture(root) -> list[Fragment]:
    """Every file-level setting element of a parsed export root, in document order."""
    out: list[Fragment] = []
    for top in root:
        if top.tag == "Metadata":
            for action in top:
                if action.tag.endswith("Action"):
                    for child in action:
                        out.append(Fragment(child.tag, f"Metadata/{action.tag}",
                                            ET.tostring(child, encoding="unicode")))
                else:
                    out.append(Fragment(action.tag, "Metadata", ET.tostring(action, encoding="unicode")))
        elif top.tag not in _SKIP_ROOT:
            out.append(Fragment(top.tag, "root", ET.tostring(top, encoding="unicode")))
    return out


def grouped(fragments) -> "dict[str, list[Fragment]]":
    """Tag → its fragments in document order (first appearance orders the tags)."""
    out: dict[str, list[Fragment]] = {}
    for f in fragments:
        out.setdefault(f.tag, []).append(f)
    return out


def item_id(tag: str) -> str:
    return f"{SECTION}/{tag}"


def setting_tag(item) -> str:
    """The tag an item stands for — from its retained source, else its stored key."""
    for src in getattr(item, "xml_sources", None) or []:
        try:
            return ET.fromstring(src.xml).tag
        except ET.ParseError:
            continue
    return getattr(item, "xml_key", "") or getattr(item, "name", "") or ""


_SCHEMA_TYPES = frozenset({"SaveAsXML", "AddonXML", "MergedXML"})


def applies(artifact) -> bool:
    """File Settings exist only for a schema export; a clip or other deliverable has no file options."""
    t = getattr(getattr(artifact, "type", None), "value", getattr(artifact, "type", ""))
    return t in _SCHEMA_TYPES


def captured(artifact) -> bool:
    """Whether this artifact's ingestion captured File Settings at all."""
    if any(it.section == SECTION for it in artifact.items.values()):
        return True
    return int(getattr(artifact, "render_version", 0) or 0) >= CAPTURED_FROM_RENDER


def not_captured_note(side: str = "") -> str:
    who = (f"Snapshot{'s' if len(side) > 1 else ''} {' and '.join(side)} "
           f"{'were' if len(side) > 1 else 'was'}") if side else "This artifact was"
    return (f"{who} ingested before File Settings were captured (render version below "
            f"{CAPTURED_FROM_RENDER}), so file-level options (window state, page setup, sign-in, "
            "default layout, file icon, file script triggers, …) are unknown there — not absent. "
            "Re-ingest from the source XML to read and compare them.")


def coverage_note(art_a, art_b) -> str:
    """Why File Settings cannot be compared between two schema artifacts, or "" when they can (or
    when either side is not a schema export, which has no file options at all)."""
    if not (applies(art_a) and applies(art_b)):
        return ""
    missing = "".join(side for side, art in (("A", art_a), ("B", art_b)) if not captured(art))
    return not_captured_note(missing) if missing else ""


# ── file-level script triggers (one capture feeds xref edges AND dead-end analysis) ──────────

@dataclass(frozen=True)
class FileTrigger:
    action: str
    trigger_id: str
    script_ref: object      # the ScriptReference element (or None)


def file_triggers(fragments) -> list[FileTrigger]:
    out: list[FileTrigger] = []
    for f in fragments:
        if f.tag != "ScriptTriggers":
            continue
        try:
            el = ET.fromstring(f.xml)
        except ET.ParseError:
            continue
        for t in el.iter("ScriptTrigger"):
            out.append(FileTrigger(t.get("action", ""), t.get("id", ""), t.find(".//ScriptReference")))
    return out


# ── text ─────────────────────────────────────────────────────────────────────────────────────

#: Elements whose text is an encoded payload by FileMaker's own declaration — the only places a
#: value is summarised by size + SHA-256. Everything else, however long (a formula, a comment), is
#: human text and stays readable and searchable.
_PAYLOAD_TAGS = frozenset({"Stream", "Image", "BinaryData", "Data"})
_SECRET_RE = re.compile(r"password|passwd|secret", re.I)
_FINGERPRINT_KEY = os.urandom(32)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_payload(el) -> bool:
    """A declared encoded payload: a Stream/Image/BinaryData/Data element whose text is not a short
    id/hex code (a Stream typed Base64 is a payload whatever its length)."""
    if el.tag not in _PAYLOAD_TAGS:
        return False
    text = (el.text or "").strip()
    if not text:
        return False
    return el.get("type", "") == "Base64" or len(text) > 64


def binary_summary(text: str) -> str:
    t = (text or "").strip()
    return f"[{len(t)} encoded characters · SHA-256 {digest(t)}]"


def is_secret(name: str) -> bool:
    return bool(_SECRET_RE.search(name or ""))


def secret_text(value: str, *, for_compare: bool) -> str:
    """Stored text never carries a secret. Compare text carries a fingerprint keyed per process, so
    two snapshots compared in one run differ exactly when the secret differs, and the fingerprint is
    useless outside that run."""
    if not value:
        return "(empty)"
    if not for_compare:
        return "[redacted]"
    fp = hmac.new(_FINGERPRINT_KEY, value.encode("utf-8"), hashlib.sha256).hexdigest()[:12]
    return f"[redacted · comparison fingerprint {fp}]"


def attr_value(name: str, value: str, *, for_compare: bool = False) -> str:
    return secret_text(value, for_compare=for_compare) if is_secret(name) else value


def _attrs(el, for_compare: bool = False) -> str:
    return " ".join(f'{k}="{attr_value(k, v, for_compare=for_compare)}"' for k, v in el.attrib.items())


def xml_lines(el, indent: str = "  ", *, skip: frozenset = frozenset(), for_compare: bool = False) -> list[str]:
    """A lossless, readable outline of an element: tag, every attribute in source order, text, and
    every child — except a declared encoded payload (summarised by size + SHA-256) and a secret
    element or attribute (redacted). Used for every setting/child a dedicated renderer does not name."""
    out: list[str] = []
    head = el.tag
    a = _attrs(el, for_compare)
    if a:
        head += f" {a}"
    text = (el.text or "").strip()
    if text and is_secret(el.tag):
        out.append(f"{indent}{head}: {secret_text(text, for_compare=for_compare)}")
    elif is_payload(el):
        out.append(f"{indent}{head}: {binary_summary(text)}")
    elif text and "\n" in text:
        out.append(f"{indent}{head}:")
        out.extend(f"{indent}  | {ln}" for ln in text.splitlines())
    elif text:
        out.append(f"{indent}{head}: {text}")
    else:
        out.append(f"{indent}{head}")
    for c in el:
        if c.tag in skip:
            continue
        out.extend(xml_lines(c, indent + "  ", skip=skip, for_compare=for_compare))
    return out


def _yes(v: "str | None") -> str:
    if v is None:
        return "(not exported)"
    return {"True": "Yes", "False": "No"}.get(v, v)


def _ref(r) -> str:
    if r is None:
        return "(none)"
    name = r.get("name", "") or "(unnamed)"
    rid = r.get("id", "")
    return f"{name} (ID {rid})" if rid else name


def _trigger_lines(el, for_compare: bool) -> list[str]:
    out = []
    for t in el.findall("ScriptTrigger"):
        extra = {k: v for k, v in t.attrib.items() if k not in ("action", "id")}
        sr = t.find("ScriptReference")
        line = f"  {t.get('action', '?')} → {_ref(sr)}"
        if t.get("id"):
            line += f"  [trigger {t.get('id')}]"
        if extra:
            line += "  " + " ".join(f"{k}={attr_value(k, v, for_compare=for_compare)}" for k, v in extra.items())
        out.append(line)
        # Every child — the reference itself included, with every attribute (its UUID is what
        # resolution uses first) — so no reference change can hide behind an unchanged label.
        for c in t:
            out.extend(xml_lines(c, "    ", for_compare=for_compare))
    for c in el:
        if c.tag != "ScriptTrigger":
            out.extend(xml_lines(c, "  ", for_compare=for_compare))
    return out


def _icon_lines(el, for_compare: bool) -> list[str]:
    """Every attribute and child of the icon, losslessly outlined; only the declared encoded stream
    payloads are summarised (size + SHA-256)."""
    out = [f"  {k}: {attr_value(k, v, for_compare=for_compare)}" for k, v in el.attrib.items()]
    for size in el:
        out.extend(xml_lines(size, "  ", for_compare=for_compare))
    return out


def _defaults_lines(el, for_compare: bool) -> list[str]:
    out = [f"  Switch to layout on open: {_yes(el.get('onOpenLayout'))}"]
    lr = el.find("LayoutReference")
    if lr is not None:
        out.append(f"  Layout: {_ref(lr)}")
    for k, v in el.attrib.items():
        if k != "onOpenLayout":
            out.append(f"  {k}: {attr_value(k, v, for_compare=for_compare)}")
    for c in el:
        out.extend(xml_lines(c, "    " if c is lr else "  ", for_compare=for_compare))
    return out


def _login_lines(el, for_compare: bool) -> list[str]:
    out = [f"  {k}: {attr_value(k, v, for_compare=for_compare)}" for k, v in el.attrib.items()]
    for c in el:
        out.extend(xml_lines(c, "  ", for_compare=for_compare))
    return out


_DEDICATED = {"ScriptTriggers": _trigger_lines, "IconData": _icon_lines,
              "Defaults": _defaults_lines, "Login": _login_lines}


def setting_body_lines(el, *, for_compare: bool = False) -> list[str]:
    fn = _DEDICATED.get(el.tag)
    if fn is not None:
        return fn(el, for_compare)
    out: list[str] = []
    if el.attrib:
        out.append("  " + _attrs(el, for_compare))
    text = (el.text or "").strip()
    if text:
        if is_secret(el.tag):
            out.append("  " + secret_text(text, for_compare=for_compare))
        elif is_payload(el):
            out.append("  " + binary_summary(text))
        else:
            out.extend(f"  | {ln}" for ln in text.splitlines())
    for c in el:
        out.extend(xml_lines(c, "  ", for_compare=for_compare))
    return out or ["  (empty)"]


def render_text(tag: str, xmls: "list[str]", origins: "list[str] | None" = None,
                *, for_compare: bool = False) -> str:
    """The item text: a summary line, then each fragment's readable body (several fragments of one
    tag are numbered with where each sat)."""
    label = TAG_LABELS.get(tag, tag)
    summary = label if label == tag else f"{label}  ({tag})"
    els = []
    for x in xmls:
        try:
            els.append(ET.fromstring(x))
        except ET.ParseError:
            els.append(None)
    if tag == "ScriptTriggers":
        n = sum(len(e.findall("ScriptTrigger")) for e in els if e is not None)
        summary += f"  {n} trigger{'s' if n != 1 else ''}"
    lines = [summary]
    for i, el in enumerate(els):
        if len(els) > 1:
            where = f" — {origins[i]}" if origins and i < len(origins) else ""
            lines.append(f"  Source {i + 1} of {len(els)}{where}:")
        if el is None:
            lines.append("  (source XML does not parse)")
            continue
        body = setting_body_lines(el, for_compare=for_compare)
        lines.extend(("  " + b) if len(els) > 1 else b for b in body)
    return "\n".join(lines)


def item_text(item, *, for_compare: bool = False) -> str:
    srcs = getattr(item, "xml_sources", None) or []
    if not srcs:
        return getattr(item, "rendered_text", "") or ""
    return render_text(setting_tag(item), [s.xml for s in srcs], [s.catalog for s in srcs],
                       for_compare=for_compare)
