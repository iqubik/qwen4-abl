[CmdletBinding()]
param(
    [ValidateRange(4096, 1048576)][int]$ContextSize = 0,
    [ValidateRange(1, 65535)][int]$Port = 0,
    [switch]$EnableMtp,
    [switch]$Restart,
    # The menu binds a confirmed action to the original process instance.
    [string]$MenuStartTicket = '',
    [switch]$RequireIdleForRestart,
    [switch]$EmitLaunchIdentity,
    [switch]$SkipBackendCheck,
    # Per-run overrides for controlled experiments. Zero/empty uses the configured/default behavior; FitTarget defaults to 1024 MiB and ThreadsBatch=0 leaves the backend default.
    [string]$CacheTypeK = "",
    [string]$CacheTypeV = "",
    [ValidateRange(0, 2048)][int]$BatchSize = 0,
    [ValidateRange(0, 2048)][int]$UBatchSize = 0,
    [ValidateRange(0, 128)][int]$Threads = 0,
    [ValidateRange(0, 128)][int]$ThreadsBatch = 0,
    [ValidateRange(0, 8192)][int]$FitTarget = 0,
    [ValidateSet("on", "off")][string]$FlashAttention = "on",
    [ValidateRange(0, 16)][int]$MtpDraftNMax = 0,
    [switch]$StopOnStartupFailure
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\lifecycle.ps1")
. (Join-Path $PSScriptRoot "..\..\core\backend_preflight.ps1")

function Test-QwenStartupHealth {
    param($Response)
    return ($null -ne $Response -and $Response -isnot [array] -and
        $Response.status -is [string] -and $Response.status -ceq 'ok')
}

function Assert-QwenStartupOwner {
    param($Process, [int]$Port)
    # Успешный ответ на smoke мог прийти уже перед завершением процесса.
    Assert-QwenListenerOwner -Port $Port -ExpectedId $Process.Id
    $Process.Refresh()
    if ($Process.HasExited) { throw "llama-server exited during startup (exit $($Process.ExitCode))." }
}

function Confirm-QwenStartupSmoke {
    param($Response, [string]$ExpectedModel, [double]$ElapsedSeconds)
    # Сравнение PowerShell с массивом работает как фильтр. Сначала проверяем типы.
    if ($null -eq $Response -or $Response -is [array] -or $Response.model -isnot [string] -or $Response.model -cne $ExpectedModel -or
        $Response.choices -isnot [array] -or $Response.choices.Count -ne 1) {
        throw 'Startup inference returned an unexpected model or number of choices.'
    }
    $choice = $Response.choices[0]
    if ($null -eq $choice -or $choice -is [array] -or $null -eq $choice.message -or $choice.message -is [array]) { throw 'Startup inference did not return a message.' }
    $toolCalls = $choice.message.PSObject.Properties['tool_calls']
    if ($choice.finish_reason -isnot [string] -or $choice.finish_reason -cne 'stop' -or
        $choice.message.role -isnot [string] -or $choice.message.role -cne 'assistant' -or
        $choice.message.content -isnot [string] -or $choice.message.content -cne 'QWEN4-STARTUP-OK' -or
        ($toolCalls -and $null -ne $toolCalls.Value -and
            ($toolCalls.Value -isnot [array] -or $toolCalls.Value.Count -ne 0))) {
        throw 'Startup inference did not return the expected completed text response.'
    }
    $timing = '{0:F2} s' -f $ElapsedSeconds
    if ($ElapsedSeconds -gt 6) {
        Write-Warning "Startup inference verified but slow ($timing; warning threshold 6 s)."
    }
    return $timing
}

$parentLeaseToken = [string]$env:QWEN_LIFECYCLE_PARENT_LEASE
Remove-Item Env:QWEN_LIFECYCLE_PARENT_LEASE -ErrorAction SilentlyContinue
$lifecycleLease = Open-QwenLifecycleLease -ParentToken $parentLeaseToken
try {
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$loraArguments = @(Get-QwenLoraArguments -Config $config)
if ($ContextSize -eq 0) { $ContextSize = [int]$config.ContextSize }
if ($Port -eq 0) { $Port = [int]$config.Port }
$hostAddress = [string]$config.Host
Assert-QwenLocalLaunchEndpoint -Address $hostAddress -Port $Port
# Невалидная конфигурация не должна останавливать уже работающий сервер.
Assert-QwenLaunchTokens -Config $config
$startupTimeout = $config['StartupTimeoutSeconds']
if ($config['VerboseLogging'] -isnot [bool] -or $startupTimeout -isnot [int] -or
    $startupTimeout -lt 1 -or $startupTimeout -gt 3600 -or $ContextSize -lt 4096 -or $ContextSize -gt 1048576) {
    throw 'Invalid verbosity, startup timeout, or context in server configuration.'
}


# Keep config/qwen4.psd1 unchanged: experimental KV types apply only to this server launch.
$allowedCacheTypes = @("q8_0", "q5_0", "q4_0")
foreach ($entry in @(
    @{ Name = "CacheTypeK"; Value = $CacheTypeK },
    @{ Name = "CacheTypeV"; Value = $CacheTypeV }
)) {
    if (-not [string]::IsNullOrWhiteSpace([string]$entry.Value) -and $entry.Value -notin $allowedCacheTypes) {
        throw "Unsupported $($entry.Name) override '$($entry.Value)'. Allowed experiment values: $($allowedCacheTypes -join ', ')."
    }
}
$effectiveCacheTypeK = if ([string]::IsNullOrWhiteSpace($CacheTypeK)) { [string]$config.CacheTypeK } else { $CacheTypeK }
$effectiveCacheTypeV = if ([string]::IsNullOrWhiteSpace($CacheTypeV)) { [string]$config.CacheTypeV } else { $CacheTypeV }
$effectiveBatchSize = if ($BatchSize -gt 0) { $BatchSize } else { [int]$config.BatchSize }
$effectiveUBatchSize = if ($UBatchSize -gt 0) { $UBatchSize } else { [int]$config.UBatchSize }
$effectiveThreads = if ($Threads -gt 0) { $Threads } else { [int]$config.Threads }
$effectiveThreadsBatch = $ThreadsBatch
$effectiveFitTarget = Get-QwenEffectiveFitTarget -FitTarget $FitTarget
$effectiveMtpDraftNMax = if (-not $EnableMtp) { 0 } elseif ($MtpDraftNMax -gt 0) { $MtpDraftNMax } else { [int]$config.MtpDraftNMax }
if ($effectiveBatchSize -lt 1 -or $effectiveUBatchSize -lt 1 -or $effectiveThreads -lt 1) {
    throw "Effective batch, ubatch and thread values must all be positive."
}
if ($effectiveUBatchSize -gt $effectiveBatchSize) {
    throw "UBatchSize ($effectiveUBatchSize) cannot exceed BatchSize ($effectiveBatchSize)."
}
if ($EnableMtp -and $effectiveMtpDraftNMax -lt 1) {
    throw "MtpDraftNMax must be positive when MTP is enabled."
}

foreach ($required in @($paths.Server, $paths.Shard1, $paths.Shard2)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        throw "Required file not found: $required"
    }
}
$visionPath = Get-QwenVisionPath -Config $config

$backendPreflight = $null
if (-not $SkipBackendCheck) {
    $backendPreflight = & (Join-Path $paths.ProjectRoot "testing\smoke\test-backend.ps1") `
        -BackendId $config.BackendId -EnableMtp:$EnableMtp -Quiet
}

# Verify ownership before writing launch state or touching the running server.
# A menu ticket never permits recovery or adoption of a different listener.
$target = Get-QwenLifecycleTarget -Paths $paths -Port $Port -RecoverListener:($Restart -and -not $MenuStartTicket)
if ($MenuStartTicket) {
    try {
        Assert-QwenMenuStartTicket -Target $target -RequestedPort $Port -Ticket $MenuStartTicket -Restart ([bool]$Restart)
    } catch {
        if ($target.Process) { $target.Process.Dispose() }
        throw
    }
}
$hasPidFile = Test-Path -LiteralPath $paths.PidFile
$modelJournal = Join-Path $paths.ModelDirectory '.hf-qwen4-download\publication.json'
if (Test-Path -LiteralPath $modelJournal) {
    if ($target.Process) { $target.Process.Dispose() }
    throw 'Model publication is incomplete. Use offline recovery in the Hugging Face model manager before launch/restart.'
}
if ($target.Process -and -not $target.Process.HasExited -and -not $Restart) {
    Write-Host "Qwen4 Abliterated server is already running (PID $($target.ProcessId))." -ForegroundColor Yellow
    Write-Host "Use -Restart to reload it, or stop it from .\qwen4-menu.bat."
    $target.Process.Dispose()
    exit 0
}
# Неподдерживаемые параметры и занятый чужой порт проверяем до остановки.
if ((Test-QwenPortListening -Port $Port) -and
        (-not $target.Process -or $target.Process.HasExited -or (Get-QwenListenerOwner -Port $Port) -ne $target.ProcessId)) {
    if ($target.Process) { $target.Process.Dispose() }
    throw "Port $Port has an unverified listener. No process was stopped."
}
# Detect whether this exact backend supports --api-key-file. Prefer it so the secret
# does not appear in the process command line. Older builds fall back to LLAMA_API_KEY.
$helpText = if ($null -ne $backendPreflight) {
    [string]$backendPreflight.HelpText
} else {
    $helpResult = Invoke-QwenNativeProcess -Executable $paths.Server -Arguments @('--help')
    if ($helpResult.ExitCode -ne 0) { throw "llama-server --help exited with code $($helpResult.ExitCode)." }
    $helpResult.StdOut + "`n" + $helpResult.StdErr
}
$apiKeyFileSupported = Test-QwenBackendOption -HelpText $helpText -Option "--api-key-file"
if ($config.UseApiKey -and -not $apiKeyFileSupported -and
    -not (Test-QwenBackendOption -HelpText $helpText -Option 'LLAMA_API_KEY')) {
    if ($target.Process) { $target.Process.Dispose() }
    throw 'Backend has no advertised API-key support. No process was stopped.'
}
foreach ($requiredOption in @("--fit-target", "--flash-attn")) {
    if (-not (Test-QwenBackendOption -HelpText $helpText -Option $requiredOption)) {
        throw "Installed llama.cpp backend does not advertise required option $requiredOption."
    }
}
if ($effectiveThreadsBatch -gt 0 -and -not (Test-QwenBackendOption -HelpText $helpText -Option "--threads-batch")) {
    throw "Installed llama.cpp backend does not advertise --threads-batch."
}

if ($RequireIdleForRestart -and $Restart -and $target.Process -and -not $target.Process.HasExited) {
    try {
        $currentKey = Get-QwenApiKey -Config $config -Paths $paths
        if ($config.UseApiKey -and -not $currentKey) { throw "Cannot verify active slots without the current API key." }
        Assert-QwenListenerOwner -Port $target.Port -ExpectedId $target.ProcessId; Assert-QwenSlotsIdle -BaseUri "http://$hostAddress`:$($target.Port)" -ApiKey $currentKey
    }
    catch { $target.Process.Dispose(); throw }
}
New-Item -ItemType Directory -Force -Path $paths.StateDirectory, $paths.LogDirectory | Out-Null

$apiKey = Get-QwenApiKey -Config $config -Paths $paths -Create
if ($config.UseApiKey -and [string]::IsNullOrWhiteSpace($apiKey)) {
    throw "Could not create/read API key: $($paths.KeyFile)"
}

if ($Restart -or $hasPidFile) {
    Stop-QwenLifecycleTarget -Target $target -Paths $paths
} elseif ($target.Process) {
    $target.Process.Dispose()
}

# Never start on a port occupied by another listener. Do not kill unrelated processes.
if (Test-QwenPortListening -Port $Port) {
    $owner = Get-QwenListenerOwner -Port $Port
    throw "Port $Port is still listening (owner PID $owner). No new server was started."
}

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$outLog = Join-Path $paths.LogDirectory "server-$stamp.out.log"
$errLog = Join-Path $paths.LogDirectory "server-$stamp.err.log"

$arguments = @(
    "--model", "`"$($paths.Shard1)`"",
    "--alias", [string]$config.ModelAlias,
    "--host", $hostAddress,
    "--port", "$Port",
    "--no-webui",
    "--jinja",
    "--fit", [string]$config.FitMode,
    "--fit-target", "$effectiveFitTarget",
    "--load-mode", [string]$config.LoadMode,
    "--lazy-mode", [string]$config.LazyMode,
    "--ctx-size", "$ContextSize",
    "--cache-type-k", $effectiveCacheTypeK,
    "--cache-type-v", $effectiveCacheTypeV,
    "--flash-attn", $FlashAttention,
    "--batch-size", "$effectiveBatchSize",
    "--ubatch-size", "$effectiveUBatchSize",
    "--threads", "$effectiveThreads",
    "--parallel", "1"
)
$arguments += $loraArguments
if ($effectiveThreadsBatch -gt 0) {
    $arguments += @("--threads-batch", "$effectiveThreadsBatch")
}

if (-not [string]::IsNullOrWhiteSpace($apiKey)) {
    if ($apiKeyFileSupported) {
        $arguments += @("--api-key-file", "`"$($paths.KeyFile)`"")
    }
}
if (-not [string]::IsNullOrWhiteSpace($visionPath)) {
    $arguments += @("--mmproj", "`"$visionPath`"", "--no-mmproj-offload")
}
if ($config.VerboseLogging) {
    $arguments += "--verbose"
}
if ($EnableMtp) {
    $arguments += @("--spec-type", "draft-mtp", "--spec-draft-n-max", "$effectiveMtpDraftNMax")
    Write-Warning "MTP is experimental. Keep it off until baseline inference and tool calling are verified."
}

$argLine = $arguments -join " "

Write-Host ""
Write-QwenConsoleLine "Starting Qwen4-35B-A3B Abliterated UD-IQ4_XS..."
Write-Host "  backend:     $($config.BackendName) [$($config.BackendId)]"
Write-Host "  backend:     $($paths.Server)"
Write-Host "  model:       $($paths.ModelDirectory)"
Write-Host "  shard 1:     $($paths.Shard1)"
Write-Host "  shard 2:     $($paths.Shard2)"
Write-Host "  PLE:         lazy GGUF tensor on host + mmap reads (no manual override)"
Write-QwenConsoleLine "  fit:         $($config.FitMode), target margin $effectiveFitTarget MiB"
Write-Host "  GPU layers:  auto-selected by fit (not forced)"
Write-Host "  load mode:   $($config.LoadMode)"
Write-Host "  lazy mode:   $($config.LazyMode)"
Write-QwenConsoleLine "  context:     $ContextSize"
Write-QwenConsoleLine "  KV:          K=$effectiveCacheTypeK, V=$effectiveCacheTypeV$(if ($CacheTypeK -or $CacheTypeV) { ' (per-run override; config/qwen4.psd1 unchanged)' })"
Write-Host "  flash-attn:  $FlashAttention"
Write-QwenConsoleLine "  batch:       $effectiveBatchSize / ubatch $effectiveUBatchSize"
Write-QwenConsoleLine "  threads:     $effectiveThreads"
Write-QwenConsoleLine "  threads-batch: $(if ($effectiveThreadsBatch -gt 0) { $effectiveThreadsBatch } else { 'backend default' })"
Write-Host "  auth:        $(if ($apiKey -and $apiKeyFileSupported) { 'API key file (secret not in command line)' } elseif ($apiKey) { 'LLAMA_API_KEY environment variable' } else { 'disabled' })"
Write-Host "  verbose:     $($config.VerboseLogging)"
$mtpLabel = if ($EnableMtp) { "ON (experimental, draft max $effectiveMtpDraftNMax)" } else { "OFF" }
Write-QwenConsoleLine "  MTP:         $mtpLabel"
Write-QwenConsoleLine "  endpoint:    http://$hostAddress`:$Port/v1"
Write-Host "  error log:   $errLog"

$previousPath = $env:PATH
$previousAuth = $env:LLAMA_API_KEY
try {
    if ($apiKey -and -not $apiKeyFileSupported) { $env:LLAMA_API_KEY = $apiKey }
    else { Remove-Item Env:LLAMA_API_KEY -ErrorAction SilentlyContinue }
    $env:PATH = Get-QwenBackendProcessPath -Config $config -Paths $paths
    $process = Start-Process -FilePath $paths.Server -ArgumentList $argLine `
        -WorkingDirectory $paths.BackendDirectory `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog `
        -PassThru -WindowStyle Hidden
} finally { $env:PATH = $previousPath; $env:LLAMA_API_KEY = $previousAuth }

try {
    # PS 5.1 теряет ExitCode перенаправленного процесса без сохранённого handle.
    $null = $process.Handle
    Write-QwenConfigAtomically -Path $paths.PidFile -Bytes ([Text.Encoding]::ASCII.GetBytes([string]$process.Id))
    Set-Content -LiteralPath $paths.LatestLogFile -Value $errLog -Encoding utf8
} catch {
    # Не оставляем запущенный сервер без надёжной записи о владельце.
    $registrationError = $_
    $owned = [pscustomobject]@{ Process=$process; ProcessId=$process.Id; Port=$Port }
    Stop-QwenLifecycleTarget -Target $owned -Paths $paths
    throw $registrationError
}

$deadline = (Get-Date).AddSeconds($startupTimeout)
$ready = $false
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds $script:QwenStartupPollDelaySeconds
    $process.Refresh()
    if ($process.HasExited) {
        Write-QwenConsoleLine "llama-server exited with code $($process.ExitCode)."
        Get-Content -LiteralPath $errLog -Tail 100 -ErrorAction SilentlyContinue
        Remove-QwenTrackedPid -Path $paths.PidFile -ExpectedId $process.Id
        exit 1
    }
    try {
        Assert-QwenListenerOwner -Port $Port -ExpectedId $process.Id
        $health = Invoke-QwenApi -Uri "http://$hostAddress`:$Port/health" -ApiKey $apiKey -TimeoutSec $script:QwenStartupApiTimeoutSeconds
        if ((Test-QwenStartupHealth -Response $health) -and (Get-QwenListenerOwner -Port $Port) -eq $process.Id) {
            $inventory = Invoke-QwenApi -Uri "http://$hostAddress`:$Port/v1/models" -ApiKey $apiKey -TimeoutSec $script:QwenStartupApiTimeoutSeconds
            Assert-QwenListenerOwner -Port $Port -ExpectedId $process.Id
            $slotResponse = Invoke-QwenApi -Uri "http://$hostAddress`:$Port/slots" -ApiKey $apiKey -TimeoutSec $script:QwenStartupApiTimeoutSeconds
            $slots = @($slotResponse)
            if (@($inventory.data | Where-Object { $null -ne $_ -and $_.id -is [string] -and $_.id -ceq $config.ModelAlias }).Count -eq 1 -and $slots.Count -gt 0 -and @($slots | Where-Object { $null -eq $_ -or ($_.n_ctx -isnot [int] -and $_.n_ctx -isnot [long]) -or $_.n_ctx -ne $ContextSize }).Count -eq 0) { $ready = $true; break }
        }
    } catch {}
}
if (-not $ready) {
    Write-QwenConsoleLine "Server did not become ready within $($config.StartupTimeoutSeconds) seconds."
    Write-Host "Inspect: $errLog"
    Get-Content -LiteralPath $errLog -Tail 100 -ErrorAction SilentlyContinue
    if ($StopOnStartupFailure) {
        Write-Warning "StopOnStartupFailure was supplied; stopping only the llama-server process created by this invocation (PID $($process.Id))."
        # Use the process object obtained by Start-Process, not a recycled PID.
        $owned = [pscustomobject]@{ Process=$process; ProcessId=$process.Id; Port=$Port }
        Stop-QwenLifecycleTarget -Target $owned -Paths $paths

    } else {
        Write-Host "Process left running for diagnosis because -StopOnStartupFailure was not supplied."
    }
    exit 1
}

Write-Host ""
Write-QwenConsoleLine "Running a short text-generation smoke test..."
try {
    $startupBody = @{
        model = [string]$config.ModelAlias
        messages = @(@{ role = "user"; content = "Reply with exactly this text and nothing else: QWEN4-STARTUP-OK" })
        temperature = 0
        max_tokens = 16
        chat_template_kwargs = @{ enable_thinking = $false }
        stream = $false
    }
    $startupSmokeClock = [Diagnostics.Stopwatch]::StartNew()
    Assert-QwenListenerOwner -Port $Port -ExpectedId $process.Id
    $startupResult = Invoke-QwenApi -Uri "http://$hostAddress`:$Port/v1/chat/completions" `
        -ApiKey $apiKey -Method POST -Body $startupBody -TimeoutSec $script:QwenStartupInferenceTimeoutSeconds
    $startupSmokeClock.Stop()
    $smokeTiming = Confirm-QwenStartupSmoke -Response $startupResult -ExpectedModel $config.ModelAlias -ElapsedSeconds $startupSmokeClock.Elapsed.TotalSeconds
    Assert-QwenStartupOwner -Process $process -Port $Port
    Write-QwenConsoleLine "Inference smoke PASS: QWEN4-STARTUP-OK ($smokeTiming)"
} catch {
    Write-QwenConsoleLine "Server started and API readiness passed, but inference smoke failed: $($_.Exception.Message)"
    Write-Host "Inspect: $errLog"
    if ($StopOnStartupFailure) {
        Write-Warning "StopOnStartupFailure was supplied; stopping only the llama-server process created by this invocation (PID $($process.Id))."
        $owned = [pscustomobject]@{ Process=$process; ProcessId=$process.Id; Port=$Port }
        Stop-QwenLifecycleTarget -Target $owned -Paths $paths
    } else {
        Write-Host "Process left running for diagnosis because -StopOnStartupFailure was not supplied."
    }
    exit 1
}

Write-Host ""
Write-QwenConsoleLine "Server is READY (PID $($process.Id))."
Write-Host "Inference response verified. Run .\qwen4-menu.bat and choose Server status."
if ($EmitLaunchIdentity) {
    Write-Output ('QWEN_LAUNCH_IDENTITY={0}:{1}:{2}' -f $process.Id, $process.StartTime.ToUniversalTime().Ticks, $Port)
}
} finally { if ($lifecycleLease) { $lifecycleLease.Handle.Dispose() } }
