[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\lifecycle.ps1")

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$port = [int]$config.Port

if (-not (Test-Path -LiteralPath $paths.PidFile) -and -not (Test-QwenPortListening -Port $port)) {
    Write-Host "Qwen4 Abliterated server is not running (no PID file or listener)."
    exit 0
}

$target = Get-QwenLifecycleTarget -Paths $paths -Port $port -RecoverListener
Stop-QwenLifecycleTarget -Target $target -Paths $paths
