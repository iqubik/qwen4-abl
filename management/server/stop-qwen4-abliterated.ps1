[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\lifecycle.ps1")

$lifecycleLease = Open-QwenLifecycleLease
try {
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$port = [int]$config.Port

if (-not (Test-Path -LiteralPath $paths.PidFile) -and -not (Test-QwenPortListening -Port $port)) {
    Write-QwenConsoleLine "Qwen4 Abliterated server is not running (no PID file or listener)."
    exit 0
}

$otherBackendId = if ($config.BackendId -eq 'lmstudio') { 'upstream' } else { 'lmstudio' }
$otherPrefix = if ($otherBackendId -eq 'lmstudio') { 'LMStudio' } else { 'Upstream' }
$otherFields = @('BackendDirectory','CudaVendorDirectory','MinimumLlamaCppBuild','ExpectedCommit')
$otherConfigured = @($otherFields | Where-Object {
    $config.ContainsKey($otherPrefix + $_)
}).Count -gt 0
$otherPaths = @()
if ($otherConfigured) {
    $otherPaths = @(Get-QwenPaths -Config (Get-QwenConfig -BackendId $otherBackendId))
}

$target = Get-QwenLifecycleTarget -Paths $paths -Port $port -RecoverListener -AdditionalPaths @($otherPaths)
Stop-QwenLifecycleTarget -Target $target -Paths $paths
} finally { if ($lifecycleLease) { $lifecycleLease.Handle.Dispose() } }
