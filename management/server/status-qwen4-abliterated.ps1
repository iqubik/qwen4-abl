[CmdletBinding()]
param()

$ErrorActionPreference = "Continue"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\server_profile.ps1")
. (Join-Path $PSScriptRoot "..\..\core\lifecycle.ps1")
. (Join-Path $PSScriptRoot "..\..\core\backend_preflight.ps1")
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config

$serverPid = 0
if (Test-Path -LiteralPath $paths.PidFile) {
    [void][int]::TryParse(([string](Get-Content -LiteralPath $paths.PidFile -Raw)).Trim(), [ref]$serverPid)
}
$processInfo = Get-QwenProcessById -ProcessId $serverPid
$runningConfig = $null; $runningPaths = $null; $runningBackend = $null
foreach ($backendId in @('lmstudio','upstream')) {
    $candidateConfig = Get-QwenConfig -BackendId $backendId
    $candidatePaths = Get-QwenPaths -Config $candidateConfig
    if (Test-QwenManagedProcess -ProcessInfo $processInfo -ServerPath $candidatePaths.Server -Shard1Path $candidatePaths.Shard1 -ExpectedKeyFile $candidatePaths.KeyFile) {
        $runningConfig = $candidateConfig; $runningPaths = $candidatePaths; $runningBackend = $backendId; break
    }
}
$managed = $null -ne $runningConfig

$profile = Get-QwenLaunchProfile -CommandLine $(if ($managed) { [string]$processInfo.CommandLine } else { '' })
$runtimeVersion = ''
if ($managed) {
    $savedPath = $env:PATH
    try {
        $env:PATH = Get-QwenBackendProcessPath -Config $runningConfig -Paths $runningPaths
        $nativeVersion = Invoke-QwenNativeProcess -Executable $runningPaths.Server -Arguments @('--version')
        if ($nativeVersion.ExitCode -eq 0) { $runtimeVersion = ($nativeVersion.StdOut + $nativeVersion.StdErr).Trim() }
    } catch {} finally { $env:PATH = $savedPath }
}
$health = $null; $models = $null; $slots = $null
$apiHost = [string]$config.Host
$apiPort = [int]$config.Port
$endpointSource = 'config (not verified against process)'
$launchPort = 0
if ($managed -and [int]::TryParse($profile.Port, [ref]$launchPort) -and $launchPort -ge 1 -and $launchPort -le 65535) {
    $apiPort = $launchPort
    if ($profile.HostAddress -in @('127.0.0.1','localhost','0.0.0.0')) {
        $apiHost = if ($profile.HostAddress -eq '0.0.0.0') { '127.0.0.1' } else { $profile.HostAddress }
        $endpointSource = 'process launch arguments'
    } else { $endpointSource = 'launch port / configured host (host not verified)' }
}
$baseUri = "http://${apiHost}:$apiPort"
$endpoint = "$baseUri/v1"
if ($managed -and $endpointSource -eq 'process launch arguments') {
    try {
        Assert-QwenListenerOwner -Port $apiPort -ExpectedId $serverPid
        $endpointSource += ' / owner verified'
        $apiKey = Get-QwenApiKey -Config $runningConfig -Paths $runningPaths
        $health = Invoke-QwenApi -Uri "$baseUri/health" -ApiKey $apiKey -TimeoutSec 4
        Assert-QwenListenerOwner -Port $apiPort -ExpectedId $serverPid
        $models = (Invoke-QwenApi -Uri "$endpoint/models" -ApiKey $apiKey -TimeoutSec 4).data
        Assert-QwenListenerOwner -Port $apiPort -ExpectedId $serverPid
        $slots = Invoke-QwenApi -Uri "$baseUri/slots" -ApiKey $apiKey -TimeoutSec 4
    } catch { $endpointSource += ' / API unavailable or owner not verified' }
}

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
$first = $slots
while ($first -is [array]) {
    if ($first.Count -eq 0) { $first = $null; break }
    $first = $first[0]
}
if ($null -ne $first) {
    $ctxProperty = $first.PSObject.Properties['n_ctx']
    $tokensProperty = $first.PSObject.Properties['n_prompt_tokens']
    if ($ctxProperty) { $context = $ctxProperty.Value }
    if ($tokensProperty) { $promptTokens = $tokensProperty.Value }
}

[pscustomobject]@{
    SelectedBackend = "$($config.BackendName) [$($config.BackendId)]"
    RunningBackend = if ($managed) { "$($runningConfig.BackendName) [$runningBackend]" } else { 'not managed by this project' }
    BackendSelectionMismatch = [bool]($managed -and $runningBackend -ne $config.BackendId)
    BackendBuildCommit = $runtimeVersion
    BackendExecutable = if ($managed) { $runningPaths.Server } else { $null }
    ManagedProcess = [bool]$managed
    PID = if ($managed) { $serverPid } else { $null }
    Health = if ($health) { $health.status } else { "unreachable" }
    Endpoint = $endpoint
    EndpointSource = $endpointSource
    Model = if ($models) { ($models.id -join ", ") } else { $null }
    ConfiguredCtx = [int]$config.ContextSize
    ConfiguredBatch = [int]$config.BatchSize
    ConfiguredUBatch = [int]$config.UBatchSize
    LaunchSource = if ($profile.CommandLineAvailable) { 'Win32_Process.CommandLine (not set = flag absent)' } else { 'unavailable; not inferred from config' }
    LaunchAlias = $profile.Alias
    LaunchCtx = $profile.Context
    LaunchBatch = $profile.Batch
    LaunchUBatch = $profile.UBatch
    LaunchCacheK = $profile.CacheK
    LaunchCacheV = $profile.CacheV
    LaunchThreads = $profile.Threads
    LaunchThreadsBatch = $profile.ThreadsBatch
    LaunchFit = $profile.Fit
    LaunchFitTarget_MiB = $profile.FitTarget
    LaunchFlashAttention = $profile.Flash
    LaunchParallel = $profile.Parallel
    LaunchGpuLayers = $profile.GpuLayers
    LaunchSpecType = $profile.SpecType
    LaunchMtpDraftMax = $profile.MtpDraftMax
    LaunchMoeCache_MiB = $profile.MoeCache
    LaunchCpuMoe = $profile.CpuMoe
    LaunchLoadMode = $profile.LoadMode
    LaunchLazyMode = $profile.LazyMode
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
