[CmdletBinding()]
param(
    [ValidateRange(1, 60)]
    [int]$SampleIntervalSeconds = 5,

    [ValidateRange(60, 14400)]
    [int]$RequestTimeoutSeconds = 3600,

    [switch]$TakeOverRunningServer,

    # Reuse an already-running, verified Q4_0 candidate after recovering from the launcher wait bug.
    [switch]$ResumeCurrentCandidate,

    # By default, restore the known Q8_0 profile after the experiment.
    [switch]$KeepExperimentalServer
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\core\common.ps1')
. (Join-Path $PSScriptRoot '..\core\lifecycle.ps1')
. (Join-Path $PSScriptRoot '..\core\backend_preflight.ps1')
. (Join-Path $PSScriptRoot '..\core\server_profile.ps1')

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$apiKey = Get-QwenApiKey -Config $config -Paths $paths
$baseUri = "http://$($config.Host):$([int]$config.Port)"
$apiUri = "$baseUri/v1"
$alias = [string]$config.ModelAlias
$ContextSize = 131072
$CacheTypeK = 'q4_0'
$CacheTypeV = 'q4_0'
$MaxTokens = 192
$PromptLines = 3600 # Locked to the exact baseline prompt; changing it would invalidate the comparison.
$startScript = Join-Path $paths.ProjectRoot 'management\server\start-qwen4-abliterated.ps1'
$baselinePath = Join-Path $PSScriptRoot 'baselines\baseline-q8_0-128k.json'

if (-not (Test-Path -LiteralPath $startScript -PathType Leaf)) {
    throw "Start script not found: $startScript"
}
$startText = Get-Content -LiteralPath $startScript -Raw
if ($startText -notmatch '\$CacheTypeK' -or $startText -notmatch '\$CacheTypeV') {
    throw 'The installed start-qwen4-abliterated.ps1 does not support per-run CacheTypeK/CacheTypeV overrides. Install the updated file from this package first.'
}
if ($config.UseApiKey -and [string]::IsNullOrWhiteSpace($apiKey)) {
    throw "API key is missing: $($paths.KeyFile)"
}
if (-not (Test-Path -LiteralPath $baselinePath -PathType Leaf)) {
    throw "Baseline reference not found: $baselinePath"
}
$baseline = Get-Content -LiteralPath $baselinePath -Raw | ConvertFrom-Json
if ([int]$baseline.context_size -ne $ContextSize -or [string]$baseline.cache_type_k -ne 'q8_0' -or [string]$baseline.cache_type_v -ne 'q8_0') {
    throw 'The baseline reference is not the expected Q8_0/Q8_0 128K profile. No server restart was attempted.'
}

$runRoot = $paths.BenchmarkDirectory
$runId = '{0}-optimize-{1}-{2}-128k' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $CacheTypeK, $CacheTypeV
$runDir = Join-Path $runRoot $runId
$serverLogDir = Join-Path $runDir 'server-logs'
$promptDir = Join-Path $runDir 'prompts'
New-Item -ItemType Directory -Force -Path $runDir, $serverLogDir, $promptDir | Out-Null

$runLog = Join-Path $runDir 'runner.log'
$telemetryCsv = Join-Path $runDir 'telemetry.csv'
$summaryCsv = Join-Path $runDir 'summary.csv'
$summaryJson = Join-Path $runDir 'summary.json'
$script:TelemetryRows = New-Object System.Collections.ArrayList
$script:RequestTimedOut = $false
$script:LaunchStateUnknown = $false
$script:RequestStarted = $false
$script:RequestCompleted = $false
$script:CandidateTicket = $null
$script:ResumeCandidate = $false
$script:ObservedProfile = $null
$script:ProfileMismatches = @()
$script:RollbackStatus = 'NOT_ATTEMPTED'
$script:CandidateLogCopy = $null
$script:RollbackLogCopy = $null
$script:ErrorText = $null
$script:ResponseObject = $null
$script:WallSeconds = $null
$script:ServerPid = $null
$script:SlotContext = $null
$script:PromptHash = $null
$script:PromptTokenCount = $null
$script:CompletionTokenCount = $null
$script:PromptMs = $null
$script:DecodeMs = $null
$script:PrefillTps = $null
$script:DecodeTps = $null

function Write-RunLog {
    param([string]$Message, [string]$Level = 'INFO')
    $line = '[{0}] [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
    Add-Content -LiteralPath $runLog -Value $line -Encoding UTF8
    Write-QwenConsoleLine $line
}

function Get-QwenPidFromFile {
    $value = 0
    if (Test-Path -LiteralPath $paths.PidFile -PathType Leaf) {
        $raw = (Get-Content -LiteralPath $paths.PidFile -Raw).Trim()
        if (-not [int]::TryParse($raw, [ref]$value)) { return 0 }
    }
    return $value
}

function Get-QwenManagedServer {
    $serverPid = Get-QwenPidFromFile
    if ($serverPid -le 0) { return $null }
    $info = Get-QwenProcessById -ProcessId $serverPid
    if (-not (Test-QwenManagedProcess -ProcessInfo $info -ServerPath $paths.Server -Shard1Path $paths.Shard1)) {
        return $null
    }
    return [pscustomobject]@{ PID = $serverPid; ProcessInfo = $info }
}

function Test-QwenPortListeningLocal {
    param([int]$Port)
    $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    return [bool](@($listeners | Where-Object { $_.Port -eq $Port }).Count -gt 0)
}

function Get-QwenLatestLogPath {
    if (-not (Test-Path -LiteralPath $paths.LatestLogFile -PathType Leaf)) { return $null }
    $candidate = (Get-Content -LiteralPath $paths.LatestLogFile -Raw).Trim()
    if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    return $null
}

function Get-QwenSlotContext {
    param([string]$CommandLine = '')

    # llama.cpp builds differ in the JSON shape returned by /slots. Try the
    # common response shapes and field names, but do not make this endpoint
    # the sole source of truth for the configured context.
    try {
        $response = Invoke-QwenApi -Uri "$baseUri/slots" -ApiKey $apiKey -TimeoutSec 10
        $slotItems = @()
        if ($null -ne $response) {
            if ($response -is [System.Array]) {
                $slotItems = @($response)
            } elseif ($response.PSObject.Properties.Name -contains 'slots') {
                $slotItems = @($response.slots)
            } elseif ($response.PSObject.Properties.Name -contains 'data') {
                $slotItems = @($response.data)
            } else {
                $slotItems = @($response)
            }
        }

        foreach ($slotItem in $slotItems) {
            foreach ($fieldName in @('n_ctx', 'n_ctx_slot', 'context_size', 'ctx_size')) {
                if ($slotItem -and $slotItem.PSObject.Properties.Name -contains $fieldName) {
                    $parsedContext = 0
                    if ([int]::TryParse([string]$slotItem.$fieldName, [ref]$parsedContext) -and $parsedContext -gt 0) {
                        return $parsedContext
                    }
                }
            }
        }
    } catch {}

    # The optimizer independently verifies that this is the managed llama-server
    # process. Its explicit --ctx-size argument is therefore a reliable fallback
    # when /slots omits n_ctx or wraps its payload in an unsupported shape.
    if ([string]::IsNullOrWhiteSpace($CommandLine)) {
        $managedForContext = Get-QwenManagedServer
        if ($managedForContext) {
            $CommandLine = [string]$managedForContext.ProcessInfo.CommandLine
        }
    }
    if (-not [string]::IsNullOrWhiteSpace($CommandLine)) {
        $contextMatch = [regex]::Match($CommandLine, '(?i)--ctx-size(?:\s+|=)"?(?<context>\d+)')
        if ($contextMatch.Success) {
            $parsedContext = 0
            if ([int]::TryParse($contextMatch.Groups['context'].Value, [ref]$parsedContext) -and $parsedContext -gt 0) {
                return $parsedContext
            }
        }
    }
    return $null
}

function Test-QwenSlotBusy {
    try {
        # Invoke-RestMethod may return the entire JSON array as one pipeline item.
        $response = Invoke-QwenApi -Uri "$baseUri/slots" -ApiKey $apiKey -TimeoutSec 10
        $slots = @($response)
        $unknown = $slots.Count -eq 0
        foreach ($slot in $slots) {
            if ($null -eq $slot -or -not $slot.PSObject.Properties['is_processing']) {
                $unknown = $true
                continue
            }
            $state = $slot.is_processing
            if ($state -is [bool]) {
                if ($state) { return $true }
            } else {
                # Retain legacy busy signals, but only JSON false proves idle.
                if ($state -is [string] -and $state -match '^(true|1|yes)$') { return $true }
                if ($state -isnot [string] -and [bool]$state) { return $true }
                $unknown = $true
            }
        }
        if (-not $unknown) { return $false }
    } catch { return $null }
    return $null
}

function Get-QwenPowerShellExe {
    try {
        $current = Get-Process -Id $PID -ErrorAction Stop
        if ($current.Path -and (Test-Path -LiteralPath $current.Path)) { return $current.Path }
    } catch {}
    $candidate = Get-Command pwsh.exe -ErrorAction SilentlyContinue
    if ($candidate) { return $candidate.Source }
    $candidate = Get-Command powershell.exe -ErrorAction SilentlyContinue
    if ($candidate) { return $candidate.Source }
    throw 'Could not locate powershell.exe or pwsh.exe.'
}

function Quote-QwenArgument {
    param([string]$Value)
    return '"' + $Value.Replace('"', '\"') + '"'
}

function Copy-QwenServerLogs {
    param([string]$Label)
    $errPath = Get-QwenLatestLogPath
    if (-not $errPath) { return $null }
    $safeLabel = $Label -replace '[^a-zA-Z0-9_-]', '_'
    $destErr = Join-Path $serverLogDir "server-$safeLabel.err.log"
    Copy-Item -LiteralPath $errPath -Destination $destErr -Force
    $outPath = $errPath -replace '\.err\.log$', '.out.log'
    if (Test-Path -LiteralPath $outPath -PathType Leaf) {
        Copy-Item -LiteralPath $outPath -Destination (Join-Path $serverLogDir "server-$safeLabel.out.log") -Force
    }
    return $destErr
}

function Add-QwenTelemetry {
    param([string]$Stage)

    $serverPid = Get-QwenPidFromFile
    $totalRam = $null; $freeRam = $null; $commit = $null; $commitLimit = $null; $pagesPerSec = $null
    $pagefileCurrent = $null; $pagefileAllocated = $null; $pagefilePeak = $null
    $workingSet = $null; $privateMemory = $null
    $gpuName = $null; $gpuTotal = $null; $gpuUsed = $null; $gpuFree = $null; $gpuUtil = $null

    try {
        $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
        $totalRam = [math]::Round($os.TotalVisibleMemorySize / 1MB, 2)
        $freeRam = [math]::Round($os.FreePhysicalMemory / 1MB, 2)
    } catch {}
    try {
        $mem = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory -ErrorAction Stop
        $commit = [math]::Round($mem.CommittedBytes / 1GB, 2)
        $commitLimit = [math]::Round($mem.CommitLimit / 1GB, 2)
        $pagesPerSec = [int64]$mem.PagesPerSec
    } catch {}
    try {
        $pf = @(Get-CimInstance Win32_PageFileUsage -ErrorAction Stop)
        if ($pf.Count -gt 0) {
            $pagefileCurrent = [int](($pf | Measure-Object -Property CurrentUsage -Sum).Sum)
            $pagefileAllocated = [int](($pf | Measure-Object -Property AllocatedBaseSize -Sum).Sum)
            $pagefilePeak = [int](($pf | Measure-Object -Property PeakUsage -Sum).Sum)
        }
    } catch {}
    if ($serverPid -gt 0) {
        try {
            $proc = Get-Process -Id $serverPid -ErrorAction Stop
            $workingSet = [math]::Round($proc.WorkingSet64 / 1GB, 2)
            $privateMemory = [math]::Round($proc.PrivateMemorySize64 / 1GB, 2)
        } catch {}
    }
    try {
        $gpuLine = @(& nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu --format=csv,noheader,nounits 2>$null | Select-Object -First 1)
        if ($LASTEXITCODE -eq 0 -and $gpuLine.Count -gt 0) {
            $parts = ([string]$gpuLine[0]).Split(',')
            if ($parts.Count -ge 5) {
                $gpuName = $parts[0].Trim()
                $gpuTotal = $parts[1].Trim()
                $gpuUsed = $parts[2].Trim()
                $gpuFree = $parts[3].Trim()
                $gpuUtil = $parts[4].Trim()
            }
        }
    } catch {}

    $row = [pscustomobject]@{
        Timestamp = (Get-Date).ToString('o')
        Stage = $Stage
        ContextSize = $ContextSize
        CacheTypeK = $CacheTypeK
        CacheTypeV = $CacheTypeV
        ServerPID = $serverPid
        TotalRAM_GB = $totalRam
        FreeRAM_GB = $freeRam
        Commit_GB = $commit
        CommitLimit_GB = $commitLimit
        PagesPerSec = $pagesPerSec
        PagefileCurrent_MB = $pagefileCurrent
        PagefileAllocated_MB = $pagefileAllocated
        PagefilePeak_MB = $pagefilePeak
        ServerWorkingSet_GB = $workingSet
        ServerPrivateMemory_GB = $privateMemory
        GPUName = $gpuName
        GPU_Total_MiB = $gpuTotal
        GPU_Used_MiB = $gpuUsed
        GPU_Free_MiB = $gpuFree
        GPU_Utilization_pct = $gpuUtil
    }
    $null = $script:TelemetryRows.Add($row)
    if (Test-Path -LiteralPath $telemetryCsv) {
        $row | Export-Csv -LiteralPath $telemetryCsv -NoTypeInformation -Append -Encoding UTF8
    } else {
        $row | Export-Csv -LiteralPath $telemetryCsv -NoTypeInformation -Encoding UTF8
    }
    return $row
}

function Get-QwenTelemetryPeaks {
    $samples = @($script:TelemetryRows)
    $free = @($samples | Where-Object { $null -ne $_.FreeRAM_GB } | ForEach-Object { [double]$_.FreeRAM_GB })
    $gpuFreeValues = @($samples | Where-Object { $null -ne $_.GPU_Free_MiB } | ForEach-Object { [double]$_.GPU_Free_MiB })
    $ws = @($samples | Where-Object { $null -ne $_.ServerWorkingSet_GB } | ForEach-Object { [double]$_.ServerWorkingSet_GB })
    $privateValues = @($samples | Where-Object { $null -ne $_.ServerPrivateMemory_GB } | ForEach-Object { [double]$_.ServerPrivateMemory_GB })
    $gpuUsedValues = @($samples | Where-Object { $null -ne $_.GPU_Used_MiB } | ForEach-Object { [double]$_.GPU_Used_MiB })
    [pscustomobject]@{
        SampleCount = $samples.Count
        MinFreeRAM_GB = if ($free.Count) { ($free | Measure-Object -Minimum).Minimum } else { $null }
        MinGPUFree_MiB = if ($gpuFreeValues.Count) { ($gpuFreeValues | Measure-Object -Minimum).Minimum } else { $null }
        PeakWorkingSet_GB = if ($ws.Count) { ($ws | Measure-Object -Maximum).Maximum } else { $null }
        PeakPrivateMemory_GB = if ($privateValues.Count) { ($privateValues | Measure-Object -Maximum).Maximum } else { $null }
        PeakGPUUsed_MiB = if ($gpuUsedValues.Count) { ($gpuUsedValues | Measure-Object -Maximum).Maximum } else { $null }
    }
}

function Start-QwenProfile {
    param(
        [string]$Label,
        [string]$ProfileCacheK,
        [string]$ProfileCacheV,
        [string]$ExpectedTicket = $initialTicket
    )

    $hostExe = Get-QwenPowerShellExe
    $stdout = Join-Path $runDir "start-$Label.stdout.log"
    $stderr = Join-Path $runDir "start-$Label.stderr.log"
    $childArgs = @(
        '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $startScript,
        '-ContextSize', [string]$ContextSize, '-Port', [string]$config.Port,
        '-MenuStartTicket', $ExpectedTicket, '-RequireIdleForRestart', '-EmitLaunchIdentity'
    )
    if ($ExpectedTicket -ne 'stopped') { $childArgs += '-Restart' }
    if (-not [string]::IsNullOrWhiteSpace($ProfileCacheK)) { $childArgs += @('-CacheTypeK', $ProfileCacheK) }
    if (-not [string]::IsNullOrWhiteSpace($ProfileCacheV)) { $childArgs += @('-CacheTypeV', $ProfileCacheV) }
    $argLine = ($childArgs | ForEach-Object { Quote-QwenArgument ([string]$_) }) -join ' '

    Write-RunLog "Starting profile '$Label': context=$ContextSize, K=$ProfileCacheK, V=$ProfileCacheV."
    # Do NOT use Start-Process -Wait here: PowerShell waits for the entire child
    # process tree, including the long-running llama-server launched by the child.
    # Start without -Wait, then wait only for the launcher PowerShell process itself.
    $child = Start-Process -FilePath $hostExe -ArgumentList $argLine -PassThru `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden

    # Until the launcher has exited, a second -Restart could race the first.
    $script:LaunchStateUnknown = $true
    try {
        $null = $child.Handle
        $startupTimeout = [int]$config.StartupTimeoutSeconds
        $wrapperTimeout = Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds $startupTimeout
        if (-not $child.WaitForExit($wrapperTimeout * 1000)) {
            throw "Launcher PowerShell PID $($child.Id) did not exit within $($wrapperTimeout) seconds. Inspect '$stdout' and '$stderr' before retrying."
        }
        $launcherExitCode = $child.ExitCode
        $script:LaunchStateUnknown = $false
    } finally {
        $child.Dispose()
    }
    if ($launcherExitCode -ne 0) {
        $tail = @()
        if (Test-Path -LiteralPath $stderr) { $tail += Get-Content -LiteralPath $stderr -Tail 40 }
        if (Test-Path -LiteralPath $stdout) { $tail += Get-Content -LiteralPath $stdout -Tail 40 }
        throw "Start script failed for profile '$Label' (exit $launcherExitCode). $($tail -join ' | ')"
    }

    $deadline = (Get-Date).AddSeconds($startupTimeout)
    $ready = $false
    while ((Get-Date) -lt $deadline) {
        try {
            $health = Invoke-QwenApi -Uri "$baseUri/health" -ApiKey $apiKey -TimeoutSec 5
            if ($health.status -eq 'ok') { $ready = $true; break }
        } catch {}
        Start-Sleep -Seconds 3
    }
    if (-not $ready) { throw "Profile '$Label' did not become healthy within $startupTimeout seconds." }

    $ticket = Get-QwenLaunchReceipt -LogPath $stdout -Paths $paths -Port ([int]$config.Port)
    $pidValue = [int]($ticket.Split(':')[0])
    $procInfo = Get-QwenProcessById -ProcessId $pidValue
    if (-not (Test-QwenManagedProcess -ProcessInfo $procInfo -ServerPath $paths.Server -Shard1Path $paths.Shard1)) {
        throw "Profile '$Label' is healthy but PID $pidValue could not be verified as the managed Qwen4 server."
    }
    $commandLine = [string]$procInfo.CommandLine
    if ($commandLine -notmatch ('--cache-type-k\s+"?' + [regex]::Escape($ProfileCacheK))) {
        throw "Actual server command line does not confirm K cache type '$ProfileCacheK'."
    }
    if ($commandLine -notmatch ('--cache-type-v\s+"?' + [regex]::Escape($ProfileCacheV))) {
        throw "Actual server command line does not confirm V cache type '$ProfileCacheV'."
    }

    $slot = Get-QwenSlotContext -CommandLine $commandLine
    if ($slot -ne $ContextSize) {
        throw "Requested context $ContextSize but server reports slot context '$slot'."
    }
    Write-RunLog "Profile '$Label' ready and verified: PID=$pidValue; slot=$slot; K=$ProfileCacheK; V=$ProfileCacheV." 'PASS'
    return [pscustomobject]@{ PID = $pidValue; Ticket = $ticket; SlotContext = $slot; CommandLine = $commandLine; ServerLog = Get-QwenLatestLogPath }
}

function Invoke-QwenOptimizationRequest {
    param([string]$Prompt)

    $body = @{
        model = $alias
        messages = @(@{ role = 'user'; content = $Prompt })
        temperature = 0
        max_tokens = $MaxTokens
        cache_prompt = $false
        stream = $false
        chat_template_kwargs = @{ enable_thinking = $false; reasoning_effort = 'off' }
    }
    $jsonBody = $body | ConvertTo-Json -Depth 30 -Compress
    $requestUri = "$apiUri/chat/completions"
    $job = Start-Job -ArgumentList $requestUri, $apiKey, $jsonBody, $RequestTimeoutSeconds -ScriptBlock {
        param($Uri, $Key, $JsonBody, $Timeout)
        $headers = @{}
        if (-not [string]::IsNullOrWhiteSpace([string]$Key)) { $headers['Authorization'] = "Bearer $Key" }
        try {
            $response = Invoke-RestMethod -Uri $Uri -Method Post -Headers $headers `
                -ContentType 'application/json' -Body $JsonBody -TimeoutSec $Timeout -MaximumRedirection 0
            [pscustomobject]@{ Success = $true; ResponseJson = ($response | ConvertTo-Json -Depth 50 -Compress); Error = $null }
        } catch {
            $responseText = $null
            try {
                if ($_.Exception.Response) {
                    $stream = $_.Exception.Response.GetResponseStream()
                    if ($stream) {
                        $reader = New-Object System.IO.StreamReader($stream)
                        $responseText = $reader.ReadToEnd()
                        $reader.Dispose()
                    }
                }
            } catch {}
            [pscustomobject]@{ Success = $false; ResponseJson = $responseText; Error = $_.Exception.Message }
        }
    }

    $script:RequestStarted = $true
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $jobResult = $null
    try {
        while ($job.State -eq 'NotStarted' -or $job.State -eq 'Running') {
            Add-QwenTelemetry -Stage 'inference' | Out-Null
            if ($clock.Elapsed.TotalSeconds -gt ($RequestTimeoutSeconds + 30)) {
                $script:RequestTimedOut = $true
                Stop-Job -Job $job -ErrorAction SilentlyContinue
                throw "API request exceeded $RequestTimeoutSeconds seconds. The server may still be processing; it will not be restarted automatically."
            }
            Start-Sleep -Seconds $SampleIntervalSeconds
        }
        $received = @(Receive-Job -Job $job -ErrorAction SilentlyContinue)
        $jobResult = $received | Where-Object { $_ -and ($_.PSObject.Properties.Name -contains 'Success') } | Select-Object -Last 1
    } finally {
        if ($job -and $job.State -eq 'Running') { Stop-Job -Job $job -ErrorAction SilentlyContinue }
        if ($job) { Remove-Job -Job $job -Force -ErrorAction SilentlyContinue }
        $clock.Stop()
    }

    if (-not $jobResult) { throw 'Background API request returned no structured result.' }
    if (-not $jobResult.Success) {
        $detail = [string]$jobResult.Error
        if ($jobResult.ResponseJson) { $detail += ' Response: ' + [string]$jobResult.ResponseJson }
        throw "API request failed: $detail"
    }

    $parsedResponse = $jobResult.ResponseJson | ConvertFrom-Json
    if (-not $parsedResponse) { throw 'Background API request returned an empty response.' }
    # Без завершившегося HTTP-ответа сервер может ещё обрабатывать запрос.
    $script:RequestCompleted = $true
    return [pscustomobject]@{
        Response = $parsedResponse
        WallSeconds = [math]::Round($clock.Elapsed.TotalSeconds, 2)
    }
}

function Measure-QwenOptimizationReply {
    param($Response, [string]$ExpectedModel, [int]$ExpectedOutputTokens)
    # The server log may contain unrelated tasks; only this HTTP response can prove the measurement.
    if ($null -eq $Response -or $Response -is [array] -or -not $Response.PSObject.Properties['model'] -or
        $Response.model -isnot [string] -or $Response.model -cne $ExpectedModel -or
        -not $Response.PSObject.Properties['choices'] -or $Response.choices -isnot [array] -or $Response.choices.Count -ne 1) {
        throw 'Unexpected model or missing choices.'
    }
    $choice = $Response.choices[0]
    if ($null -eq $choice -or $choice -is [array] -or -not $choice.PSObject.Properties['finish_reason'] -or
        $choice.finish_reason -isnot [string] -or $choice.finish_reason -cnotin @('stop','length')) {
        throw 'Expected a single completed text choice.'
    }
    $property = $choice.PSObject.Properties['message']
    if (-not $property -or $null -eq $property.Value -or $property.Value -is [array]) {
        throw 'Missing assistant message.'
    }
    $message = $property.Value
    $role = $message.PSObject.Properties['role']
    $tools = $message.PSObject.Properties['tool_calls']
    if (-not $message.PSObject.Properties['content'] -or
        $message.content -isnot [string] -or [string]::IsNullOrWhiteSpace($message.content) -or
        ($role -and ($role.Value -isnot [string] -or $role.Value -cne 'assistant')) -or
        ($tools -and $null -ne $tools.Value -and ($tools.Value -isnot [array] -or $tools.Value.Count -ne 0))) {
        throw 'Expected a non-empty text completion without tool calls.'
    }
    if (-not $Response.PSObject.Properties['usage'] -or -not $Response.usage) {
        throw 'Missing request token counters.'
    }
    $usage = $Response.usage
    foreach ($field in @('prompt_tokens','completion_tokens')) {
        $p = $usage.PSObject.Properties[$field]
        if (-not $p -or ($p.Value -isnot [int] -and $p.Value -isnot [long]) -or
            $p.Value -lt 1 -or $p.Value -gt [int]::MaxValue) {
            throw "Invalid request token count: $field."
        }
    }
    if ($usage.prompt_tokens -lt 100000 -or $usage.prompt_tokens -gt 125000 -or
        $usage.prompt_tokens -gt (131072 - $usage.completion_tokens)) { throw 'Prompt outside the expected 128K budget.' }
    if ($usage.completion_tokens -ne $ExpectedOutputTokens) {
        throw "Output budget not met: $($usage.completion_tokens) of $ExpectedOutputTokens tokens."
    }
    if (-not $Response.PSObject.Properties['timings'] -or -not $Response.timings) {
        throw 'Response has no request-scoped timings.'
    }
    $timings = $Response.timings
    $details = $usage.PSObject.Properties['prompt_tokens_details']
    $cached = if ($details -and $null -ne $details.Value) { $details.Value.PSObject.Properties['cached_tokens'] }
    foreach ($counter in @(
        @{Field=$timings.PSObject.Properties['cache_n']; Expected=0},
        @{Field=$cached; Expected=0},
        @{Field=$timings.PSObject.Properties['prompt_n']; Expected=$usage.prompt_tokens},
        @{Field=$timings.PSObject.Properties['predicted_n']; Expected=$usage.completion_tokens}
    )) {
        if ($counter.Field) {
            $count = $counter.Field.Value
            if (($count -isnot [int] -and $count -isnot [long]) -or $count -ne $counter.Expected) {
                throw 'Response counters do not match an uncached request.'
            }
        }
    }
    foreach ($field in @('prompt_ms','prompt_per_second','predicted_ms','predicted_per_second')) {
        $p = $timings.PSObject.Properties[$field]
        if (-not $p -or $p.Value -isnot [ValueType] -or $p.Value -is [bool] -or
            -not ([double]$p.Value -gt 0) -or [double]::IsInfinity([double]$p.Value)) {
            throw "Incomplete or invalid response timing: $field."
        }
    }
    [pscustomobject]@{
        PromptTokens = [int]$usage.prompt_tokens
        CompletionTokens = [int]$usage.completion_tokens
        PromptMs = [double]$timings.prompt_ms
        PrefillTps = [double]$timings.prompt_per_second
        DecodeMs = [double]$timings.predicted_ms
        DecodeTps = [double]$timings.predicted_per_second
    }
}

function Save-QwenJson {
    param([string]$Path, $Value)
    $Value | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $Path -Encoding UTF8
}

function Get-QwenOptimizationCandidateProfile {
    param([string]$CommandLine, [System.Collections.IDictionary]$Requested)
    $launch = Get-QwenLaunchProfile -CommandLine $CommandLine
    $observed = [ordered]@{}
    $mismatches = @(
        foreach ($field in $Requested.Keys) {
            $value = $null
            if ($launch.CommandLineAvailable) {
                if ($field -eq 'MTP') {
                    if ($launch.SpecType -eq 'draft-mtp') { $value = $true }
                    elseif ($launch.SpecType -in @('not set','none') -and $launch.MtpDraftMax -eq 'not set') { $value = $false }
                } else {
                    $raw = $launch.PSObject.Properties[$field].Value
                    if ($Requested[$field] -is [int]) {
                        $number = 0
                        if ([int]::TryParse([string]$raw, [ref]$number)) { $value = $number }
                    } elseif ($raw -is [bool] -or $raw -ne 'unknown') { $value = $raw }
                }
            }
            $observed[$field] = $value
            if ($null -eq $value -or $value -cne $Requested[$field]) { [string]$field }
        }
    )
    return [pscustomobject]@{ Observed = [pscustomobject]$observed; Mismatches = $mismatches }
}

# Ожидаемые аргументы описывают тот же профиль, который запускает Start-QwenProfile.
# Их нельзя подставлять в отчёт вместо аргументов реально работающего процесса.
$requestedProfile = [ordered]@{
    Alias = $alias; HostAddress = [string]$config.Host; Port = [int]$config.Port
    Context = $ContextSize; CacheK = $CacheTypeK; CacheV = $CacheTypeV
    Batch = [int]$config.BatchSize; UBatch = [int]$config.UBatchSize; Threads = [int]$config.Threads
    ThreadsBatch = 'not set'; Parallel = 1; Flash = 'on'
    Fit = [string]$config.FitMode; FitTarget = (Get-QwenEffectiveFitTarget)
    LoadMode = [string]$config.LoadMode; LazyMode = [string]$config.LazyMode
    MTP = $false; LoraEnabled = ($config.BackendId -eq 'upstream' -and [bool]$config['UpstreamLora'])
}

$script:StartedAt = (Get-Date).ToString('o')
Write-RunLog "Optimization experiment: KV K=$CacheTypeK, V=$CacheTypeV, context=$ContextSize; no previous contexts will be repeated."
Write-RunLog "Baseline: Q8_0/Q8_0, prompt=$($baseline.prompt_tokens) tokens, prefill=$($baseline.prefill_tokens_per_sec) tok/s, decode=$($baseline.decode_tokens_per_sec) tok/s."

# Safety gate: never interrupt an active request, and require explicit takeover of an idle managed server.
try {
$initialTicket = Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port)
$existingManaged = Get-QwenManagedServer
if (($initialTicket -eq "stopped") -ne (-not $existingManaged) -or
    ($existingManaged -and [int]($initialTicket.Split(":")[0]) -ne $existingManaged.PID)) {
    throw "Managed server changed during preflight. Run the operation again."
}
$portBusy = Test-QwenPortListeningLocal -Port ([int]$config.Port)
if ($existingManaged) {
    Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $existingManaged.PID
    $busy = Test-QwenSlotBusy
    if ($ResumeCurrentCandidate) {
        $existingCommandLine = [string]$existingManaged.ProcessInfo.CommandLine
        $assessment = Get-QwenOptimizationCandidateProfile -CommandLine $existingCommandLine -Requested $requestedProfile
        $script:ObservedProfile = $assessment.Observed
        $script:ProfileMismatches = @($assessment.Mismatches)
        if ($script:ProfileMismatches.Count) {
            throw ('Resume refused: running profile differs in: ' + ($script:ProfileMismatches -join ', '))
        }
        if ($busy -isnot [bool] -or $busy) {
            throw 'Resume refused: could not prove the existing Q4_0 server is idle.'
        }
        $resumeSlot = Get-QwenSlotContext -CommandLine $existingCommandLine
        if ($resumeSlot -ne $ContextSize) {
            throw "Resume refused: expected slot context $ContextSize but server reports '$resumeSlot'."
        }
        $script:ResumeCandidate = $true
        Write-RunLog "Resuming the already-running Q4_0 candidate without restarting it (PID $($existingManaged.PID), slot=$resumeSlot)." 'PASS'
    } else {
        if ($busy -eq $true) {
            throw "The managed server (PID $($existingManaged.PID)) reports an active slot. Wait for inference to finish; no restart was attempted."
        }
        if (-not $TakeOverRunningServer) {
            throw "Managed Qwen4 server is running (PID $($existingManaged.PID)). After confirming no request is active, rerun with -TakeOverRunningServer."
        }
        if ($null -eq $busy) {
            throw 'Cannot prove all slots idle; takeover refused.'
        }
    }
} elseif ($portBusy) {
    throw "Port $($config.Port) is occupied by a process that is not verified as this Qwen4 package. Refusing to touch it."
} elseif ($ResumeCurrentCandidate) {
    throw 'Resume refused: no managed Qwen4 server is running to resume.'
}

} catch {
    Save-QwenJson -Path (Join-Path $runDir 'completion.json') -Value @{
        Status='NOT_STARTED'; Error=$_.Exception.Message; RequestedProfile=$requestedProfile
        ObservedProfile=$script:ObservedProfile; ProfileMismatches=$script:ProfileMismatches
    }
    throw
}

# Reproduce the exact 3,600-line prompt used for the Q8_0 128K baseline.
$lines = New-Object System.Collections.Generic.List[string]
for ($i = 1; $i -le $PromptLines; $i++) {
    $lines.Add("Module $i : service_$($i) processes requests, validates configuration, checks dependencies, records execution status and returns diagnostic information.")
}
$payload = $lines -join "`n"
$prompt = "$payload`n`nAnalyze these modules and propose ten architectural improvements with explanations."
$promptPath = Join-Path $promptDir 'prompt-3600-lines.txt'
Set-Content -LiteralPath $promptPath -Value $prompt -Encoding UTF8
$sha = [Security.Cryptography.SHA256]::Create()
try {
    $hashBytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($prompt))
    $script:PromptHash = ([BitConverter]::ToString($hashBytes)).Replace('-', '').ToLowerInvariant()
} finally { $sha.Dispose() }
if ($baseline.prompt_sha256 -and $script:PromptHash -ne [string]$baseline.prompt_sha256) {
    throw "Generated prompt SHA256 does not match the recorded Q8_0 baseline. Expected $($baseline.prompt_sha256); got $($script:PromptHash). No server restart was attempted."
}

$metadata = [pscustomobject]@{
    RunId = $runId
    Experiment = 'KV cache quantization comparison'
    StartedAt = $script:StartedAt
    Computer = $env:COMPUTERNAME
    PowerShellVersion = $PSVersionTable.PSVersion.ToString()
    ModelAlias = $alias
    ModelDirectory = $paths.ModelDirectory
    BackendPath = $paths.Server
    Port = [int]$config.Port
    ContextSize = $ContextSize
    CandidateCacheTypeK = $CacheTypeK
    CandidateCacheTypeV = $CacheTypeV
    BaselineCacheTypeK = [string]$baseline.cache_type_k
    BaselineCacheTypeV = [string]$baseline.cache_type_v
    PromptLines = $PromptLines
    PromptSHA256 = $script:PromptHash
    ExpectedBaselinePromptTokens = [int]$baseline.prompt_tokens
    MaxTokens = $MaxTokens
    Temperature = 0
    Thinking = $false
    RequestedProfile = $requestedProfile
    ObservedProfile = $script:ObservedProfile
    ProfileMismatches = $script:ProfileMismatches
    SampleIntervalSeconds = $SampleIntervalSeconds
    RequestTimeoutSeconds = $RequestTimeoutSeconds
    ConfigFileModified = $false
    OutputDirectory = $runDir
}
Save-QwenJson -Path (Join-Path $runDir 'run-metadata.json') -Value $metadata
Save-QwenJson -Path (Join-Path $runDir 'baseline-reference.json') -Value $baseline

$runStatus = 'FAIL'
try {
    if ($script:ResumeCandidate) {
        if ((Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port)) -cne $initialTicket) {
            throw "Resume refused: the managed process changed."
        }
        $resumePid = [int]($initialTicket.Split(":")[0])
        $resumeInfo = Get-QwenProcessById -ProcessId $resumePid
        if (-not (Test-QwenManagedProcess -ProcessInfo $resumeInfo -ServerPath $paths.Server -Shard1Path $paths.Shard1)) {
            throw "Resume refused: PID $resumePid is no longer verified as the managed Qwen4 server."
        }
        $resumeCommandLine = [string]$resumeInfo.CommandLine
        Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $resumePid
        $resumeBusy = Test-QwenSlotBusy
        if ($resumeBusy -isnot [bool] -or $resumeBusy) { throw 'Resume refused: idle state changed before inference.' }
        $resumeContext = Get-QwenSlotContext -CommandLine $resumeCommandLine
        if ($resumeContext -ne $ContextSize) {
            throw "Resume refused: verified process command line does not expose the expected context $ContextSize."
        }
        $candidate = [pscustomobject]@{ PID = $resumePid; Ticket = $initialTicket; SlotContext = $resumeContext; CommandLine = $resumeCommandLine; ServerLog = Get-QwenLatestLogPath }
    } else {
        $candidate = Start-QwenProfile -Label 'candidate' -ProfileCacheK $CacheTypeK -ProfileCacheV $CacheTypeV
        $script:CandidateTicket = $candidate.Ticket
        $script:ServerPid = $candidate.PID
        $script:SlotContext = $candidate.SlotContext
        try { $script:CandidateLogCopy = Copy-QwenServerLogs -Label 'candidate-startup' }
        catch { Write-RunLog "Could not copy startup log; original log remains in the package logs directory. $($_.Exception.Message)" 'WARN' }
    }
    $assessment = Get-QwenOptimizationCandidateProfile -CommandLine $candidate.CommandLine -Requested $requestedProfile
    $script:ObservedProfile = $assessment.Observed
    $script:ProfileMismatches = @($assessment.Mismatches)
    $metadata.ObservedProfile = $script:ObservedProfile
    $metadata.ProfileMismatches = $script:ProfileMismatches
    Save-QwenJson -Path (Join-Path $runDir 'run-metadata.json') -Value $metadata
    if ($script:ProfileMismatches.Count) {
        throw ('Candidate profile does not match the requested experiment: ' + ($script:ProfileMismatches -join ', '))
    }
    if ($script:ResumeCandidate) {
        # Только совпавший экспериментальный профиль разрешает автоматический откат.
        $script:CandidateTicket = $candidate.Ticket
        $script:ServerPid = $candidate.PID
        $script:SlotContext = $candidate.SlotContext
        Write-RunLog "Reusing existing Q4_0 candidate PID=$($candidate.PID); no model reload." 'PASS'
    }
    try { if (-not $script:CandidateLogCopy) { $script:CandidateLogCopy = Copy-QwenServerLogs -Label 'candidate-startup' } }
    catch { Write-RunLog "Could not copy startup log; original log remains in the package logs directory. $($_.Exception.Message)" 'WARN' }
    Add-QwenTelemetry -Stage 'candidate-ready' | Out-Null

    Write-RunLog "Sending one 128K optimization request with $PromptLines exact synthetic lines; target baseline prompt tokens=$($baseline.prompt_tokens)."
    Add-QwenTelemetry -Stage 'before-inference' | Out-Null
    $request = Invoke-QwenOptimizationRequest -Prompt $prompt
    $script:ResponseObject = $request.Response
    $script:WallSeconds = $request.WallSeconds

    Add-QwenTelemetry -Stage 'after-inference' | Out-Null
    try { $script:CandidateLogCopy = Copy-QwenServerLogs -Label 'candidate-complete' }
    catch { Write-RunLog "Could not copy completed server log; original log remains in the package logs directory. $($_.Exception.Message)" 'WARN' }
    Save-QwenJson -Path (Join-Path $runDir 'response.json') -Value $script:ResponseObject

    $runStatus = 'UNVERIFIED'
    $measurement = Measure-QwenOptimizationReply -Response $script:ResponseObject -ExpectedModel $alias -ExpectedOutputTokens $MaxTokens
    $script:PromptTokenCount = $measurement.PromptTokens
    $script:CompletionTokenCount = $measurement.CompletionTokens
    $script:PromptMs = $measurement.PromptMs
    $script:PrefillTps = $measurement.PrefillTps
    $script:DecodeMs = $measurement.DecodeMs
    $script:DecodeTps = $measurement.DecodeTps
    $runStatus = 'PASS'
    Write-RunLog "Candidate completed: prompt=$script:PromptTokenCount tokens, prefill=$script:PrefillTps tok/s, decode=$script:DecodeTps tok/s, wall=$($script:WallSeconds)s." 'PASS'
} catch {
    $script:ErrorText = $_.Exception.Message
    Write-RunLog "Candidate ${runStatus}: $($script:ErrorText)" 'ERROR'
    try { $script:CandidateLogCopy = Copy-QwenServerLogs -Label 'candidate-failed' } catch {}
}

function Invoke-QwenProfileRollback {
    if ($script:LaunchStateUnknown) {
        $script:RollbackStatus = 'SKIPPED_LAUNCH_STATE_UNKNOWN'
        Write-RunLog 'Launcher exit not confirmed. Automatic rollback skipped to avoid a second restart.' 'WARN'
        return
    }
    if (-not $script:CandidateTicket) {
        $script:RollbackStatus = 'SKIPPED_CANDIDATE_NOT_VERIFIED'
        Write-RunLog 'Automatic rollback skipped: no verified candidate instance.' 'WARN'
        return
    }
    try { $currentTicket = Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port) }
    catch { $currentTicket = $null }
    if ($currentTicket -cne $script:CandidateTicket) {
        $script:RollbackStatus = 'SKIPPED_CANDIDATE_CHANGED'
        Write-RunLog 'Automatic rollback skipped: the candidate instance is no longer current.' 'WARN'
        return
    }
    if ($KeepExperimentalServer -and $runStatus -eq 'PASS') {
        $script:RollbackStatus = 'KEPT_EXPERIMENTAL_SERVER'
        Write-RunLog 'KeepExperimentalServer was selected; Q4_0 remains active.' 'WARN'
        return
    }
    if ($script:RequestTimedOut -or ($script:RequestStarted -and -not $script:RequestCompleted)) {
        $script:RollbackStatus = 'SKIPPED_POSSIBLY_ACTIVE_REQUEST'
        Write-RunLog 'Automatic rollback skipped because the request may still be active. Inspect server status/logs before restarting.' 'WARN'
        return
    }

    # Check immediately before every automatic restart, even after a pre-request failure.
    $busy = Test-QwenSlotBusy
    if ($busy -isnot [bool] -or $busy) {
        $script:RollbackStatus = if ($busy -eq $true) { 'SKIPPED_BUSY_SLOT' } else { 'SKIPPED_SLOT_STATE_UNKNOWN' }
        Write-RunLog "Automatic rollback skipped ($script:RollbackStatus). Cannot confirm all slots idle. Check /slots before restarting." 'WARN'
        return
    }
    try {
        $rollback = Start-QwenProfile -Label 'rollback-q8_0' -ProfileCacheK 'q8_0' -ProfileCacheV 'q8_0' -ExpectedTicket $script:CandidateTicket
        $script:RollbackStatus = 'RESTORED_Q8_0'
        try { $script:RollbackLogCopy = Copy-QwenServerLogs -Label 'rollback-q8_0' }
        catch { Write-RunLog ('Q8 restored; could not copy the log: ' + $_.Exception.Message) 'WARN' }
        Write-RunLog "Restored baseline Q8_0 server at context $ContextSize (PID $($rollback.PID))." 'PASS'
    } catch {
        $script:RollbackStatus = if ($script:LaunchStateUnknown) { 'ROLLBACK_LAUNCH_STATE_UNKNOWN' } else { 'ROLLBACK_FAILED' }
        Write-RunLog "Could not restore Q8_0 automatically: $($_.Exception.Message)" 'ERROR'
    }
}

Invoke-QwenProfileRollback
$rollbackOK = $script:RollbackStatus -in @('RESTORED_Q8_0','KEPT_EXPERIMENTAL_SERVER')
$operationStatus = if ($runStatus -eq 'PASS' -and -not $rollbackOK) { 'INCOMPLETE_ROLLBACK' } else { $runStatus }

$peaks = Get-QwenTelemetryPeaks
$finalSample = $script:TelemetryRows | Where-Object { $_.Stage -eq 'after-inference' } | Select-Object -Last 1
# The bundled baseline is historical. This command runs only the candidate.
$comparisonMode = 'HISTORICAL_REFERENCE_ONLY'
$promptMatch = ($null -ne $script:PromptTokenCount -and
    $script:PromptTokenCount -eq [int]$baseline.prompt_tokens -and
    $script:PromptHash -ceq [string]$baseline.prompt_sha256)
$summary = [pscustomobject]@{
    RunId = $runId
    Status = $runStatus
    ContextSize = $ContextSize
    SlotContext = $script:SlotContext
    ServerPID = $script:ServerPid
    PromptLines = $PromptLines
    BaselineKV = "$($baseline.cache_type_k)/$($baseline.cache_type_v)"
    CandidateKV = if ($script:ObservedProfile -and $script:ObservedProfile.CacheK -and $script:ObservedProfile.CacheV) {
        "$($script:ObservedProfile.CacheK)/$($script:ObservedProfile.CacheV)"
    } else { $null }
    BaselinePromptTokens = [int]$baseline.prompt_tokens
    CandidatePromptTokens = $script:PromptTokenCount
    CandidateCompletionTokens = $script:CompletionTokenCount
    PromptTokenCountComparable = $promptMatch
    BaselinePrefillTokensPerSec = [double]$baseline.prefill_tokens_per_sec
    CandidatePrefillTokensPerSec = $script:PrefillTps
    PrefillDeltaPercent = $null
    BaselineDecodeTokensPerSec = [double]$baseline.decode_tokens_per_sec
    CandidateDecodeTokensPerSec = $script:DecodeTps
    DecodeDeltaPercent = $null
    ComparisonMode = $comparisonMode
    CandidatePromptMs = $script:PromptMs
    CandidateDecodeMs = $script:DecodeMs
    CandidateWallSeconds = $script:WallSeconds
    TelemetrySamples = $peaks.SampleCount
    MinFreeRAM_GB = $peaks.MinFreeRAM_GB
    MinGPUFree_MiB = $peaks.MinGPUFree_MiB
    PeakWorkingSet_GB = $peaks.PeakWorkingSet_GB
    PeakPrivateMemory_GB = $peaks.PeakPrivateMemory_GB
    PeakGPUUsed_MiB = $peaks.PeakGPUUsed_MiB
    BaselineFinalFreeRAM_GB = [double]$baseline.memory_final_snapshot.free_ram_gb
    CandidateFinalFreeRAM_GB = if ($finalSample) { $finalSample.FreeRAM_GB } else { $null }
    FinalFreeRAMDelta_GB = $null
    BaselineFinalGPUFree_MiB = [double]$baseline.memory_final_snapshot.gpu_free_mib
    CandidateFinalGPUFree_MiB = if ($finalSample -and $null -ne $finalSample.GPU_Free_MiB) { [double]$finalSample.GPU_Free_MiB } else { $null }
    FinalGPUFreeDelta_MiB = $null
    BaselineFinalGPUUsed_MiB = [double]$baseline.memory_final_snapshot.gpu_used_mib
    CandidateFinalGPUUsed_MiB = if ($finalSample -and $null -ne $finalSample.GPU_Used_MiB) { [double]$finalSample.GPU_Used_MiB } else { $null }
    BaselineFinalServerWorkingSet_GB = [double]$baseline.memory_final_snapshot.server_working_set_gb
    CandidateFinalServerWorkingSet_GB = if ($finalSample) { $finalSample.ServerWorkingSet_GB } else { $null }
    BaselineFinalServerPrivateMemory_GB = [double]$baseline.memory_final_snapshot.server_private_memory_gb
    CandidateFinalServerPrivateMemory_GB = if ($finalSample) { $finalSample.ServerPrivateMemory_GB } else { $null }
    BaselineFinalPagefileCurrent_MB = [double]$baseline.memory_final_snapshot.pagefile_current_mb
    CandidateFinalPagefileCurrent_MB = if ($finalSample) { $finalSample.PagefileCurrent_MB } else { $null }
    BaselineFinalPagesPerSec = [double]$baseline.memory_final_snapshot.pages_per_sec
    CandidateFinalPagesPerSec = if ($finalSample) { $finalSample.PagesPerSec } else { $null }
    RollbackStatus = $script:RollbackStatus
    Error = $script:ErrorText
    PromptSHA256 = $script:PromptHash
    CandidateServerLog = $script:CandidateLogCopy
    RollbackServerLog = $script:RollbackLogCopy
}
$summary | Export-Csv -LiteralPath $summaryCsv -NoTypeInformation -Encoding UTF8
Save-QwenJson -Path $summaryJson -Value $summary

$comparison = [pscustomobject]@{
    Baseline = $baseline
    Candidate = $summary
    Interpretation = [pscustomobject]@{
        Mode = $comparisonMode
        PerformanceComparable = $false
        MemoryFinalSnapshotComparable = $false
        MemoryPeakComparable = $false
        Reason = 'Baseline is a historical run, not a matched Q8 control for this candidate.'
        MemoryBaselineNote = 'Snapshots are descriptive only. Historical baseline has no sampled peak series.'
        QualityStatus = 'NOT_EVALUATED_BY_SYNTHETIC_PERFORMANCE_PROMPT'
        NextQualityGate = 'If Q4_0 performance is promising, run a separate long-context retrieval/needle check before adopting it.'
    }
}
Save-QwenJson -Path (Join-Path $runDir 'comparison.json') -Value $comparison

$report = @"
# Qwen4 KV-cache optimization experiment

- Operation: **$operationStatus**
- Candidate measurement: **$runStatus**
- Requested: **$CacheTypeK / $CacheTypeV**, context $ContextSize
- Observed KV: $($summary.CandidateKV); launch profile and deviations: run-metadata.json
- Historical reference: **Q8_0 / Q8_0**, not a matched control for this run
- Prompt token count: baseline $($baseline.prompt_tokens); candidate $script:PromptTokenCount
- Prompt SHA256: $($script:PromptHash)

| Metric | Historical Q8_0 reference | Candidate |
|---|---:|---:|
| Prefill | $($baseline.prefill_tokens_per_sec) tok/s | $script:PrefillTps tok/s |
| Decode | $($baseline.decode_tokens_per_sec) tok/s | $script:DecodeTps tok/s |
| Prompt time | $($baseline.prompt_ms) ms | $script:PromptMs ms |
| Decode time | $($baseline.decode_ms) ms | $script:DecodeMs ms |

## Candidate telemetry

- Samples: $($peaks.SampleCount)
- Minimum free RAM: $($peaks.MinFreeRAM_GB) GB
- Minimum free VRAM: $($peaks.MinGPUFree_MiB) MiB
- Peak process Working Set: $($peaks.PeakWorkingSet_GB) GB
- Peak process Private Memory: $($peaks.PeakPrivateMemory_GB) GB
- Peak GPU memory used: $($peaks.PeakGPUUsed_MiB) MiB
- Final free RAM: $($summary.CandidateFinalFreeRAM_GB) GB (Q8_0 baseline: $($baseline.memory_final_snapshot.free_ram_gb) GB)
- Final free VRAM: $($summary.CandidateFinalGPUFree_MiB) MiB (Q8_0 baseline: $($baseline.memory_final_snapshot.gpu_free_mib) MiB)
- Final Working Set: $($summary.CandidateFinalServerWorkingSet_GB) GB
- Final Private Memory: $($summary.CandidateFinalServerPrivateMemory_GB) GB

## Safety and interpretation

- Q8_0 baseline values are taken from the completed user-provided 128K run, not rerun.
- These measurements do not isolate the effect of KV. Use a matched Q8 control with the same model, backend, launch profile, prompt, output budget and cache conditions.
- Memory snapshots are descriptive. Candidate min/peak values are sampled every $SampleIntervalSeconds seconds; the baseline has no historical peak series.
- The synthetic performance prompt does not establish model quality under Q4_0. A separate long-context retrieval check is required before adopting Q4_0.
- Config file was not edited. Rollback status: **$($script:RollbackStatus)**.

Error: $($script:ErrorText)
"@
Set-Content -LiteralPath (Join-Path $runDir 'report.md') -Value $report -Encoding UTF8

$finishedMetadata = [pscustomobject]@{
    RunId = $runId
    StartedAt = $script:StartedAt
    FinishedAt = (Get-Date).ToString('o')
    Status = $operationStatus
    MeasurementStatus = $runStatus
    CandidateKV = $summary.CandidateKV
    ContextSize = $script:SlotContext
    PromptSHA256 = $script:PromptHash
    PromptTokens = $script:PromptTokenCount
    RollbackStatus = $script:RollbackStatus
    ConfigFileModified = $false
    OutputDirectory = $runDir
}
Save-QwenJson -Path (Join-Path $runDir 'completion.json') -Value $finishedMetadata

Write-Host ""
Write-QwenConsoleLine "Optimization experiment: $operationStatus (measurement: $runStatus)"
Write-QwenConsoleLine "  Candidate KV:  $CacheTypeK / $CacheTypeV"
Write-QwenConsoleLine "  Context:       $ContextSize"
Write-QwenConsoleLine "  Prompt tokens: $script:PromptTokenCount (baseline $($baseline.prompt_tokens))"
Write-QwenConsoleLine "  Prefill:       $script:PrefillTps tok/s (historical $($baseline.prefill_tokens_per_sec))"
Write-QwenConsoleLine "  Decode:        $script:DecodeTps tok/s (historical $($baseline.decode_tokens_per_sec))"
Write-Host "  Comparison:    historical reference only; no matched control."
Write-QwenConsoleLine "  Rollback:      $script:RollbackStatus"
Write-Host "  Results:       $runDir"
if ($script:ErrorText) { Write-QwenConsoleLine "  Error:         $script:ErrorText" }
if ($runStatus -ne 'PASS') { exit 1 }
if (-not $rollbackOK) { exit 2 }
