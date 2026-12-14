[CmdletBinding()]
param(
    [ValidateSet('Matrix', 'CaptureCurrent', 'CaptureLatest')]
    [string]$Mode = 'Matrix',

    [int[]]$Contexts = @(16384, 32768, 65536, 131072),
    [string]$ContextsCsv = '',

    [ValidateRange(0.50, 0.95)]
    [double]$PromptUtilization = 0.82,

    [ValidateRange(1.0, 100.0)]
    [double]$TokensPerLine = 29.5,

    [ValidateRange(1, 4096)]
    [int]$MaxTokens = 192,

    [ValidateRange(1, 60)]
    [int]$SampleIntervalSeconds = 5,

    [ValidateRange(60, 14400)]
    [int]$RequestTimeoutSeconds = 3600,

    [ValidateRange(60, 14400)]
    [int]$CaptureTimeoutSeconds = 7200,

    [switch]$TakeOverRunningServer
)

$ErrorActionPreference = 'Stop'
if ($PSBoundParameters.ContainsKey('ContextsCsv')) {
    if ($Mode -ne 'Matrix' -or $PSBoundParameters.ContainsKey('Contexts') -or $ContextsCsv -notmatch '^\d{1,7}(,\d{1,7})*$') {
        throw 'ContextsCsv requires Matrix mode and a comma-separated list; do not combine with Contexts.'
    }
    $Contexts = [int[]]($ContextsCsv.Split(','))
}
. (Join-Path $PSScriptRoot '..\core\common.ps1')
. (Join-Path $PSScriptRoot '..\core\lifecycle.ps1')
. (Join-Path $PSScriptRoot '..\core\backend_preflight.ps1')
. (Join-Path $PSScriptRoot '..\core\server_profile.ps1')
. (Join-Path $PSScriptRoot 'benchmark-timing.ps1')

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$apiKey = Get-QwenApiKey -Config $config -Paths $paths
$baseUri = "http://$($config.Host):$([int]$config.Port)"
$apiUri = "$baseUri/v1"
$alias = [string]$config.ModelAlias
$startScript = Join-Path $paths.ProjectRoot 'management\server\start-qwen4-abliterated.ps1'

if (-not (Test-Path -LiteralPath $startScript -PathType Leaf)) {
    throw "Start script not found: $startScript"
}
if ($config.UseApiKey -and [string]::IsNullOrWhiteSpace($apiKey)) {
    throw "API key is missing: $($paths.KeyFile)"
}

$runRoot = $paths.BenchmarkDirectory
$runId = '{0}-{1}' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $Mode.ToLowerInvariant()
$runDir = Join-Path $runRoot $runId
$promptDir = Join-Path $runDir 'prompts'
$serverLogDir = Join-Path $runDir 'server-logs'
New-Item -ItemType Directory -Force -Path $promptDir, $serverLogDir | Out-Null

$runLog = Join-Path $runDir 'runner.log'
$telemetryCsv = Join-Path $runDir 'telemetry.csv'
$summaryCsv = Join-Path $runDir 'summary.csv'
$summaryJson = Join-Path $runDir 'summary.json'
$script:TelemetryRows = New-Object System.Collections.ArrayList
$script:SummaryRows = New-Object System.Collections.ArrayList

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

function Test-QwenPortListeningLocal {
    param([int]$Port)
    $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    return [bool](@($listeners | Where-Object { $_.Port -eq $Port }).Count -gt 0)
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

function Get-QwenLatestLogPath {
    if (-not (Test-Path -LiteralPath $paths.LatestLogFile -PathType Leaf)) { return $null }
    $candidate = (Get-Content -LiteralPath $paths.LatestLogFile -Raw).Trim()
    if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    return $null
}

function Get-QwenTelemetry {
    param(
        [int]$ContextSize,
        [string]$Stage,
        [int]$PromptLines = 0
    )

    $now = (Get-Date).ToString('o')
    $totalRam = $null; $freeRam = $null
    $commit = $null; $commitLimit = $null; $pagesPerSec = $null
    $pagefileCurrent = $null; $pagefileAllocated = $null; $pagefilePeak = $null
    $workingSet = $null; $privateMemory = $null; $serverPid = Get-QwenPidFromFile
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
        $gpuLines = @(& nvidia-smi --query-gpu=name,memory.total,memory.used,memory.free,utilization.gpu --format=csv,noheader,nounits 2>$null)
        if ($LASTEXITCODE -eq 0 -and $gpuLines.Count -gt 0) {
            $parts = ([string]$gpuLines[0]).Split(',')
            if ($parts.Count -ge 5) {
                $gpuName = $parts[0].Trim()
                $gpuTotal = $parts[1].Trim()
                $gpuUsed = $parts[2].Trim()
                $gpuFree = $parts[3].Trim()
                $gpuUtil = $parts[4].Trim()
            }
        }
    } catch {}

    [pscustomobject]@{
        Timestamp = $now
        Stage = $Stage
        ContextSize = $ContextSize
        PromptLines = $PromptLines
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
        ServerPrivate_GB = $privateMemory
        GPUName = $gpuName
        GPU_Total_MiB = $gpuTotal
        GPU_Used_MiB = $gpuUsed
        GPU_Free_MiB = $gpuFree
        GPU_Utilization_pct = $gpuUtil
    }
}

function Add-QwenTelemetry {
    param(
        [int]$ContextSize,
        [string]$Stage,
        [int]$PromptLines = 0
    )
    $row = Get-QwenTelemetry -ContextSize $ContextSize -Stage $Stage -PromptLines $PromptLines
    $null = $script:TelemetryRows.Add($row)
    if (Test-Path -LiteralPath $telemetryCsv) {
        $row | Export-Csv -LiteralPath $telemetryCsv -NoTypeInformation -Append -Encoding UTF8
    } else {
        $row | Export-Csv -LiteralPath $telemetryCsv -NoTypeInformation -Encoding UTF8
    }
    return $row
}

function Get-QwenBenchmarkMeasurement {
    param($Response, [string]$Model, [int]$OutputLimit, [int]$RequestedContext, [int]$ActualContext)
    function Get-ResponseField($Object, [string]$Name) {
        if ($null -eq $Object) { return }
        $prop = $Object.PSObject.Properties[$Name]
        if ($prop) { return ,$prop.Value }
    }
    # Отсутствие необязательных полей допустимо. Невалидный ответ не должен
    # ронять StrictMode или выдавать чужой/недостоверный замер за успешный.
    $returnedModel = Get-ResponseField $Response 'model'
    if ($returnedModel -isnot [string] -or $returnedModel -cne $Model -or $RequestedContext -ne $ActualContext) { return }
    $choices = Get-ResponseField $Response 'choices'
    if ($choices -isnot [array] -or $choices.Count -ne 1 -or $choices[0] -is [array]) { return }
    $finish = Get-ResponseField $choices[0] 'finish_reason'
    if ($finish -isnot [string] -or $finish -cnotin @('stop','length')) { return }
    $message = Get-ResponseField $choices[0] 'message'
    if ($message -is [array]) { return }
    $role = Get-ResponseField $message 'role'
    $content = Get-ResponseField $message 'content'
    $calls = Get-ResponseField $message 'tool_calls'
    if ($role -isnot [string] -or $role -cne 'assistant' -or
            $content -isnot [string] -or [string]::IsNullOrWhiteSpace($content) -or
            ($null -ne $calls -and ($calls -isnot [array] -or $calls.Count -ne 0))) { return }
    $usage = Get-ResponseField $Response 'usage'
    $prompt = Get-ResponseField $usage 'prompt_tokens'
    $completion = Get-ResponseField $usage 'completion_tokens'
    if (($prompt -isnot [int] -and $prompt -isnot [long]) -or
            ($completion -isnot [int] -and $completion -isnot [long]) -or $prompt -le 0 -or
            $completion -le 0 -or $completion -gt $OutputLimit -or $prompt -gt ($ActualContext - $completion)) { return }
    $details = Get-ResponseField $usage 'prompt_tokens_details'
    if ($null -ne $details -and $details.PSObject.Properties['cached_tokens']) {
        $cached = Get-ResponseField $details 'cached_tokens'
        if (($cached -isnot [int] -and $cached -isnot [long]) -or $cached -ne 0) { return }
    }
    $timings = Get-ResponseField $Response 'timings'
    foreach ($field in 'prompt_ms','prompt_per_second','predicted_ms','predicted_per_second') {
        $value = Get-ResponseField $timings $field
        if (($value -isnot [double] -and $value -isnot [int] -and $value -isnot [long] -and $value -isnot [decimal]) -or
            -not ([double]$value -gt 0) -or [double]::IsInfinity($value)) { return }
    }
    foreach ($counter in @(@{Name='predicted_n'; Value=$completion}, @{Name='cache_n'; Value=0}, @{Name='prompt_n'; Value=$prompt})) {
        if ($timings.PSObject.Properties[$counter.Name]) {
            $count = Get-ResponseField $timings $counter.Name
            if (($count -isnot [int] -and $count -isnot [long]) -or $count -ne $counter.Value) { return }
        }
    }
    return [pscustomobject]@{
        PromptTokens=$prompt; CompletionTokens=$completion; PromptMs=$timings.prompt_ms; Prefill=$timings.prompt_per_second
        DecodeMs=$timings.predicted_ms; Decode=$timings.predicted_per_second
    }
}

function Add-QwenSummary {
    param($Row)
    $null = $script:SummaryRows.Add($Row)
    if (Test-Path -LiteralPath $summaryCsv) {
        $Row | Export-Csv -LiteralPath $summaryCsv -NoTypeInformation -Append -Encoding UTF8
    } else {
        $Row | Export-Csv -LiteralPath $summaryCsv -NoTypeInformation -Encoding UTF8
    }
    $script:SummaryRows | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $summaryJson -Encoding UTF8
}

function Assert-QwenCaptureSource {
    param(
        [int]$ExpectedPid,
        [long]$ExpectedProcessStartTicks,
        [string]$ExpectedLogPath,
        [long]$ExpectedLogCreationTicks,
        $Cursor
    )
    $currentManaged = Get-QwenManagedServer
    if (-not $currentManaged -or $currentManaged.PID -ne $ExpectedPid) {
        throw 'The managed Qwen4 process changed while benchmark capture was active.'
    }
    $process = Get-Process -Id $ExpectedPid -ErrorAction Stop
    if ($process.StartTime.ToUniversalTime().Ticks -ne $ExpectedProcessStartTicks) {
        throw 'The Qwen4 process instance changed while benchmark capture was active.'
    }
    $currentLog = Get-QwenLatestLogPath
    if (-not $currentLog -or -not [string]::Equals([IO.Path]::GetFullPath($currentLog), [IO.Path]::GetFullPath($ExpectedLogPath), [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The server log path changed while benchmark capture was active.'
    }
    $item = Get-Item -LiteralPath $ExpectedLogPath -ErrorAction Stop
    if ($item.CreationTimeUtc.Ticks -ne $ExpectedLogCreationTicks) {
        throw 'The server log file was replaced while benchmark capture was active.'
    }
    if ($Cursor -and $item.Length -lt $Cursor.Offset) {
        throw 'The server log was truncated while benchmark capture was active.'
    }
}

function Get-QwenSlotContext {
    try {
        $slots = Invoke-QwenApi -Uri "$baseUri/slots" -ApiKey $apiKey -TimeoutSec 8
        return Get-QwenSlotContextValue -Response $slots
    } catch {}
    return $null
}

function Copy-QwenServerLogs {
    param([string]$Label)
    $errPath = Get-QwenLatestLogPath
    if (-not $errPath) { return $null }
    $safeLabel = $Label -replace '[^a-zA-Z0-9_-]', '_'
    $destErr = Join-Path $serverLogDir "server-$safeLabel.err.log"
    Copy-QwenTimingLogEvidence -SourcePath $errPath -DestinationPath $destErr | Out-Null
    $outPath = $errPath -replace '\.err\.log$', '.out.log'
    if (Test-Path -LiteralPath $outPath -PathType Leaf) {
        Copy-QwenTimingLogEvidence -SourcePath $outPath `
            -DestinationPath (Join-Path $serverLogDir "server-$safeLabel.out.log") | Out-Null
    }
    return $destErr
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

function Start-QwenForContext {
    param([int]$ContextSize, [string]$ExpectedTicket)
    $hostExe = Get-QwenPowerShellExe
    $stdout = Join-Path $runDir "start-$ContextSize.stdout.log"
    $stderr = Join-Path $runDir "start-$ContextSize.stderr.log"
    $argParts = @(
        '-NoProfile',
        '-ExecutionPolicy', 'Bypass',
        '-File', (Quote-QwenArgument $startScript),
        '-ContextSize', [string]$ContextSize, '-Port', [string]$config.Port,
        '-MenuStartTicket', $ExpectedTicket, '-RequireIdleForRestart', '-EmitLaunchIdentity'
    )
    if ($ExpectedTicket -ne 'stopped') { $argParts += '-Restart' }
    $argLine = ($argParts | ForEach-Object {
        if ($_ -match '^".*"$') { $_ } elseif ($_ -match '\s') { Quote-QwenArgument ([string]$_) } else { [string]$_ }
    }) -join ' '

    Write-RunLog "Starting/restarting managed server for context $ContextSize."
    $startupTimeoutSeconds = [int]$config.StartupTimeoutSeconds
    $wrapperTimeout = Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds $startupTimeoutSeconds
    $child = Start-Process -FilePath $hostExe -ArgumentList $argLine -PassThru `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden
    try {
        # Windows PowerShell 5.1 needs the handle retained to read ExitCode after exit.
        $null = $child.Handle
        # Only wait for PowerShell. Its server must survive the launcher.
        if (-not $child.WaitForExit($wrapperTimeout * 1000)) {
            throw "Launcher PID $($child.Id) still active after $wrapperTimeout seconds. Inspect $stdout and $stderr before retrying."
        }
        $launcherCode = $child.ExitCode
    } finally { $child.Dispose() }
    if ($launcherCode -ne 0) {
        $tail = @()
        if (Test-Path -LiteralPath $stderr) { $tail += Get-Content -LiteralPath $stderr -Tail 40 }
        if (Test-Path -LiteralPath $stdout) { $tail += Get-Content -LiteralPath $stdout -Tail 40 }
        throw "Start script failed for context $ContextSize (exit $launcherCode). $($tail -join ' | ')"
    }

    $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
    $ready = $false
    while ((Get-Date) -lt $deadline) {
        try {
            $health = Invoke-QwenApi -Uri "$baseUri/health" -ApiKey $apiKey -TimeoutSec 5
            if ($health.status -eq 'ok') { $ready = $true; break }
        } catch {}
        Start-Sleep -Seconds 3
    }
    if (-not $ready) { throw "Server did not become healthy within $StartupTimeoutSeconds seconds for context $ContextSize." }

    $ticket = Get-QwenLaunchReceipt -LogPath $stdout -Paths $paths -Port ([int]$config.Port)
    $slotContext = Get-QwenSlotContext
    if ($slotContext -ne $ContextSize) { throw 'The launched server does not expose the requested slot context.' }
    Write-RunLog "Server ready. Requested context=$ContextSize; slot context=$slotContext."
    return [pscustomobject]@{
        SlotContext = $slotContext
        StartupStdout = $stdout
        StartupStderr = $stderr
        ServerLog = Get-QwenLatestLogPath
        PID = [int]($ticket.Split(":")[0])
        Ticket = $ticket
    }
}

function Invoke-QwenBenchmarkRequest {
    param(
        [string]$Prompt,
        [int]$ContextSize,
        [int]$PromptLines
    )

    $body = @{
        model = $alias
        messages = @(@{ role = 'user'; content = $Prompt })
        temperature = 0
        max_tokens = $MaxTokens
        stream = $false
        cache_prompt = $false
        chat_template_kwargs = @{
            enable_thinking = $false
            reasoning_effort = 'off'
        }
    }
    $jsonBody = $body | ConvertTo-Json -Depth 30 -Compress
    $requestUri = "$apiUri/chat/completions"
    $timeout = $RequestTimeoutSeconds

    $job = Start-Job -ArgumentList $requestUri, $apiKey, $jsonBody, $timeout -ScriptBlock {
        param($Uri, $Key, $JsonBody, $Timeout)
        $headers = @{}
        if (-not [string]::IsNullOrWhiteSpace([string]$Key)) {
            $headers['Authorization'] = "Bearer $Key"
        }
        try {
            $response = Invoke-RestMethod -Uri $Uri -Method Post -Headers $headers `
                -ContentType 'application/json' -Body $JsonBody -TimeoutSec $Timeout -MaximumRedirection 0
            [pscustomobject]@{
                Success = $true
                ResponseJson = ($response | ConvertTo-Json -Depth 50 -Compress)
                Error = $null
            }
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
            [pscustomobject]@{
                Success = $false
                ResponseJson = $responseText
                Error = $_.Exception.Message
            }
        }
    }

    $clock = [Diagnostics.Stopwatch]::StartNew()
    $jobResult = $null
    try {
        while ($job.State -eq 'NotStarted' -or $job.State -eq 'Running') {
            Add-QwenTelemetry -ContextSize $ContextSize -Stage 'inference' -PromptLines $PromptLines | Out-Null
            if ($clock.Elapsed.TotalSeconds -gt ($RequestTimeoutSeconds + 30)) {
                Stop-Job -Job $job -ErrorAction SilentlyContinue
                throw "API request exceeded $RequestTimeoutSeconds seconds."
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

    $responseObject = $jobResult.ResponseJson | ConvertFrom-Json
    [pscustomobject]@{
        Response = $responseObject
        WallSeconds = [math]::Round($clock.Elapsed.TotalSeconds, 2)
    }
}

function Get-QwenPeakTelemetry {
    param([int]$ContextSize, [string]$Stage)
    if ($Stage -eq 'inference') {
        $samples = @($script:TelemetryRows | Where-Object { $_.ContextSize -eq $ContextSize -and $_.Stage -in @('before-inference', 'inference', 'after-inference') })
    } else {
        $samples = @($script:TelemetryRows | Where-Object { $_.ContextSize -eq $ContextSize -and $_.Stage -eq $Stage })
    }
    $freeRamValues = @($samples | Where-Object { $null -ne $_.FreeRAM_GB } | ForEach-Object { [double]$_.FreeRAM_GB })
    $gpuFreeValues = @($samples | Where-Object { $null -ne $_.GPU_Free_MiB } | ForEach-Object { [double]$_.GPU_Free_MiB })
    $wsValues = @($samples | Where-Object { $null -ne $_.ServerWorkingSet_GB } | ForEach-Object { [double]$_.ServerWorkingSet_GB })
    $privateValues = @($samples | Where-Object { $null -ne $_.ServerPrivate_GB } | ForEach-Object { [double]$_.ServerPrivate_GB })
    $gpuUsedValues = @($samples | Where-Object { $null -ne $_.GPU_Used_MiB } | ForEach-Object { [double]$_.GPU_Used_MiB })
    [pscustomobject]@{
        SampleCount = $samples.Count
        MinFreeRAM_GB = if ($freeRamValues.Count) { ($freeRamValues | Measure-Object -Minimum).Minimum } else { $null }
        MinGPUFree_MiB = if ($gpuFreeValues.Count) { ($gpuFreeValues | Measure-Object -Minimum).Minimum } else { $null }
        PeakWorkingSet_GB = if ($wsValues.Count) { ($wsValues | Measure-Object -Maximum).Maximum } else { $null }
        PeakPrivateMemory_GB = if ($privateValues.Count) { ($privateValues | Measure-Object -Maximum).Maximum } else { $null }
        PeakGPUUsed_MiB = if ($gpuUsedValues.Count) { ($gpuUsedValues | Measure-Object -Maximum).Maximum } else { $null }
    }
}

function Save-QwenRunMetadata {
    param([string]$RunMode, [object[]]$RunContexts)
    $metadata = [pscustomobject]@{
        RunId = $runId
        Mode = $RunMode
        StartedAt = $script:RunStartedAt
        FinishedAt = (Get-Date).ToString('o')
        Computer = $env:COMPUTERNAME
        PowerShellVersion = $PSVersionTable.PSVersion.ToString()
        ModelAlias = $alias
        BackendPath = $paths.Server
        ModelDirectory = $paths.ModelDirectory
        Port = [int]$config.Port
        CacheTypeK = [string]$config.CacheTypeK
        CacheTypeV = [string]$config.CacheTypeV
        FitMode = [string]$config.FitMode
        LoadMode = [string]$config.LoadMode
        LazyMode = [string]$config.LazyMode
        BatchSize = [int]$config.BatchSize
        UBatchSize = [int]$config.UBatchSize
        Threads = [int]$config.Threads
        PromptUtilization = $PromptUtilization
        TokensPerLineEstimate = $TokensPerLine
        MaxTokens = $MaxTokens
        SampleIntervalSeconds = $SampleIntervalSeconds
        Contexts = @($RunContexts)
        OutputDirectory = $runDir
    }
    if ($RunMode -in @('CaptureCurrent','CaptureLatest')) {
        $metadata.ModelAlias = $captureProfile.Alias
        $metadata.Port = [int]$captureProfile.Port
        $metadata.CacheTypeK = $captureProfile.CacheK
        $metadata.CacheTypeV = $captureProfile.CacheV
        $metadata.FitMode = $captureProfile.Fit
        $metadata.LoadMode = $captureProfile.LoadMode
        $metadata.LazyMode = $captureProfile.LazyMode
        $metadata.BatchSize = [int]$captureProfile.Batch
        $metadata.UBatchSize = [int]$captureProfile.UBatch
        $metadata.Threads = [int]$captureProfile.Threads
        $metadata | Add-Member -NotePropertyName LaunchProfile -NotePropertyValue $captureProfile
    }
    $metadata | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath (Join-Path $runDir 'run-metadata.json') -Encoding UTF8
}

$script:RunStartedAt = (Get-Date).ToString('o')
Write-RunLog "Mode=$Mode; output=$runDir"
if ($Mode -in @('CaptureCurrent','CaptureLatest')) {
    $managed = Get-QwenManagedServer
    if (-not $managed) { throw 'Capture requires a verified managed Qwen4 process.' }
    $captureProfile = Get-QwenLaunchProfile -CommandLine $managed.ProcessInfo.CommandLine
    $baseUri = "http://$($config.Host):$([int]$captureProfile.Port)"
    $apiUri = "$baseUri/v1"
    $alias = $captureProfile.Alias
    Write-RunLog "Model=$alias; endpoint=$apiUri; KV=$($captureProfile.CacheK)/$($captureProfile.CacheV); B/U=$($captureProfile.Batch)/$($captureProfile.UBatch)"
} else {
    Write-RunLog "Model=$alias; endpoint=$apiUri; KV=$($config.CacheTypeK)/$($config.CacheTypeV); fit=$($config.FitMode); mmap=$($config.LoadMode); lazy=$($config.LazyMode)."
}

if ($Mode -eq 'CaptureLatest') {
    $logPath = Get-QwenLatestLogPath
    if (-not $logPath) { throw 'latest-log.txt does not point to an existing server log.' }
    $process = Get-Process -Id $managed.PID -ErrorAction Stop
    $processStartTicks = $process.StartTime.ToUniversalTime().Ticks
    $logCreationTicks = (Get-Item -LiteralPath $logPath -ErrorAction Stop).CreationTimeUtc.Ticks
    Assert-QwenCaptureSource -ExpectedPid $managed.PID -ExpectedProcessStartTicks $processStartTicks -ExpectedLogPath $logPath -ExpectedLogCreationTicks $logCreationTicks
    $pairs = @(Get-QwenTimingPairsFromFile -LogPath $logPath)
    if ($pairs.Count -eq 0) {
        throw 'The latest server log does not contain a complete prompt/decode timing pair yet. Use -Mode CaptureCurrent while inference is running.'
    }
    $pair = $pairs[-1]
    Assert-QwenCaptureSource -ExpectedPid $managed.PID -ExpectedProcessStartTicks $processStartTicks -ExpectedLogPath $logPath -ExpectedLogCreationTicks $logCreationTicks

    $slotContext = Get-QwenSlotContext
    $promptTiming = $pair.PromptTiming
    $decodeTiming = $pair.DecodeTiming
    Add-QwenTelemetry -ContextSize ([int]$slotContext) -Stage 'capture-latest' | Out-Null
    $copiedLog = $null
    try { $copiedLog = Copy-QwenServerLogs -Label 'capture-latest' } catch { Write-RunLog "Could not copy the open server log; original remains at $logPath. $($_.Exception.Message)" 'WARN' }
    $peaks = Get-QwenPeakTelemetry -ContextSize ([int]$slotContext) -Stage 'capture-latest'

    $row = [pscustomobject]@{
        RunId = $runId
        Mode = 'CaptureLatest'
        Status = 'CAPTURED_LATEST'
        ContextRequested = $slotContext
        SlotContext = $slotContext
        PromptLines = $null
        PromptTargetTokens = $null
        PromptTokens = if ($promptTiming) { $promptTiming.Tokens } else { $null }
        CompletionTokens = if ($decodeTiming) { $decodeTiming.Tokens } else { $null }
        SlotId = $pair.SlotId
        TaskId = $pair.TaskId
        PromptMs = if ($promptTiming) { $promptTiming.Milliseconds } else { $null }
        PrefillTokensPerSec = if ($promptTiming) { $promptTiming.TokensPerSecond } else { $null }
        DecodeMs = if ($decodeTiming) { $decodeTiming.Milliseconds } else { $null }
        DecodeTokensPerSec = if ($decodeTiming) { $decodeTiming.TokensPerSecond } else { $null }
        CaptureWaitSeconds = 0
        WallSeconds = $null
        TelemetrySamples = $peaks.SampleCount
        MinFreeRAM_GB = $peaks.MinFreeRAM_GB
        MinGPUFree_MiB = $peaks.MinGPUFree_MiB
        PeakWorkingSet_GB = $peaks.PeakWorkingSet_GB
        PeakPrivateMemory_GB = $peaks.PeakPrivateMemory_GB
        PeakGPUUsed_MiB = $peaks.PeakGPUUsed_MiB
        ServerPID = $managed.PID
        ServerLog = $copiedLog
        Error = 'Only a final snapshot was collected; historical peak telemetry was not sampled during inference.'
    }
    Add-QwenSummary -Row $row
    Set-Content -LiteralPath (Join-Path $runDir 'timing-lines.txt') -Value (@($pair.PromptLine, $pair.DecodeLine) -join "`r`n") -Encoding UTF8
    Save-QwenRunMetadata -RunMode $Mode -RunContexts @($slotContext)
    Write-RunLog "Captured latest completed timing pair: prompt=$($row.PromptTokens) tokens at $($row.PrefillTokensPerSec) tok/s; decode=$($row.CompletionTokens) tokens at $($row.DecodeTokensPerSec) tok/s." 'PASS'
    Write-QwenConsoleLine "`nLatest timing pair saved to: $runDir"
    exit 0
}

if ($Mode -eq 'CaptureCurrent') {
    $logPath = Get-QwenLatestLogPath
    if (-not $logPath) { throw 'latest-log.txt does not point to an existing server log.' }

    $process = Get-Process -Id $managed.PID -ErrorAction Stop
    $processStartTicks = $process.StartTime.ToUniversalTime().Ticks
    $logCreationTicks = (Get-Item -LiteralPath $logPath -ErrorAction Stop).CreationTimeUtc.Ticks
    Assert-QwenCaptureSource -ExpectedPid $managed.PID -ExpectedProcessStartTicks $processStartTicks -ExpectedLogPath $logPath -ExpectedLogCreationTicks $logCreationTicks
    $cursor = New-QwenTimingCursor -LogPath $logPath
    $slotContext = Get-QwenSlotContext
    Write-RunLog 'Waiting for a complete prompt/decode pair from one slot and task.'

    Add-QwenTelemetry -ContextSize ([int]$slotContext) -Stage 'capture-current' | Out-Null
    $captureClock = [Diagnostics.Stopwatch]::StartNew()
    $capturedPair = $null
    while ($captureClock.Elapsed.TotalSeconds -lt $CaptureTimeoutSeconds) {
        Assert-QwenCaptureSource -ExpectedPid $managed.PID -ExpectedProcessStartTicks $processStartTicks -ExpectedLogPath $logPath -ExpectedLogCreationTicks $logCreationTicks -Cursor $cursor
        Start-Sleep -Seconds $SampleIntervalSeconds
        Add-QwenTelemetry -ContextSize ([int]$slotContext) -Stage 'capture-current' | Out-Null
        Assert-QwenCaptureSource -ExpectedPid $managed.PID -ExpectedProcessStartTicks $processStartTicks -ExpectedLogPath $logPath -ExpectedLogCreationTicks $logCreationTicks -Cursor $cursor
        $newPairs = @(Read-QwenTimingCursor -Cursor $cursor)
        if ($newPairs.Count -gt 0) {
            # Keep the first newly completed pair in event order, even when several
            # requests finish between polls. Never reread a moving tail after this.
            $capturedPair = $newPairs[0]
            break
        }
    }
    $captureClock.Stop()
    if (-not $capturedPair) { throw "Timed out after $CaptureTimeoutSeconds seconds waiting for the active request to finish. Partial telemetry is saved in $runDir." }

    Assert-QwenCaptureSource -ExpectedPid $managed.PID -ExpectedProcessStartTicks $processStartTicks -ExpectedLogPath $logPath -ExpectedLogCreationTicks $logCreationTicks -Cursor $cursor
    $promptTiming = $capturedPair.PromptTiming
    $decodeTiming = $capturedPair.DecodeTiming
    Add-QwenTelemetry -ContextSize ([int]$slotContext) -Stage 'capture-current-final' | Out-Null
    $copiedLog = $null
    try { $copiedLog = Copy-QwenServerLogs -Label 'capture-current' } catch { Write-RunLog "Could not copy the open server log; original remains at $logPath. $($_.Exception.Message)" 'WARN' }
    $peaks = Get-QwenPeakTelemetry -ContextSize ([int]$slotContext) -Stage 'capture-current'

    $row = [pscustomobject]@{
        RunId = $runId
        Mode = 'CaptureCurrent'
        Status = 'CAPTURED'
        ContextRequested = $slotContext
        SlotContext = $slotContext
        PromptLines = $null
        PromptTargetTokens = $null
        PromptTokens = if ($promptTiming) { $promptTiming.Tokens } else { $null }
        CompletionTokens = if ($decodeTiming) { $decodeTiming.Tokens } else { $null }
        SlotId = $capturedPair.SlotId
        TaskId = $capturedPair.TaskId
        PromptMs = if ($promptTiming) { $promptTiming.Milliseconds } else { $null }
        PrefillTokensPerSec = if ($promptTiming) { $promptTiming.TokensPerSecond } else { $null }
        DecodeMs = if ($decodeTiming) { $decodeTiming.Milliseconds } else { $null }
        DecodeTokensPerSec = if ($decodeTiming) { $decodeTiming.TokensPerSecond } else { $null }
        CaptureWaitSeconds = [math]::Round($captureClock.Elapsed.TotalSeconds, 2)
        WallSeconds = $null
        TelemetrySamples = $peaks.SampleCount
        MinFreeRAM_GB = $peaks.MinFreeRAM_GB
        MinGPUFree_MiB = $peaks.MinGPUFree_MiB
        PeakWorkingSet_GB = $peaks.PeakWorkingSet_GB
        PeakPrivateMemory_GB = $peaks.PeakPrivateMemory_GB
        PeakGPUUsed_MiB = $peaks.PeakGPUUsed_MiB
        ServerPID = $managed.PID
        ServerLog = $copiedLog
        Error = $null
    }
    Add-QwenSummary -Row $row
    $timingText = @($capturedPair.PromptLine, $capturedPair.DecodeLine) -join "`r`n"
    Set-Content -LiteralPath (Join-Path $runDir 'timing-lines.txt') -Value $timingText -Encoding UTF8
    Save-QwenRunMetadata -RunMode $Mode -RunContexts @($slotContext)
    Write-RunLog "Captured current request: prompt=$($row.PromptTokens) tokens at $($row.PrefillTokensPerSec) tok/s; decode=$($row.CompletionTokens) tokens at $($row.DecodeTokensPerSec) tok/s."
    Write-RunLog "Capture complete. Results: $runDir" 'PASS'
    Write-QwenConsoleLine "`nCapture complete. Results saved to: $runDir"
    exit 0
}

# Matrix mode: refuse to interrupt a running server unless the caller explicitly opts in.
$expectedTicket = Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port)
$existingManaged = Get-QwenManagedServer
if (($expectedTicket -eq "stopped") -ne (-not $existingManaged) -or
    ($existingManaged -and [int]($expectedTicket.Split(":")[0]) -ne $existingManaged.PID)) {
    throw "Managed server changed during preflight. Run the operation again."
}
$portBusy = Test-QwenPortListeningLocal -Port ([int]$config.Port)
if ($existingManaged -and -not $TakeOverRunningServer) {
    throw "Managed Qwen4 server is already running (PID $($existingManaged.PID)). The current request will not be interrupted. Use -Mode CaptureCurrent in a second PowerShell window, or after the request finishes rerun with -TakeOverRunningServer."
}
if ($portBusy -and -not $existingManaged) {
    throw "Port $($config.Port) is occupied by a process that is not verified as this Qwen4 package. Refusing to touch it."
}
if ($existingManaged -and $TakeOverRunningServer) {
    Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $existingManaged.PID
    Assert-QwenSlotsIdle -BaseUri $baseUri -ApiKey $apiKey
    Write-RunLog "Explicit takeover accepted for managed PID $($existingManaged.PID). The next start will restart it." 'WARN'
}

foreach ($ctx in $Contexts) {
    if ($ctx -lt 4096 -or $ctx -gt 1048576) {
        Write-RunLog "Skipping invalid context value $ctx." 'WARN'
        continue
    }
}
$validContexts = @($Contexts | Where-Object { $_ -ge 4096 -and $_ -le 1048576 } | Select-Object -Unique | Sort-Object)
if ($validContexts.Count -eq 0) { throw 'No valid context sizes were supplied.' }
Save-QwenRunMetadata -RunMode $Mode -RunContexts $validContexts

$abortRemaining = $false
foreach ($contextSize in $validContexts) {
    if ($abortRemaining) { break }
    $status = 'FAIL'
    $errorText = $null
    $slotContext = $null
    $promptLines = 0
    $promptTargetTokens = [int][math]::Floor($contextSize * $PromptUtilization)
    $promptFile = $null
    $promptHash = $null
    $serverLogCopy = $null
    $wallSeconds = $null
    $responseObject = $null
    $promptTokens = $null
    $completionTokens = $null
    $promptMs = $null
    $prefillTps = $null
    $decodeMs = $null
    $decodeTps = $null
    $pidValue = $null

    try {
        Write-RunLog "===== CONTEXT $contextSize ====="
        $serverInfo = Start-QwenForContext -ContextSize $contextSize -ExpectedTicket $expectedTicket
        $expectedTicket = $serverInfo.Ticket
        $slotContext = $serverInfo.SlotContext
        $pidValue = $serverInfo.PID
        Add-QwenTelemetry -ContextSize $contextSize -Stage 'server-ready' | Out-Null

        $promptLines = [int][math]::Ceiling($promptTargetTokens / $TokensPerLine)
        $lines = New-Object System.Collections.Generic.List[string]
        for ($i = 1; $i -le $promptLines; $i++) {
            $lines.Add("Module $i : service_$($i) processes requests, validates configuration, checks dependencies, records execution status and returns diagnostic information.")
        }
        $payload = $lines -join "`n"
        $prompt = "$payload`n`nAnalyze these modules and propose ten architectural improvements with explanations."
        $promptFile = Join-Path $promptDir "prompt-$contextSize.txt"
        Set-Content -LiteralPath $promptFile -Value $prompt -Encoding UTF8

        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $hashBytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($prompt))
            $promptHash = ([BitConverter]::ToString($hashBytes)).Replace('-', '').ToLowerInvariant()
        } finally { $sha.Dispose() }

        Write-RunLog "Sending benchmark prompt: target~$promptTargetTokens tokens, lines=$promptLines, max output=$MaxTokens."
        Add-QwenTelemetry -ContextSize $contextSize -Stage 'before-inference' -PromptLines $promptLines | Out-Null
        $requestResult = Invoke-QwenBenchmarkRequest -Prompt $prompt -ContextSize $contextSize -PromptLines $promptLines
        $responseObject = $requestResult.Response
        $wallSeconds = $requestResult.WallSeconds

        # Тайминги из серверного лога не привязываются к этому запросу.
        $measurement = Get-QwenBenchmarkMeasurement -Response $responseObject -Model $alias -OutputLimit $MaxTokens -RequestedContext $contextSize -ActualContext $slotContext
        $verified = $null -ne $measurement
        if ($verified) {
            $promptTokens = $measurement.PromptTokens
            $completionTokens = $measurement.CompletionTokens
            $promptMs = $measurement.PromptMs
            $prefillTps = $measurement.Prefill
            $decodeMs = $measurement.DecodeMs
            $decodeTps = $measurement.Decode
        }

        Add-QwenTelemetry -ContextSize $contextSize -Stage 'after-inference' -PromptLines $promptLines | Out-Null
        try { $serverLogCopy = Copy-QwenServerLogs -Label "ctx-$contextSize" } catch { Write-RunLog "Could not copy server log for context $contextSize. $($_.Exception.Message)" 'WARN' }
        $responsePath = Join-Path $runDir "response-$contextSize.json"
        $responseObject | ConvertTo-Json -Depth 50 | Set-Content -LiteralPath $responsePath -Encoding UTF8
        if ($verified) {
            $status = 'PASS'
            Write-RunLog "PASS context=$contextSize; prompt=$promptTokens tokens; prefill=$prefillTps tok/s; decode=$decodeTps tok/s; wall=${wallSeconds}s." 'PASS'
        } else {
            $status = 'UNVERIFIED'
            $errorText = 'Incomplete or invalid API response, token counts, context or timings. Server log timings cannot be attributed to this request.'
            $abortRemaining = $true
            Write-RunLog "UNVERIFIED context=$contextSize. $errorText Remaining contexts skipped." 'WARN'
        }
    } catch {
        $errorText = $_.Exception.Message
        Write-RunLog "FAIL context=${contextSize}: $errorText" 'ERROR'
        try { $serverLogCopy = Copy-QwenServerLogs -Label "ctx-$contextSize-failed" } catch { Write-RunLog "Could not copy failed server log for context $contextSize. $($_.Exception.Message)" 'WARN' }
        # A failed client request may still be executing server-side. Do not restart
        # the server for another context until the operator has inspected the failure.
        $abortRemaining = $true
        Write-RunLog 'Remaining contexts skipped after failure to avoid interrupting a possibly active inference.' 'WARN'
    }

    $peaks = Get-QwenPeakTelemetry -ContextSize $contextSize -Stage 'inference'
    $row = [pscustomobject]@{
        RunId = $runId
        Mode = 'Matrix'
        Status = $status
        ContextRequested = $contextSize
        SlotContext = $slotContext
        PromptLines = $promptLines
        PromptTargetTokens = $promptTargetTokens
        PromptTokens = $promptTokens
        CompletionTokens = $completionTokens
        PromptMs = $promptMs
        PrefillTokensPerSec = $prefillTps
        DecodeMs = $decodeMs
        DecodeTokensPerSec = $decodeTps
        WallSeconds = $wallSeconds
        TelemetrySamples = $peaks.SampleCount
        MinFreeRAM_GB = $peaks.MinFreeRAM_GB
        MinGPUFree_MiB = $peaks.MinGPUFree_MiB
        PeakWorkingSet_GB = $peaks.PeakWorkingSet_GB
        PeakPrivateMemory_GB = $peaks.PeakPrivateMemory_GB
        PeakGPUUsed_MiB = $peaks.PeakGPUUsed_MiB
        ServerPID = $pidValue
        PromptFile = $promptFile
        PromptSHA256 = $promptHash
        ServerLog = $serverLogCopy
        Error = $errorText
    }
    Add-QwenSummary -Row $row
}

Add-QwenTelemetry -ContextSize $(if ($validContexts.Count -gt 0) { $validContexts[-1] } else { 0 }) -Stage 'run-finished' | Out-Null
Save-QwenRunMetadata -RunMode $Mode -RunContexts $validContexts
if ($abortRemaining) {
    Write-RunLog "Benchmark stopped ($status). Summary: $summaryCsv" 'WARN'
    exit 1
}
Write-RunLog "Benchmark run finished. Summary: $summaryCsv" 'PASS'
Write-QwenConsoleLine "`nBenchmark complete. Results saved to: $runDir"
Write-Host "  Summary:   $summaryCsv"
Write-Host "  Telemetry: $telemetryCsv"
Write-Host "  Logs:      $serverLogDir"
