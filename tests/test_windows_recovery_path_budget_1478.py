"""Actual longest pinned Anthropic wheel member must fit recovery's private Windows TEMP root."""
import json
import ntpath
import re
import shutil
import subprocess
from pathlib import Path
import pytest

ROOT=Path(__file__).resolve().parents[1]
SRC=(ROOT/'installer/windows/install.ps1').read_text(encoding='ascii')
RECEIPT=json.loads((ROOT/'tests/fixtures/anthropic_2_12_0_wheel_path_1478.json').read_text())


def test_actual_pinned_wheel_member_fits_reported_windows_temp_without_reducing_randomness():
    pin=(ROOT/'installer/constraints-server-win-py313.txt').read_text()
    assert f"anthropic=={RECEIPT['version']}" in pin
    member=RECEIPT['longest_member'].replace('/','\\')
    assert len(RECEIPT['longest_member'])==RECEIPT['member_length']==123
    assert "$root = Join-Path $RuntimeTemp 'r'" in SRC
    assert f"$longestRecoveryWheelMember = '{member}'" in SRC
    base=r'C:\Users\Administrator\AppData\Local\Temp\corpusfm-installer-runtime.'+'a'*32
    old=ntpath.join(base,'lifecycle-recovery-runtime','python','Lib','site-packages',member)
    new=ntpath.join(base,'r','python','Lib','site-packages',member)
    assert len(old)==277 and len(new)==252 and len(new)<260
    assert '.<32hex>' not in base and base.endswith('a'*32)
    # Current pip writes members directly; do not claim this also bounds bytecode/other future wheels.
    assert RECEIPT['wheel_sha256']=='8631e3880ee18b0f87ce61d5d08e67804200463cf27c4182024715e232c99ba6'


@pytest.mark.skipif(not shutil.which('pwsh'),reason='PowerShell supplementary control unavailable')
def test_excessive_temp_path_refuses_before_any_recovery_runtime_mutation(tmp_path):
    start=SRC.index('function Initialize-PackagedRecoveryRuntime {')
    end=SRC.index('\n# HTTP status',start)
    fn=SRC[start:end]
    script="""$ErrorActionPreference='Stop'
$script:RecoveryRuntimeKind='installed'; $InstallerSeries='2'
$RuntimeTemp='/%s'; $RuntimeRoot='/package'
function Die($m){ throw ('DIE: '+$m) }
%s
try { Initialize-PackagedRecoveryRuntime; throw 'FAILED: did not refuse' }
catch { if ($_ -notlike '*shorter TEMP path*journal remains untouched*') { throw }; Write-Output 'PASS early path refusal' }
""" % ('x'*220,fn)
    path=tmp_path/'probe.ps1';path.write_text(script)
    r=subprocess.run([shutil.which('pwsh'),'-NoProfile','-File',str(path)],capture_output=True,text=True)
    assert r.returncode==0 and 'PASS early path refusal' in r.stdout,r.stdout+r.stderr
