"""Asset Catalog — FileMaker's LibraryCatalog of embedded images (packet 1478 asset catalog).

One authority for three questions, shared by ingestion, the Explorer and the Diff:

* **which asset is this?** — the `id` of the BinaryData's own nested `<LibraryReference>`. The
  `key` is the exported reference key. Its meaning is not established — FileMaker repeats one key
  across assets whose streams differ (measured on a FileMaker 26.1.1 export: 79 assets, 79
  distinct ids, 70 distinct keys) — so it is a compatibility CHECK, never an identity and never a
  fallback.
* **what does it hold?** — cheap metadata read from the stream attributes and the small streams
  (FNAM / SIZE / DPI_). The image payload is hashed as the encoded text it was exported as and is
  never decoded here. The content digest is therefore STRUCTURAL equality of the exported element,
  not equivalence of decoded images: two exports of one image that differ only in encoding or
  attribute form count as different, which is the honest direction to err.
* **which asset does a layout reference name?** — `AssetIndex.resolve`, id first: exactly one
  catalog asset must carry the id, and the reference's key, when it gives one, must agree.

The artifact item ids are NOT derived here. Assets keep the id ingestion always gave them
(`LibraryCatalog/<key>`, `__N` for a repeated key); this module maps an asset id onto that existing
item id instead of minting a new one, so saved Diff and Work selections stay valid.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
from dataclasses import dataclass, field

from corpusfm.core import safe_xml as ET

SECTION = "LibraryCatalog"
EDGE_TYPE = "LayoutAsset"

RESOLVED = "resolved"
NO_ID = "no_id"
MISSING = "missing"
AMBIGUOUS = "ambiguous"
KEY_MISMATCH = "key_mismatch"

#: MAIN stream value → (kind, payload stream name). MAIN arrives as `type="id"` text (`SVG `,
#: `PNGf`) or as the same four bytes in hex (`504E4766`). Anything else is an unknown kind whose
#: source is kept and shown, never guessed at.
_KINDS = {"PNGf": ("png", "PNGf"), "SVG ": ("svg", "SVG ")}
_FNAM_MASK = 0x5A

_OBJECT_TAGS = ("LayoutObject", "LayoutObjectReference", "TableViewLayoutObject")


@dataclass
class StreamInfo:
    name: str
    type: str
    size: str           # the size FileMaker declared, verbatim
    chars: int          # length of the encoded text as exported
    sha256: str         # of the encoded text, exactly as exported

    def to_dict(self) -> dict:
        return {"name": self.name, "type": self.type, "size": self.size,
                "chars": self.chars, "sha256": self.sha256}


@dataclass
class AssetMeta:
    id: str = ""
    key: str = ""
    main: str = ""                  # decoded MAIN value, e.g. "PNGf" / "SVG "
    kind: str = "unknown"           # png | svg | unknown
    payload_stream: str = ""        # the stream holding the image, when the kind is known
    payload_type: str = ""          # its encoding attribute (Base64 / Hex)
    payload_bytes: str = ""         # its declared size
    file_name: str = ""             # decoded from FNAM; "" when it does not decode cleanly
    pixel_size: str = ""            # "W × H" from SIZE, when present and well-formed
    dpi: str = ""                   # "X × Y" from DPI_
    content_sha256: str = ""        # structural digest of the whole exported BinaryData
    streams: list = field(default_factory=list)
    extras: list = field(default_factory=list)      # uninterpreted attrs/children, shown verbatim
    problems: list = field(default_factory=list)

    @property
    def label(self) -> str:
        base = self.file_name or (f"{self.kind.upper()} asset" if self.kind != "unknown"
                                  else "Asset")
        return f"{base} (ID {self.id})" if self.id else f"{base} (no ID)"

    def to_dict(self) -> dict:
        return {"id": self.id, "key": self.key, "main": self.main, "kind": self.kind,
                "payload_stream": self.payload_stream, "payload_type": self.payload_type,
                "payload_bytes": self.payload_bytes, "file_name": self.file_name,
                "pixel_size": self.pixel_size, "dpi": self.dpi,
                "content_sha256": self.content_sha256, "label": self.label,
                "streams": [s.to_dict() for s in self.streams], "extras": list(self.extras),
                "problems": list(self.problems)}


def _structural_digest(el) -> str:
    """SHA-256 of a canonical, length-prefixed walk: tag, sorted attributes, text, children, tail.
    Independent of attribute order and serializer whitespace choices outside text nodes."""
    h = hashlib.sha256()

    def put(v: str) -> None:
        b = v.encode("utf-8")
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)

    def walk(e) -> None:
        put("<" + e.tag)
        for k in sorted(e.attrib):
            put(k)
            put(e.attrib[k])
        # A leaf's text is content, hashed exactly; a container's text is indentation.
        put((e.text or "").strip() if len(e) else (e.text or ""))
        put(str(len(e)))
        for c in e:
            walk(c)
            put(c.tail.strip() if c.tail else "")
        put(">")

    walk(el)
    return h.hexdigest()


def _stream_bytes(el) -> bytes | None:
    """Decode a SMALL metadata stream. Never called on the image payload."""
    text = (el.text or "").strip()
    try:
        if el.get("type") == "Hex":
            return bytes.fromhex(text)
        if el.get("type") == "Base64":
            return base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None
    return None


def _decode_fnam(raw: bytes) -> str:
    """FNAM, as measured on all 79 assets of one real export: the header 00000001, a 1-byte length
    + the masked kind "image", then 0x00 and a length — one byte, or two when its first byte
    carries the 0x80 flag — and the masked file name. Strings are XOR 0x5A; lengths are not. A
    different header or kind, or any byte left unaccounted for, decodes to "" — an honest blank,
    never a guessed name. The name is untrusted text; every consumer renders it as text."""
    try:
        if raw[:4] != b"\x00\x00\x00\x01":
            return ""
        n = raw[4]
        if bytes(b ^ _FNAM_MASK for b in raw[5:5 + n]) != b"image":
            return ""
        pos = 5 + n
        if raw[pos] != 0:
            return ""
        if raw[pos + 1] & 0x80:
            length = ((raw[pos + 1] & 0x7F) << 8) | raw[pos + 2]
            pos += 3
        else:
            length = raw[pos + 1]
            pos += 2
        if pos + length != len(raw) or length == 0:
            return ""
        name = bytes(b ^ _FNAM_MASK for b in raw[pos:])
        try:
            return name.decode("utf-8")
        except UnicodeDecodeError:
            # Measured: a name containing "·" arrives as the single Latin-1 byte 0xB7.
            return name.decode("latin-1")
    except IndexError:
        return ""


def _pair(raw: bytes | None) -> str:
    if raw is None or len(raw) != 4:
        return ""
    a, b = int.from_bytes(raw[:2], "big"), int.from_bytes(raw[2:], "big")
    return f"{a} × {b}"


def asset_identity(el) -> tuple[str, str]:
    """(id, key) of a BinaryData element's OWN LibraryReference; ("", "") when it has none."""
    ref = el.find("LibraryReference") if el is not None else None
    if ref is None:
        return "", ""
    return (ref.get("id") or "").strip(), (ref.get("key") or "").strip()


def asset_identity_from_xml(xml_str: str) -> tuple[str, str]:
    try:
        return asset_identity(ET.fromstring(xml_str)) if xml_str else ("", "")
    except ET.ParseError:
        return "", ""


def asset_metadata(xml_str: str) -> AssetMeta:
    """Metadata for one LibraryCatalog BinaryData. Hashes the payload text; decodes none of it."""
    meta = AssetMeta()
    try:
        el = ET.fromstring(xml_str or "")
    except ET.ParseError as exc:
        meta.problems.append(f"source XML does not parse: {exc}")
        return meta
    meta.id, meta.key = asset_identity(el)
    if not meta.id:
        meta.problems.append("no LibraryReference id")
    streams = el.find("StreamList")
    by_name: dict = {}
    for s in (streams if streams is not None else ()):
        if s.tag != "Stream":
            meta.extras.append(f"StreamList child <{s.tag}>")
            continue
        text = s.text or ""
        info = StreamInfo(s.get("name", ""), s.get("type", ""), s.get("size", ""), len(text),
                          hashlib.sha256(text.encode("utf-8")).hexdigest())
        meta.streams.append(info)
        by_name.setdefault(info.name, s)
        for k in sorted(set(s.attrib) - {"name", "type", "size"}):
            meta.extras.append(f"Stream {info.name.strip() or '(unnamed)'} @{k}={s.get(k)}")
    # The digest covers the WHOLE element, structurally: every tag, attribute, text and child —
    # including anything this module does not interpret (a reference `version`, a new stream
    # attribute, an unknown child). The per-stream digests above are display; this is the contract.
    meta.content_sha256 = _structural_digest(el)
    ref = el.find("LibraryReference")
    for k in sorted(set(el.attrib)):
        meta.extras.append(f"BinaryData @{k}={el.get(k)}")
    if ref is not None:
        for k in sorted(set(ref.attrib) - {"id", "key"}):
            meta.extras.append(f"LibraryReference @{k}={ref.get(k)}")
    for ch in el:
        if ch.tag not in ("LibraryReference", "StreamList"):
            meta.extras.append(f"child <{ch.tag}> (kept in source, not interpreted)")
    if not meta.streams:
        meta.problems.append("no StreamList streams")

    main_el = by_name.get("MAIN")
    if main_el is not None:
        if main_el.get("type") == "id":
            meta.main = main_el.text or ""
        else:
            raw = _stream_bytes(main_el)
            meta.main = raw.decode("latin-1") if raw else ""
    kind = _KINDS.get(meta.main)
    if kind and kind[1] in by_name:
        meta.kind, meta.payload_stream = kind
        p = by_name[kind[1]]
        meta.payload_type, meta.payload_bytes = p.get("type", ""), p.get("size", "")
    elif kind:
        meta.problems.append(f"MAIN names {meta.main!r} but no {kind[1]!r} stream is present")
    if "FNAM" in by_name:
        raw = _stream_bytes(by_name["FNAM"])
        meta.file_name = _decode_fnam(raw) if raw else ""
    if "SIZE" in by_name:
        meta.pixel_size = _pair(_stream_bytes(by_name["SIZE"]))
    if "DPI_" in by_name:
        meta.dpi = _pair(_stream_bytes(by_name["DPI_"]))
    return meta


def summary_lines(meta: AssetMeta) -> list[str]:
    """The asset's full comparable description: every stream's attributes and payload digest plus
    the decoded metadata. Bounded (one line per stream), so a changed payload is one changed line."""
    kind = meta.kind.upper() if meta.kind != "unknown" else f"unknown (MAIN {meta.main!r})"
    lines = [f"  Asset ID: {meta.id or '(none)'}",
             f"  Key: {meta.key or '(none)'}",
             f"  Type: {kind}"]
    if meta.file_name:
        lines.append(f"  File name: {meta.file_name}")
    if meta.pixel_size:
        lines.append(f"  Pixel size: {meta.pixel_size}")
    if meta.dpi:
        lines.append(f"  DPI: {meta.dpi}")
    for s in meta.streams:
        lines.append(f"  Stream {s.name.strip() or '(unnamed)'}: {s.type}, declared size {s.size}, "
                     f"{s.chars} encoded chars, SHA-256 {s.sha256}")
    lines.extend(f"  Other: {x if len(x) <= 200 else x[:200] + f'… ({len(x)} chars)'}"
                 for x in meta.extras)
    lines.append(f"  Content SHA-256: {meta.content_sha256}")
    lines.extend(f"  Note: {p}" for p in meta.problems)
    return lines


def compare_text(item) -> str:
    """The text two snapshots of one asset are compared by — derived from the item's stored
    source (every stream digest, metadata line and the structural digest), never `rendered_text`,
    so an artifact stored before the asset renderer compares the same way."""
    xml = item.xml_sources[0].xml if getattr(item, "xml_sources", None) else ""
    return "\n".join(summary_lines(asset_metadata(xml))) if xml else (item.rendered_text or "")


@dataclass(frozen=True)
class AssetResolution:
    status: str
    item_id: str = ""
    reason: str = ""


class AssetIndex:
    """Asset id → existing artifact item ids, for one artifact. Built from stored items, so it
    works on any artifact that holds the LibraryCatalog source."""

    def __init__(self, items):
        self._by_id: dict[str, list[tuple[str, str]]] = {}
        for item_id, item in items:
            xml = item.xml_sources[0].xml if item.xml_sources else ""
            aid, key = asset_identity_from_xml(xml)
            if aid:
                self._by_id.setdefault(aid, []).append((item_id, key))

    @classmethod
    def from_artifact_items(cls, items: dict) -> "AssetIndex":
        return cls((iid, it) for iid, it in items.items() if it.section == SECTION)

    def resolve(self, ref_id: str, ref_key: str) -> AssetResolution:
        if not ref_id:
            return AssetResolution(NO_ID, reason="the reference carries no id")
        hits = self._by_id.get(ref_id, [])
        if not hits:
            return AssetResolution(MISSING, reason=f"no catalog asset carries id {ref_id}")
        if len(hits) > 1:
            return AssetResolution(AMBIGUOUS, reason=f"{len(hits)} catalog assets carry id {ref_id}")
        item_id, key = hits[0]
        if ref_key and key != ref_key:
            return AssetResolution(KEY_MISMATCH, reason=(
                f"asset id {ref_id} has key {key or '(none)'}, the reference says {ref_key}"))
        return AssetResolution(RESOLVED, item_id)


@dataclass(frozen=True)
class AssetSite:
    """One LibraryReference placed on a layout: the object that owns it and where."""
    ref_id: str
    ref_key: str
    object_type: str
    object_id: str
    object_name: str
    object_z: int          # the object's document order — the Explorer Objects tab's # column
    role: str              # "icon" (button IconData) | "graphic" | the reference's parent tag
    ordinal: int = 1       # this reference's position among its owner's references
    of: int = 1            # how many references its owner carries

    @property
    def site(self) -> str:
        """Unique per reference within a layout: the owner, and — when the owner carries more than
        one reference — this reference's ordinal, so two references never share a site."""
        n = f" · reference {self.ordinal} of {self.of}" if self.of > 1 else ""
        if self.object_z < 0:
            return f"Layout · {self.role}{n}"
        oid = f" id {self.object_id}" if self.object_id else ""
        name = f" “{self.object_name}”" if self.object_name else ""
        return f"{self.object_type or 'Object'}{oid}{name} · {self.role} · Objects #{self.object_z}{n}"


def layout_asset_sites(layout_xml: str) -> list[AssetSite]:
    """Every LibraryReference on a layout, each with the NEAREST layout object that owns it, in
    document order. One entry per reference site — repeated uses are never collapsed."""
    if not layout_xml:
        return []
    try:
        root = ET.fromstring(layout_xml)
    except ET.ParseError:
        return []
    out: list[AssetSite] = []

    # z must count objects in the same document order `layout_objects.scan_layout_objects` uses.
    order = {id(e): i for i, e in enumerate(e for e in root.iter() if e.tag in _OBJECT_TAGS)}

    def walk_z(el, owner, parent_tag):
        for ch in el:
            if ch.tag in _OBJECT_TAGS:
                walk_z(ch, ch, ch.tag)
                continue
            if ch.tag == "LibraryReference":
                role = {"IconData": "icon", "Graphic": "graphic"}.get(parent_tag, parent_tag)
                out.append(AssetSite(
                    (ch.get("id") or "").strip(), (ch.get("key") or "").strip(),
                    owner.get("type", owner.tag) if owner is not None else "Layout",
                    (owner.get("id") or "") if owner is not None else "",
                    (owner.get("name") or "") if owner is not None else "",
                    order.get(id(owner), -1) if owner is not None else -1, role))
                continue
            walk_z(ch, owner, el.tag if ch.tag == "BinaryData" else ch.tag)

    walk_z(root, None, root.tag)
    per_owner: dict = {}
    for s in out:
        per_owner.setdefault(s.object_z, []).append(s)
    numbered = {}
    for group in per_owner.values():
        for i, s in enumerate(group, 1):
            numbered[id(s)] = AssetSite(s.ref_id, s.ref_key, s.object_type, s.object_id,
                                        s.object_name, s.object_z, s.role, i, len(group))
    return [numbered[id(s)] for s in out]
