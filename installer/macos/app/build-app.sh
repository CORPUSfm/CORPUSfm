#!/bin/bash
# build-app.sh — build CORPUSfm.app, the signed owner of the macOS LaunchDaemons.
#
#   build-app.sh <app-revision> <application-checkout>
#
# Tier-3 build script, run on the development Mac, like ../build-runtime-payloads.sh: the app is built
# once per revision, signed inside-out with the hardened runtime, notarized and stapled, and reused
# unchanged by every package until a daemon definition or its program changes. The definitions are the
# application's own rendering (`service_identity.render_app_daemon_plist`); the installer compares the
# installed ones with the same function, so the two repositories cannot drift silently.
#
# CFM_MAC_SIGN_IDENTITY and CFM_MAC_NOTARY_PROFILE as for the runtime payloads. Output:
#   dist/macos-runtime/app-<revision>/cfm-macos-app-arm64-<revision>.tar.gz + records.json
set -euo pipefail

REV="${1:?usage: build-app.sh <app-revision> <application-checkout>}"
APPLICATION="$(cd "${2:?usage: build-app.sh <app-revision> <application-checkout>}" && pwd)"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
OUT="$ROOT/dist/macos-runtime/app-$REV"
PYTHON="${CFM_BUILD_PYTHON:-python3}"
SIGN_IDENTITY="${CFM_MAC_SIGN_IDENTITY:-}"
NOTARY_PROFILE="${CFM_MAC_NOTARY_PROFILE:-}"
die() { printf 'build-app: %s\n' "$1" >&2; exit 1; }

[[ "$REV" =~ ^[1-9][0-9]*$ ]] || die "the app revision is a positive integer"
[[ ! -e "$OUT" ]] || die "app revision $REV already exists at $OUT (revisions are immutable)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/cfm-app.XXXXXX")"; trap 'rm -rf "$WORK"' EXIT
APP="$WORK/CORPUSfm.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$APP/Contents/Library/LaunchDaemons"

cc() { xcrun clang -arch arm64 -mmacosx-version-min=13.0 -O2 -Wall -Werror -fobjc-arc "$@"; }
cc "$HERE/CORPUSfm.m" -framework AppKit -framework ServiceManagement -o "$APP/Contents/MacOS/CORPUSfm"
cc -DCFM_WEB "$HERE/launcher.m" -framework Foundation -o "$APP/Contents/MacOS/corpusfm-web"
cc -DCFM_UPDATE "$HERE/launcher.m" -framework Foundation -o "$APP/Contents/MacOS/corpusfm-update"
cc -DCFM_TMPFILES "$HERE/launcher.m" -framework Foundation -o "$APP/Contents/MacOS/corpusfm-tmpfiles"

sed "s/@@REVISION@@/$REV/g" "$HERE/Info.plist" > "$APP/Contents/Info.plist"
(cd "$APPLICATION" && "$PYTHON" - "$APP/Contents/Library/LaunchDaemons" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, ".")
from corpusfm.lifecycle import service_identity as si
for label in si.MACOS_APP_PROGRAMS:
    Path(sys.argv[1], f"{label}.plist").write_text(si.render_app_daemon_plist(label), encoding="utf-8")
PY
)
plutil -lint -s "$APP/Contents/Info.plist" "$APP"/Contents/Library/LaunchDaemons/*.plist

ICON="$APPLICATION/media/corpusfm-node-icon@2x.png"
[[ -f "$ICON" ]] || die "the application checkout carries no media/corpusfm-node-icon@2x.png"
mkdir "$WORK/CORPUSfm.iconset"
for s in 16 32 128 256 512; do
    sips -s format png -z "$s" "$s" "$ICON" --out "$WORK/CORPUSfm.iconset/icon_${s}x${s}.png" >/dev/null
    sips -s format png -z "$((s * 2))" "$((s * 2))" "$ICON" --out "$WORK/CORPUSfm.iconset/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$WORK/CORPUSfm.iconset" -o "$APP/Contents/Resources/CORPUSfm.icns"
find "$APP" -type d -exec chmod 755 {} + ; find "$APP" -type f -exec chmod 644 {} +
chmod 755 "$APP"/Contents/MacOS/*

signed=false; notarized=false
if [[ -n "$SIGN_IDENTITY" ]]; then
    for role in web update tmpfiles; do
        codesign --force --options runtime --timestamp --identifier "com.corpusfm.$role" \
            --sign "$SIGN_IDENTITY" "$APP/Contents/MacOS/corpusfm-$role"
    done
    codesign --force --options runtime --timestamp --sign "$SIGN_IDENTITY" "$APP"
    codesign --verify --deep --strict "$APP" || die "the app signature did not verify"
    signed=true
    if [[ -n "$NOTARY_PROFILE" ]]; then
        ditto -c -k --keepParent "$APP" "$WORK/app.zip"
        xcrun notarytool submit "$WORK/app.zip" --keychain-profile "$NOTARY_PROFILE" --wait 2>&1 \
            | tee "$WORK/notary.log"
        grep -q "status: Accepted" "$WORK/notary.log" || die "notarization was not accepted"
        xcrun stapler staple "$APP"
        xcrun stapler validate "$APP"
        notarized=true
    fi
fi

mkdir -p "$OUT"
FILE="cfm-macos-app-arm64-$REV.tar.gz"
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$WORK" -czf "$OUT/$FILE" CORPUSfm.app
printf '{\n  "schema_version": 1,\n  "app": "%s",\n  "application_commit": "%s",\n  "signed": %s,\n  "notarized": %s,\n  "file": "%s",\n  "size": %s,\n  "sha256": "%s"\n}\n' \
    "$REV" "$(git -C "$APPLICATION" rev-parse HEAD)" "$signed" "$notarized" "$FILE" \
    "$(stat -f %z "$OUT/$FILE")" "$(shasum -a 256 "$OUT/$FILE" | awk '{print $1}')" > "$OUT/records.json"
cat "$OUT/records.json"
