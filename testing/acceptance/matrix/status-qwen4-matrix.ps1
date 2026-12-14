[CmdletBinding()]
param()
$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot '..\..\..\core\common.ps1')
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$pidPath = $paths.MatrixPidFile
$runnerPid = 0
if (Test-Path -LiteralPath $pidPath) {
    [void][int]::TryParse((Get-Content -LiteralPath $pidPath -Raw).Trim(), [ref]$runnerPid)
}
$proc = if ($runnerPid -gt 0) { Get-Process -Id $runnerPid -ErrorAction SilentlyContinue } else { $null }
Write-QwenConsoleLine '=== QWEN4 128K MATRIX RUNNER ==='
$marker = Join-Path $paths.StateDirectory 'matrix-launch.pending'
if (Test-Path -LiteralPath $marker) {
    Write-QwenConsoleLine "Launcher has not confirmed exit: $marker"
    Get-Content -LiteralPath $marker -ErrorAction SilentlyContinue
}
if ($proc) {
    [pscustomobject]@{ PID = $runnerPid; Running = $true; CPUSeconds = [math]::Round($proc.CPU, 1); Started = $proc.StartTime }
} else {
    [pscustomobject]@{ PID = $runnerPid; Running = $false; Note = 'Runner process is not active (or PID file is stale).' }
}

$root = $paths.BenchmarkDirectory
$latest = Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like '*-matrix-128k-qwen4-optimization' } |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($latest) {
    Write-QwenConsoleLine "`n=== LATEST RUN: $($latest.Name) ==="
    $log = Join-Path $latest.FullName 'matrix.log'
    if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 25 }
    $state = Join-Path $latest.FullName 'matrix-state.json'
    if (Test-Path -LiteralPath $state) {
        $data = Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
        Write-QwenConsoleLine "`nCompleted cases: $($data.CompletedCases); FatalStop: $($data.FatalStop)"
    }
}
