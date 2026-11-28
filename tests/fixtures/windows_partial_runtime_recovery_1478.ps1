# Read-only function-level control. No installed lifecycle command, FMS, service or journal is invoked.
param([Parameter(Mandatory=$true)][string]$InstallerPath,
      [Parameter(Mandatory=$true)][string]$ProbePython)
$ErrorActionPreference = 'Stop'
$src = [IO.File]::ReadAllText($InstallerPath)
$tokens = $null; $parseErrors = $null
$ast = [Management.Automation.Language.Parser]::ParseInput($src, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'Installer did not parse' }
foreach ($name in @('Get-CfmLifecyclePython','Test-CfmInstalledLifecycleDependency','Get-LcState','La-Lifecycle','Lc-Field','Initialize-PackagedRecoveryRuntime')) {
  $fn = $ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]}, $true) |
    Where-Object { $_.Name -eq $name }
  if (@($fn).Count -ne 1) { throw "Function not unique: $name" }
  . ([scriptblock]::Create($fn.Extent.Text))
}
$libPath = Join-Path (Split-Path -Parent $InstallerPath) '_cfm_lib.ps1'
$libAst = [Management.Automation.Language.Parser]::ParseInput([IO.File]::ReadAllText($libPath), [ref]$tokens, [ref]$parseErrors)
foreach ($name in @('Cfm-Run','Cfm-Logline','Cfm-IsVerbose','Cfm-Ts')) {
  $fn = $libAst.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst]}, $true) | Where-Object { $_.Name -eq $name }
  if (@($fn).Count -ne 1) { throw "Library function not unique: $name" }
  . ([scriptblock]::Create($fn.Extent.Text))
}
$root = Join-Path ([IO.Path]::GetTempPath()) ('cfm-recovery-control-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($root)
# Windows PBS ._pth can force site imports despite -S. Force a real yaml ImportError in a child-only
# import hook instead; neither installed files nor its Python path policy are modified.
$missingWrapper = Join-Path $root 'missing_yaml.py'
[IO.File]::WriteAllText($missingWrapper, @'
import runpy, sys
class MissingYaml:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "yaml":
            raise ModuleNotFoundError("isolated control: yaml unavailable", name="yaml")
sys.modules.pop("yaml", None)
sys.meta_path.insert(0, MissingYaml())
runpy.run_path(sys.argv[1], run_name="__main__")
'@, [Text.Encoding]::ASCII)
function Die($m) { throw ('DIE: ' + $m) }
function Warn($m) { }
function Info($m) { }
function Ok($m) { }
function Test-CfmInstallationAuthority { return $script:Authority }
function Test-Path {
  param([string]$Path, [string]$LiteralPath, [string]$PathType)
  $p = if ($LiteralPath) { $LiteralPath } else { $Path }
  if ($p -like '*lifecycle-journal.json') { return $false }
  if ($p -match '[\\/]r[\\/]python$') { return $false }
  if ($p -like '*corpusfm-recovery-source.zip') { return $script:CompletePackage }
  return $true
}
function New-CfmProbeFile($text) {
  $p = Join-Path $root ([guid]::NewGuid().ToString('N') + '.py')
  [IO.File]::WriteAllText($p, $text, [Text.Encoding]::ASCII)
  return $p
}
# All provisioning actions are stubs; actual initializer/runner above still select argv, capture streams
# and check native exit status. No archive, installed path, dependency install or network is touched.
function Get-VerifiedInput($record,$inputsDir) { return $record.File }
function Expand-Archive { }
function New-Item { }
function Move-Item { }
function Assert-StagePathNotRedirected { }
function Expand-PinnedPythonRuntime { return 'fake-python-stage' }
function Join-Path([string]$Path,[string]$ChildPath) {
  if ($ChildPath -eq 'python.exe') { return 'PackagedPy' }
  return (Microsoft.PowerShell.Management\Join-Path -Path $Path -ChildPath $ChildPath)
}

function Invoke-FixturePython([string]$Kind, $Argv, $InputText) {
  if (@($Argv)[0] -eq 'getpip-fixture') {
    $script:PackageCalls++
    Write-Output 'Collecting pip==26.3 (bootstrap stdout)'
    $global:LASTEXITCODE = $script:BootstrapExit
    return
  }
  if (@($Argv) -contains 'pip') {
    Write-Output 'Locked recovery dependencies installed (fixture)'
    $global:LASTEXITCODE=0; return
  }
  if (@($Argv) -contains 'status') {
    $script:StatusKinds += $Kind
    if ($script:Malformed) { Write-Output 'not JSON' } else { Write-Output '{"journal":"none","locator":"present","manifest":"valid","install_dir":"C:\\ProgramFiles\\CORPUSfm"}' }
    $global:LASTEXITCODE = 0; return
  }
  if (@($Argv) -contains '-m') {
    $script:WrapperKinds += $Kind
    Write-Output '{"result":"no_change"}'; $global:LASTEXITCODE = 0; return
  }
  $file = @($Argv)[0]; $probe = [IO.File]::ReadAllText($file)
  if ($probe -like '*CFM-LIFECYCLE-DEPENDENCY-UNIMPORTABLE yaml*') {
    if ($script:Unknown) { Write-Output 'unrecognized probe result'; $global:LASTEXITCODE = 3; return }
    if ($Kind -eq 'installed' -and $script:Missing) {
      & $ProbePython -B $missingWrapper $file 2>$null  # real ImportError, independent of ._pth/site policy
    } else { & $ProbePython -B $file 2>$null }
    return
  }
  $InputText | & $ProbePython -B $file 2>$null  # execute the actual stdlib JSON validation probe
}
function InstalledPy { $i = ($input | Out-String); Invoke-FixturePython 'installed' @($args) $i }
function PackagedPy { $i = ($input | Out-String); Invoke-FixturePython 'package' @($args) $i }
function Reset-Control {
  $script:Authority=$true; $script:CompletePackage=$true; $script:Missing=$false
  $script:Unknown=$false; $script:Malformed=$false; $script:PackageCalls=0; $script:BootstrapExit=0
  $script:CfmLog=Join-Path $root "fixture.log"; $script:CfmVerbose=$false
  [IO.File]::WriteAllText($script:CfmLog, "")
  $script:StatusKinds=@(); $script:WrapperKinds=@(); $script:LcStateRaw=$null
  $script:RecoveryRuntimeKind='installed'; $script:RecoverySource='installed-source'; $script:Py='InstalledPy'
  $script:CfmDependencyRecovery=$false; $script:CfmInstalledPy=$null; $script:CfmInstalledRecoverySource=$null
  $script:CfmRecoveryPy=$null
  $script:CfmDependencyMissingSentinel='CFM-LIFECYCLE-DEPENDENCY-UNIMPORTABLE yaml'
  $script:CfmDependencyPresentSentinel='CFM-LIFECYCLE-DEPENDENCY-PRESENT yaml'
}
function Assert($Value,[string]$Message) { if (-not $Value) { throw "ASSERT: $Message" } }
$InstallerSeries='2'; $RuntimeTemp=$root; $RuntimeRoot=$root; $FixedState=$root; $InstallDir='C:\ProgramFiles\CORPUSfm'
$script:PythonRuntimeRecord=@{File='python-fixture'}; $script:GetPipRecord=@{File='getpip-fixture'}; $script:PipPin='pip==26.3'
$results = @()
try {
  Reset-Control; $script:Missing=$true
  $r=Get-LcState
  Assert (@($r).Count -eq 1) 'Get-LcState must emit exactly one status object, not bootstrap stdout'
  $lcStateEarly=$r
  $classStart=$src.IndexOf('$PublishedHere = $false')
  $classEnd=$src.IndexOf('$IsUpgrade =', $classStart)
  . ([scriptblock]::Create($src.Substring($classStart,$classEnd-$classStart)))
  Assert $PublishedHere 'published-shaped valid record must still classify as this installation'
  Assert ([IO.File]::ReadAllText($script:CfmLog) -like '*Collecting pip==26.3*') 'bootstrap stdout retained in transcript'
  Assert ($script:PackageCalls -eq 1 -and $script:StatusKinds[0] -eq 'package') 'missing import uses package'
  Assert ($script:Py -eq 'InstalledPy' -and (Get-CfmLifecyclePython) -eq 'PackagedPy') 'runtime target stays installed, lifecycle stays package'
  [void](La-Lifecycle @('attempt','inspect'))
  Assert ($script:WrapperKinds[-1] -eq 'package') 'lifecycle wrapper keeps package during runtime repair'
  [void](Get-LcState); Assert ($script:StatusKinds.Count -eq 1) 'memoized observation'
  $script:Missing=$false
  $start=$src.IndexOf('# The installed graph is now bound and proven')
  $end=$src.IndexOf('# -- Installed uninstaller', $start)
  Assert ($start -ge 0 -and $end -gt $start) 'installed handoff block found'
  . ([scriptblock]::Create($src.Substring($start,$end-$start)))
  Assert ((Get-CfmLifecyclePython) -eq 'InstalledPy' -and $script:RecoverySource -eq 'installed-source') 'handoff only after actual healthy import'
  $results += 'missing-import/package/target-separation/handoff/memoization'
  Reset-Control; [void](Get-LcState)
  Assert ($script:PackageCalls -eq 0 -and $script:StatusKinds[0] -eq 'installed') 'healthy remains installed'
  $results += 'healthy'
  Reset-Control; $script:Missing=$true; $script:BootstrapExit=42; $failed=$false
  try { [void](Get-LcState) } catch { $failed=("$_" -like '*Recovery pip bootstrap failed*') }
  Assert ($failed -and $script:StatusKinds.Count -eq 0) 'bootstrap nonzero preserved and refuses before status'
  $results += 'bootstrap-exit-refusal'
  Reset-Control; $script:Authority=$false; $script:Missing=$true; [void](Get-LcState)
  Assert ($script:PackageCalls -eq 0) 'no authority does not select package'
  $results += 'no-authority'
  Reset-Control; $script:Missing=$true; $script:CompletePackage=$false; $failed=$false
  try { [void](Get-LcState) } catch { $failed=$true }
  Assert ($failed -and $script:PackageCalls -eq 0) 'unavailable verified package refuses'
  $results += 'missing-package-refusal'
  foreach ($unknown in @($false,$true)) {
    Reset-Control; $script:Unknown=$unknown; $script:Malformed=$true; $failed=$false
    try { [void](Get-LcState) } catch { $failed=$true }
    Assert ($failed -and $script:PackageCalls -eq 0) 'malformed status is not dependency fallback'
  }
  $results += 'malformed-and-unknown-refusal'
  Write-Output ('RESULT ' + (@{passed=$results; count=$results.Count} | ConvertTo-Json -Compress))
} finally { [IO.Directory]::Delete($root,$true) }
