#!/bin/bash
# build-runtime-payloads.sh — build the pinned macOS runtime payloads (packet 1464 plan §4).
#
# Tier-3 build script, run on the development Mac (Xcode required HERE, never on a customer box).
# It produces, per architecture, the two executable payloads the macOS installer provisions instead
# of OS tools — exactly the role MinGit and the embeddable Python play on Windows — plus the Git
# corresponding-source bundle that travels beside the binary:
#
#   cfm-macos-python-<py>-<arch>-<rev>.tar.gz   python/ ...  (python-build-standalone install_only)
#   cfm-macos-git-<git>-<arch>-<rev>.tar.gz     git/ ...     (relocatable, system libraries only)
#   cfm-macos-git-<git>-source-<rev>.tar.gz     upstream tarball + BUILD-MACOS.md + notices
#   records.json                                file, size, sha256, arch, signed, notarized
#
# Payloads are built ONCE per revision and reused unchanged across application releases. A revision
# directory is immutable: this script refuses to overwrite one.
#
# Signing (plan §6): with CFM_MAC_SIGN_IDENTITY set (a Developer ID Application identity in the
# login Keychain) every Mach-O is signed inside-out with the hardened runtime and a secure
# timestamp; with CFM_MAC_NOTARY_PROFILE set each payload is submitted to notarytool. Python's
# interpreter alone receives the demonstrated library-validation entitlement described below.
# Without an identity the payloads keep their linker ad-hoc signatures and
# records.json says so — an unsigned revision is a development candidate, never a release input.
set -euo pipefail

REV="${1:?usage: build-runtime-payloads.sh <revision> [arch...]}"; shift
ARCHES=("$@"); [[ ${#ARCHES[@]} -gt 0 ]] || ARCHES=(arm64 x86_64)
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$ROOT/dist/macos-runtime/$REV"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/cfm-macos-runtime.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

GIT_VERSION=2.56.1
GIT_TARBALL="git-${GIT_VERSION}.tar.xz"
GIT_URL="https://mirrors.edge.kernel.org/pub/software/scm/git/${GIT_TARBALL}"
GIT_SHA256=f0b0bf89264b9bd2e1c640363e7529643989da76281600473c50745cd34a607f

PY_FULL=3.13.18
PY_PBS_TAG=20261110
py_sha256() { case "$1" in
    arm64)  echo 1afd3983237c2a10277345f235be730e9cb49a123e0574ed252dbf3a841a24e4 ;;
    x86_64) echo a46bcdeecd28ba253522b321dcb3806da1b0ff581479fc1d27e9613e3ac44764 ;;
    *) return 1 ;; esac; }
pbs_arch() { case "$1" in arm64) echo aarch64 ;; x86_64) echo x86_64 ;; *) return 1 ;; esac; }

MIN_MACOS=13.0
SIGN_IDENTITY="${CFM_MAC_SIGN_IDENTITY:-}"
NOTARY_PROFILE="${CFM_MAC_NOTARY_PROFILE:-}"

die() { printf 'build-runtime-payloads: %s\n' "$1" >&2; exit 1; }
sha() { shasum -a 256 "$1" | awk '{print $1}'; }
INPUT_CACHE="$ROOT/dist/macos-runtime/_inputs"
fetch_verified() { # url sha256 dest  -- upstream inputs are pinned by digest; a cached copy is
    # reused only when its digest matches, so the cache can never change what is built.
    local cached; cached="$INPUT_CACHE/$(basename "$3")"
    if [[ -f "$cached" && "$(sha "$cached")" == "$2" ]]; then cp "$cached" "$3"; return 0; fi
    curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 -o "$3.part" "$1" || die "download failed: $1"
    [[ "$(sha "$3.part")" == "$2" ]] || { rm -f "$3.part"; die "checksum mismatch: $1"; }
    mv "$3.part" "$3"
    mkdir -p "$INPUT_CACHE" && cp "$3" "$cached"
}
is_macho() { file -b "$1" | grep -q 'Mach-O'; }

[[ "$(uname -s)" == Darwin ]] || die "run on macOS"
[[ ! -e "$OUT" ]] || die "revision $REV already exists at $OUT (revisions are immutable)"
xcrun --show-sdk-path >/dev/null 2>&1 || die "Xcode/macOS SDK not available on this build host"
if [[ -n "$SIGN_IDENTITY" ]]; then
    security find-identity -v -p codesigning | grep -Fq "$SIGN_IDENTITY" \
        || die "signing identity not found in the Keychain (named in CFM_MAC_SIGN_IDENTITY)"
fi
mkdir -p "$WORK/out"

fetch_verified "$GIT_URL" "$GIT_SHA256" "$WORK/$GIT_TARBALL"

# ONE entitlement, on the Python interpreter only, and only because it was DEMONSTRATED necessary
# (packet 1464, 2026-11-08): a hardened, Developer-ID-signed python3.13 refused to load the
# ad-hoc-signed extension modules pip installs ("mapping process and mapped file (non-platform) have
# different Team IDs"). With `disable-library-validation` the full set imported, including ctypes
# callbacks and cffi, so `allow-unsigned-executable-memory` is NOT added. Git carries no entitlement.
PY_ENTITLEMENTS="$ROOT/installer/macos/python-entitlements.plist"
sign_tree() { # tree [entitled-executable-relative-path]
    [[ -n "$SIGN_IDENTITY" ]] || return 0
    local entitled="${2:-}"
    if [[ -n "$entitled" ]]; then
        [[ -f "$1/$entitled" && ! -L "$1/$entitled" ]] || die "entitled Python executable missing or symlinked"
        [[ -f "$PY_ENTITLEMENTS" ]] || die "Python signing entitlement policy missing"
    fi
    # Inside-out: dylibs and bundles before executables; deepest paths first.
    find "$1" -type f | awk '{print length, $0}' | sort -rn | cut -d' ' -f2- | while IFS= read -r f; do
        is_macho "$f" || continue
        if [[ -n "$entitled" && "$f" == "$1/$entitled" ]]; then
            codesign --force --options runtime --timestamp --entitlements "$PY_ENTITLEMENTS" \
                --sign "$SIGN_IDENTITY" "$f" >/dev/null
        else
            codesign --force --options runtime --timestamp --sign "$SIGN_IDENTITY" "$f" >/dev/null
        fi
    done
    find "$1" -type f | while IFS= read -r f; do
        is_macho "$f" || continue
        codesign --verify --strict "$f" || die "signature did not verify: $f"
    done
}

notarize() { # archive  -- one submission; its own scratch and log, so several can run at once
    [[ -n "$SIGN_IDENTITY" && -n "$NOTARY_PROFILE" ]] || return 1
    local base; base="$(basename "$1")"
    local d="$WORK/notary-src-$base" z="$WORK/notary-$base.zip" log="$WORK/notary-$base.log"
    rm -rf "$d"; mkdir -p "$d"; tar -xzf "$1" -C "$d"
    ditto -c -k --keepParent "$d" "$z"
    if ! xcrun notarytool submit "$z" --keychain-profile "$NOTARY_PROFILE" --wait >"$log" 2>&1 \
            || ! grep -q "status: Accepted" "$log"; then
        cat "$log" >&2
        return 1
    fi
}

build_git() { # arch
    local arch="$1"; local src="$WORK/git-src-$arch" stage="$WORK/git-stage-$arch"
    mkdir -p "$src" "$stage"
    tar -xJf "$WORK/$GIT_TARBALL" -C "$src" --strip-components=1
    (
        cd "$src"
        # A SYSTEM-ONLY toolchain view. The build host may carry MacPorts (/opt/local) or Homebrew;
        # their curl-config, pkg-config and headers must never reach a payload that customers run
        # without either. Git's Makefile consults `curl-config` from PATH.
        export PATH=/usr/bin:/bin:/usr/sbin:/sbin
        unset CPATH C_INCLUDE_PATH LIBRARY_PATH PKG_CONFIG_PATH CPPFLAGS
        export MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS"
        make -j"$(sysctl -n hw.ncpu)" prefix=/ RUNTIME_PREFIX=YesPlease \
            gitexecdir=libexec/git-core template_dir=share/git-core/templates sysconfdir=etc \
            NO_GETTEXT=1 NO_PERL=1 NO_PYTHON=1 NO_TCLTK=1 NO_RUST=1 NO_INSTALL_HARDLINKS=1 \
            NO_EXPAT= NO_CURL= USE_LIBPCRE= NO_DARWIN_PORTS=1 NO_FINK=1 HOMEBREW_PREFIX= USE_HOMEBREW_LIBICONV= CURL_CONFIG=/usr/bin/curl-config \
            CC="xcrun clang" CFLAGS="-O2 -arch $arch" LDFLAGS="-arch $arch" \
            DESTDIR="$stage/git" install >"$WORK/git-build-$arch.log" 2>&1
    ) || { tail -40 "$WORK/git-build-$arch.log" >&2; die "git build failed ($arch)"; }
    # Manual pages, contrib and GUI helpers are not shipped; notices are.
    rm -rf "$stage/git/share/man" "$stage/git/share/gitweb" "$stage/git/share/git-gui" "$stage/git/share/gitk"
    mkdir -p "$stage/git/share/doc/git"
    cp "$src/COPYING" "$src/LGPL-2.1" "$stage/git/share/doc/git/"
    printf 'Git %s built for CORPUSfm (macOS %s, min %s).\nCorresponding source: cfm-macos-git-%s-source-%s.tar.gz in the same CORPUSfm package.\n' \
        "$GIT_VERSION" "$arch" "$MIN_MACOS" "$GIT_VERSION" "$REV" >"$stage/git/share/doc/git/README-CORPUSFM.txt"
    # Gates: only system libraries; the deployment target took; the requested architecture.
    local f libs
    while IFS= read -r f; do
        is_macho "$f" || continue
        lipo -archs "$f" | grep -qx "$arch" || die "$f is not $arch-only"
        libs="$(otool -L "$f" | tail -n +2 | awk '{print $1}' | grep -vE '^(/usr/lib/|/System/)' || true)"
        [[ -z "$libs" ]] || die "$f links non-system libraries: $libs"
        otool -l "$f" | grep -A3 LC_BUILD_VERSION | grep -q "minos $MIN_MACOS" || die "$f minos is not $MIN_MACOS"
    done < <(find "$stage/git" -type f)
    [[ ! -e "$stage/git/etc/gitconfig" ]] || die "a system gitconfig was installed"
    [[ ! -e "$stage/git/libexec/git-core/git-credential-osxkeychain" ]] || die "osxkeychain helper present"
    sign_tree "$stage/git"
    tar -C "$stage" -czf "$WORK/out/cfm-macos-git-${GIT_VERSION}-${arch}-${REV}.tar.gz" git
}

build_python() { # arch
    local arch="$1"; local pa asset stage="$WORK/py-stage-$arch"
    pa="$(pbs_arch "$arch")"
    asset="cpython-${PY_FULL}+${PY_PBS_TAG}-${pa}-apple-darwin-install_only.tar.gz"
    fetch_verified "https://github.com/astral-sh/python-build-standalone/releases/download/${PY_PBS_TAG}/${asset}" \
        "$(py_sha256 "$arch")" "$WORK/$asset"
    mkdir -p "$stage"; tar -xzf "$WORK/$asset" -C "$stage"
    [[ -x "$stage/python/bin/python3" ]] || die "unexpected PBS layout ($arch)"
    sign_tree "$stage/python" "bin/python${PY_FULL%.*}"
    tar -C "$stage" -czf "$WORK/out/cfm-macos-python-${PY_FULL}-${arch}-${REV}.tar.gz" python
}

build_source() {
    local s="$WORK/src-bundle/cfm-macos-git-${GIT_VERSION}-source"
    mkdir -p "$s"
    cp "$WORK/$GIT_TARBALL" "$s/"
    tar -xJf "$WORK/$GIT_TARBALL" -C "$WORK" "git-${GIT_VERSION}/COPYING" "git-${GIT_VERSION}/LGPL-2.1"
    cp "$WORK/git-${GIT_VERSION}/COPYING" "$WORK/git-${GIT_VERSION}/LGPL-2.1" "$s/"
    cat >"$s/BUILD-MACOS.md" <<EOF
# Git ${GIT_VERSION} for CORPUSfm on macOS — corresponding source and build

- Upstream: ${GIT_URL}
- SHA-256: ${GIT_SHA256} (the ${GIT_TARBALL} in this directory, unmodified)
- Licence: GNU GPL version 2 (COPYING); parts LGPL 2.1 (LGPL-2.1).
- Built by installer/macos/build-runtime-payloads.sh (CORPUSfm installer repository), revision ${REV}.

Build, per architecture (arm64, x86_64), with Xcode's clang and the macOS SDK:

    export MACOSX_DEPLOYMENT_TARGET=${MIN_MACOS}
    make prefix=/ RUNTIME_PREFIX=YesPlease gitexecdir=libexec/git-core \\
         template_dir=share/git-core/templates sysconfdir=etc \\
         NO_GETTEXT=1 NO_PERL=1 NO_PYTHON=1 NO_TCLTK=1 NO_RUST=1 NO_INSTALL_HARDLINKS=1 \\
         NO_DARWIN_PORTS=1 NO_FINK=1 HOMEBREW_PREFIX= USE_HOMEBREW_LIBICONV= CC="xcrun clang" \\
         CFLAGS="-O2 -arch <arch>" LDFLAGS="-arch <arch>" DESTDIR=<stage>/git install

Linked libraries: macOS system libcurl, zlib, iconv and expat only. Manual pages, gitweb,
git-gui and gitk are removed from the staged tree; COPYING and LGPL-2.1 are added under
share/doc/git. No source modification is made.
EOF
    tar -C "$WORK/src-bundle" -czf "$WORK/out/cfm-macos-git-${GIT_VERSION}-source-${REV}.tar.gz" \
        "cfm-macos-git-${GIT_VERSION}-source"
}

for a in "${ARCHES[@]}"; do
    pbs_arch "$a" >/dev/null || die "unsupported architecture $a"
    build_git "$a"
    build_python "$a"
done
build_source

notarized=false
if [[ -n "$SIGN_IDENTITY" && -n "$NOTARY_PROFILE" ]]; then
    # The submissions are independent, so they run concurrently and every one must be Accepted.
    pids=()
    for f in "$WORK"/out/cfm-macos-python-*.tar.gz "$WORK"/out/cfm-macos-git-*-arm64-*.tar.gz "$WORK"/out/cfm-macos-git-*-x86_64-*.tar.gz; do
        [[ -e "$f" ]] || continue
        notarize "$f" & pids+=("$!")
    done
    for pid in "${pids[@]}"; do wait "$pid" || die "a notarization submission was not accepted"; done
    notarized=true
fi

signed=false; [[ -n "$SIGN_IDENTITY" ]] && signed=true
mkdir -p "$OUT"
cp "$WORK"/out/* "$OUT/"
(
    cd "$OUT"
    printf '{\n  "schema_version": 1,\n  "revision": "%s",\n  "python": "%s",\n  "python_pbs_tag": "%s",\n  "git": "%s",\n  "min_macos": "%s",\n  "signed": %s,\n  "notarized": %s,\n  "payloads": [\n' \
        "$REV" "$PY_FULL" "$PY_PBS_TAG" "$GIT_VERSION" "$MIN_MACOS" "$signed" "$notarized"
    first=true
    for f in cfm-macos-*.tar.gz; do
        $first || printf ',\n'; first=false
        printf '    {"file": "%s", "size": %s, "sha256": "%s"}' "$f" "$(stat -f %z "$f")" "$(sha "$f")"
    done
    printf '\n  ]\n}\n'
) >"$OUT/records.json.tmp"
mv "$OUT/records.json.tmp" "$OUT/records.json"
printf 'Built revision %s into %s (signed=%s notarized=%s)\n' "$REV" "$OUT" "$signed" "$notarized"
