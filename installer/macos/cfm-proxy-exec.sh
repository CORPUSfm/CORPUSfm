#!/bin/bash
# cfm-proxy-exec - the macOS OS-native proxy executor (packet 1464; parity port of
# installer/linux/cfm-proxy-exec.sh, packet 1246-06).
#
# It owns ONE type's ENTIRE filesystem transaction and NOTHING else:
#
#   observe -> durable SAME-DIRECTORY backup + residue -> place the candidate -> publish IN PLACE
#           -> validate the PUBLISHED WHOLE config -> read back (bytes, inode, link count, metadata)
#           -> on failure: restore exact bytes + metadata IN PLACE, VERIFY the restoration
#
# IT NEVER ACTIVATES. No `fmsadmin`, no restart, no graceful, no write to HTTPServer/graceful, no
# launchctl of any kind. Activation is planned once per run by the Python engine. A VALIDATION
# failure is not an ACTIVATION failure: the running server never consumed the candidate, so
# restoring the bytes is the whole of the recovery and nothing is restarted here.
#
# IT NEVER RENDERS. The marked block arrives as a file (--block-file), rendered once by
# corpusfm/lifecycle/proxy_render.py (`_macos_apache_lines`). Two renderers drift.
#
# WHAT DIFFERS FROM LINUX, and only this:
#   * ONE type: `apache`. FileMaker Server on macOS runs the SYSTEM Apache
#     (`/usr/sbin/httpd -D FILEMAKER -f "<FMS root>/HTTPServer/conf/httpd.conf"`); there is no FMS
#     nginx front here, so `fms-nginx` (and its include file) refuses.
#   * The target is `HTTPServer/conf/extra/httpd-proxy-ssl.conf` - FMS's documented dummy include
#     INSIDE the 443 virtual host (so CORPUSfm is HTTPS-only, as with nginx). It is HARD-LINKED to
#     `httpd-proxy-ssl.conf.2.4`: a rename over it would silently split the pair. Every write to it
#     is therefore IN PLACE (`cat > "$CONF"`), never `mv`/`cp` over it, and every write is read back
#     for content digest, inode, link count and owner/group/mode.
#   * The validator is exactly `/usr/sbin/httpd` against exactly `<FMS root>/HTTPServer/conf/httpd.conf`
#     (the pair FMS itself runs). If either is absent, publish/remove REFUSE before any mutation.
#   * The bound is `/usr/bin/perl` (`alarm` + `exec`); macOS has no `timeout(1)`.
#   * bash 3.2 + BSD userland: `stat -f`, `shasum -a 256`, no `mapfile`, no GNU `find -perm /`.
#
# Usage:
#   cfm-proxy-exec <verb> apache --fms-root DIR [--block-file F] [--operation-id ID --evidence-dir DIR]
#   verb  = prepare | classify | observe | validate | publish | remove | restore | retire | digest
# Emits ONE JSON object on stdout (except `digest`/`family-digest`, which print one hex line).
# Exit 0 = the verb's contract was met; 2 = refused; 1 = failed.

set -uo pipefail

MARK="CORPUSFM"

# The two pure-filter verbs are dispatched BEFORE any argument is consumed: they take no type and
# no FMS root, and the positional `shift 2` below would eat their first `name=file` pair.
CFM_ARGV=("$@")
VERB="${1:-}"; TYPE="${2:-}"; shift 2 2>/dev/null || true
FMS_ROOT=""; BLOCK_FILE=""; INCLUDE_FILE=""; OPERATION_ID=""; EVIDENCE_DIR=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --fms-root)     FMS_ROOT="${2:-}";     shift 2 2>/dev/null || shift ;;
    --block-file)   BLOCK_FILE="${2:-}";   shift 2 2>/dev/null || shift ;;
    --include-file) INCLUDE_FILE="${2:-}"; shift 2 2>/dev/null || shift ;;
    --operation-id) OPERATION_ID="${2:-}"; shift 2 2>/dev/null || shift ;;
    --evidence-dir) EVIDENCE_DIR="${2:-}"; shift 2 2>/dev/null || shift ;;
    *) shift ;;
  esac
done

# JSON emission. Every field the Python engine reads is emitted by exactly one of these, so a new
# field cannot be half-added.
emit() { # ok restored restore_verified detail [fingerprint] [backup] [evidence] [unchanged]
  printf '{"ok":%s,"restored":%s,"restore_verified":%s,"detail":"%s","fingerprint":%s,"backup":%s,"evidence":%s,"unchanged":%s}\n' \
    "$1" "$2" "$3" "$(printf '%s' "$4" | sed 's/\\/\\\\/g; s/"/\\"/g')" \
    "${5:-null}" "${6:-null}" "${7:-null}" "${8:-null}"
}
ok_json()   { emit true  false false "$1" "\"${2:-}\"" "\"${3:-}\"" "${4:-null}" "${5:-null}"; exit 0; }
# A successful restore must SAY it restored and verified - the dispatcher requires
# `ok AND restore_verified`.
ok_restored() { emit true true true "$1" null null null null; exit 0; }
refuse()    { emit false false false "$1"; exit 2; }
failed()    { emit false "$2" "$3" "$1"; exit 1; }

# ---------------------------------------------------------------------------------------------
# THE CANONICAL FINGERPRINT (ruling 4). SHA-256 of the block with LF newlines, NO terminal newline
# and NO BOM. Python, bash and PowerShell must agree byte-for-byte.
#
# The BOM is built with printf rather than written `\xEF\xBB\xBF` in the sed program: `\x` escapes
# in a sed regex are a GNU extension, and LC_ALL=C makes the three bytes three bytes.
# ---------------------------------------------------------------------------------------------
BOM="$(printf '\357\273\277')"
canonicalize() { # reads stdin -> canonical text on stdout, no terminal newline
  LC_ALL=C sed "1s/^${BOM}//" | tr -d '\r' | awk '{ a[NR]=$0 } END { n=NR
    while (n > 1 && a[n] == "") n--
    for (i = 1; i <= n; i++) printf "%s%s", a[i], (i < n ? "\n" : "") }'
}

sha256_stdin() { /usr/bin/shasum -a 256 | cut -d' ' -f1; }

canonical_digest() { # reads stdin -> 64 hex chars
  canonicalize | sha256_stdin
}

# THE FAMILY DIGEST (Codex ruling 3), LENGTH-PREFIXED per part, in sorted name order:
#   <name>\n<byte length of canonical body>\n<canonical body>   joined by LF
family_digest() { # name=file [name=file ...] -> 64 hex chars
  local doc="" first=1 pair name file body len
  local -a sorted=()
  while IFS= read -r -d '' pair; do sorted+=("$pair"); done < <(
    printf '%s\0' "$@" | LC_ALL=C sort -z)
  for pair in ${sorted[@]+"${sorted[@]}"}; do
    name="${pair%%=*}"; file="${pair#*=}"
    body="$(canonicalize < "$file")"
    len=$(printf '%s' "$body" | LC_ALL=C wc -c | tr -d ' ')
    if [[ $first -eq 1 ]]; then first=0; else doc+=$'\n'; fi
    doc+="$name"$'\n'"$len"$'\n'"$body"
  done
  printf '%s' "$doc" | sha256_stdin
}

if [[ "$VERB" == "digest" ]]; then canonical_digest; exit 0; fi

if [[ "$VERB" == "family-digest" ]]; then
  if [[ "${CFM_ARGV[1]:-}" == "--parts-file" ]]; then
    _pairs=()
    while IFS= read -r _line; do
      [[ -n "$_line" ]] && _pairs+=("$_line")
    done < "${CFM_ARGV[2]}"
    family_digest ${_pairs[@]+"${_pairs[@]}"}
  else
    family_digest "${CFM_ARGV[@]:1}"
  fi
  exit 0
fi

[[ -n "$VERB" && -n "$TYPE" ]] || refuse "usage: cfm-proxy-exec <verb> apache --fms-root DIR ..."
[[ -n "$FMS_ROOT" ]] || refuse "--fms-root is required; detection is bounded to a verified FMS root"
[[ -d "$FMS_ROOT" ]] || refuse "the FMS root '$FMS_ROOT' is not a directory"

case "$TYPE" in
  apache) CONF="$FMS_ROOT/HTTPServer/conf/extra/httpd-proxy-ssl.conf" ;;
  fms-nginx) refuse "'fms-nginx' is not a macOS proxy type: FileMaker Server on macOS fronts with the system Apache only (apache)" ;;
  *) refuse "'$TYPE' is not a macOS proxy type (apache)" ;;
esac
[[ -z "$INCLUDE_FILE" ]] || refuse "--include-file is an nginx argument; the macOS apache front has no include file"
[[ -f "$CONF" && ! -L "$CONF" ]] || refuse "no FMS-bundled configuration at $CONF"
MAIN_CONF="$FMS_ROOT/HTTPServer/conf/httpd.conf"

# ---------------------------------------------------------------------------------------------
# File identity. The target shares its inode with `httpd-proxy-ssl.conf.2.4`; a write that is not
# in place would leave the two names pointing at different files, so every write is checked here.
# ---------------------------------------------------------------------------------------------
digest()     { /usr/bin/shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1; }
inode_of()   { /usr/bin/stat -f '%i' "$1" 2>/dev/null; }
links_of()   { /usr/bin/stat -f '%l' "$1" 2>/dev/null; }
meta_of()    { /usr/bin/stat -f '%Su:%Sg:%Lp' "$1" 2>/dev/null; }   # owner:group:mode

# ---------------------------------------------------------------------------------------------
# Marker state: EXACTLY zero, or EXACTLY one balanced pair. Anything else refuses.
# Horizontal whitespace only, so the pattern can never consume a physical newline.
# ---------------------------------------------------------------------------------------------
marker_count() { LC_ALL=C grep -cE "^[[:space:]]*#+[[:space:]]*${MARK}[[:space:]]*$" "$1" 2>/dev/null || true; }

marker_state() {
  local n; n="$(marker_count "$1")"
  case "$n" in 0) echo none ;; 2) echo one ;; *) echo invalid ;; esac
}

# ── APACHE'S OWNED APPEND GEOMETRY, IN BYTES ─────────────────────────────────────────────────
#
# Identical rule to Linux; only the shipped file's state differs. The macOS dummy
# `httpd-proxy-ssl.conf` is two comment lines that END WITH a terminal newline (measured on the
# Tahoe VM snapshot, 2026-11-08). The geometry this executor creates, and the ONLY one it removes:
#
#   <original bytes, exactly><owned \n><opening marker line>…<closing marker line>\n
#
# The owned separator is appended whether or not the original ended with a newline, so the original
# bytes are always an exact prefix and removal is always "keep the first <first marker offset - 1>
# bytes". On this file that separator shows as one blank line before the block, which Apache
# ignores. Because the shipped file is newline-terminated, the block is also written WITH a
# terminal newline, so the published file keeps that property; the geometry check accepts the
# closing marker with or without one.
apache_marker_offsets() { # file -> "<first byte offset> <last byte offset>", or non-zero
  local f="$1" hits count
  hits="$(LC_ALL=C grep -abE "^[[:space:]]*#+[[:space:]]*${MARK}[[:space:]]*$" "$f" 2>/dev/null)" || return 1
  [[ -n "$hits" ]] || return 1
  count="$(printf '%s\n' "$hits" | grep -c .)"
  [[ "$count" -eq 2 ]] || return 1
  printf '%s %s' "$(printf '%s\n' "$hits" | head -1 | cut -d: -f1)" \
                 "$(printf '%s\n' "$hits" | tail -1 | cut -d: -f1)"
}

# REFUSES rather than guessing. A block this executor did not create cannot be removed byte-exactly.
apache_geometry_ok() { # file -> 0 when the marked block is exactly what publish creates
  local f="$1" offs first last size rest line sep
  offs="$(apache_marker_offsets "$f")" || return 1
  first="${offs%% *}"; last="${offs##* }"
  [[ "$first" -ge 1 ]] || return 1                    # no room for the owned separator
  sep="$(dd if="$f" bs=1 skip=$((first - 1)) count=1 2>/dev/null | od -An -tu1 | tr -d ' ')"
  [[ "$sep" == "10" ]] || return 1
  size="$(LC_ALL=C wc -c < "$f" | tr -d ' ')"
  line="$(tail -c +$((last + 1)) "$f" | head -1)"
  rest=$(( size - last ))
  # The closing marker ends the file, with or without a terminal newline of its own.
  local len; len="$(printf '%s' "$line" | LC_ALL=C wc -c | tr -d ' ')"
  [[ "$rest" -eq "$len" || "$rest" -eq $(( len + 1 )) ]] || return 1
  return 0
}

apache_strip() { # file -> stdout: the ORIGINAL bytes, exactly, terminal newline state included
  local f="$1" offs first
  offs="$(apache_marker_offsets "$f")" || return 1
  first="${offs%% *}"
  head -c $(( first - 1 )) "$f"
}

extract_block() { # file -> stdout
  local f="$1" first last
  first="$(LC_ALL=C grep -nE "^[[:space:]]*#+[[:space:]]*${MARK}[[:space:]]*$" "$f" | head -1 | cut -d: -f1)"
  last="$(LC_ALL=C grep -nE "^[[:space:]]*#+[[:space:]]*${MARK}[[:space:]]*$" "$f" | tail -1 | cut -d: -f1)"
  awk -v a="$first" -v b="$last" 'NR>=a && NR<=b' "$f"
}

family_fingerprint() { # -> the digest of the WHOLE owned family (the block alone, on apache)
  [[ "$(marker_state "$CONF")" == "one" ]] || return 0
  local tmpb="$CONF.cfmpart-block"
  extract_block "$CONF" > "$tmpb"
  family_digest "block=$tmpb"
  rm -f -- "$tmpb"
  return 0
}

# A marked block handed to publish must itself be exactly one balanced pair whose first and last
# lines ARE the markers. Anything else would produce a file the geometry check (and therefore
# `remove`) refuses, so it is refused BEFORE the backup.
block_file_ok() { # file -> 0 when the block is one marker pair bracketing the whole text
  local f="$1" n firstl lastl
  [[ -s "$f" ]] || return 1
  n="$(marker_count "$f")"; [[ "$n" -eq 2 ]] || return 1
  firstl="$(head -1 "$f")"
  lastl="$(canonicalize < "$f" | tail -n 1)"
  printf '%s\n' "$firstl" | LC_ALL=C grep -qE "^[[:space:]]*#+[[:space:]]*${MARK}[[:space:]]*$" || return 1
  printf '%s\n' "$lastl"  | LC_ALL=C grep -qE "^[[:space:]]*#+[[:space:]]*${MARK}[[:space:]]*$" || return 1
  return 0
}

# ---------------------------------------------------------------------------------------------
# Durable SAME-DIRECTORY backup + residue. `.cfmbak` beside the file it protects, so a later run
# can FIND it. The backup is a NEW file (cp -p: bytes, owner, group, mode); the target is never
# replaced by it - restoration copies its BYTES back in place.
# ---------------------------------------------------------------------------------------------
backup_of() { echo "$1.cfmbak"; }

residue_present() {
  local d; d="$(dirname "$1")"
  ls "$d"/*.cfmbak 2>/dev/null | head -1
}

make_backup() { # file
  local bak; bak="$(backup_of "$1")"
  cp -p -- "$1" "$bak" || return 1
  [[ "$(digest "$1")" == "$(digest "$bak")" ]] || return 1
  sync 2>/dev/null || true
  echo "$bak"
}

# IN PLACE. `cat > f` truncates and rewrites the existing inode, so the hard-link partner sees the
# same bytes and the link count stays 2. Owner/group/mode are those of the backup (= the original,
# captured by cp -p) and are re-applied only if they somehow differ, then verified.
restore_backup() { # file -> 0 when restored AND verified
  local f="$1" bak ino0 nl0 want
  bak="$(backup_of "$f")"
  [[ -f "$bak" ]] || return 1
  ino0="$(inode_of "$f")"; nl0="$(links_of "$f")"
  cat -- "$bak" > "$f" || return 1
  want="$(meta_of "$bak")"
  if [[ "$(meta_of "$f")" != "$want" ]]; then
    chown -- "${want%:*}" "$f" 2>/dev/null || true
    chmod -- "${want##*:}" "$f" 2>/dev/null || true
  fi
  sync 2>/dev/null || true
  [[ "$(digest "$f")" == "$(digest "$bak")" ]] || return 1
  [[ "$(inode_of "$f")" == "$ino0" && "$(links_of "$f")" == "$nl0" ]] || return 1
  [[ "$(meta_of "$f")" == "$want" ]] || return 1
  rm -f -- "$bak"
  return 0
}

retire_backups() {
  local conf_bak; conf_bak="$(backup_of "$CONF")"
  rm -f -- "$conf_bak" || return 1
  [[ ! -e "$conf_bak" ]] || return 1
  return 0
}

# ---------------------------------------------------------------------------------------------
# Validator - the system Apache FileMaker Server runs, against the configuration FMS names.
# ---------------------------------------------------------------------------------------------
# macOS: `launchctl print system/com.filemaker.httpd.start` and the running process
# (`/usr/sbin/httpd -D FILEMAKER -f "/Library/FileMaker Server/HTTPServer/conf/httpd.conf"`) show FMS
# drives the SYSTEM binary; nothing named httpd exists under the FMS root. So the validator is that
# fixed absolute path - never PATH, never `command -v`, never a caller argument - and it must pass
# the privileged-command policy before it is run as root.
SYSTEM_APACHE="/usr/sbin/httpd"
# The bound. macOS has no `timeout(1)`; perl's `alarm` survives `exec`, so the validator itself is
# killed by SIGALRM at the bound. Held to the same policy: it runs as root with the validator as
# its argument. No usable bound is `cannot validate` (rc 2), never an unbounded run.
SYSTEM_PERL="/usr/bin/perl"

# A validator is a privileged command: this process is about to run it as root. THE FILE AND ITS
# CONTAINING DIRECTORY, both: root-owned, not a symlink, not group/other-writable.
# `find -perm -MODE` (all listed bits) is used twice instead of GNU `-perm /022`, which BSD find
# does not accept.
not_group_other_writable() { # path -> 0 when neither g+w nor o+w is set
  [[ -z "$(find "$1" -maxdepth 0 \( -perm -0020 -o -perm -0002 \) -print 2>/dev/null)" ]]
}
validator_usable() {   # validator_usable <path> -> 0 usable, 1 not
  local exe="$1" dir
  [[ -n "$exe" ]] || return 1
  [[ -f "$exe" && ! -L "$exe" ]] || return 1
  [[ -x "$exe" ]] || return 1
  [[ "$(/usr/bin/stat -f '%Su' "$exe" 2>/dev/null)" == "root" ]] || return 1
  not_group_other_writable "$exe" || return 1
  dir="${exe%/*}"; [[ -n "$dir" ]] || dir="/"
  [[ -d "$dir" && ! -L "$dir" ]] || return 1
  [[ "$(/usr/bin/stat -f '%Su' "$dir" 2>/dev/null)" == "root" ]] || return 1
  not_group_other_writable "$dir" || return 1
  return 0
}

timeout_usable() { validator_usable "$SYSTEM_PERL"; }

bounded() { # seconds cmd... -> the command's rc, 124 when cut short, or 2 when there is no bound
  timeout_usable || return 2
  local secs="$1" rc; shift
  "$SYSTEM_PERL" -e 'alarm shift @ARGV; exec { $ARGV[0] } @ARGV or exit 127' "$secs" "$@"; rc=$?
  [[ "$rc" -eq 142 ]] && return 124                 # 128 + SIGALRM
  return "$rc"
}

# Validator output crosses a JSON line boundary. Fold physical newlines and control whitespace.
validation_line() { tr '\r\n\t' '   ' | sed 's/[[:space:]][[:space:]]*/ /g; s/^ //; s/ $//'; }
VALIDATION_DETAIL=""

# The two validation prerequisites, checked BEFORE any mutation on publish/remove: a change that
# cannot be validated is never made.
validation_ready() { # -> 0 ready; otherwise VALIDATION_DETAIL says why
  if ! validator_usable "$SYSTEM_APACHE"; then
    VALIDATION_DETAIL="the Apache validator $SYSTEM_APACHE is absent or not protected for root execution"
    return 2
  fi
  if ! timeout_usable; then
    VALIDATION_DETAIL="the validation bound $SYSTEM_PERL is absent or not protected for root execution"
    return 2
  fi
  if [[ ! -f "$MAIN_CONF" ]]; then
    VALIDATION_DETAIL="the FileMaker Apache configuration $MAIN_CONF does not exist"
    return 2
  fi
  return 0
}

validate_apache() {
  # THE WHOLE CONFIGURATION, NEVER THE EDITED FRAGMENT. `httpd-proxy-ssl.conf` is included inside
  # the 443 <VirtualHost> of `extra/httpd-ssl.conf`; on its own it is not a configuration at all.
  # `HTTP_ROOT` and `SERVER_NAME` are exported because `httpd.conf` dereferences both
  # (`ServerRoot "${HTTP_ROOT}"`, `ServerName "${SERVER_NAME}"`). `-D FILEMAKER` mirrors FMS's own
  # invocation exactly. `-t` is the syntax check, and it neither starts nor signals anything.
  validation_ready || return 2
  local out rc host
  host="$(/bin/hostname)"
  out="$(HTTP_ROOT="$FMS_ROOT/HTTPServer" SERVER_NAME="$host" \
    bounded 30 "$SYSTEM_APACHE" -t -D FILEMAKER -f "$MAIN_CONF" 2>&1)"; rc=$?
  if [[ "$rc" -eq 0 ]]; then return 0; fi
  VALIDATION_DETAIL="$(printf '%s' "$out" | validation_line)"
  [[ "$rc" -eq 124 ]] && VALIDATION_DETAIL="Apache validation did not finish within 30 seconds${VALIDATION_DETAIL:+: $VALIDATION_DETAIL}"
  [[ -n "$VALIDATION_DETAIL" ]] || VALIDATION_DETAIL="Apache rejected its existing configuration (exit $rc)"
  return "$rc"
}

validate_now() { validate_apache; }

# ---------------------------------------------------------------------------------------------
case "$VERB" in
  validate)
    VALIDATION_DETAIL=""
    if validate_now; then
      ok_json "the existing $TYPE configuration validates" "" ""
    fi
    failed "${VALIDATION_DETAIL:-the existing $TYPE configuration did not validate}" false false
    ;;

  observe)
    st="$(marker_state "$CONF")"
    case "$st" in
      invalid) refuse "the ${MARK} markers in $CONF are neither absent nor one balanced pair" ;;
      none) ok_json "no CORPUSfm block present" "" "" ;;
      one)  ok_json "CORPUSfm block present" "$(family_fingerprint)" "" ;;
    esac
    ;;

  publish|remove)
    st="$(marker_state "$CONF")"
    [[ "$st" == "invalid" ]] && \
      refuse "the ${MARK} markers in $CONF are neither absent nor one balanced pair"
    res="$(residue_present "$CONF")"
    [[ -n "$res" ]] && \
      refuse "an unresolved transaction residue is present ($res); resolve it before mutating"
    if [[ "$VERB" == "publish" ]]; then
      [[ -f "$BLOCK_FILE" ]] || \
        refuse "--block-file is required for publish; this executor never renders its own block"
      block_file_ok "$BLOCK_FILE" || \
        refuse "the --block-file is not one ${MARK} marker pair bracketing the whole block; refusing to publish it"
    fi

    # BEFORE the backup and before any mutation: an Apache block that is not the geometry this
    # executor creates cannot be removed byte-exactly, so it refuses rather than guessing.
    if [[ "$st" == "one" ]] && ! apache_geometry_ok "$CONF"; then
      refuse "the CORPUSfm block in $CONF is not the appended geometry this executor creates (one \
balanced pair, closing marker at end of file, a single owned newline before it); refusing to remove \
it byte-inexactly"
    fi

    # A change that cannot be validated is never made (macOS: the validator and the FMS httpd.conf
    # are both fixed paths, so their absence is known before the first write).
    VALIDATION_DETAIL=""
    validation_ready || refuse "cannot validate, so nothing was changed: $VALIDATION_DETAIL"

    ino0="$(inode_of "$CONF")"; nl0="$(links_of "$CONF")"; meta0="$(meta_of "$CONF")"
    bak="$(make_backup "$CONF")" || failed "could not create a durable backup beside $CONF" false false
    tmp="$CONF.cfmnew"
    if [[ "$st" == "one" ]]; then
      apache_strip "$CONF" > "$tmp"                 # byte-exact
    else
      cat -- "$CONF" > "$tmp"
    fi
    if [[ "$VERB" == "publish" ]]; then
      # THE OWNED SEPARATOR, appended unconditionally (see the geometry note), then the block and
      # a terminal newline so the published file stays newline-terminated like the shipped one.
      printf '\n' >> "$tmp"
      cat -- "$BLOCK_FILE" >> "$tmp"
      [[ "$(tail -c 1 "$tmp" | od -An -tu1 | tr -d ' ')" == "10" ]] || printf '\n' >> "$tmp"
    fi
    want="$(digest "$tmp")"
    cat -- "$tmp" > "$CONF"; rm -f -- "$tmp"        # publish the candidate IN PLACE

    # READ BACK before asking the server: the bytes, and that the write did not split the hard
    # link or change the file's identity or metadata.
    vrc=0
    if [[ "$(digest "$CONF")" != "$want" ]]; then
      VALIDATION_DETAIL="the published bytes do not read back as the candidate"; vrc=1
    elif [[ "$(inode_of "$CONF")" != "$ino0" || "$(links_of "$CONF")" != "$nl0" ]]; then
      VALIDATION_DETAIL="the publication changed the file's inode or link count"; vrc=1
    elif [[ "$(meta_of "$CONF")" != "$meta0" ]]; then
      VALIDATION_DETAIL="the publication changed the file's owner, group or mode"; vrc=1
    else
      VALIDATION_DETAIL=""
      validate_now; vrc=$?
    fi
    if [[ "$vrc" -eq 0 ]]; then
      fp=""
      [[ "$VERB" == "publish" ]] && fp="$(family_fingerprint)"
      # The backup STAYS until `retire` (the manifest and the configuration agree).
      ok_json "published and validated" "$fp" "$bak"
    fi
    # PUBLICATION or VALIDATION failed. The running server never consumed this candidate, so put the
    # bytes back and RESTART NOTHING.
    if restore_backup "$CONF"; then
      failed "validation failed: ${VALIDATION_DETAIL:-the validator rejected the candidate}; exact bytes restored and verified (nothing was activated)" true true
    fi
    failed "validation failed: ${VALIDATION_DETAIL:-the validator rejected the candidate}; the restoration could not be verified; backup retained at $(backup_of "$CONF")" true false
    ;;

  restore)
    if restore_backup "$CONF"; then
      ok_restored "restored and verified"
    fi
    failed "restoration could not be verified; backup retained at $(backup_of "$CONF")" true false
    ;;

  prepare)
    # STAGE ONE (ruling 4). Capture the before-image; change NO routing.
    [[ -n "$OPERATION_ID" ]] || refuse "--operation-id is required to capture a before-image"
    [[ -n "$EVIDENCE_DIR" ]] || refuse "--evidence-dir is required to capture a before-image"
    st="$(marker_state "$CONF")"
    [[ "$st" == "invalid" ]] && \
      refuse "the ${MARK} markers in $CONF are neither absent nor one balanced pair"
    mkdir -p -- "$EVIDENCE_DIR" || refuse "the evidence directory $EVIDENCE_DIR is not writable"
    ev="$EVIDENCE_DIR/cfm-${TYPE}-before-${OPERATION_ID}.json"
    tmp_ev="$ev.new"
    # Same record shape as Linux; the apache front has no include, so it is recorded absent.
    printf '{"operation_id":"%s","proxy_type":"%s","config":"%s","config_digest":"%s","marker_state":"%s","include":"%s","include_present":%s,"include_digest":%s}\n' \
      "$OPERATION_ID" "$TYPE" "$CONF" "$(digest "$CONF")" "$st" "" false null \
      > "$tmp_ev" || refuse "the before-image could not be written to $EVIDENCE_DIR"
    sync 2>/dev/null || true
    mv -f -- "$tmp_ev" "$ev" || refuse "the before-image could not be published"
    sync 2>/dev/null || true
    ok_json "before-image captured; nothing was changed" "" "" "\"$ev\""
    ;;

  classify)
    # RECOVERY CLASSIFICATION. `unchanged` is NEVER guessed: an unreadable or missing before-image
    # refuses, which the caller treats as "may have changed".
    [[ -n "$OPERATION_ID" && -n "$EVIDENCE_DIR" ]] || \
      refuse "--operation-id and --evidence-dir are required to classify a recovery"
    ev="$EVIDENCE_DIR/cfm-${TYPE}-before-${OPERATION_ID}.json"
    [[ -f "$ev" ]] || refuse "no before-image for this operation at $ev"
    want_conf="$(sed -n -E 's/.*"config_digest":"([^"]*)".*/\1/p' "$ev")"
    [[ -n "$want_conf" ]] || refuse "the before-image at $ev does not record a configuration digest"
    now_conf="$(digest "$CONF")"
    if [[ "$now_conf" == "$want_conf" ]]; then
      ok_json "the artifact family still matches its before-image" "" "" "\"$ev\"" true
    fi
    ok_json "the artifact family differs from its before-image" "" "" "\"$ev\"" false
    ;;

  retire)
    retire_backups || failed "one or more transaction backups could not be retired" false false
    [[ -n "$OPERATION_ID" && -n "$EVIDENCE_DIR" ]] && \
      rm -f -- "$EVIDENCE_DIR/cfm-${TYPE}-before-${OPERATION_ID}.json"
    ok_json "backups retired" "" ""
    ;;

  *) refuse "'$VERB' is not a verb (prepare | classify | observe | validate | publish | remove | restore | retire)" ;;
esac
