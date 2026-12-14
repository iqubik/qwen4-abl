[CmdletBinding()]
param([int]$Tail = 300)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config

Write-QwenConsoleLine "`n=== SYSTEM MEMORY ==="
Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory |
    Select-Object AvailableMBytes, CommittedBytes, CommitLimit, PagesPerSec |
    Format-List

Write-QwenConsoleLine "`n=== SERVER PROCESS MEMORY ==="
$pidValue = 0
if (Test-Path -LiteralPath $paths.PidFile) {
    [void][int]::TryParse((Get-Content -LiteralPath $paths.PidFile -Raw).Trim(), [ref]$pidValue)
}
if ($pidValue -gt 0) {
    Get-Process -Id $pidValue -ErrorAction SilentlyContinue |
        Select-Object Id,
            @{N="WorkingSetGB";E={[math]::Round($_.WorkingSet64/1GB,2)}},
            @{N="PrivateMemoryGB";E={[math]::Round($_.PrivateMemorySize64/1GB,2)}} |
        Format-List
}

Write-QwenConsoleLine "`n=== GPU ==="
& nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free --format=csv

if (-not (Test-Path -LiteralPath $paths.LatestLogFile)) {
    Write-Warning "No latest-log.txt found."
    exit 0
}
$log = (Get-Content -LiteralPath $paths.LatestLogFile -Raw).Trim()
if (-not (Test-Path -LiteralPath $log)) {
    Write-Warning "Latest log not found: $log"
    exit 0
}
Write-QwenConsoleLine "`n=== RELEVANT MODEL / MEMORY LOG LINES ==="
Select-String -Path $log -Pattern `
    'lazy read enabled|CPU_Mapped|offload|CUDA0|Host |memory breakdown|buffer size|tensor_buft|failed to fit|load_tensors|n_ctx_slot|model loaded|error|warning' |
    Select-Object -Last $Tail |
    ForEach-Object { $_.Line }
