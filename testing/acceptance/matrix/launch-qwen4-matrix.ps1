[CmdletBinding()]
param(
    [switch]$SkipMtp,
    [switch]$SkipQualityGate,
    [switch]$SkipFlashOff,
    [switch]$ForceRepeat
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\..\core\common.ps1')
$runner = Join-Path $PSScriptRoot 'run-qwen4-matrix.ps1'
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) { throw "Matrix runner not found: $runner" }

$existing = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    [string]$_.CommandLine -match '(?i)run-qwen4-matrix\.ps1'
})
if ($existing.Count -gt 0) {
    $pids = ($existing | ForEach-Object { $_.ProcessId }) -join ', '
    throw "A Qwen4 128K matrix runner is already active (PID $pids). Check it with .\qwen4-menu.bat (Matrix status)."
}

$psExe = $null
try {
    $current = Get-Process -Id $PID -ErrorAction Stop
    if ($current.Path -and (Test-Path -LiteralPath $current.Path)) { $psExe = $current.Path }
} catch {}
if (-not $psExe) {
    $cmd = Get-Command pwsh.exe -ErrorAction SilentlyContinue
    if ($cmd) { $psExe = $cmd.Source }
}
if (-not $psExe) {
    $cmd = Get-Command powershell.exe -ErrorAction SilentlyContinue
    if ($cmd) { $psExe = $cmd.Source }
}
if (-not $psExe) { throw 'Could not locate pwsh.exe or powershell.exe.' }

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$logDir = $paths.BenchmarkDirectory
New-Item -ItemType Directory -Force -Path $paths.StateDirectory | Out-Null
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$stdout = Join-Path $logDir "matrix-launch-$stamp.stdout.log"
$stderr = Join-Path $logDir "matrix-launch-$stamp.stderr.log"
$childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $runner)
if ($SkipMtp) { $childArgs += '-SkipMtp' }
if ($SkipQualityGate) { $childArgs += '-SkipQualityGate' }
if ($SkipFlashOff) { $childArgs += '-SkipFlashOff' }
if ($ForceRepeat) { $childArgs += '-ForceRepeat' }
$argLine = ($childArgs | ForEach-Object { '"' + ([string]$_).Replace('"','\"') + '"' }) -join ' '
$proc = Start-Process -FilePath $psExe -ArgumentList $argLine -PassThru -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr
$pidPath = $paths.MatrixPidFile
Set-Content -LiteralPath $pidPath -Value $proc.Id -Encoding ascii

# Catch syntax/runtime failures that happen before the first matrix checkpoint.
$null = $proc.WaitForExit(2500)
if ($proc.HasExited) {
    Remove-Item -LiteralPath $pidPath -Force -ErrorAction SilentlyContinue
    Write-Host "Matrix runner exited during startup (exit code $($proc.ExitCode))." -ForegroundColor Red
    Write-Host "Stdout: $stdout"
    Write-Host "Stderr: $stderr"
    if (Test-Path -LiteralPath $stderr) {
        Get-Content -LiteralPath $stderr -Tail 40 | ForEach-Object { Write-Host $_ -ForegroundColor Red }
    }
    throw "Matrix runner failed during startup. Inspect $stderr and the newest matrix.log."
}

Write-Host 'Qwen4 fixed-128K optimization matrix launched in the background.' -ForegroundColor Green
Write-Host "PID:       $($proc.Id)"
Write-Host "Stdout:    $stdout"
Write-Host "Stderr:    $stderr"
Write-Host 'Progress:  .\qwen4-menu.bat (Matrix status)'
Write-Host 'All inference profiles remain at context 131072.'
