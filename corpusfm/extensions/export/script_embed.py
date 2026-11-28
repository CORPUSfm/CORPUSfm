"""One encoding policy for captured data embedded in an inline <script> (packet 1450)."""

from __future__ import annotations

import json


def script_json(value: object) -> str:
    """JSON that can't change how the HTML parser reads the surrounding <script>.

    Escaping only `</` isn't enough: `<!--<script` puts the parser in a state where the page's real
    `</script>` no longer closes the element, and the application's code never runs. JSON only has `<`
    inside strings, so a Unicode escape covers every such sequence and decodes to exactly the source
    text. U+2028 and U+2029 must be escaped too, for JavaScript engines older than ES2019.

    The output is ASCII: `ensure_ascii` escapes every non-ASCII character, U+2028/U+2029 included.
    A str holding one astral character costs 4 bytes per character for its whole length, so a
    multi-MB Explorer payload kept 1 byte per character through this function instead (packet 1478).
    `_savePage` in explorer.html keeps non-ASCII characters raw; its output differs byte-wise and
    decodes to the same value.
    """
    return json.dumps(value).replace("<", "\\u003c")
