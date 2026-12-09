[CmdletBinding()]
param()

$ErrorActionPreference = "Continue"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$apiKey = Get-QwenApiKey -Config $config -Paths $paths

$serverPid = 0
if (Test-Path -LiteralPath $paths.PidFile) {
    [void][int]::TryParse((Get-Content -LiteralPath $paths.PidFile -Raw).Trim(), [ref]$serverPid)
}
$processInfo = Get-QwenProcessById -ProcessId $serverPid
$managed = Test-QwenManagedProcess -ProcessInfo $processInfo -ServerPath $paths.Server -Shard1Path $paths.Shard1

$health = $null; $models = $null; $slots = $null
$endpoint = "http://$($config.Host):$($config.Port)/v1"
try { $health = Invoke-QwenApi -Uri "http://$($config.Host):$($config.Port)/health" -ApiKey $apiKey -TimeoutSec 4 } catch {}
try { $models = (Invoke-QwenApi -Uri "$endpoint/models" -ApiKey $apiKey -TimeoutSec 4).data } catch {}
try { $slots = Invoke-QwenApi -Uri "http://$($config.Host):$($config.Port)/slots" -ApiKey $apiKey -TimeoutSec 4 } catch {}

$freeRam = $null; $totalRam = $null; $commit = $null; $commitLimit = $null; $pagesPerSec = $null
try {
    $os = Get-CimInstance Win32_OperatingSystem
    $freeRam = [math]::Round($os.FreePhysicalMemory / 1MB, 2)
    $totalRam = [math]::Round($os.TotalVisibleMemorySize / 1MB, 2)
    $mem = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
    $commit = [math]::Round($mem.CommittedBytes / 1GB, 2)
    $commitLimit = [math]::Round($mem.CommitLimit / 1GB, 2)
    $pagesPerSec = $mem.PagesPerSec
} catch {}

$pagefile = $null
try {
    $pf = Get-CimInstance Win32_PageFileUsage | Select-Object -First 1
    if ($pf) {
        $pagefile = [pscustomobject]@{
            CurrentMB = $pf.CurrentUsage
            AllocatedMB = $pf.AllocatedBaseSize
            PeakMB = $pf.PeakUsage
        }
    }
} catch {}

$gpuUsed = $null; $gpuFree = $null
try {
    $gpu = & nvidia-smi --query-gpu=memory.used,memory.free --format=csv,noheader,nounits 2>$null
    if ($LASTEXITCODE -eq 0 -and $gpu) {
        $parts = ([string]($gpu | Select-Object -First 1)).Split(",")
        if ($parts.Count -ge 2) { $gpuUsed = $parts[0].Trim(); $gpuFree = $parts[1].Trim() }
    }
} catch {}

$procWs = $null; $procPrivate = $null
if ($managed) {
    try {
        $p = Get-Process -Id $serverPid
        $procWs = [math]::Round($p.WorkingSet64 / 1GB, 2)
        $procPrivate = [math]::Round($p.PrivateMemorySize64 / 1GB, 2)
    } catch {}
}
$context = $null; $promptTokens = $null
if ($slots -and $slots.Count -gt 0) {
    $first = $slots | Select-Object -First 1
    if ($first.PSObject.Properties.Name -contains "n_ctx") { $context = $first.n_ctx }
    if ($first.PSObject.Properties.Name -contains "n_prompt_tokens") { $promptTokens = $first.n_prompt_tokens }
}

[pscustomobject]@{
    ManagedProcess = [bool]$managed
    PID = if ($managed) { $serverPid } else { $null }
    Health = if ($health) { $health.status } else { "unreachable" }
    Endpoint = $endpoint
    Model = if ($models) { ($models.id -join ", ") } else { $null }
    ConfiguredCtx = [int]$config.ContextSize
    SlotContext = $context
    PromptTokens = $promptTokens
    TotalRAM_GB = $totalRam
    FreeRAM_GB = $freeRam
    ServerWorkingSet_GB = $procWs
    ServerPrivate_GB = $procPrivate
    Commit_GB = $commit
    CommitLimit_GB = $commitLimit
    PagesPerSec = $pagesPerSec
    Pagefile = $pagefile
    GPU_Used_MiB = $gpuUsed
    GPU_Free_MiB = $gpuFree
    Shard1Exists = Test-Path -LiteralPath $paths.Shard1
    Shard2Exists = Test-Path -LiteralPath $paths.Shard2
    LatestLog = if (Test-Path -LiteralPath $paths.LatestLogFile) { (Get-Content -LiteralPath $paths.LatestLogFile -Raw).Trim() } else { $null }
} | Format-List
