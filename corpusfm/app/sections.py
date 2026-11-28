"""Section display configuration."""

# Alphabetical by display name.
# "FieldsForTables" is a virtual key — handled via cr.fields, not cr.sections.

# Intentionally omitted sections:
#   BaseDirectoryCatalog — "Addons" label was misleading; entries are internal FM path aliases
#     (file: URLs) that appear on every file with addons but carry no user-meaningful content.
#     BaseDirectory name attributes are raw paths, not addon names; SourceUUID is an internal
#     package ID with no display value. Dropped in favour of surfacing nothing rather than noise.

SECTION_ORDER = [
    ("AccountsCatalog",           "Accounts"),
    # LibraryCatalog: the file's embedded images (layout graphics, button icons). Labelled by
    # what it is; the internal catalog and item ids stay LibraryCatalog (packet 1478).
    ("LibraryCatalog",            "Asset Catalog"),
    ("BaseTableCatalog",          "Base Tables"),
    ("CustomFunctionsCatalog",    "Custom Functions"),
    ("CustomMenuCatalog",         "Custom Menus"),
    ("ExtendedPrivilegesCatalog", "Extended Privileges"),
    ("ExternalDataSourceCatalog", "External Data Sources"),
    ("FieldsForTables",           "Fields"),
    # FileSettings: the file-level options outside every catalog (root Metadata) — packet 1478.
    ("FileSettings",              "File Settings"),
    ("LayoutCatalog",             "Layouts"),
    ("PrivilegeSetsCatalog",      "Privilege Sets"),
    ("RelationshipCatalog",       "Relationships"),
    ("ScriptCatalog",             "Scripts"),
    ("TableOccurrenceCatalog",    "Table Occurrences"),
    ("ThemeCatalog",              "Themes"),
    ("ValueListCatalog",          "Value Lists"),
]
