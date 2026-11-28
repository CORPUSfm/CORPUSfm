"""Packet 1405 — bundled CPython runtime identity and Windows runtime recovery.

What must be true:
  - Linux and Windows ship the SAME exact CPython, from exact checksum-pinned artifacts;
  - the Windows runtime is only "healthy" when it is the pinned version AND `python -m pip --version`
    works (a matching interpreter without pip must be replaced, never skipped);
  - everything the replacement needs from the network is fetched BEFORE the destructive wipe;
  - once a transient fault is removed, an ordinary rerun restores a working runtime;
  - the service stop and installed-runtime process termination still precede the replacement.
"""
from __future__ import annotations

import hashlib
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SH = (ROOT / "installer/linux/install.sh").read_text()
PS1 = (ROOT / "installer/windows/install.ps1").read_text()

# Independently downloaded and hashed: 3.13.16 on 2026-10-10 (packet 1405); 3.13.18 / PBS 20261110
# (Linux and Windows) on 2026-11-23 (1478), each equal to the immutable release's SHA256SUMS. Bytes.
PY_VERSION = "3.13.18"
PBS_TAG = "20261110"
LINUX = {
    "x86_64": ("50c774f6674740739f791c05a9177ed03e2fe02abebda9bca3512eb7309b37cc", 77155083),
    "aarch64": ("d25a65036d5e149db902fa52ad65878d0c00e9301360ec197832f99063087e9e", 59041869),
}
WINDOWS_SHA256 = "7e93813bd362c6413f30788b248590e2f169df2d17dcac81aafbcc7a6eeb542c"
WINDOWS_SIZE = 48466149


def _sh(name: str) -> str:
    m = re.search(rf'^{name}="([^"]*)"', SH, re.M)
    assert m, name
    return m.group(1)


def test_linux_runtime_identity_is_exact():
    assert _sh("PY_FULL") == PY_VERSION
    assert _sh("PY_PBS_TAG") == PBS_TAG
    for arch, (sha, _size) in LINUX.items():
        assert re.search(rf'PY_ARCH="{arch}";\s+PY_SHA256="{sha}"', SH), arch
    assert 'PY_ASSET="cpython-${PY_FULL}+${PY_PBS_TAG}-${PY_ARCH}-unknown-linux-gnu-install_only.tar.gz"' in SH


def test_windows_runtime_identity_is_exact_and_matches_linux():
    assert f"$script:PythonRuntimeVersion = '{PY_VERSION}'" in PS1
    assert f"$script:PythonRuntimeSha256 = '{WINDOWS_SHA256}'" in PS1
    assert f"$script:PythonRuntimeSize = {WINDOWS_SIZE}" in PS1
    # ONE provider and release on both platforms (1478): the same PBS tag Linux pins.
    assert f"$script:PythonPbsTag = '{PBS_TAG}'" in PS1
    rec = PS1[PS1.index("$script:PythonRuntimeRecord = @{"):PS1.index("$script:GetPipRecord = @{")]
    assert ("'https://github.com/astral-sh/python-build-standalone/releases/download/' + "
            "$script:PythonPbsTag") in rec
    assert "'-x86_64-pc-windows-msvc-install_only.tar.gz'" in rec
    assert "python.org" not in rec
    assert "Size = $script:PythonRuntimeSize" in rec and "Sha256 = $script:PythonRuntimeSha256" in rec


@pytest.mark.parametrize("path", ["installer/constraints-server-py313.txt",
                                  "installer/constraints-server-win-py313.txt"])
def test_lock_headers_name_the_pinned_runtime_and_do_not_overclaim(path):
    head = (ROOT / path).read_text().split("\n\n")[0]
    assert PY_VERSION in head
    # RE-EXPRESSED (0.3051 records): the rule is "the header must not claim more than was validated".
    # Revalidation under the pinned runtime is recorded, so the header must say so, and say how.
    assert "REVALIDATED under 3.13.16" in head and "137 = 137" in head
    # RE-EXPRESSED (2026-11-23 web/auth/network candidate): the 2026-11-19 branches named those candidates'
    # pins literally and could not follow the 0.3366 record. The rule they defended: pins changed after the
    # last recorded box freeze are NAMED in the header as pending and OWED, each named pin is the one the
    # file actually carries, and the record's stated reach excludes exactly those pins. (Limit: a changed
    # pin the header forgets to name is not detectable here without the recorded freeze itself.)
    pins = [l for l in (ROOT / path).read_text().splitlines() if re.match(r"^[A-Za-z0-9][^#\s]*==", l)]
    if "PENDING PRIVATE-VM VALIDATION" in head:
        assert "OWED" in head and f"({len(pins)} = {len(pins)})" in head
        section = head.split("PENDING PRIVATE-VM VALIDATION", 1)[1].split("\n#\n", 1)[0].replace("\n# ", " ")
        pending = re.findall(r"([A-Za-z0-9][A-Za-z0-9._-]*) [0-9][^\s,;>]*->([0-9][^\s,;.]*(?:\.[0-9A-Za-z]+)*)",
                             section)
        pending += re.findall(r"NEW ([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s,;]+)", section)
        assert pending, "a pending section must name its changed pins"
        lowered = {p.lower() for p in pins}
        for name, version in pending:
            assert f"{name}=={version}".lower() in lowered, (name, version)
        assert f"candidate for {len(pending)} packages" in section
        assert f"covers only the other {len(pins) - len(pending)} pins" in section


# -- Windows runtime health + ordering (static) ---------------------------------------------------

def _function_block() -> str:
    a = PS1.index("function Ensure-BundledPython {")
    b = PS1.index("\n}\nEnsure-BundledPython", a)
    return PS1[a:b + 2]


def _state_block() -> str:
    a = PS1.index("function Get-BundledPythonState {")
    b = PS1.index("\n}\n", a)
    return PS1[a:b + 3]


def _primitive_block() -> str:
    a = PS1.index("# >>> verified-input primitive")
    b = PS1.index("# <<< verified-input primitive")
    return PS1[a:b]


def _extract_block() -> str:
    a = PS1.index("# >>> pinned runtime extraction")
    b = PS1.index("# <<< pinned runtime extraction")
    return PS1[a:b]


def test_windows_health_requires_working_pip_not_an_import():
    health = _state_block()
    assert '-ne $script:PythonRuntimeVersion' in health
    assert "-m pip --version" in health
    assert "import pip" not in health and "import pip" not in _function_block()
    assert "Get-BundledPythonState" in _function_block()


def test_windows_fetches_everything_before_the_destructive_wipe():
    fn = _function_block()
    wipe = fn.index("Remove-Item $PyDir")
    # 1478: the archive is also EXTRACTED AND PROVEN in a stage before the wipe.
    for needle in ("Get-VerifiedInput $script:PythonRuntimeRecord", "Get-VerifiedInput $script:GetPipRecord",
                   "Expand-PinnedPythonRuntime $archive $stage $Src $InstallDir"):
        assert fn.index(needle) < wipe, needle
    assert wipe < fn.index("Move-Item -LiteralPath $staged -Destination $PyDir")
    assert "Get-File" not in fn and "bootstrap.pypa.io" not in fn


def test_windows_service_stop_and_process_cleanup_precede_replacement():
    stop = PS1.index("Stop-Service $svc -Force")
    kill = PS1.index("StartsWith($PyDir.ToLower())")
    fn = PS1.index("function Ensure-BundledPython {")
    call = PS1.index("\nEnsure-BundledPython\n")
    assert stop < kill < fn < call
    assert ("ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            in PS1[kill:kill + 200])
    code = [l for l in PS1.splitlines() if not l.lstrip().startswith("#")]
    assert sum("Remove-Item $PyDir -Recurse -Force" in l for l in code) == 1, "the wipe lives only in the function"


def test_dependency_install_follows_a_healthy_runtime():
    assert PS1.index("\nEnsure-BundledPython\n") < PS1.index('Cfm-Run "pip (exact)"')


# -- VecturaDB distribution replacement (2026-11-19 candidate, pending private-VM validation) --------
# VecturaDB and the `chromadb` distribution own the same `chromadb` import package, so they must never be
# registered together. Linux builds a fresh venv every run; the Windows runtime's site-packages is reused
# on a same-version upgrade, so the old distribution must be removed BEFORE the locked install and only
# AFTER phase 9 has stopped every service.

_DEPENDENCY_INPUTS = ("installer/requirements-server.txt", "installer/constraints-server-py313.txt",
                      "installer/constraints-server-win-py313.txt")


def _requirement_names(path: str) -> set[str]:
    names = set()
    for line in (ROOT / path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line)
        if m:
            names.add(re.sub(r"[-_.]+", "-", m.group(0)).lower())
    return names


@pytest.mark.parametrize("path", _DEPENDENCY_INPUTS)
def test_vector_distribution_is_exactly_one_of_chromadb_or_vecturadb(path):
    names = _requirement_names(path)
    assert ("chromadb" in names) != ("vecturadb" in names), names & {"chromadb", "vecturadb"}


def test_windows_removes_the_superseded_distribution_between_quiesce_and_install():
    if "vecturadb" not in _requirement_names("installer/requirements-server.txt"):
        pytest.skip("chromadb distribution still selected")
    uninstall = PS1.index('Cfm-Run "pip uninstall superseded chromadb distribution" $Py -m pip uninstall -y chromadb')
    assert 'NeedExit $LASTEXITCODE "pip uninstall chromadb"' in PS1[uninstall:uninstall + 200]
    assert PS1.index("Stop-Service $svc -Force") < PS1.index("\nEnsure-BundledPython\n") < uninstall
    assert PS1.index('Cfm-Run "pip (exact)"') < uninstall < PS1.index('Cfm-Run "pip install (locked)"')
    assert uninstall < PS1.index('Cfm-Run "pip install (unpinned)"')


# -- Windows runtime recovery (behavioral; pwsh only) ---------------------------------------------

pwsh = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(pwsh is None, reason="pwsh not available")

FAKE_PYTHON = r"""#!/bin/bash
D="$(dirname "$0")"
case "$1" in
  -c) case "$2" in *platform*) cat "$D/version";; *) exit 0;; esac;;
  -m) [ "$2" = pip ] || exit 0; [ -f "$D/pip.ok" ] || exit 1; echo "pip 25.0";;
  *)  [ -f "$FAULT_GETPIP_RUN" ] && exit 1; touch "$D/pip.ok";;
esac
"""

HARNESS = r"""
$ErrorActionPreference = 'Stop'
# Emulates Windows PowerShell 5.1, where a failing native command terminates under 'Stop' (packet 1407).
$PSNativeCommandUseErrorActionPreference = $true
$Root = $env:H_ROOT
$InstallDir = $Root
$PyDir = Join-Path $Root 'python'; $Py = Join-Path $PyDir 'python.exe'
$Dl = Join-Path $Root 'dl'; $Src = Join-Path $Root 'src'
$pyVer = '3.13.18'; $script:PythonRuntimeVersion = $pyVer
$InputsDir = Join-Path $Root 'inputs'
$script:TarExe = $env:H_TAR; $script:CfmLog = $null
$script:PythonRuntimeRecord = @{ File = 'python-runtime.tar.gz'; Name = 'test python'; Url = 'https://test.invalid/python.tar.gz'
  Size = [int]$env:H_ZIP_LEN; Sha256 = $env:H_SHA }
$script:GetPipRecord = @{ File = 'get-pip.py'; Name = 'test get-pip'; Url = 'https://test.invalid/get-pip.py'
  Size = [int]$env:H_GP_LEN; Sha256 = $env:H_GP_SHA }
$log = Join-Path $Root 'calls.log'
function Info($m) {}; function Ok($m) {}; function Warn($m) {}
function Die($m) { throw "DIE: $m" }
function Get-File($url, $out) {
  Add-Content $log "get $url"
  if ($env:FAULT_FETCH -and $url -like "*$($env:FAULT_FETCH)*") { throw "DIE: Download failed: $url" }
  if ($url -like '*get-pip*') { Copy-Item $env:H_GP $out -Force } else { Copy-Item $env:H_ZIP $out -Force }
}
function Cfm-Run($what, $exe) {   # like _cfm_lib's: the command runs under a scoped 'Continue'
  $e = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { & $exe @args | Out-Null } finally { $ErrorActionPreference = $e }
}
"""


# The real system bsdtar (the same libarchive tar Windows ships as System32\\tar.exe) behind a wrapper
# that only logs extraction, so "nothing was extracted" stays observable.
TAR_WRAPPER = """#!/bin/bash
[ "$1" = "-xzf" ] && echo expand >> "$H_ROOT/calls.log"
exec /usr/bin/tar "$@"
"""


def _runtime_archive(version: str = PY_VERSION) -> bytes:
    """A synthetic PBS-shaped `install_only` archive: `python/` with the files the helper requires."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, data, mode in (("python/python.exe", FAKE_PYTHON.encode(), 0o755),
                                 ("python/version", version.encode(), 0o644),
                                 ("python/python313.dll", b"dll", 0o644),
                                 ("python/Lib/os.py", b"", 0o644), ("python/Lib/site.py", b"", 0o644),
                                 ("python/Lib/site-packages/README.txt", b"", 0o644),
                                 ("python/DLLs/_ssl.pyd", b"pyd", 0o644)):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), mode, 0
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _run(tmp_path: pathlib.Path, *, mutate=None, env_extra=None):
    root = tmp_path
    (root / "dl").mkdir(exist_ok=True)
    (root / "src").mkdir(exist_ok=True)
    archive = _runtime_archive()
    zipf = root / "fake.tar.gz"
    zipf.write_bytes(archive)
    tar = root / "tar.sh"
    tar.write_text(TAR_WRAPPER)
    tar.chmod(0o755)
    gp = root / "getpip.bin"
    gp.write_bytes(b"fake-get-pip")
    fn = _primitive_block() + _state_block() + _extract_block() + _function_block()
    if mutate:
        fn = mutate(fn)
    script = root / "h.ps1"
    script.write_text(HARNESS + "\n" + fn + "\nEnsure-BundledPython\n'DONE'\n")
    import os
    env = dict(os.environ, H_ROOT=str(root), H_ZIP=str(zipf), H_TAR=str(tar),
               H_SHA=hashlib.sha256(archive).hexdigest(),
               H_ZIP_LEN=str(len(archive)), H_GP=str(gp), H_GP_LEN=str(len(b"fake-get-pip")),
               H_GP_SHA=hashlib.sha256(b"fake-get-pip").hexdigest())
    env.update(env_extra or {})
    return subprocess.run([pwsh, "-NoProfile", "-File", str(script)], capture_output=True, text=True, env=env)


def _seed(root: pathlib.Path, *, version=PY_VERSION, pip=True, sentinel=True):
    py = root / "python"
    (py / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)
    exe = py / "python.exe"
    exe.write_text(FAKE_PYTHON)
    exe.chmod(0o755)
    (py / "version").write_text(version)
    if pip:
        (py / "pip.ok").write_text("")
    if sentinel:
        (py / "Lib" / "site-packages" / "sentinel.txt").write_text("x")


def _calls(root):
    f = root / "calls.log"
    return f.read_text().splitlines() if f.exists() else []


@needs_pwsh
def test_healthy_runtime_is_kept_so_a_dependency_retry_needs_no_wipe(tmp_path):
    _seed(tmp_path)
    r = _run(tmp_path)
    assert r.returncode == 0 and "DONE" in r.stdout, r.stderr
    assert _calls(tmp_path) == []
    assert (tmp_path / "python/Lib/site-packages/sentinel.txt").exists()


@needs_pwsh
def test_matching_python_without_working_pip_is_replaced(tmp_path):
    _seed(tmp_path, pip=False)
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "python/pip.ok").exists()
    assert not (tmp_path / "python/Lib/site-packages/sentinel.txt").exists()


@needs_pwsh
def test_old_version_is_replaced_even_with_working_pip(tmp_path):
    _seed(tmp_path, version="3.13.16")
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "python/version").read_text() == PY_VERSION
    assert not (tmp_path / "python/Lib/site-packages/sentinel.txt").exists()


@needs_pwsh
def test_failed_get_pip_fetch_leaves_the_old_runtime_untouched(tmp_path):
    _seed(tmp_path, pip=False)
    r = _run(tmp_path, env_extra={"FAULT_FETCH": "get-pip"})
    assert r.returncode != 0 and "Download failed" in (r.stderr + r.stdout)
    assert "expand" not in _calls(tmp_path)
    assert (tmp_path / "python/Lib/site-packages/sentinel.txt").exists()


@needs_pwsh
def test_rerun_recovers_once_a_transient_pip_bootstrap_fault_is_removed(tmp_path):
    fault = tmp_path / "fault"
    fault.write_text("")
    env = {"FAULT_GETPIP_RUN": str(fault)}
    first = _run(tmp_path, env_extra=env)
    assert first.returncode != 0 and "pip bootstrap failed" in (first.stderr + first.stdout)
    py = tmp_path / "python"
    assert (py / "python.exe").exists() and not (py / "pip.ok").exists()   # the stranded state

    still_faulty = _run(tmp_path, env_extra=env)                            # fault still active
    assert still_faulty.returncode != 0 and not (py / "pip.ok").exists()

    fault.unlink()                                                           # transient fault removed
    healed = _run(tmp_path, env_extra=env)
    assert healed.returncode == 0 and "DONE" in healed.stdout, healed.stderr
    assert (py / "pip.ok").exists()


@needs_pwsh
def test_control_the_old_import_only_health_check_strands_the_rerun(tmp_path):
    # Discriminates the test above: with the pip check removed, a rerun trusts the stranded runtime.
    fault = tmp_path / "fault"
    fault.write_text("")
    env = {"FAULT_GETPIP_RUN": str(fault)}
    _run(tmp_path, env_extra=env)
    fault.unlink()

    def old_health(fn: str) -> str:   # the import-only predicate: no pip probe
        out = fn.replace("    & $Py -m pip --version 2>$null | Out-Null\n    $rc = $LASTEXITCODE\n    $state.Ok = ($rc -eq 0)\n",
                         "    $state.Ok = $true\n")
        assert out != fn
        return out

    r = _run(tmp_path, mutate=old_health, env_extra=env)
    assert r.returncode == 0
    assert not (tmp_path / "python/pip.ok").exists(), "old predicate would have skipped the bootstrap"
