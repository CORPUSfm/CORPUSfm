"""Script → table-occurrence field use for the Explorer, derived at export time.

A stored script → field edge names the field, whose base table may have many occurrences, so it cannot say
which occurrence the step used. The step's own `FieldReference` still does, in the script XML every artifact
retains. One edge per (script, occurrence), however many operands repeat it.

* Only a `FieldReference`'s DIRECT `TableOccurrenceReference` counts. An occurrence on its own in a step is a
  navigation or import target, and one inside a `Calculation` is the context it evaluates in; neither is
  field use. Formula text is not read.
* The occurrence resolves by UUID, else by an unambiguous id, never by name. Anything else links nothing.
* Disabled steps count, as they do for the stored edges behind "Uses fields".

Nothing here is persisted; the stored artifact and its `xref_map` are untouched.
"""
from __future__ import annotations

from corpusfm.core import safe_xml as ET
from corpusfm.core.occurrence_titles import artifact_occurrence_titles
from corpusfm.extensions.export.asset_usage import UsageEdge

EDGE_TYPE = "ScriptFieldTO"
SCRIPT_SECTION = "ScriptCatalog"
STEPS_CATALOG = "StepsForScripts"


def compute(artifact) -> list:
    occurrences = artifact_occurrence_titles(artifact)
    if not occurrences.titles:
        return []
    resolved: dict = {}          # (UUID, id) → occurrence item id, or None
    edges = []
    for it in artifact.items.values():
        if it.section != SCRIPT_SECTION or it.is_folder:
            continue
        used: dict = {}          # insertion-ordered: occurrences in the order the script first uses them
        for src in it.xml_sources:
            if src.catalog != STEPS_CATALOG or "TableOccurrenceReference" not in src.xml:
                continue
            try:
                root = ET.fromstring(src.xml)
            except ET.ParseError:
                continue
            for step in root.iter("Step"):
                for field_ref in step.iter("FieldReference"):
                    ref = field_ref.find("TableOccurrenceReference")
                    if ref is None:
                        continue
                    key = (ref.get("UUID", ""), ref.get("id", ""))
                    if key not in resolved:
                        resolved[key] = occurrences.resolve(ref)[0]
                    if resolved[key]:
                        used[resolved[key]] = True
        edges += [UsageEdge(it.item_id, it.name, to_id, artifact.items[to_id].name, EDGE_TYPE, "", "", "explicit")
                  for to_id in used]
    return edges
