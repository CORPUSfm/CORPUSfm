"""1478 — every pip bootstrap route installs EXACTLY the maintained pip, on every platform.

What must be true:
  - one maintained version per installer (Linux, Windows), all equal, and equal to the pip the
    verified get-pip record embeds;
  - the three former `--upgrade pip` routes (Linux staged + recovery venv, Windows pip step) and both
    Windows get-pip bootstraps (installed and packaged recovery runtime) name `pip==<version>`; no
    floating `--upgrade pip` remains in any installer script;
  - the pin applies to fresh installs, upgrades and recovery: Linux rebuilds the staged venv on
    every run, and the Windows pip step runs on every run (also over a reused interpreter).
The step lines run under bash/pwsh with a fake pip that records its arguments; get-pip's own semantics
(`pip==X` beside the bare `pip` it appends) were proven offline and are recorded in evidence.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
LINUX = (ROOT / "installer/linux/install.sh").read_text()
PS1 = (ROOT / "installer/windows/install.ps1").read_text()
PIP = "26.3"
SH = {"linux": LINUX}


def _code(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def test_one_maintained_version_everywhere_equal_to_the_get_pip_record():
    for name, text in SH.items():
        assert re.findall(r'^PIP_VERSION="([^"]+)"$', text, re.M) == [PIP], name
    assert re.findall(r"^\$script:PipVersion = '([^']+)'$", PS1, re.M) == [PIP]
    assert "$script:PipPin = 'pip==' + $script:PipVersion" in PS1
    rec = PS1[PS1.index("$script:GetPipRecord = @{"):]
    assert f"pip {PIP})'" in rec[:rec.index("}")], "the get-pip record must embed the maintained pip"


def test_no_floating_pip_upgrade_remains_in_any_installer_script():
    scripts = [p for p in (ROOT / "installer").rglob("*") if p.suffix in (".sh", ".ps1")]
    hits = [f"{p.relative_to(ROOT)}: {l.strip()}" for p in scripts
            for l in _code(p.read_text()).splitlines() if re.search(r"--upgrade\s+pip\b", l)]
    assert hits == []


@pytest.mark.parametrize("name", sorted(SH))
def test_posix_routes_pin_exactly(name):
    code = _code(SH[name])
    staged = 'cfm_run "pip (exact)" "$VENV_STAGE/bin/pip" install "pip==$PIP_VERSION"'
    recovery = '"$venv/bin/pip" install "pip==$PIP_VERSION"'
    assert code.count(staged) == 1 and code.count(recovery) == 1
    assert len(re.findall(r"bin/pip\" install \"pip==", code)) == 2
    # upgrade/fresh: the staged venv is recreated every run before the exact pip step
    assert code.index('rm -rf "$VENV_STAGE"') < code.index('-m venv "$VENV_STAGE"') < code.index(staged)
    # recovery: the temporary venv is created and pinned before the locked dependency install
    at = code.index(recovery)
    assert code.rindex('"$python" -m venv "$venv"', 0, at) > code.rindex("\n", 0, at) - 400
    assert at < code.index('"$venv/bin/pip" install -r "$req" -c "$constraints"', at)


def test_windows_routes_pin_exactly():
    code = _code(PS1)
    assert code.count("$getpip --no-warn-script-location $script:PipPin") == 2   # installed + recovery
    assert re.search(r"\$getpip --no-warn-script-location\s*(>>|\n|$)", code) is None
    step = 'Cfm-Run "pip (exact)" $Py -m pip install $script:PipPin'
    assert code.count(step) == 1
    # every run: after the (conditional) runtime replacement, unconditionally, before the locked install
    assert code.index("\nEnsure-BundledPython\n") < code.index(step) < code.index('Cfm-Run "pip install (locked)"')
    line = next(l for l in code.splitlines() if step in l)
    assert not line.startswith((" ", "\t")), "the pip step must be top-level, not inside a conditional"


# -- behavioral: the real step lines with a fake pip that records its arguments ---------------------

def _fake_pip(path: pathlib.Path, log: pathlib.Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    path.chmod(0o755)


@pytest.mark.parametrize("name", sorted(SH))
def test_posix_staged_step_invokes_pip_with_the_exact_pin(tmp_path, name):
    text = SH[name]
    version_line = next(l for l in text.splitlines() if l.startswith("PIP_VERSION="))
    step = next(l for l in text.splitlines() if l.startswith('cfm_run "pip (exact)"'))
    log = tmp_path / "pip.log"
    _fake_pip(tmp_path / "venv/bin/pip", log)
    script = (f'set -euo pipefail\n{version_line}\nVENV_STAGE="{tmp_path}/venv"\n'
              'cfm_run() { shift; "$@"; }\ndie() { echo "DIE: $*" >&2; exit 9; }\n' + step + "\n")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert log.read_text().splitlines() == [f"install pip=={PIP}"]


pwsh = shutil.which("pwsh")


@pytest.mark.skipif(pwsh is None, reason="pwsh not available")
def test_windows_step_invokes_pip_with_the_exact_pin(tmp_path):
    log = tmp_path / "pip.log"
    _fake_pip(tmp_path / "python", log)
    lines = PS1.splitlines()
    defs = [l for l in lines if l.startswith(("$script:PipVersion = ", "$script:PipPin = "))]
    step = next(l for l in lines if l.startswith('Cfm-Run "pip (exact)"'))
    body = "\n".join([
        "$ErrorActionPreference = 'Stop'", *defs, f"$Py = '{tmp_path}/python'",
        "function Cfm-Run($label) { $exe, $rest = $args; & $exe @rest }",
        "function NeedExit($code, $what) { if ($code -ne 0) { throw \"DIE: $what\" } }", step, "'DONE'"])
    (tmp_path / "s.ps1").write_text(body)
    r = subprocess.run([pwsh, "-NoProfile", "-File", str(tmp_path / "s.ps1")], capture_output=True, text=True,
                       env=dict(os.environ))
    assert r.returncode == 0 and "DONE" in r.stdout, r.stderr
    assert log.read_text().splitlines() == [f"-m pip install pip=={PIP}"]


def test_control_the_floating_form_is_detected():
    floating = LINUX.replace('install "pip==$PIP_VERSION" >>', "install --upgrade pip >>", 1)
    assert floating != LINUX
    assert re.search(r"--upgrade\s+pip\b", _code(floating))
