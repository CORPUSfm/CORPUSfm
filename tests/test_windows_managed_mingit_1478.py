"""1478 — the CORPUSfm-MANAGED MinGit is refreshed when older than the verified record, and only it.

What must be true:
  - absent -> installed; older or unreadable -> replaced; equal or NEWER -> kept (never a downgrade,
    nothing downloaded);
  - replacement bytes are the verified record's, staged beside the live copy and required to report
    the record's version BEFORE anything is renamed;
  - any failure (bad bytes, wrong staged version, set-aside or promotion failure) leaves or restores
    a working existing copy, leaves no staging residue, and a rerun recovers;
  - a replacement interrupted between its two renames is researched read-only through the set-aside
    copy and restored or replaced in phase 10;
  - a user/system Git outside the installation is never run, moved or written.
The real `install.ps1` functions run under pwsh with offline fakes for download and extraction; the
fake git.exe files are runnable stand-ins that report a version.
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PS1 = (ROOT / "installer/windows/install.ps1").read_text()
SPEC = (ROOT / "installer/SPEC.md").read_text()
RECORD = "2.56.1.windows.1"
OLD = "2.56.0.windows.2"
NEWER = "2.57.0.windows.1"

pwsh = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(pwsh is None, reason="pwsh not available")
ZIP = b"verified-mingit-zip-bytes"


def _block(start: str, end: str, text: str = PS1) -> str:
    return text[text.index(start):text.index(end)]


def _func(name: str, text: str = PS1) -> str:
    a = re.search(rf"function {re.escape(name)}\b[^\n]*\{{\n", text).start()
    return text[a:text.index("\n}\n", a) + 3]


def _derived() -> str:
    """The managed-path derivation, including the read-only interrupted-swap redirect."""
    return _block("# The CORPUSfm-MANAGED MinGit", "$Src      = ")


HARNESS = r"""
$ErrorActionPreference = 'Stop'
$Root = $env:H_ROOT
$InputsDir = Join-Path $Root 'inputs'
$InstallDir = Join-Path $Root 'install'
$log = Join-Path $Root 'calls.log'
$Git = Join-Path $InstallDir 'git\cmd\git.exe'
function Die($m) { throw "DIE: $m" }
function Info($m) { Add-Content $log "info $m" }
function Get-File($url, $out) {
  Add-Content $log "get $url"
  [IO.File]::WriteAllBytes($out, [IO.File]::ReadAllBytes($env:H_SERVE))
}
function New-FakeGit([string]$Dir, [string]$Version) {
  $exe = Join-Path $Dir 'cmd/git.exe'
  New-Item -ItemType Directory -Force -Path (Split-Path $exe) | Out-Null
  $exit = if ($env:H_STAGED_EXIT) { $env:H_STAGED_EXIT } else { '0' }
  Set-Content -LiteralPath $exe -Value "#!/bin/sh`necho 'git version $Version'`nexit $exit"
  chmod +x $exe
}
function Expand-Archive([string]$Path, [string]$DestinationPath, [switch]$Force) {
  Add-Content $log ("expand " + (Split-Path $DestinationPath -Leaf))
  New-FakeGit $DestinationPath $env:H_STAGED_VERSION
}
$script:MoveFailures = if ($env:H_MOVEFAIL_TIMES) { [int]$env:H_MOVEFAIL_TIMES } else { 1 }
function Move-Item([string]$LiteralPath, [string]$Destination, $ErrorAction) {
  if ($env:H_MOVEFAIL -and $script:MoveFailures -gt 0 -and
      (Split-Path $Destination -Leaf) -eq $env:H_MOVEFAIL) {
    $script:MoveFailures--
    Add-Content $log ("movefail " + (Split-Path $LiteralPath -Leaf) + " -> " + (Split-Path $Destination -Leaf))
    throw "simulated: the directory is in use"
  }
  Add-Content $log ("move " + (Split-Path $LiteralPath -Leaf) + " -> " + (Split-Path $Destination -Leaf))
  Microsoft.PowerShell.Management\Move-Item -LiteralPath $LiteralPath -Destination $Destination
}
# A sibling directory whose removal silently fails (a locked file under -ErrorAction SilentlyContinue).
function Remove-Item([string[]]$LiteralPath, [switch]$Recurse, [switch]$Force, $ErrorAction) {
  foreach ($p in $LiteralPath) {
    if ($env:H_RMFAIL -and (Split-Path $p -Leaf) -eq $env:H_RMFAIL) { Add-Content $log ("rmfail " + $env:H_RMFAIL); continue }
    Microsoft.PowerShell.Management\Remove-Item -LiteralPath $p -Recurse:$Recurse -Force:$Force -ErrorAction SilentlyContinue
  }
}
$script:MinGitRecord = @{ File = 'MinGit.zip'; Name = 'test MinGit'; Url = 'https://test.invalid/MinGit.zip'
  Size = [int]$env:H_SIZE; Sha256 = $env:H_SHA; Version = '__RECORD__' }
""".replace("__RECORD__", RECORD)


def _write_git(dir_: pathlib.Path, version: str | None, exit_code: int = 0):
    exe = dir_ / "cmd" / "git.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    if version is None:
        exe.write_bytes(b"MZ not runnable here")   # a managed git.exe that does not report a version
        # Executable, so pwsh EXECs it and gets an exec-format error. Without the mode, pwsh on macOS
        # treats the file as a document and asks LaunchServices to open it in the .exe handler app.
        exe.chmod(0o755)
        return exe
    exe.write_text(f"#!/bin/sh\necho 'git version {version}'\nexit {exit_code}\n")
    exe.chmod(0o755)
    return exe


def _system_git(root: pathlib.Path) -> pathlib.Path:
    """A user/system Git outside the installation; it records any invocation."""
    exe = root / "ProgramFiles/Git/cmd/git.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text(f"#!/bin/sh\necho invoked >> '{root}/system-git-invoked'\necho 'git version 2.40.0.windows.1'\n")
    exe.chmod(0o755)
    SYSTEM_GIT_SHA[str(root)] = hashlib.sha256(exe.read_bytes()).hexdigest()
    return exe


def _run(root: pathlib.Path, *, installed: str | None | bool = False, previous: str | None = None,
         serve: bytes = ZIP, staged_version: str = RECORD, movefail: str = "", movefail_times: int = 1,
         rmfail: str = "", staged_exit: int = 0, mutate=None):
    if installed is not False:
        _write_git(root / "install/git", installed)
    if previous is not None:
        _write_git(root / "install/git.previous", previous)
    (root / "install").mkdir(exist_ok=True)
    system = root / "ProgramFiles/Git/cmd/git.exe"
    if not system.exists():
        _system_git(root)
    (root / "serve.bin").write_bytes(serve)
    managed = _block("# >>> managed MinGit", "# <<< managed MinGit")
    install = _func("Install-MinGit")
    if mutate:
        managed, install = mutate(managed, install)
    body = (HARNESS + _derived() + _block("# >>> verified-input primitive", "# <<< verified-input primitive")
            + managed + install
            + "Add-Content $log ('research-git ' + $Git)\nInstall-MinGit\n"
            + "Add-Content $log ('final-git ' + $Git)\n'DONE'\n")
    (root / "h.ps1").write_text(body)
    path = str(system.parent) + os.pathsep + os.environ.get("PATH", "")
    env = dict(os.environ, H_ROOT=str(root), H_SERVE=str(root / "serve.bin"),
               H_SHA=hashlib.sha256(ZIP).hexdigest(), H_SIZE=str(len(ZIP)),
               H_STAGED_VERSION=staged_version, H_MOVEFAIL=movefail, H_MOVEFAIL_TIMES=str(movefail_times),
               H_RMFAIL=rmfail, H_STAGED_EXIT=str(staged_exit), PATH=path)
    return subprocess.run([pwsh, "-NoProfile", "-File", str(root / "h.ps1")], capture_output=True, text=True,
                          env=env)


def _log(root):
    f = root / "calls.log"
    return f.read_text().splitlines() if f.exists() else []


def _version(root, name="git"):
    exe = root / "install" / name / "cmd" / "git.exe"
    if not exe.exists():
        return None
    try:
        return subprocess.run([str(exe), "--version"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return "unrunnable"


def _no_residue(root):
    return not (root / "install/git.staged").exists() and not (root / "install/git.previous").exists()


SYSTEM_GIT_SHA: dict[str, str] = {}


def _system_untouched(root):
    """The user/system Git still exists with identical bytes and was never invoked."""
    exe = root / "ProgramFiles/Git/cmd/git.exe"
    return (exe.exists() and hashlib.sha256(exe.read_bytes()).hexdigest() == SYSTEM_GIT_SHA[str(root)]
            and not (root / "system-git-invoked").exists())


# -- static -----------------------------------------------------------------------------------------

def test_record_carries_the_verified_version_and_spec_states_the_version_aware_rule():
    rec = PS1[PS1.index("$script:MinGitRecord = @{"):]
    rec = rec[:rec.index("}") + 1]
    assert f"Version = '{RECORD}'" in rec and "MinGit-2.56.1-64-bit.zip" in rec
    assert "CORPUSfm-managed MinGit" in SPEC and "older than the verified record" in SPEC
    assert "never downgraded" in SPEC
    assert "An already-installed MinGit or WinSW is not\n  replaced" not in SPEC


def test_only_managed_paths_are_touched():
    code = _block("# >>> managed MinGit", "# <<< managed MinGit") + _func("Install-MinGit") + _derived()
    for forbidden in ("Program Files", "Get-Command git", "where.exe", "$env:PATH", "Machine"):
        assert forbidden not in code, forbidden
    for p in ("$GitHome", "$GitStaged", "$GitPrevious"):
        assert re.search(re.escape(p) + r"\s+= Join-Path \$InstallDir '", _derived()), p


def test_staging_asks_the_same_version_aware_decision_before_any_stop():
    stage = _func("Stage-VerifiedInputs")
    assert "(Get-ManagedMinGitState).Action -ne 'keep'" in stage
    assert PS1.index("\nStage-VerifiedInputs\n") < PS1.index("Stop-Service $svc -Force")


def test_interrupted_replacement_residue_is_installer_owned():
    assert "'git','git.staged','git.previous'" in PS1


@needs_pwsh
@pytest.mark.parametrize("a,b,expected", [
    ("2.56.0.windows.2", RECORD, -1), ("2.56.1", RECORD, -1), (RECORD, RECORD, 0),
    ("2.56.1.windows.2", RECORD, 1), (NEWER, RECORD, 1), ("2.100.0.windows.1", RECORD, 1),
])
def test_version_order(tmp_path, a, b, expected):
    s = _block("# >>> managed MinGit", "# <<< managed MinGit") + f"\nCompare-MinGitVersion '{a}' '{b}'\n"
    (tmp_path / "c.ps1").write_text(s)
    out = subprocess.run([pwsh, "-NoProfile", "-File", str(tmp_path / "c.ps1")], capture_output=True, text=True)
    assert out.stdout.strip() == str(expected), out.stderr


# -- behavioral -------------------------------------------------------------------------------------

@needs_pwsh
@pytest.mark.parametrize("installed", [None, OLD, "2.56.1"], ids=["unreadable", "older", "older-no-build"])
def test_older_or_unreadable_managed_copy_is_replaced_from_verified_bytes(tmp_path, installed):
    r = _run(tmp_path, installed=installed)
    assert r.returncode == 0 and "DONE" in r.stdout, r.stderr
    assert _version(tmp_path) == f"git version {RECORD}"
    log = _log(tmp_path)
    assert "get https://test.invalid/MinGit.zip" in log and "expand git.staged" in log
    assert log.index("expand git.staged") < log.index("move git -> git.previous") < log.index("move git.staged -> git")
    assert _no_residue(tmp_path) and _system_untouched(tmp_path)


@needs_pwsh
def test_absent_managed_copy_is_installed(tmp_path):
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert _version(tmp_path) == f"git version {RECORD}"
    assert "move git -> git.previous" not in _log(tmp_path)
    assert _no_residue(tmp_path) and _system_untouched(tmp_path)


@needs_pwsh
@pytest.mark.parametrize("installed", [RECORD, NEWER], ids=["equal", "newer"])
def test_equal_or_newer_managed_copy_is_kept_and_nothing_is_downloaded(tmp_path, installed):
    exe = _write_git(tmp_path / "install/git", installed)
    before = exe.read_bytes()
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert exe.read_bytes() == before
    assert not [l for l in _log(tmp_path) if l.startswith(("get ", "expand ", "move git"))]
    assert _no_residue(tmp_path) and _system_untouched(tmp_path)


@needs_pwsh
def test_bad_bytes_refuse_and_leave_the_existing_copy(tmp_path):
    r = _run(tmp_path, installed=OLD, serve=ZIP[:-1] + b"X")
    assert r.returncode != 0 and "DIE: Refusing" in r.stderr + r.stdout
    assert _version(tmp_path) == f"git version {OLD}"
    assert not [l for l in _log(tmp_path) if l.startswith(("expand ", "move git"))]
    assert _no_residue(tmp_path) and _system_untouched(tmp_path)


@needs_pwsh
def test_a_staged_copy_reporting_the_wrong_version_is_refused_before_any_rename(tmp_path):
    r = _run(tmp_path, installed=OLD, staged_version="2.55.0.windows.1")
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "left unchanged" in out, out
    assert _version(tmp_path) == f"git version {OLD}"
    assert not [l for l in _log(tmp_path) if l.startswith("move git")]
    assert _no_residue(tmp_path)


@needs_pwsh
def test_set_aside_failure_leaves_the_existing_copy_and_a_rerun_recovers(tmp_path):
    r = _run(tmp_path, installed=OLD, movefail="git.previous")
    assert r.returncode != 0 and "left unchanged" in r.stderr + r.stdout
    assert _version(tmp_path) == f"git version {OLD}" and _no_residue(tmp_path)
    again = _run(tmp_path)
    assert again.returncode == 0, again.stderr
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)


@needs_pwsh
def test_promotion_failure_restores_the_previous_copy_and_a_rerun_recovers(tmp_path):
    r = _run(tmp_path, installed=OLD, movefail="git")
    assert r.returncode != 0 and "was restored" in r.stderr + r.stdout
    assert _version(tmp_path) == f"git version {OLD}" and _no_residue(tmp_path)
    again = _run(tmp_path)
    assert again.returncode == 0, again.stderr
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)
    assert _system_untouched(tmp_path)


@needs_pwsh
@pytest.mark.parametrize("previous,downloads", [(OLD, True), (RECORD, False)], ids=["older", "current"])
def test_interrupted_swap_is_researched_read_only_then_restored_or_replaced(tmp_path, previous, downloads):
    r = _run(tmp_path, previous=previous)
    assert r.returncode == 0, r.stderr
    log = _log(tmp_path)
    research = next(l for l in log if l.startswith("research-git "))
    assert research.replace("\\", "/").endswith("git.previous/cmd/git.exe"), research
    assert "move git.previous -> git" in log
    assert log.index(research) < log.index("move git.previous -> git")
    final = next(l for l in log if l.startswith("final-git "))
    assert final.replace("\\", "/").endswith("install/git/cmd/git.exe"), final
    assert any(l.startswith("get ") for l in log) is downloads
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)


# -- mutation controls ------------------------------------------------------------------------------

@needs_pwsh
def test_control_presence_only_check_would_keep_an_older_copy(tmp_path):
    def presence_only(managed, install):
        out = install.replace("if ($state.Action -eq 'keep')", "if ($state.Action -ne 'install')")
        assert out != install
        return managed, out
    r = _run(tmp_path, installed=OLD, mutate=presence_only)
    assert r.returncode == 0 and _version(tmp_path) == f"git version {OLD}", \
        "the older-copy test above would catch a presence-only check"


@needs_pwsh
def test_control_skipping_the_staged_version_check_would_promote_a_wrong_copy(tmp_path):
    def no_check(managed, install):
        out = install.replace("if ($staged -ne $script:MinGitRecord.Version) {", "if ($false) {")
        assert out != install
        return managed, out
    r = _run(tmp_path, installed=OLD, staged_version="2.55.0.windows.1", mutate=no_check)
    assert r.returncode == 0 and _version(tmp_path) == "git version 2.55.0.windows.1"


@needs_pwsh
def test_control_a_downgrading_comparison_would_replace_a_newer_copy(tmp_path):
    def downgrade(managed, install):
        out = managed.replace("-lt 0) { return @{ Action = 'replace'", "-ne 0) { return @{ Action = 'replace'")
        assert out != managed
        return out, install
    _write_git(tmp_path / "install/git", NEWER)
    r = _run(tmp_path, mutate=downgrade)
    assert r.returncode == 0 and _version(tmp_path) == f"git version {RECORD}"


# -- review corrections: exit status, uncleared siblings, truthful rollback ------------------------

@needs_pwsh
def test_a_managed_copy_that_exits_nonzero_is_unreadable_even_with_a_version_like_output(tmp_path):
    _write_git(tmp_path / "install/git", RECORD, exit_code=3)      # prints the record version, exits 3
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert any("an unreadable version" in l for l in _log(tmp_path))
    assert "move git.staged -> git" in _log(tmp_path)
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)


@needs_pwsh
def test_a_staged_copy_that_exits_nonzero_is_refused_before_any_rename(tmp_path):
    r = _run(tmp_path, installed=OLD, staged_exit=3)
    assert r.returncode != 0 and "reports ''" in r.stderr + r.stdout
    assert _version(tmp_path) == f"git version {OLD}"
    assert not [l for l in _log(tmp_path) if l.startswith("move git")]


@needs_pwsh
def test_an_uncleared_staging_directory_refuses_before_extraction(tmp_path):
    stale = tmp_path / "install/git.staged/stale.bin"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"left by an earlier run")
    r = _run(tmp_path, installed=OLD, rmfail="git.staged")
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "staging directory" in out and "left unchanged" in out, out
    log = _log(tmp_path)
    assert "rmfail git.staged" in log
    assert not [l for l in log if l.startswith(("expand ", "move git"))], "never extract over leftovers"
    assert _version(tmp_path) == f"git version {OLD}" and stale.exists()
    again = _run(tmp_path)                                       # the lock is gone: a rerun recovers
    assert again.returncode == 0, again.stderr
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)


@needs_pwsh
def test_an_uncleared_prior_backup_refuses_before_the_live_copy_is_moved(tmp_path):
    _write_git(tmp_path / "install/git.previous", "2.50.0.windows.1")   # stale backup beside a live git
    r = _run(tmp_path, installed=OLD, rmfail="git.previous")
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "backup at" in out and "left unchanged" in out, out
    assert not [l for l in _log(tmp_path) if l.startswith("move git")], "no rename into a surviving backup"
    assert _version(tmp_path) == f"git version {OLD}"
    assert _version(tmp_path, "git.previous") == "git version 2.50.0.windows.1"
    assert not (tmp_path / "install/git/git.previous").exists() and not (tmp_path / "install/git.staged").exists()
    again = _run(tmp_path)
    assert again.returncode == 0, again.stderr
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)


@needs_pwsh
def test_a_failed_restore_is_reported_truthfully_and_the_next_run_restores_and_retries(tmp_path):
    r = _run(tmp_path, installed=OLD, movefail="git", movefail_times=2)   # promotion AND restore fail
    out = r.stderr + r.stdout
    assert r.returncode != 0
    assert "could not be moved back" in out and "retained at" in out and "git.previous" in out, out
    assert "was restored" not in out
    log = _log(tmp_path)
    assert "movefail git.staged -> git" in log and "movefail git.previous -> git" in log
    assert not (tmp_path / "install/git").exists()
    assert _version(tmp_path, "git.previous") == f"git version {OLD}"      # the previous copy is intact
    assert not (tmp_path / "install/git.staged").exists()
    again = _run(tmp_path)
    assert again.returncode == 0, again.stderr
    log = _log(tmp_path)[len(log):]                               # this rerun's calls only
    assert [l for l in log if l.startswith("research-git ")][-1].replace("\\", "/").endswith("git.previous/cmd/git.exe")
    assert "move git.previous -> git" in log
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)


@needs_pwsh
def test_control_ignoring_the_exit_status_would_keep_a_broken_copy(tmp_path):
    def ignore_exit(managed, install):
        out = managed.replace("if ($code -ne 0) { return '' }", "")
        assert out != managed
        return out, install
    _write_git(tmp_path / "install/git", RECORD, exit_code=3)
    r = _run(tmp_path, mutate=ignore_exit)
    assert r.returncode == 0 and not [l for l in _log(tmp_path) if l.startswith("get ")]


@needs_pwsh
def test_control_unchecked_backup_clearing_would_nest_the_live_copy(tmp_path):
    def unchecked(managed, install):
        out = install.replace("if (-not (Clear-MinGitSibling $GitPrevious)) {", "if ($false) {")
        assert out != install
        return managed, out
    _write_git(tmp_path / "install/git.previous", "2.50.0.windows.1")
    _run(tmp_path, installed=OLD, rmfail="git.previous", mutate=unchecked)
    # Move-Item into an existing directory nests it: the rollback layout the guard protects is destroyed
    assert (tmp_path / "install/git.previous/git").exists()


@needs_pwsh
def test_a_fresh_install_promotion_failure_claims_no_backup_and_a_rerun_recovers(tmp_path):
    r = _run(tmp_path, movefail="git")                    # no managed copy existed: nothing set aside
    out = r.stderr + r.stdout
    assert r.returncode != 0 and "No managed Git existed before this run" in out, out
    assert "retained" not in out and "restored" not in out and "moved back" not in out
    assert not (tmp_path / "install/git.previous").exists() and not (tmp_path / "install/git").exists()
    assert not (tmp_path / "install/git.staged").exists()
    assert "move git -> git.previous" not in _log(tmp_path)
    again = _run(tmp_path)
    assert again.returncode == 0, again.stderr
    assert _version(tmp_path) == f"git version {RECORD}" and _no_residue(tmp_path)
