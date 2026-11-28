"""Load the rendering.yaml catalog via the schema registry."""

from __future__ import annotations

from typing import Optional

from corpusfm.core.schemas.registry import load_rendering_catalog as _load_raw


def load_catalog(version: str) -> tuple[dict, Optional[str]]:
    """Return ({step_id_int: entry_dict}, warning | None) for the given FM XML version."""
    raw, warning = _load_raw(version)
    steps_raw = raw.get("script_steps", {})
    catalog = {int(k): v for k, v in steps_raw.items()}
    return catalog, warning


class CatalogScope:
    """Rendering catalogs reused within one ingestion or export operation.

    Renderers read these dictionaries; they must not mutate them. The operation owns this scope and
    drops it on completion, so a later call still observes changed schema files or test overlays.
    Catalogs and fallback warnings remain separate for each requested schema version. Failed loads
    are not cached: the existing per-script error handling can report them as before.
    """

    def __init__(self) -> None:
        self._catalogs: dict[str, tuple[dict, Optional[str]]] = {}

    def load(self, version: str) -> tuple[dict, Optional[str]]:
        if version not in self._catalogs:
            self._catalogs[version] = load_catalog(version)
        return self._catalogs[version]
