"""Source-extracted recovery routing. Local pwsh is supplementary; native PS5 fixture is also maintained."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / 'installer/windows/install.ps1'
FIXTURE = ROOT / 'tests/fixtures/windows_partial_runtime_recovery_1478.ps1'
PWSH = shutil.which('pwsh')


def run_fixture(path):
    return subprocess.run([PWSH,'-NoProfile','-File',str(FIXTURE),'-InstallerPath',str(path),
                           '-ProbePython',sys.executable],capture_output=True,text=True,timeout=60)


@pytest.mark.skipif(not PWSH, reason='local pwsh supplementary execution unavailable')
def test_actual_import_failure_routes_without_losing_installed_target_or_json_refusals():
    r=run_fixture(INSTALL)
    assert r.returncode==0,r.stdout+r.stderr
    result=json.loads(next(l[7:] for l in r.stdout.splitlines() if l.startswith('RESULT ')))
    assert result['count']==6


@pytest.mark.skipif(not PWSH, reason='local pwsh supplementary execution unavailable')
@pytest.mark.parametrize('mutation',['no-fallback','lose-target','wrong-wrapper','bootstrap-stdout'])
def test_discriminating_controls_fail_when_recovery_or_target_separation_is_removed(tmp_path,mutation):
    text=INSTALL.read_text()
    if mutation=='no-fallback':
        old="(Test-CfmInstalledLifecycleDependency $script:Py) -eq 'missing'"
        assert old in text
        text=text.replace(old,"$false")
    elif mutation=='lose-target':
        old='    $script:Py = $script:CfmInstalledPy\n'
        assert old in text
        text=text.replace(old,'',1)
    elif mutation=='bootstrap-stdout':
        old='Cfm-Run "recovery pip bootstrap" $py $getpip --no-warn-script-location $script:PipPin | Out-Null'
        assert old in text
        text=text.replace(old,'& $py $getpip --no-warn-script-location $script:PipPin')
    else:
        start=text.index('function La-Lifecycle(')
        end=text.index('\nfunction ',start+1)
        old=text[start:end]
        assert 'Get-CfmLifecyclePython' in old
        text=text[:start]+old.replace('(Get-CfmLifecyclePython)','$script:Py')+text[end:]
    candidate=tmp_path/'broken.ps1';candidate.write_text(text)
    shutil.copyfile(INSTALL.parent/'_cfm_lib.ps1',tmp_path/'_cfm_lib.ps1')
    r=run_fixture(candidate)
    assert r.returncode!=0 and 'ASSERT:' in r.stdout+r.stderr,r.stdout+r.stderr
