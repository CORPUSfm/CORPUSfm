#!/bin/bash
# corpusfm-proxy - the PUBLIC administrator surface (packet 1246-06 section 8.1).
#
#   corpusfm-proxy status|add|ignore|remove|reconcile [<type>|all] [--json]
#
# It accepts NO request-file option and NO disposition option, and it never asks an administrator to
# choose a persistence mode: mutating verbs use direct_commit internally. Route facts come from the
# published manifest (`manifest.web`) and from nowhere else - not install.yaml, not the environment,
# not a default - and a missing or incomplete WebBlock REFUSES.
#
# The integrator protocol beneath this tool (`python -m corpusfm.lifecycle proxy ... --request`) is
# NOT reachable from here. Same engine, different caller, different authority.
set -euo pipefail
# macOS: the default interpreter is the installation's own venv, found relative to this command
# (`bin/..`, as corpusfm-recovery does), never `python3` from PATH — on macOS that resolves to the
# Command Line Tools stub, which must never be executed (port contract §1). The CORPUSFM_PYTHON
# override is kept for parity with Linux.
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PY="${CORPUSFM_PYTHON:-$(dirname -- "$HERE")/venv/bin/python}"
if [[ ! -x "$PY" ]]; then
    echo "corpusfm-proxy: no CORPUSfm runtime beside this command (looked for $PY)" >&2
    exit 2
fi
exec "$PY" -m corpusfm.lifecycle proxy-public "$@"
