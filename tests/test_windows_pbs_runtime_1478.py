"""1478 — Windows takes the SAME CPython 3.13.18 as Linux, from python-build-standalone 20261110.

What must be true:
  - one exact record (URL, size, SHA-256) for the PBS `install_only` Windows archive, the same version
    and release tag Linux pins, and no python.org / embeddable / unpinned route left behind;
  - the archive is extracted only by the in-box System32 tar, only after the primitive verified the
    bytes, and only into a STAGE. BEFORE anything is written: unsafe names, and every non-regular member
    (symlink, hardlink, directory, special) - judged from libarchive's anchored `-tv` type character -
    are refused, and a stage or stage parent below the trusted root that is a reparse point is refused
    without being cleared through. After extraction an archive `._pth` or missing layout file is
    refused. The live runtime is untouched by every refusal;
  - the installer writes `python313._pth` itself (Lib, DLLs, `.`, Lib\\site-packages, bound source,
    `import site`), so the interpreter stays isolated and source-bound - and the recovery runtime is
    built the same way, bound to the verified package's recovery source;
  - a failed extract never strands the box, and a rerun starts from a clean stage;
  - a healthy current runtime is kept, an older one is replaced whole, never overlaid.

Windows executables cannot run on the development host, so `python.exe` is a shell stand-in and the
extractor is the host's bsdtar (the libarchive tar Windows ships), wrapped only to log or inject a
fault. The archives are synthetic and PBS-shaped.
"""
from __future__ import annotations

import hashlib
import io
import os
import pathlib
import re
import shutil
import subprocess
import tarfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PS1 = (ROOT / "installer/windows/install.ps1").read_text()
SH = (ROOT / "installer/linux/install.sh").read_text()
SPEC = (ROOT / "installer/SPEC.md").read_text()

# Independently downloaded 2026-11-23 (1478): equal to the immutable release's SHA256SUMS.
URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/20261110/"
       "cpython-3.13.18+20261110-x86_64-pc-windows-msvc-install_only.tar.gz")
SIZE = 48466149
SHA = "7e93813bd362c6413f30788b248590e2f169df2d17dcac81aafbcc7a6eeb542c"


def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def _func(name: str) -> str:
    a = re.search(rf"function {re.escape(name)}\b[^\n]*\{{\n", PS1).start()
    return PS1[a:PS1.index("\n}\n", a) + 3]


def _between(a: str, b: str) -> str:
    return PS1[PS1.index(a):PS1.index(b)]


pwsh = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(pwsh is None, reason="pwsh not available")
needs_tar = pytest.mark.skipif(not pathlib.Path("/usr/bin/tar").exists(), reason="no host tar")


# -- static: identity, single provider, no fallback -----------------------------------------------

@needs_pwsh
def test_the_record_evaluates_to_the_exact_independently_verified_identity(tmp_path):
    block = _between("$script:PythonRuntimeVersion = ", "# ONE get-pip identity")
    script = tmp_path / "r.ps1"
    script.write_text(block + "\n$r = $script:PythonRuntimeRecord\n"
                      "\"$($r.Url)|$($r.File)|$($r.Size)|$($r.Sha256)\"\n")
    out = subprocess.run([pwsh, "-NoProfile", "-File", str(script)], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == f"{URL}|{URL.rsplit('/', 1)[1]}|{SIZE}|{SHA}"


def test_windows_and_linux_pin_one_version_from_one_release():
    ver = re.search(r"\$script:PythonRuntimeVersion = '([^']+)'", PS1).group(1)
    tag = re.search(r"\$script:PythonPbsTag = '([^']+)'", PS1).group(1)
    assert (ver, tag) == (re.search(r'^PY_FULL="([^"]+)"', SH, re.M).group(1),
                          re.search(r'^PY_PBS_TAG="([^"]+)"', SH, re.M).group(1)) == ("3.13.18", "20261110")


def test_no_embeddable_or_unpinned_runtime_route_remains():
    code = _code(PS1)
    assert "embed-amd64" not in code and "www.python.org/ftp" not in code
    assert "PythonEmbedRecord" not in PS1
    assert PS1.count("$script:PythonRuntimeRecord = @{") == 1
    # The runtime archive is consumed only by the helper, and only from the primitive's return value.
    for fn in ("Ensure-BundledPython", "Initialize-PackagedRecoveryRuntime"):
        body = _func(fn)
        got = body.index("$archive = Get-VerifiedInput $script:PythonRuntimeRecord $InputsDir")
        assert got < body.index("Expand-PinnedPythonRuntime $archive"), fn
        assert "Expand-Archive -LiteralPath $archive" not in body and "Expand-Archive -Path $archive" not in body


def test_the_extractor_is_the_absolute_in_box_tar_with_no_fallback():
    assert "$script:TarExe = Join-Path ([Environment]::SystemDirectory) 'tar.exe'" in PS1
    helper = _code(_func("Expand-PinnedPythonRuntime"))
    assert "Get-Command" not in helper and "Expand-Archive" not in helper and "Get-File" not in helper
    assert "& $script:TarExe -tzf $Archive" in helper and "& $script:TarExe -xzf $Archive -C $StageDir" in helper
    assert not re.search(r"\s-P(\s|$)", helper, re.M)
    for unsafe in ("--absolute-paths", "--insecure"):
        assert unsafe not in helper, unsafe
    # The listing is judged BEFORE the extraction.
    assert helper.index("-tzf") < helper.index("unsafe or unexpected member") < helper.index("-xzf")
    # Types are judged from the anchored listing BEFORE the stage is cleared or written.
    assert "& $script:TarExe -tvzf $Archive" in helper
    assert "-cmatch '^-[-rwxsStT]{9}[ +]'" in helper and "EndsWith(' ' + $name" in helper
    assert (helper.index("is not a regular file") < helper.index("Assert-StagePathNotRedirected $StageDir")
            < helper.index("Remove-Item -LiteralPath $StageDir") < helper.index("-xzf"))


def test_stage_is_proven_before_the_single_wipe_and_never_overlaid():
    fn = _code(_func("Ensure-BundledPython"))
    stage = fn.index("Expand-PinnedPythonRuntime $archive $stage $Src $InstallDir")
    wipe = fn.index("Remove-Item $PyDir -Recurse -Force")
    refuse = fn.index("could not be removed completely")
    move = fn.index("Move-Item -LiteralPath $staged -Destination $PyDir")
    assert stage < wipe < refuse < move
    assert "$stage = Join-Path $Dl 'python-runtime.extract'" in fn
    # The stage lives under a recognized residue root, so an interrupted run stays resumable.
    a = PS1.index("$residueRootNames = @(")
    assert "'downloads'" in PS1[a:PS1.index("\n", a)]
    assert "$Dl       = Join-Path $InstallDir 'downloads'" in PS1


def test_recovery_runtime_uses_the_same_record_helper_and_layout():
    fn = _code(_func("Initialize-PackagedRecoveryRuntime"))
    assert "$pyRoot = Join-Path $root 'python'" in fn and "$py = Join-Path $pyRoot 'python.exe'" in fn
    assert "Expand-PinnedPythonRuntime $archive (Join-Path $root 'python.extract') $source $RuntimeTemp" in fn
    assert fn.index("Assert-StagePathNotRedirected $pyRoot $RuntimeTemp") < fn.index("Remove-Item -LiteralPath $pyRoot")
    assert "Get-VerifiedInput $script:GetPipRecord $InputsDir" in fn


def test_spec_records_the_single_provider():
    assert "CPython **3.13.18**, both platforms, one provider" in SPEC
    assert "python.org embeddable" not in SPEC
    assert "`python313._pth`" in SPEC


# -- behavioral (pwsh + host bsdtar) --------------------------------------------------------------

FAKE_PYTHON = r"""#!/bin/bash
D="$(dirname "$0")"
case "$1" in
  -c) case "$2" in *platform*) cat "$D/version";; *) exit 0;; esac;;
  -m) [ "$2" = pip ] || exit 0; [ -f "$D/pip.ok" ] || exit 1; echo "pip 26.3";;
  *)  touch "$D/pip.ok";;
esac
"""

TAR_WRAPPER = """#!/bin/bash
[ "$1" = "-xzf" ] && echo expand >> "$H_ROOT/calls.log"
if [ "$1" = "-xzf" ] && [ -n "$H_TAR_FAULT" ] && [ -f "$H_TAR_FAULT" ]; then
  /usr/bin/tar "$@"; echo "tar: simulated write failure" >&2; exit 1
fi
exec /usr/bin/tar "$@"
"""

GOOD_MEMBERS = (
    ("python/python.exe", FAKE_PYTHON.encode(), 0o755),
    ("python/version", b"3.13.18", 0o644),
    ("python/python313.dll", b"dll", 0o644),
    ("python/Lib/os.py", b"", 0o644),
    ("python/Lib/site.py", b"", 0o644),
    ("python/Lib/site-packages/pip/__init__.py", b"", 0o644),
    ("python/DLLs/_ssl.pyd", b"pyd", 0o644),
)


def _archive(*, drop=(), extra=(), links=(), first=()) -> bytes:
    """`first`: (name, tarfile type, linkname[, data]) members written BEFORE the good ones, so a
    link-first-then-descendant archive can be expressed. `links`: symlinks appended at the end."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        def typed(name, typ, link="", data=b""):
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.mtime, info.mode = typ, link, 0, 0o644
            info.size = len(data) if typ == tarfile.REGTYPE else 0
            t.addfile(info, io.BytesIO(data) if typ == tarfile.REGTYPE else None)
        for spec in first:
            typed(*spec)
        for name, data, mode in GOOD_MEMBERS + tuple(extra):
            if name in drop:
                continue
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), mode, 0
            t.addfile(info, io.BytesIO(data))
        for name, target in links:
            typed(name, tarfile.SYMTYPE, target)
    return buf.getvalue()


HARNESS = r"""
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$Root = $env:H_ROOT
$InstallDir = Join-Path $Root 'install'
$PyDir = Join-Path $InstallDir 'python'; $Py = Join-Path $PyDir 'python.exe'
$Dl = Join-Path $InstallDir 'downloads'; $Src = Join-Path $InstallDir 'src'
$pyVer = '3.13.18'; $script:PythonRuntimeVersion = $pyVer
$InputsDir = Join-Path $Root 'inputs'
$script:TarExe = $env:H_TAR; $script:CfmLog = (Join-Path $Root 'cfm.log')
$script:PythonRuntimeRecord = @{ File = 'cpython.tar.gz'; Name = 'test runtime'; Url = 'https://test.invalid/cpython.tar.gz'
  Size = [int]$env:H_SIZE; Sha256 = $env:H_SHA }
$script:GetPipRecord = @{ File = 'get-pip.py'; Name = 'test get-pip'; Url = 'https://test.invalid/get-pip.py'
  Size = 3; Sha256 = 'a9993e364706816aba3e25717850c26c9cd0d89d' }
$log = Join-Path $Root 'calls.log'
function Info($m) {}; function Ok($m) {}; function Warn($m) {}
# The message also goes to stderr unwrapped, so assertions read it whole (pwsh wraps error records).
function Die($m) { [Console]::Error.WriteLine("DIE: $m"); throw "DIE: $m" }
function Get-File($url, $out) {
  Add-Content $log "get $url"
  if ($url -like '*get-pip*') { Set-Content -LiteralPath $out 'abc' -NoNewline }
  else { [IO.File]::WriteAllBytes($out, [IO.File]::ReadAllBytes($env:H_SERVE)) }
}
function Cfm-Run($what, $exe) {
  $e = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { & $exe @args | Out-Null } finally { $ErrorActionPreference = $e }
}
"""


def _ps_blocks(*names: str) -> str:
    out = PS1[PS1.index("# >>> verified-input primitive"):PS1.index("# <<< verified-input primitive")]
    out += _func("Get-BundledPythonState")
    out += PS1[PS1.index("# >>> pinned runtime extraction"):PS1.index("# <<< pinned runtime extraction")]
    for n in names:
        out += _func(n)
    return out


def _env(root: pathlib.Path, served: bytes, expected: bytes | None = None, **extra) -> dict:
    serve = root / "serve.bin"
    serve.write_bytes(served)
    tar = root / "tar.sh"
    tar.write_text(TAR_WRAPPER)
    tar.chmod(0o755)
    expected = served if expected is None else expected
    # get-pip stand-in is the 3 bytes 'abc'; its record carries the real sha256 of 'abc'.
    env = dict(os.environ, H_ROOT=str(root), H_SERVE=str(serve), H_TAR=str(tar),
               H_SIZE=str(len(expected)), H_SHA=hashlib.sha256(expected).hexdigest())
    env.update(extra)
    return env


def _fix_getpip_sha(text: str) -> str:
    return text.replace("a9993e364706816aba3e25717850c26c9cd0d89d", hashlib.sha256(b"abc").hexdigest())


def _ensure(root: pathlib.Path, served: bytes, *, expected=None, mutate=None, **extra):
    body = _ps_blocks("Ensure-BundledPython")
    if mutate:
        body = mutate(body)
    (root / "install" / "downloads").mkdir(parents=True, exist_ok=True)
    (root / "install" / "src").mkdir(exist_ok=True)
    script = root / "h.ps1"
    script.write_text(_fix_getpip_sha(HARNESS) + body + "\nEnsure-BundledPython\n'DONE'\n")
    return subprocess.run([pwsh, "-NoProfile", "-File", str(script)], capture_output=True, text=True,
                          env=_env(root, served, expected, **extra))


def _seed_old(root: pathlib.Path, version="3.13.16"):
    """An installed embeddable-shaped runtime: python313.zip and root .pyd files on `.`."""
    py = root / "install" / "python"
    (py / "Lib" / "site-packages").mkdir(parents=True)
    (py / "python.exe").write_text(FAKE_PYTHON)
    (py / "python.exe").chmod(0o755)
    (py / "version").write_text(version)
    (py / "pip.ok").write_text("")
    (py / "python313.zip").write_text("old stdlib")
    (py / "_ssl.pyd").write_text("old root pyd")
    (py / "python313._pth").write_text("python313.zip\n.\nLib\\site-packages\nX\nimport site\n")
    (py / "Lib" / "site-packages" / "sentinel.txt").write_text("x")
    return py


def _calls(root):
    f = root / "calls.log"
    return f.read_text().splitlines() if f.exists() else []


def _pth_lines(py: pathlib.Path) -> list[str]:
    return (py / "python313._pth").read_text().splitlines()


@needs_pwsh
@needs_tar
def test_fresh_install_stages_extracts_and_binds_the_source_exactly(tmp_path):
    r = _ensure(tmp_path, _archive())
    assert r.returncode == 0 and "DONE" in r.stdout, r.stderr + r.stdout
    py = tmp_path / "install" / "python"
    assert (py / "version").read_text() == "3.13.18" and (py / "pip.ok").exists()
    assert _pth_lines(py) == ["Lib", "DLLs", ".", "Lib\\site-packages",
                              str(tmp_path / "install" / "src"), "import site"]
    assert not (tmp_path / "install" / "downloads" / "python-runtime.extract").exists()
    assert _calls(tmp_path).count("expand") == 1


@needs_pwsh
@needs_tar
def test_a_healthy_current_runtime_is_kept_without_fetch_or_extract(tmp_path):
    py = _seed_old(tmp_path, version="3.13.18")
    r = _ensure(tmp_path, _archive())
    assert r.returncode == 0, r.stderr
    assert _calls(tmp_path) == []
    assert (py / "Lib" / "site-packages" / "sentinel.txt").exists()


@needs_pwsh
@needs_tar
def test_an_older_embeddable_runtime_is_replaced_whole_never_overlaid(tmp_path):
    py = _seed_old(tmp_path, version="3.13.16")
    r = _ensure(tmp_path, _archive())
    assert r.returncode == 0, r.stderr
    assert (py / "version").read_text() == "3.13.18"
    for stale in ("python313.zip", "_ssl.pyd", "Lib/site-packages/sentinel.txt"):
        assert not (py / stale).exists(), stale
    assert "python313.zip" not in _pth_lines(py)


UNSAFE = {
    "parent-traversal": dict(extra=(("python/../escaped.txt", b"x", 0o644),), why="unsafe or unexpected member"),
    "absolute": dict(extra=(("/tmp/abs-escape.txt", b"x", 0o644),), why="unsafe or unexpected member"),
    "second-top-level": dict(extra=(("other/x.txt", b"x", 0o644),), why="unsafe or unexpected member"),
    "backslash-name": dict(extra=(("python/Lib\\..\\x.py", b"x", 0o644),), why="unsafe or unexpected member"),
    "symlink": dict(links=(("python/Lib/evil", "/etc"),), why="is not a regular file"),
    "hardlink-internal": dict(first=(("python/hard", tarfile.LNKTYPE, "python/python.exe"),), why="is not a regular file"),
    "hardlink-absolute": dict(first=(("python/habs", tarfile.LNKTYPE, "/etc/passwd"),), why="is not a regular file"),
    # tar lists a directory as `python/Lib/`; its empty last segment is refused by the name rule,
    # which also runs before anything is written.
    "directory-entry": dict(first=(("python/Lib", tarfile.DIRTYPE, ""),), why="unsafe or unexpected member"),
    "fifo": dict(first=(("python/fifo", tarfile.FIFOTYPE, ""),), why="is not a regular file"),
    "own-pth": dict(extra=(("python/python313._pth", b"..\n", 0o644),), why="carries its own path policy"),
    "no-python-exe": dict(drop=("python/python.exe",), why="no python/python.exe"),
    "no-ssl": dict(drop=("python/DLLs/_ssl.pyd",), why="unexpected layout"),
}


@needs_pwsh
@needs_tar
@pytest.mark.parametrize("case", sorted(UNSAFE))
def test_unsafe_or_unexpected_archives_are_refused_and_the_live_runtime_is_untouched(tmp_path, case):
    spec = dict(UNSAFE[case])
    why = spec.pop("why")
    py = _seed_old(tmp_path, version="3.13.16")
    r = _ensure(tmp_path, _archive(**spec))
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "DIE:" in out and why in out, out
    assert (py / "version").read_text() == "3.13.16"
    assert (py / "Lib" / "site-packages" / "sentinel.txt").exists() and (py / "python313.zip").exists()
    assert not (tmp_path / "install" / "escaped.txt").exists()
    assert not (tmp_path / "install" / "downloads" / "escaped.txt").exists()
    if why not in ("carries its own path policy", "unexpected layout"):   # judged before any write
        assert not (tmp_path / "install" / "downloads" / "python-runtime.extract").exists()
        assert "expand" not in _calls(tmp_path)


@needs_pwsh
@needs_tar
@pytest.mark.parametrize("served", ["mutated", "short"])
def test_wrong_bytes_are_refused_before_anything_is_extracted(tmp_path, served):
    good = _archive()
    bad = good[:-1] + bytes([good[-1] ^ 1]) if served == "mutated" else good[:-10]
    py = _seed_old(tmp_path)
    r = _ensure(tmp_path, bad, expected=good)
    assert r.returncode != 0 and "DIE: Refusing" in (r.stderr + r.stdout)
    assert "expand" not in _calls(tmp_path)
    assert (py / "version").read_text() == "3.13.16"


@needs_pwsh
@needs_tar
def test_a_failed_extract_leaves_the_old_runtime_and_a_rerun_recovers_from_a_clean_stage(tmp_path):
    fault = tmp_path / "fault"
    fault.write_text("")
    py = _seed_old(tmp_path)
    first = _ensure(tmp_path, _archive(), H_TAR_FAULT=str(fault))
    assert first.returncode != 0 and "could not be extracted" in (first.stderr + first.stdout)
    assert (py / "version").read_text() == "3.13.16" and (py / "python313.zip").exists()
    stage = tmp_path / "install" / "downloads" / "python-runtime.extract"
    assert stage.exists()                                     # partial stage left behind...
    (stage / "python" / "junk-from-failed-run").write_text("x")

    fault.unlink()
    again = _ensure(tmp_path, _archive(), H_TAR_FAULT=str(fault))
    assert again.returncode == 0 and "DONE" in again.stdout, again.stderr
    assert (py / "version").read_text() == "3.13.18"
    assert not (py / "junk-from-failed-run").exists(), "...and never reused by the rerun"
    assert not stage.exists()


@needs_pwsh
@needs_tar
def test_a_missing_in_box_tar_refuses_with_no_fallback(tmp_path):
    py = _seed_old(tmp_path)
    r = _ensure(tmp_path, _archive(), H_TAR=str(tmp_path / "no-such-tar.exe"))
    assert r.returncode != 0 and "tar extractor is missing" in (r.stderr + r.stdout)
    assert (py / "version").read_text() == "3.13.16"


@needs_pwsh
@needs_tar
@pytest.mark.skipif(shutil.which("chflags") is None, reason="needs BSD chflags to pin a file")
def test_an_incompletely_removed_old_runtime_is_never_overlaid(tmp_path):
    py = _seed_old(tmp_path)
    pinned = py / "_ssl.pyd"
    subprocess.run(["chflags", "uchg", str(pinned)], check=True)
    try:
        r = _ensure(tmp_path, _archive())
        assert r.returncode != 0 and "could not be removed completely" in (r.stderr + r.stdout)
        assert pinned.exists()                                   # the remains of the old layout...
        assert not (py / "DLLs").exists(), "the new runtime must not be overlaid onto the remains"
        assert (tmp_path / "install/downloads/python-runtime.extract/python/python.exe").exists()
    finally:
        subprocess.run(["chflags", "nouchg", str(pinned)], check=False)


def _link_first(outside: pathlib.Path) -> bytes:
    """The classic traversal: `python/Lib` is a symlink to a directory outside the stage, and a later
    member `python/Lib/payload` would be written through it."""
    return _archive(drop=("python/Lib/os.py", "python/Lib/site.py", "python/Lib/site-packages/pip/__init__.py"),
                    first=(("python/Lib", tarfile.SYMTYPE, str(outside)),
                           ("python/Lib/payload", tarfile.REGTYPE, "", b"PAYLOAD")))


@needs_pwsh
@needs_tar
def test_a_link_first_then_descendant_archive_is_refused_before_anything_is_written(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    py = _seed_old(tmp_path)
    r = _ensure(tmp_path, _link_first(outside))
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "'python/Lib' is not a regular file" in out, out
    assert list(outside.iterdir()) == []
    assert "expand" not in _calls(tmp_path)
    assert not (tmp_path / "install/downloads/python-runtime.extract").exists()
    assert (py / "version").read_text() == "3.13.16"


@needs_pwsh
@needs_tar
def test_control_without_the_type_check_the_link_reaches_the_disk(tmp_path):
    # Discriminates the test above: with only the name check, tar runs and the link exists on disk
    # before anything notices (the post-extract scan is defence in depth, not the guarantee).
    def drop_type_check(body: str) -> str:
        out = re.sub(r"if \(-not \(\$line -cmatch [^\n]*\{\n", "if ($false) {\n", body, count=1)
        assert out != body
        return out
    outside = tmp_path / "outside"
    outside.mkdir()
    _seed_old(tmp_path)
    r = _ensure(tmp_path, _link_first(outside), mutate=drop_type_check)
    assert r.returncode != 0
    assert "expand" in _calls(tmp_path), r.stderr
    assert (tmp_path / "install/downloads/python-runtime.extract/python/Lib").is_symlink()


@needs_pwsh
@needs_tar
@pytest.mark.parametrize("which", ["stage", "stage-parent"])
def test_a_redirected_stage_or_stage_parent_is_refused_and_not_cleared_through(tmp_path, which):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("victim")
    py = _seed_old(tmp_path)
    dl = tmp_path / "install" / "downloads"
    if which == "stage":
        dl.mkdir(parents=True)
        (dl / "python-runtime.extract").symlink_to(outside, target_is_directory=True)
    else:
        (tmp_path / "install").mkdir(exist_ok=True)
        dl.symlink_to(outside, target_is_directory=True)
    r = _ensure(tmp_path, _archive())
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "is a reparse point" in out, out
    assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"], "nothing cleared or written through"
    assert "expand" not in _calls(tmp_path)
    assert (py / "version").read_text() == "3.13.16"


@needs_pwsh
@needs_tar
def test_a_legitimate_install_root_reached_through_a_link_is_still_accepted(tmp_path):
    # The administrator's chosen root (and its ancestors) are not judged - only what lies below it.
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    script_root = alias
    (script_root / "install" / "downloads").mkdir(parents=True)
    (script_root / "install" / "src").mkdir()
    body = _ps_blocks("Ensure-BundledPython")
    script = tmp_path / "h.ps1"
    script.write_text(_fix_getpip_sha(HARNESS) + body + "\nEnsure-BundledPython\n'DONE'\n")
    env = _env(tmp_path, _archive())
    env["H_ROOT"] = str(script_root)
    r = subprocess.run([pwsh, "-NoProfile", "-File", str(script)], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "DONE" in r.stdout, r.stderr + r.stdout
    assert (real / "install/python/python313._pth").exists()


# -- recovery runtime (behavioral) ----------------------------------------------------------------

RECOVERY_PRELUDE = r"""
$InstallerSeries = '2'
$RuntimeTemp = Join-Path $Root 'rt'
$RuntimeRoot = Join-Path $Root 'pkg'
$script:RecoveryRuntimeKind = 'installed'
$script:Py = $Py; $script:RecoverySource = $Src
"""


def _recovery(root: pathlib.Path, served: bytes, **extra):
    import zipfile
    pkg = root / "pkg"
    (pkg / "installer").mkdir(parents=True)
    (pkg / "installer" / "requirements-server.txt").write_text("x\n")
    (pkg / "installer" / "constraints-server-win-py313.txt").write_text("x==1\n")
    with zipfile.ZipFile(pkg / "corpusfm-recovery-source.zip", "w") as z:
        z.writestr("corpusfm/__init__.py", "")
        z.writestr("corpusfm/lifecycle/__main__.py", "")
    (root / "rt").mkdir()
    installed = _seed_old(root, version="3.13.16")
    script = root / "r.ps1"
    script.write_text(_fix_getpip_sha(HARNESS) + RECOVERY_PRELUDE
                      + _ps_blocks("Initialize-PackagedRecoveryRuntime")
                      + "\nInitialize-PackagedRecoveryRuntime\n"
                      + "\"PY=$($script:Py)\"; \"SRC=$($script:RecoverySource)\"; \"KIND=$($script:RecoveryRuntimeKind)\"\n")
    r = subprocess.run([pwsh, "-NoProfile", "-File", str(script)], capture_output=True, text=True,
                       env=_env(root, served, **extra))
    return r, installed


@pytest.fixture
def short_recovery_path():
    # Recovery now deliberately refuses excessive paths; pytest's full test-name TEMP can exceed
    # Windows MAX_PATH even on a POSIX development host. Use a bounded representative scratch root.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pbr-") as d:
        yield pathlib.Path(d)


@needs_pwsh
@needs_tar
def test_recovery_runtime_has_the_installed_layout_and_binds_the_package_source(short_recovery_path):
    tmp_path = short_recovery_path
    r, installed = _recovery(tmp_path, _archive())
    assert r.returncode == 0, r.stderr + r.stdout
    rroot = tmp_path / "rt" / "r"
    source = rroot / "source"
    assert f"PY={rroot / 'python' / 'python.exe'}" in r.stdout
    assert f"SRC={source}" in r.stdout and "KIND=package" in r.stdout
    assert _pth_lines(rroot / "python") == ["Lib", "DLLs", ".", "Lib\\site-packages", str(source), "import site"]
    assert not (rroot / "python.extract").exists()
    # The installed runtime is not touched by building the recovery runtime.
    assert (installed / "version").read_text() == "3.13.16" and (installed / "python313.zip").exists()


@needs_pwsh
@needs_tar
def test_recovery_refuses_an_unsafe_archive_before_any_runtime_exists(short_recovery_path):
    tmp_path = short_recovery_path
    r, installed = _recovery(tmp_path, _archive(extra=(("python/../x", b"", 0o644),)))
    assert r.returncode != 0 and "unsafe or unexpected member" in (r.stderr + r.stdout)
    assert not (tmp_path / "rt" / "r" / "python").exists()
    assert (installed / "version").read_text() == "3.13.16"
