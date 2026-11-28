"""Asset Catalog usage for the Explorer, derived at export time (packet 1478).

Answers, for ONE artifact, which layout objects use which catalog asset — without touching the stored
artifact, ingestion or `core/assets.py`:

* **Explicit reference (first authority).** A layout `BinaryData` that carries a `LibraryReference`
  is resolved only by `AssetIndex.resolve` (id first, key checked). Ingested `LayoutAsset` edges are
  used as they are; an artifact stored before those edges existed gets them reconstructed here from
  its retained layout XML with the same core functions ingestion uses. An unresolved, ambiguous or
  key-mismatched reference stays unlinked — its own payload is never used to reach another ID.
* **Exact image-content match.** A layout `BinaryData` with its own `StreamList` and NO
  `LibraryReference` (an inline image — schema 2.2.3.0 exports embed every layout image this way) is
  linked to a catalog asset only when one of its streams decodes to exactly the bytes of an image
  rendition (PNG, JPEG, BMP, or SVG text in the `SVG ` stream) of exactly one uniquely-identified
  asset. SVG is compared as decoded bytes — never parsed, rendered or executed. Metadata streams and
  their representation (MAIN `size` absent vs `4`, FNAM, SIZE, …) play no part.

Every derived edge carries a `provenance` the panels show. Nothing here is persisted.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import time
from dataclasses import dataclass, field

from corpusfm.core import assets as _assets
from corpusfm.core import safe_xml as ET

#: Same owner tags, in the same document order, as `core.assets.layout_asset_sites`.
_OBJECT_TAGS = ("LayoutObject", "LayoutObjectReference", "TableViewLayoutObject")
_ROLES = {"IconData": "icon", "Graphic": "graphic"}
_WS = str.maketrans("", "", " \t\r\n\f\v")
_CHUNK = 1 << 16            # encoded chars decoded per step: memory stays bounded per stream
_PREFIX_CHARS = 1368        # encoded chars sniffed before committing to a full decode (≥ 1 KiB decoded)
_BMP_DIB = {12, 40, 52, 56, 108, 124}
_BMP_BPP = {1, 4, 8, 16, 24, 32}

EXPLICIT = "explicit"
CONTENT = "content"


@dataclass
class UsageEdge:
    """Duck-typed like `XRefRecord` for the exporter's panel builder, plus `provenance`."""
    from_id: str
    from_name: str
    to: str
    to_name: str
    type: str
    via: str
    provenance: str
    kind: str               # EXPLICIT | CONTENT
    mode: str = ""
    cond: str = ""


@dataclass
class AssetUsage:
    edges: list = field(default_factory=list)
    explicit_source: str = "none"         # "ingested" | "reconstructed" | "none"
    inline_sites: int = 0                 # layout BinaryData with own streams, no LibraryReference
    inline_matched: int = 0
    inline_ambiguous: int = 0
    inline_unmatched: int = 0             # holds a recognized image, matching no catalog rendition
    inline_unrecognized: int = 0          # no stream decodes to a supported image
    ambiguous_by_item: dict = field(default_factory=dict)   # catalog item id → inline sites
    unlinked_by_id: dict = field(default_factory=dict)      # reconstructed explicit refs only
    #: layout item id → {Objects-tab z: number of that object's OWN inline images}
    object_images: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)


# ── decoding (bounded) and signatures ────────────────────────────────────────────────────────────

def _decoded_len(text: str, enc: str) -> int | None:
    """Decoded byte length computed from the encoded text alone — the cheap prefilter."""
    n = len(text) - sum(text.count(c) for c in " \t\r\n\f\v")
    if enc == "Base64":
        if n % 4:
            return None
        # Padding after trailing whitespace, found by an end-index scan — no copy of the payload.
        i = len(text)
        while i and text[i - 1] in " \t\r\n\f\v":
            i -= 1
        pad = 2 if text[max(0, i - 2):i] == "==" else 1 if text[i - 1:i] == "=" else 0
        return n // 4 * 3 - pad
    if enc == "Hex":
        return n // 2 if n % 2 == 0 else None
    return None


def _decode(text: str, enc: str):
    unit = 4 if enc == "Base64" else 2
    carry = ""
    for i in range(0, len(text), _CHUNK):
        chunk = carry + text[i:i + _CHUNK].translate(_WS)
        cut = len(chunk) - len(chunk) % unit
        carry = chunk[cut:]
        if cut:
            yield (base64.b64decode(chunk[:cut], validate=True) if enc == "Base64"
                   else bytes.fromhex(chunk[:cut]))
    if carry:
        raise ValueError("truncated encoding")


def _prefix(text: str, enc: str) -> bytes | None:
    head = text[:_PREFIX_CHARS * 2].translate(_WS)[:_PREFIX_CHARS]
    unit = 4 if enc == "Base64" else 2
    head = head[:len(head) - len(head) % unit]
    try:
        return base64.b64decode(head, validate=True) if enc == "Base64" else bytes.fromhex(head)
    except (ValueError, binascii.Error):
        return None


def _digest(text: str, enc: str) -> tuple[int, str] | None:
    h, n = hashlib.sha256(), 0
    try:
        for part in _decode(text, enc):
            h.update(part)
            n += len(part)
    except (ValueError, binascii.Error):
        return None
    return n, h.hexdigest()


def sniff(prefix: bytes, length: int, stream_name: str) -> str:
    """The image format these bytes ARE, by signature: png | jpeg | bmp | svg | "" (none)."""
    if prefix.startswith(b"\x89PNG\r\n\x1a\n") and prefix[12:16] == b"IHDR":
        return "png"
    if prefix[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if prefix[:2] == b"BM" and len(prefix) >= 30:
        off = int.from_bytes(prefix[10:14], "little")
        dib = int.from_bytes(prefix[14:18], "little")
        planes = int.from_bytes(prefix[26:28], "little") if dib != 12 else int.from_bytes(prefix[22:24], "little")
        bpp = int.from_bytes(prefix[28:30], "little") if dib != 12 else int.from_bytes(prefix[24:26], "little")
        if dib in _BMP_DIB and planes == 1 and bpp in _BMP_BPP and 14 + dib <= off < length:
            return "bmp"
        return ""
    if stream_name == "SVG " and b"<svg" in prefix[:1024]:
        return "svg"
    return ""


def _image_streams(bd):
    """(stream name, format, length, sha256) for every stream of `bd` that decodes to a supported
    image. A malformed stream is skipped — it can match nothing."""
    out = []
    sl = bd.find("StreamList")
    for s in (sl if sl is not None else ()):
        if s.tag != "Stream":
            continue
        enc, text = s.get("type", ""), s.text or ""
        n = _decoded_len(text, enc)
        if not n:
            continue
        p = _prefix(text, enc)
        fmt = sniff(p, n, s.get("name", "")) if p else ""
        if not fmt:
            continue
        d = _digest(text, enc)
        if d:
            out.append((s.get("name", ""), fmt, d[0], d[1]))
    return out


# ── the per-artifact catalog index (built once) ──────────────────────────────────────────────────

class _CatalogIndex:
    def __init__(self, items: dict):
        self.by_digest: dict = {}           # (length, sha256) → {catalog item ids}
        self.lengths: set = set()
        self.fmt: dict = {}                 # (length, sha256) → format
        self.asset_id: dict = {}            # catalog item id → nested LibraryReference id ("" = none)
        self.label: dict = {}
        id_count: dict = {}
        for iid, it in items.items():
            if it.section != _assets.SECTION or not it.xml_sources:
                continue
            try:
                el = ET.fromstring(it.xml_sources[0].xml or "")
            except ET.ParseError:
                continue
            aid, _ = _assets.asset_identity(el)
            self.asset_id[iid] = aid
            if aid:
                id_count[aid] = id_count.get(aid, 0) + 1
            for _name, fmt, n, sha in _image_streams(el):
                self.by_digest.setdefault((n, sha), set()).add(iid)
                self.fmt[(n, sha)] = fmt
                self.lengths.add(n)
        #: Only these can be a link target: an asset whose id is present and unique in the catalog.
        self.unique = {iid for iid, aid in self.asset_id.items() if aid and id_count[aid] == 1}

    def match_site(self, bd) -> tuple[str, set, list]:
        """('matched'|'ambiguous'|'unmatched'|'unrecognized', catalog item ids, [(stream, fmt)])."""
        hits: set = set()
        via: list = []
        recognized = False
        sl = bd.find("StreamList")
        for s in (sl if sl is not None else ()):
            if s.tag != "Stream":
                continue
            enc, text = s.get("type", ""), s.text or ""
            n = _decoded_len(text, enc)
            if not n:
                continue
            p = _prefix(text, enc)
            fmt = sniff(p, n, s.get("name", "")) if p else ""
            if not fmt:
                continue
            recognized = True
            if n not in self.lengths:
                continue
            d = _digest(text, enc)
            owners = self.by_digest.get(d) if d else None
            if owners:
                hits |= owners
                via.append((s.get("name", ""), fmt))
        if not hits:
            return ("unmatched" if recognized else "unrecognized"), hits, via
        if len(hits) == 1 and next(iter(hits)) in self.unique:
            return "matched", hits, via
        return "ambiguous", hits, via


# ── sites ────────────────────────────────────────────────────────────────────────────────────────

def _inline_sites(root):
    """Every inline BinaryData on a layout with its nearest owning object, in document order, numbered
    per owner. Site text follows `AssetSite.site` and always says `inline image`."""
    order = {id(e): i for i, e in enumerate(e for e in root.iter() if e.tag in _OBJECT_TAGS)}
    found = []

    def walk(el, owner, parent_tag):
        for ch in el:
            if ch.tag in _OBJECT_TAGS:
                walk(ch, ch, ch.tag)
                continue
            if ch.tag == "BinaryData":
                if ch.find("LibraryReference") is None and ch.find("StreamList") is not None:
                    found.append((ch, owner, _ROLES.get(el.tag, el.tag)))
                continue
            walk(ch, owner, ch.tag)

    walk(root, None, root.tag)
    per_owner: dict = {}
    for _bd, owner, _r in found:
        per_owner[id(owner)] = per_owner.get(id(owner), 0) + 1
    seen: dict = {}
    for bd, owner, role in found:
        k = seen[id(owner)] = seen.get(id(owner), 0) + 1
        n = per_owner[id(owner)]
        tag = f" · inline image {k} of {n}" if n > 1 else " · inline image"
        if owner is None:
            yield bd, -1, f"Layout · {role}{tag}"
            continue
        oid = f" id {owner.get('id')}" if owner.get("id") else ""
        name = f" “{owner.get('name')}”" if owner.get("name") else ""
        z = order.get(id(owner), -1)
        yield bd, z, (f"{owner.get('type', owner.tag) or 'Object'}{oid}{name} · {role} · "
                      f"Objects #{z}{tag}")


def _fmt_label(via: list) -> str:
    seen = []
    for name, fmt in via:
        s = f"{fmt.upper()} stream “{name.strip() or name}”"
        if s not in seen:
            seen.append(s)
    return "exact image-content match (" + ", ".join(seen) + ")"


def compute(artifact) -> AssetUsage:
    """All asset usage edges for one artifact: ingested or reconstructed explicit references, plus
    exact image-content matches for inline layout images. Pure; the artifact is not modified."""
    t0 = time.perf_counter()
    out = AssetUsage()
    items = artifact.items
    cat = _CatalogIndex(items)
    t1 = time.perf_counter()

    def _explicit(iid_to, base):
        aid = cat.asset_id.get(iid_to, "")
        return f"explicit reference ID {aid}" if aid else base

    ingested = [r for r in artifact.xref_map if r.type == _assets.EDGE_TYPE]
    stored_usage = int(getattr(artifact, "render_version", 0) or 0) >= 17 or bool(ingested)
    if stored_usage:
        out.explicit_source = "ingested"
        for r in ingested:
            out.edges.append(UsageEdge(r.from_id, r.from_name, r.to, r.to_name, r.type, r.via,
                                       _explicit(r.to, "explicit reference"), EXPLICIT))

    labels: dict = {}

    def label(iid):
        if iid not in labels:
            it = items.get(iid)
            labels[iid] = (_assets.asset_metadata(it.xml_sources[0].xml).label
                           if it is not None and it.xml_sources else iid)
        return labels[iid]

    resolver = None
    if not stored_usage:
        # Stored before usage edges existed: rebuild them from the retained layout XML, exactly as
        # ingestion would, rather than asking for a re-ingest.
        resolver = _assets.AssetIndex.from_artifact_items(items)
        out.explicit_source = "reconstructed"
    parsed = 0
    for iid, it in items.items():
        if it.section != "LayoutCatalog" or it.is_folder or not it.xml_sources:
            continue
        xml = it.xml_sources[0].xml or ""
        if "<BinaryData" not in xml and (stored_usage or "<LibraryReference" not in xml):
            continue
        if resolver is not None:
            for site in _assets.layout_asset_sites(xml):
                res = resolver.resolve(site.ref_id, site.ref_key)
                if res.status != _assets.RESOLVED:
                    form = f"key:{site.ref_key or '(none)'} ({res.status}: {res.reason})"
                    lst = out.unlinked_by_id.setdefault(site.ref_id or "(none)", [])
                    if form not in lst:
                        lst.append(form)
                    continue
                out.edges.append(UsageEdge(iid, it.name, res.item_id, label(res.item_id),
                                           _assets.EDGE_TYPE, site.site,
                                           _explicit(res.item_id, "explicit reference"), EXPLICIT))
        if "<StreamList" not in xml:
            continue
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            continue
        parsed += 1
        for bd, z, site in _inline_sites(root):
            out.inline_sites += 1
            if z >= 0:
                per = out.object_images.setdefault(iid, {})
                per[z] = per.get(z, 0) + 1
            status, hits, via = cat.match_site(bd)
            if status == "matched":
                out.inline_matched += 1
                tgt = next(iter(hits))
                out.edges.append(UsageEdge(iid, it.name, tgt, label(tgt), _assets.EDGE_TYPE, site,
                                           _fmt_label(via), CONTENT))
            elif status == "ambiguous":
                out.inline_ambiguous += 1
                for h in hits:
                    out.ambiguous_by_item[h] = out.ambiguous_by_item.get(h, 0) + 1
            elif status == "unmatched":
                out.inline_unmatched += 1
            else:
                out.inline_unrecognized += 1
    t2 = time.perf_counter()
    out.stats = {"catalog_index_s": round(t1 - t0, 4), "layout_scan_s": round(t2 - t1, 4),
                 "catalog_assets": len(cat.asset_id), "catalog_renditions": len(cat.by_digest),
                 "layouts_parsed": parsed}
    return out
