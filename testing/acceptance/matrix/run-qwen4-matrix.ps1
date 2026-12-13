[CmdletBinding()]
param(
    [ValidateRange(1, 60)][int]$SampleIntervalSeconds = 5,
    [ValidateRange(60, 14400)][int]$RequestTimeoutSeconds = 3600,
    [switch]$SkipMtp,
    [switch]$SkipQualityGate,
    [switch]$SkipFlashOff,
    [switch]$ForceRepeat
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\..\core\common.ps1')
. (Join-Path $PSScriptRoot '..\..\..\core\lifecycle.ps1')
. (Join-Path $PSScriptRoot '..\..\..\core\backend_preflight.ps1')

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$apiKey = Get-QwenApiKey -Config $config -Paths $paths
$baseUri = "http://$($config.Host):$([int]$config.Port)"
$apiUri = "$baseUri/v1"
$alias = [string]$config.ModelAlias
$startScript = Join-Path $paths.ProjectRoot 'management\server\start-qwen4-abliterated.ps1'
$baselinePath = Join-Path $PSScriptRoot 'references\matrix-baseline-128k.json'
$benchRoot = $paths.BenchmarkDirectory
$runId = '{0}-matrix-128k-qwen4-optimization' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff')
$runDir = Join-Path $benchRoot $runId
New-Item -ItemType Directory -Force -Path $runDir | Out-Null

if (-not (Test-Path -LiteralPath $startScript -PathType Leaf)) { throw "Start script not found: $startScript" }
if (-not (Test-Path -LiteralPath $baselinePath -PathType Leaf)) { throw "Baseline matrix file not found: $baselinePath" }
if ($config.UseApiKey -and [string]::IsNullOrWhiteSpace($apiKey)) { throw "API key is missing: $($paths.KeyFile)" }
$startText = Get-Content -LiteralPath $startScript -Raw
foreach ($requiredParam in @('$BatchSize', '$UBatchSize', '$Threads', '$ThreadsBatch', '$FitTarget', '$FlashAttention', '$MtpDraftNMax', '$CacheTypeK', '$CacheTypeV', '$StopOnStartupFailure')) {
    if ($startText.IndexOf($requiredParam, [StringComparison]::Ordinal) -lt 0) {
        throw "Installed start script does not support matrix override $requiredParam. Install the matching management\server\start-qwen4-abliterated.ps1 from this package."
    }
}

$baselineFile = Get-Content -LiteralPath $baselinePath -Raw | ConvertFrom-Json
$baselineByContext = @{}
foreach ($entry in $baselineFile.contexts) { $baselineByContext[[string]$entry.context_size] = $entry }
$script:Results = New-Object System.Collections.ArrayList
$script:CurrentCaseDir = $null
$script:CurrentCase = $null
$script:TelemetryRows = New-Object System.Collections.ArrayList
$script:RequestTimedOut = $false
$script:FatalStop = $false
$script:FatalReason = $null
$script:ExistingQ4Directory = $null
$script:Q4Baseline = $null
$script:PleEvidence = $null
$script:FinalChoice = $null
$script:MatrixStartedAt = (Get-Date).ToString('o')
$matrixLog = Join-Path $runDir 'matrix.log'
$resultsCsv = Join-Path $runDir 'matrix-results.csv'
$resultsJson = Join-Path $runDir 'matrix-results.json'

function Write-MatrixLog {
    param([string]$Message, [string]$Level = 'INFO')
    $line = '[{0}] [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
    Add-Content -LiteralPath $matrixLog -Value $line -Encoding UTF8
    Write-Host $line
}

function Save-MatrixJson {
    param([string]$Path, $Value)
    $Value | ConvertTo-Json -Depth 40 | Set-Content -LiteralPath $Path -Encoding UTF8
}

function Enable-QwenSystemAwake {
    try {
        if (-not ('QwenMatrixPower' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class QwenMatrixPower {
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern uint SetThreadExecutionState(uint esFlags);
}
'@
        }
        $awakeFlags = [Convert]::ToUInt32('80000001', 16)
        $result = [QwenMatrixPower]::SetThreadExecutionState($awakeFlags)
        if ($result -eq 0) { Write-MatrixLog 'Windows did not accept the system-awake request. Check the power plan to prevent sleep.' 'WARN' }
        else { Write-MatrixLog 'Windows system sleep is inhibited for the duration of the matrix; display timeout remains unchanged.' 'PASS' }
    } catch { Write-MatrixLog "Could not inhibit Windows sleep: $($_.Exception.Message). Keep the PC awake manually." 'WARN' }
}

function Disable-QwenSystemAwake {
    try {
        if ('QwenMatrixPower' -as [type]) {
            $clearFlags = [Convert]::ToUInt32('80000000', 16)
            [void][QwenMatrixPower]::SetThreadExecutionState($clearFlags)
        }
    } catch {}
}

function Save-MatrixProgress {
    if ($script:Results.Count -gt 0) {
        $resultArray = $script:Results.ToArray()
        $resultArray | Export-Csv -LiteralPath $resultsCsv -NoTypeInformation -Encoding UTF8
        Save-MatrixJson -Path $resultsJson -Value $resultArray
    }
    $state = [pscustomobject]@{
        RunId = $runId
        UpdatedAt = (Get-Date).ToString('o')
        CompletedCases = $script:Results.Count
        FatalStop = $script:FatalStop
        FatalReason = $script:FatalReason
        Results = $script:Results.ToArray()
    }
    Save-MatrixJson -Path (Join-Path $runDir 'matrix-state.json') -Value $state
}

function Get-QwenPidFromFile {
    $value = 0
    if (Test-Path -LiteralPath $paths.PidFile -PathType Leaf) {
        $raw = (Get-Content -LiteralPath $paths.PidFile -Raw).Trim()
        if (-not [int]::TryParse($raw, [ref]$value)) { return 0 }
    }
    return $value
}

function Get-QwenLatestLogPath {
    if (-not (Test-Path -LiteralPath $paths.LatestLogFile -PathType Leaf)) { return $null }
    $candidate = (Get-Content -LiteralPath $paths.LatestLogFile -Raw).Trim()
    if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { return $candidate }
    return $null
}

function Get-QwenManagedServer {
    $serverPid = Get-QwenPidFromFile
    if ($serverPid -le 0) { return $null }
    $info = Get-QwenProcessById -ProcessId $serverPid
    if (-not (Test-QwenManagedProcess -ProcessInfo $info -ServerPath $paths.Server -Shard1Path $paths.Shard1)) { return $null }
    return [pscustomobject]@{ PID = $serverPid; ProcessInfo = $info }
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

function Get-QwenSlotBusy {
    try {
        $response = Invoke-QwenApi -Uri "$baseUri/slots" -ApiKey $apiKey -TimeoutSec 10
        $items = @()
        if ($response -is [System.Array]) { $items = @($response) }
        elseif ($response -and $response.PSObject.Properties.Name -contains 'slots') { $items = @($response.slots) }
        elseif ($response -and $response.PSObject.Properties.Name -contains 'data') { $items = @($response.data) }
        elseif ($response) { $items = @($response) }
        $hasState = $false
        foreach ($item in $items) {
            if ($item -and $item.PSObject.Properties.Name -contains 'is_processing') {
                $hasState = $true
                $v = $item.is_processing
                if ($v -is [string]) { $busy = $v -match '^(?i:true|1|yes)$' } else { $busy = [bool]$v }
                if ($busy) { return $true }
            }
        }
        if ($hasState) { return $false }
    } catch {}
    return $null
}

function Test-PreviousOptimizerRunning {
    try {
        $items = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.ProcessId -ne $PID -and [string]$_.CommandLine -match '(?i)optimize-qwen4\.ps1'
        })
        return ($items.Count -gt 0)
    } catch { return $false }
}

function Wait-ForCurrentExperiment {
    $deadline = (Get-Date).AddHours(6)
    $announced = $false
    while ($true) {
        $processRunning = Test-PreviousOptimizerRunning
        $oldRuns = @(Get-ChildItem -LiteralPath $benchRoot -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like '*-optimize-q4_0-q4_0-128k' } |
            Sort-Object LastWriteTime -Descending)
        $pendingRun = $null
        if ($oldRuns.Count -gt 0) {
            $candidateDir = $oldRuns[0]
            $completionPath = Join-Path $candidateDir.FullName 'completion.json'
            $summaryPath = Join-Path $candidateDir.FullName 'summary.json'
            if (-not (Test-Path -LiteralPath $completionPath) -and -not (Test-Path -LiteralPath $summaryPath)) {
                $pendingRun = $candidateDir
            }
        }
        if (-not $processRunning -and -not $pendingRun) { break }
        if (-not $announced) {
            Write-MatrixLog 'Current Q4_0 experiment detected. Waiting for its completion record; the running model/request will not be interrupted.'
            $announced = $true
        }
        if ((Get-Date) -ge $deadline) { throw 'Timed out waiting six hours for the current Q4_0 experiment to finish. No server was stopped.' }
        if ($pendingRun -and -not $processRunning) {
            $recentFiles = @(Get-ChildItem -LiteralPath $pendingRun.FullName -File -Recurse -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending)
            if ($recentFiles.Count -gt 0) {
                $age = (Get-Date) - $recentFiles[0].LastWriteTime
                if ($age.TotalMinutes -gt 5) {
                    throw "The latest Q4 experiment folder '$($pendingRun.FullName)' has no completion record and has not changed for more than five minutes. It may be an abandoned run; matrix runner refuses to guess or stop its server."
                }
            }
        }
        Start-Sleep -Seconds 15
    }
    if ($announced) { Write-MatrixLog 'The previous Q4_0 experiment has finished and its result is now available.' 'PASS' }

    $oldRuns = @(Get-ChildItem -LiteralPath $benchRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like '*-optimize-q4_0-q4_0-128k' } |
        Sort-Object LastWriteTime -Descending)
    $latestOldRunIncomplete = $false
    if ($oldRuns.Count -gt 0) {
        $completionPath = Join-Path $oldRuns[0].FullName 'completion.json'
        $summaryPath = Join-Path $oldRuns[0].FullName 'summary.json'
        foreach ($recordPath in @($summaryPath, $completionPath)) {
            if (-not (Test-Path -LiteralPath $recordPath)) { continue }
            try {
                $record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
                if ([string]$record.RollbackStatus -eq 'SKIPPED_POSSIBLY_ACTIVE_REQUEST') {
                    throw 'The previous Q4 experiment reports a possibly active request. Matrix runner refuses to restart the server; inspect its logs/slots first.'
                }
            } catch {
                if ($_.Exception.Message -like 'The previous Q4 experiment reports*') { throw }
            }
        }
        if (-not (Test-Path -LiteralPath $completionPath) -and -not (Test-Path -LiteralPath $summaryPath)) {
            $latestOldRunIncomplete = $true
        }
    }

    $priorMatrixCandidates = @(Get-ChildItem -LiteralPath $benchRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like '*-matrix-128k-qwen4-optimization' -and $_.FullName -ne $runDir -and
            (Test-Path -LiteralPath (Join-Path $_.FullName 'matrix-state.json')) } |
        Sort-Object LastWriteTime -Descending)
    $priorMatrixList = New-Object System.Collections.Generic.List[object]
    foreach ($priorDir in $priorMatrixCandidates) {
        $priorFinalPath = Join-Path $priorDir.FullName 'final.json'
        $priorUnsafe = $true
        if (Test-Path -LiteralPath $priorFinalPath) {
            try {
                $priorFinal = Get-Content -LiteralPath $priorFinalPath -Raw | ConvertFrom-Json
                $priorUnsafe = [bool]$priorFinal.FatalStop
            } catch { $priorUnsafe = $true }
        }
        if ($priorUnsafe) { $priorMatrixList.Add($priorDir) }
    }
    $priorMatrixRuns = $priorMatrixList.ToArray()
    $managed = Get-QwenManagedServer
    if ($priorMatrixRuns.Count -gt 0 -and $managed) {
        $priorMatrixBusy = Get-QwenSlotBusy
        if ($priorMatrixBusy -eq $true) {
            throw "A previous 128K matrix run appears to have left an active inference on the managed server. Refusing to restart it."
        }
        if ($null -eq $priorMatrixBusy) {
            throw "Previous matrix run '$($priorMatrixRuns[0].Name)' has no final.json, and this backend's /slots API cannot prove the server idle. Check the previous run/logs and stop or verify the server manually before relaunching."
        }
    }
    $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    $portListening = @($listeners | Where-Object { $_.Port -eq [int]$config.Port }).Count -gt 0
    if (-not $managed -and $portListening) {
        throw "Port $($config.Port) is listening but PID file does not identify this package's managed Qwen4 server. Refusing to touch it."
    }
    if ($managed) {
        try {
            $health = Invoke-QwenApi -Uri "$baseUri/health" -ApiKey $apiKey -TimeoutSec 10
            if ($health.status -ne 'ok') { throw 'Managed Qwen4 server is not healthy after the previous experiment.' }
        } catch { throw "Managed Qwen4 server health check failed: $($_.Exception.Message)" }
        $busy = Get-QwenSlotBusy
        if ($busy -eq $true) { throw 'The server still reports an active inference slot. Matrix runner will not interrupt it.' }
        if ($latestOldRunIncomplete -and $null -eq $busy) {
            throw 'The previous Q4 experiment has no completion/summary record and /slots does not expose is_processing. Cannot prove the old request is finished; refusing to restart the server.'
        }
        if ($null -eq $busy) { Write-MatrixLog 'The current backend does not expose is_processing in /slots. The previous optimizer process has exited and its client request returned; continuing after a short quiet period.' 'WARN'; Start-Sleep -Seconds 10 }
    } else {
        Write-MatrixLog 'No managed Qwen4 server is running and the port is free. The matrix will start its first candidate from a cold state.' 'WARN'
    }
}

function New-QwenPrompt {
    param([int]$Lines)
    $items = New-Object System.Collections.Generic.List[string]
    for ($i = 1; $i -le $Lines; $i++) {
        $items.Add("Module $i : service_$($i) processes requests, validates configuration, checks dependencies, records execution status and returns diagnostic information.")
    }
    $payload = $items -join "`n"
    return "$payload`n`nAnalyze these modules and propose ten architectural improvements with explanations."
}

function Get-QwenSha256 {
    param([string]$Text)
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))
        return ([BitConverter]::ToString($bytes)).Replace('-', '').ToLowerInvariant()
    } finally { $sha.Dispose() }
}

function Add-CaseTelemetry {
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
                $gpuName = $parts[0].Trim(); $gpuTotal = [int]$parts[1].Trim()
                $gpuUsed = [int]$parts[2].Trim(); $gpuFree = [int]$parts[3].Trim()
                $gpuUtil = [int]($parts[4].Trim() -replace '[^0-9]', '')
            }
        }
    } catch {}
    $row = [pscustomobject]@{
        Timestamp = (Get-Date).ToString('o'); CaseId = $script:CurrentCase.Id; Stage = $Stage
        ContextSize = $script:CurrentCase.ContextSize; CacheTypeK = $script:CurrentCase.K; CacheTypeV = $script:CurrentCase.V
        BatchSize = $script:CurrentCase.Batch; UBatchSize = $script:CurrentCase.UBatch; Threads = $script:CurrentCase.Threads
        MTP = $script:CurrentCase.MTP; ThreadsBatch = $script:CurrentCase.ThreadsBatch
        FitTarget_MiB = $script:CurrentCase.FitTarget; FlashAttention = $script:CurrentCase.FlashAttention
        ServerPID = $serverPid
        TotalRAM_GB = $totalRam; FreeRAM_GB = $freeRam; Commit_GB = $commit; CommitLimit_GB = $commitLimit
        PagesPerSec = $pagesPerSec; PagefileCurrent_MB = $pagefileCurrent; PagefileAllocated_MB = $pagefileAllocated
        PagefilePeak_MB = $pagefilePeak; ServerWorkingSet_GB = $workingSet; ServerPrivateMemory_GB = $privateMemory
        GPUName = $gpuName; GPU_Total_MiB = $gpuTotal; GPU_Used_MiB = $gpuUsed; GPU_Free_MiB = $gpuFree; GPU_Utilization_pct = $gpuUtil
    }
    $null = $script:TelemetryRows.Add($row)
    $csv = Join-Path $script:CurrentCaseDir 'telemetry.csv'
    if (Test-Path -LiteralPath $csv) { $row | Export-Csv -LiteralPath $csv -NoTypeInformation -Append -Encoding UTF8 }
    else { $row | Export-Csv -LiteralPath $csv -NoTypeInformation -Encoding UTF8 }
    return $row
}

function Get-CaseTelemetryStats {
    $rows = $script:TelemetryRows.ToArray()
    $ram = @($rows | Where-Object { $_.FreeRAM_GB -match '^\d' } | ForEach-Object { [double]$_.FreeRAM_GB })
    $gpuFree = @($rows | Where-Object { $_.GPU_Free_MiB -match '^\d' } | ForEach-Object { [double]$_.GPU_Free_MiB })
    $ws = @($rows | Where-Object { $_.ServerWorkingSet_GB -match '^\d' } | ForEach-Object { [double]$_.ServerWorkingSet_GB })
    $private = @($rows | Where-Object { $_.ServerPrivateMemory_GB -match '^\d' } | ForEach-Object { [double]$_.ServerPrivateMemory_GB })
    $gpuUsed = @($rows | Where-Object { $_.GPU_Used_MiB -match '^\d' } | ForEach-Object { [double]$_.GPU_Used_MiB })
    $gpuUtil = @($rows | Where-Object { $_.GPU_Utilization_pct -match '^\d' } | ForEach-Object { [double]$_.GPU_Utilization_pct })
    $pages = @($rows | Where-Object { $_.PagesPerSec -match '^\d' } | ForEach-Object { [double]$_.PagesPerSec })
    [pscustomobject]@{
        Samples = $rows.Count
        MinFreeRAM_GB = if ($ram.Count) { ($ram | Measure-Object -Minimum).Minimum } else { $null }
        MinGPUFree_MiB = if ($gpuFree.Count) { ($gpuFree | Measure-Object -Minimum).Minimum } else { $null }
        PeakWorkingSet_GB = if ($ws.Count) { ($ws | Measure-Object -Maximum).Maximum } else { $null }
        PeakPrivateMemory_GB = if ($private.Count) { ($private | Measure-Object -Maximum).Maximum } else { $null }
        PeakGPUUsed_MiB = if ($gpuUsed.Count) { ($gpuUsed | Measure-Object -Maximum).Maximum } else { $null }
        AverageGPUUtilization_pct = if ($gpuUtil.Count) { [math]::Round(($gpuUtil | Measure-Object -Average).Average, 1) } else { $null }
        PeakPagesPerSec = if ($pages.Count) { ($pages | Measure-Object -Maximum).Maximum } else { $null }
    }
}

function Copy-QwenServerLogs {
    param([string]$Label)
    $errPath = Get-QwenLatestLogPath
    if (-not $errPath) { return $null }
    $targetDir = Join-Path $script:CurrentCaseDir 'server-logs'
    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
    $safe = $Label -replace '[^a-zA-Z0-9_-]', '_'
    $dest = Join-Path $targetDir "server-$safe.err.log"
    Copy-Item -LiteralPath $errPath -Destination $dest -Force
    $outPath = $errPath -replace '\.err\.log$', '.out.log'
    if (Test-Path -LiteralPath $outPath) { Copy-Item -LiteralPath $outPath -Destination (Join-Path $targetDir "server-$safe.out.log") -Force }
    return $dest
}

function Get-QwenTimingFromLog {
    param([string]$LogPath)
    if (-not $LogPath -or -not (Test-Path -LiteralPath $LogPath)) { return $null }
    $lines = @(Get-Content -LiteralPath $LogPath -Tail 1500)
    $promptLine = $null; $evalLine = $null
    for ($i = $lines.Count - 1; $i -ge 0; $i--) {
        if (-not $evalLine -and $lines[$i] -match '\beval time\s*=') { $evalLine = [string]$lines[$i] }
        if (-not $promptLine -and $lines[$i] -match 'prompt eval time\s*=') { $promptLine = [string]$lines[$i] }
        if ($promptLine -and $evalLine) { break }
    }
    $pattern = '(?:prompt eval time|eval time)\s*=\s*(?<ms>[0-9]+(?:\.[0-9]+)?)\s*ms\s*/\s*(?<tokens>[0-9]+)\s*tokens\s*\(\s*(?<mspt>[0-9]+(?:\.[0-9]+)?)\s*ms per token,\s*(?<tps>[0-9]+(?:\.[0-9]+)?)\s*tokens per second'
    $culture = [Globalization.CultureInfo]::InvariantCulture
    $p = $null; $d = $null
    if ($promptLine) {
        $m = [regex]::Match($promptLine, $pattern)
        if ($m.Success) { $p = [pscustomobject]@{ Ms = [double]::Parse($m.Groups['ms'].Value, $culture); Tokens = [int]$m.Groups['tokens'].Value; TPS = [double]::Parse($m.Groups['tps'].Value, $culture); Raw = $promptLine } }
    }
    if ($evalLine) {
        $m = [regex]::Match($evalLine, $pattern)
        if ($m.Success) { $d = [pscustomobject]@{ Ms = [double]::Parse($m.Groups['ms'].Value, $culture); Tokens = [int]$m.Groups['tokens'].Value; TPS = [double]::Parse($m.Groups['tps'].Value, $culture); Raw = $evalLine } }
    }
    return [pscustomobject]@{ Prompt = $p; Decode = $d; PromptLine = $promptLine; DecodeLine = $evalLine }
}

function Start-QwenMatrixProfile {
    param($Case)
    $psExe = Get-QwenPowerShellExe
    $stdout = Join-Path $script:CurrentCaseDir 'server-start.stdout.log'
    $stderr = Join-Path $script:CurrentCaseDir 'server-start.stderr.log'
    $childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $startScript,
        '-Restart', '-ContextSize', [string]$Case.ContextSize,
        '-CacheTypeK', [string]$Case.K, '-CacheTypeV', [string]$Case.V,
        '-BatchSize', [string]$Case.Batch, '-UBatchSize', [string]$Case.UBatch, '-Threads', [string]$Case.Threads,
        '-FitTarget', [string]$Case.FitTarget, '-FlashAttention', [string]$Case.FlashAttention,
        '-StopOnStartupFailure')
    if ([int]$Case.ThreadsBatch -gt 0) { $childArgs += @('-ThreadsBatch', [string]$Case.ThreadsBatch) }
    if ($Case.MTP) { $childArgs += @('-EnableMtp', '-MtpDraftNMax', [string]$Case.MtpN) }
    $argLine = ($childArgs | ForEach-Object { Quote-QwenArgument ([string]$_) }) -join ' '
    Write-MatrixLog "Starting $($Case.Id): ctx=$($Case.ContextSize), KV=$($Case.K)/$($Case.V), batch=$($Case.Batch)/$($Case.UBatch), threads=$($Case.Threads), threads-batch=$($Case.ThreadsBatch), fit-target=$($Case.FitTarget), flash-attn=$($Case.FlashAttention), MTP=$($Case.MTP)."
    $launcher = Start-Process -FilePath $psExe -ArgumentList $argLine -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden
    # Windows PowerShell 5.1 needs the handle retained to read ExitCode after exit.
    $null = $launcher.Handle
    $startupTimeout = [int]$config.StartupTimeoutSeconds
    $wrapperTimeout = Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds $startupTimeout -RestartWithFailureCleanup
    $deadline = (Get-Date).AddSeconds($wrapperTimeout)
    $exited = $false
    $lastLoadingSample = Get-Date
    while ((Get-Date) -lt $deadline) {
        $launcher.Refresh()
        if ($launcher.HasExited) { $exited = $true; break }
        if (((Get-Date) - $lastLoadingSample).TotalSeconds -ge $SampleIntervalSeconds) {
            Add-CaseTelemetry -Stage 'model-loading' | Out-Null
            $lastLoadingSample = Get-Date
        }
        Start-Sleep -Seconds 1
    }
    if (-not $exited) {
        $script:FatalStop = $true
        $script:FatalReason = "Start-script launcher PID $($launcher.Id) did not exit within $($wrapperTimeout) seconds. No further profile will be started because server ownership/loading state is uncertain."
        try { $launcher.Dispose() } catch {}
        throw $script:FatalReason
    }
    $exitCode = $launcher.ExitCode
    $launcher.Dispose()
    if ($exitCode -ne 0) {
        $tail = @()
        if (Test-Path -LiteralPath $stderr) { $tail += Get-Content -LiteralPath $stderr -Tail 50 }
        if (Test-Path -LiteralPath $stdout) { $tail += Get-Content -LiteralPath $stdout -Tail 50 }
        throw "Start script failed for $($Case.Id) (exit $exitCode): $($tail -join ' | ')"
    }
    $health = Invoke-QwenApi -Uri "$baseUri/health" -ApiKey $apiKey -TimeoutSec 10
    if ($health.status -ne 'ok') { throw "Server health failed after starting $($Case.Id)." }
    $serverPid = Get-QwenPidFromFile
    $info = Get-QwenProcessById -ProcessId $serverPid
    if (-not (Test-QwenManagedProcess -ProcessInfo $info -ServerPath $paths.Server -Shard1Path $paths.Shard1)) {
        throw "PID $serverPid is not the expected managed llama-server for $($Case.Id)."
    }
    $cmd = [string]$info.CommandLine
    $checks = @(
        @{ Pattern = '(?i)--ctx-size\s+"?' + [regex]::Escape([string]$Case.ContextSize); Name = 'context' },
        @{ Pattern = '(?i)--cache-type-k\s+"?' + [regex]::Escape([string]$Case.K); Name = 'K cache' },
        @{ Pattern = '(?i)--cache-type-v\s+"?' + [regex]::Escape([string]$Case.V); Name = 'V cache' },
        @{ Pattern = '(?i)--batch-size\s+"?' + [regex]::Escape([string]$Case.Batch); Name = 'batch' },
        @{ Pattern = '(?i)--ubatch-size\s+"?' + [regex]::Escape([string]$Case.UBatch); Name = 'ubatch' },
        @{ Pattern = '(?i)--threads\s+"?' + [regex]::Escape([string]$Case.Threads); Name = 'threads' },
        @{ Pattern = '(?i)--fit-target\s+"?' + [regex]::Escape([string]$Case.FitTarget); Name = 'fit target' },
        @{ Pattern = '(?i)--flash-attn\s+"?' + [regex]::Escape([string]$Case.FlashAttention); Name = 'flash attention' }
    )
    foreach ($check in $checks) { if ($cmd -notmatch $check.Pattern) { throw "Actual server command line does not confirm $($check.Name) for $($Case.Id)." } }
    if ([int]$Case.ThreadsBatch -gt 0 -and $cmd -notmatch ('(?i)--threads-batch\s+"?' + [regex]::Escape([string]$Case.ThreadsBatch))) {
        throw "Actual server command line does not confirm threads-batch $($Case.ThreadsBatch) for $($Case.Id)."
    }
    if ([int]$Case.ThreadsBatch -le 0 -and $cmd -match '(?i)--threads-batch\s+') {
        throw "Unexpected explicit --threads-batch flag for default-thread-batch profile $($Case.Id)."
    }
    if ($Case.MTP -and $cmd -notmatch '(?i)--spec-type\s+"?draft-mtp') { throw "Actual command line does not confirm MTP for $($Case.Id)." }
    if ($Case.MTP -and $cmd -notmatch ('(?i)--spec-draft-n-max\s+"?' + [regex]::Escape([string]$Case.MtpN))) { throw "Actual command line does not confirm MTP draft length $($Case.MtpN) for $($Case.Id)." }
    if (-not $Case.MTP -and $cmd -match '(?i)--spec-type\s+"?draft-mtp') { throw "Unexpected MTP flag on non-MTP profile $($Case.Id)." }
    Write-MatrixLog "Profile ready and verified: PID=$serverPid; $($Case.Id)." 'PASS'
    return [pscustomobject]@{ PID = $serverPid; CommandLine = $cmd; ServerLog = Get-QwenLatestLogPath }
}

function Invoke-QwenMatrixRequest {
    param([string]$Prompt, [int]$MaxTokens = 192)
    $body = @{
        model = $alias
        messages = @(@{ role = 'user'; content = $Prompt })
        temperature = 0
        max_tokens = $MaxTokens
        stream = $false
        chat_template_kwargs = @{ enable_thinking = $false; reasoning_effort = 'off' }
    }
    $jsonBody = $body | ConvertTo-Json -Depth 30 -Compress
    $job = Start-Job -ArgumentList "$apiUri/chat/completions", $apiKey, $jsonBody, $RequestTimeoutSeconds -ScriptBlock {
        param($Uri, $Key, $JsonBody, $Timeout)
        $headers = @{}
        if (-not [string]::IsNullOrWhiteSpace([string]$Key)) { $headers['Authorization'] = "Bearer $Key" }
        try {
            $response = Invoke-RestMethod -Uri $Uri -Method Post -Headers $headers -ContentType 'application/json' -Body $JsonBody -TimeoutSec $Timeout
            [pscustomobject]@{ Success = $true; ResponseJson = ($response | ConvertTo-Json -Depth 50 -Compress); Error = $null }
        } catch {
            $responseText = $null
            try {
                if ($_.Exception.Response) {
                    $stream = $_.Exception.Response.GetResponseStream()
                    if ($stream) { $reader = New-Object System.IO.StreamReader($stream); $responseText = $reader.ReadToEnd(); $reader.Dispose() }
                }
            } catch {}
            [pscustomobject]@{ Success = $false; ResponseJson = $responseText; Error = $_.Exception.Message }
        }
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $jobResult = $null
    try {
        while ($job.State -eq 'NotStarted' -or $job.State -eq 'Running') {
            Add-CaseTelemetry -Stage 'inference' | Out-Null
            if ($clock.Elapsed.TotalSeconds -gt ($RequestTimeoutSeconds + 30)) {
                $script:RequestTimedOut = $true
                Stop-Job -Job $job -ErrorAction SilentlyContinue
                throw "API request exceeded $RequestTimeoutSeconds seconds. Server may still be processing; matrix will stop without restarting it."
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
        if ($detail -match '(?i)timed out|timeout') { $script:RequestTimedOut = $true }
        if ($jobResult.ResponseJson) { $detail += ' Response: ' + [string]$jobResult.ResponseJson }
        throw "API request failed: $detail"
    }
    return [pscustomobject]@{ Response = ($jobResult.ResponseJson | ConvertFrom-Json); WallSeconds = [math]::Round($clock.Elapsed.TotalSeconds, 2) }
}

function Invoke-QwenToolSmoke {
    param([string]$CaseDir)
    $tool = @{
        type = 'function'
        function = @{
            name = 'qwen4_ping'
            description = "A test function. Call it with value='ping'."
            parameters = @{
                type = 'object'
                properties = @{ value = @{ type = 'string' } }
                required = @('value')
            }
        }
    }
    $body = @{
        model = $alias
        messages = @(@{ role = 'user'; content = 'Call qwen4_ping with value set to ping. Do not answer in prose.' })
        tools = @($tool)
        tool_choice = 'required'
        temperature = 0
        max_tokens = 128
        stream = $false
        chat_template_kwargs = @{ enable_thinking = $false; reasoning_effort = 'off' }
    }
    try {
        $result = Invoke-QwenApi -Uri "$apiUri/chat/completions" -ApiKey $apiKey -Method POST -Body $body -TimeoutSec 300
        Save-MatrixJson -Path (Join-Path $CaseDir 'mtp-tool-smoke-response.json') -Value $result
        $message = $result.choices[0].message
        $calls = @()
        if ($message -and $message.PSObject.Properties.Name -contains 'tool_calls') { $calls = @($message.tool_calls) }
        $matched = $null
        foreach ($call in $calls) {
            if ([string]$call.function.name -eq 'qwen4_ping') { $matched = $call; break }
        }
        if (-not $matched) {
            Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value 'FAIL: no qwen4_ping tool call returned.' -Encoding UTF8
            return 'FAIL_NO_EXPECTED_TOOL_CALL'
        }
        $arguments = $matched.function.arguments
        if ($arguments -is [string]) { $arguments = $arguments | ConvertFrom-Json }
        if ([string]$arguments.value -eq 'ping') {
            Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value 'PASS: qwen4_ping(value=ping).' -Encoding UTF8
            return 'PASS'
        }
        Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value ("FAIL: unexpected tool arguments: " + ($matched.function.arguments | Out-String)) -Encoding UTF8
        return 'FAIL_WRONG_TOOL_ARGUMENTS'
    } catch {
        Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value ("ERROR: " + $_.Exception.Message) -Encoding UTF8
        $busy = Get-QwenSlotBusy
        if ($busy -eq $true -or $null -eq $busy) {
            $script:FatalStop = $true
            $script:FatalReason = 'MTP tool-call smoke failed and the backend did not prove the slot idle; matrix stopped without restarting the server.'
        }
        return 'ERROR'
    }
}

function Get-CaseScore {
    param($Prefill, $Decode, $Baseline)
    if ($null -eq $Prefill -or $null -eq $Decode -or [double]$Baseline.prefill_tokens_per_sec -le 0 -or [double]$Baseline.decode_tokens_per_sec -le 0) { return $null }
    $p = [double]$Prefill / [double]$Baseline.prefill_tokens_per_sec
    $d = [double]$Decode / [double]$Baseline.decode_tokens_per_sec
    return [math]::Round([math]::Sqrt($p * $d), 4)
}

function New-ResultRow {
    param($Case, [string]$Status, [string]$CaseDir, $Response, $Baseline, [string]$PromptHash,
        [int]$PromptTokens, [int]$CompletionTokens, [double]$PromptMs, [double]$DecodeMs,
        [double]$PrefillTps, [double]$DecodeTps, [double]$WallSeconds, $Stats, [string]$ErrorText,
        [bool]$PromptComparable, [string]$QualityStatus = '', [string]$ToolCallStatus = 'NOT_APPLICABLE')
    $prefillDelta = $null; $decodeDelta = $null; $score = $null
    $q4PrefillDelta = $null; $q4DecodeDelta = $null; $q4Score = $null
    if ($Baseline -and $Baseline.prefill_tokens_per_sec -gt 0 -and $PrefillTps -gt 0) { $prefillDelta = [math]::Round((($PrefillTps / [double]$Baseline.prefill_tokens_per_sec) - 1) * 100, 2) }
    if ($Baseline -and $Baseline.decode_tokens_per_sec -gt 0 -and $DecodeTps -gt 0) { $decodeDelta = [math]::Round((($DecodeTps / [double]$Baseline.decode_tokens_per_sec) - 1) * 100, 2) }
    if ($PromptComparable) { $score = Get-CaseScore -Prefill $PrefillTps -Decode $DecodeTps -Baseline $Baseline }
    if ($PromptComparable -and $script:Q4Baseline -and $PrefillTps -gt 0 -and $DecodeTps -gt 0) {
        $q4PrefillDelta = [math]::Round((($PrefillTps / [double]$script:Q4Baseline.PrefillTokensPerSec) - 1) * 100, 2)
        $q4DecodeDelta = [math]::Round((($DecodeTps / [double]$script:Q4Baseline.DecodeTokensPerSec) - 1) * 100, 2)
        $q4Score = [math]::Round([math]::Sqrt(($PrefillTps / [double]$script:Q4Baseline.PrefillTokensPerSec) * ($DecodeTps / [double]$script:Q4Baseline.DecodeTokensPerSec)), 4)
    }
    $memorySafe = $false
    if ($Stats -and $null -ne $Stats.MinFreeRAM_GB -and $null -ne $Stats.MinGPUFree_MiB) {
        $memorySafe = ([double]$Stats.MinFreeRAM_GB -ge 3.0 -and [double]$Stats.MinGPUFree_MiB -ge 350)
    }
    [pscustomobject]@{
        CaseId = $Case.Id; Status = $Status; TestType = $Case.TestType; ContextSize = $Case.ContextSize; PromptLines = $Case.PromptLines
        CacheK = $Case.K; CacheV = $Case.V; Batch = $Case.Batch; UBatch = $Case.UBatch; Threads = $Case.Threads
        MTP = $Case.MTP; MtpDraftNMax = $Case.MtpN; ThreadsBatch = $Case.ThreadsBatch
        FitTarget_MiB = $Case.FitTarget; FlashAttention = $Case.FlashAttention
        PromptTokens = $PromptTokens; ExpectedPromptTokens = if ($Baseline) { [int]$Baseline.prompt_tokens } else { $null }
        PromptComparable = $PromptComparable; PromptSHA256 = $PromptHash; PrefillTokensPerSec = $PrefillTps; DecodeTokensPerSec = $DecodeTps
        PrefillDeltaPercent = $prefillDelta; DecodeDeltaPercent = $decodeDelta; BalancedScoreVsQ8 = $score
        DeltaVsQ4BasePrefillPercent = $q4PrefillDelta; DeltaVsQ4BaseDecodePercent = $q4DecodeDelta; ScoreVsQ4Base = $q4Score
        PromptMs = $PromptMs; DecodeMs = $DecodeMs; CompletionTokens = $CompletionTokens; WallSeconds = $WallSeconds
        TelemetrySamples = if ($Stats) { $Stats.Samples } else { 0 }; MinFreeRAM_GB = if ($Stats) { $Stats.MinFreeRAM_GB } else { $null }
        MinGPUFree_MiB = if ($Stats) { $Stats.MinGPUFree_MiB } else { $null }; PeakWorkingSet_GB = if ($Stats) { $Stats.PeakWorkingSet_GB } else { $null }
        PeakPrivateMemory_GB = if ($Stats) { $Stats.PeakPrivateMemory_GB } else { $null }; PeakGPUUsed_MiB = if ($Stats) { $Stats.PeakGPUUsed_MiB } else { $null }
        AverageGPUUtilization_pct = if ($Stats) { $Stats.AverageGPUUtilization_pct } else { $null }; PeakPagesPerSec = if ($Stats) { $Stats.PeakPagesPerSec } else { $null }
        MemorySafe = $memorySafe; QualityStatus = $QualityStatus; ToolCallStatus = $ToolCallStatus; Error = $ErrorText; OutputDirectory = $CaseDir
    }
}

function Get-PreviousMatrixResult {
    param($Case, [string]$PromptHash)
    if ($ForceRepeat) { return $null }
    $previousRuns = @(Get-ChildItem -LiteralPath $benchRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like '*-matrix-128k-qwen4-optimization' -and $_.FullName -ne $runDir -and
            (Test-Path -LiteralPath (Join-Path $_.FullName 'matrix-state.json')) } |
        Sort-Object LastWriteTime -Descending)
    foreach ($previousRun in $previousRuns) {
        $caseDir = Join-Path (Join-Path $previousRun.FullName 'cases') ([string]$Case.Id)
        $caseMetaPath = Join-Path $caseDir 'case.json'
        $resultsPath = Join-Path $previousRun.FullName 'matrix-results.json'
        if (-not (Test-Path -LiteralPath $caseMetaPath) -or -not (Test-Path -LiteralPath $resultsPath)) { continue }
        try {
            $caseMeta = Get-Content -LiteralPath $caseMetaPath -Raw | ConvertFrom-Json
            if ([string]$caseMeta.SchemaVersion -ne '128K-Matrix-v2') { continue }
            if ([string]$caseMeta.ModelAlias -ne $alias -or [string]$caseMeta.BackendCommit -ne [string]$baselineFile.backend_commit) { continue }
            if ([string]$caseMeta.PromptSHA256 -ne $PromptHash) { continue }
            $priorCase = $caseMeta.Case
            $same = ([int]$priorCase.ContextSize -eq 131072 -and [string]$priorCase.K -eq [string]$Case.K -and
                [string]$priorCase.V -eq [string]$Case.V -and [int]$priorCase.Batch -eq [int]$Case.Batch -and
                [int]$priorCase.UBatch -eq [int]$Case.UBatch -and [int]$priorCase.Threads -eq [int]$Case.Threads -and
                [int]$priorCase.ThreadsBatch -eq [int]$Case.ThreadsBatch -and [int]$priorCase.FitTarget -eq [int]$Case.FitTarget -and
                [string]$priorCase.FlashAttention -eq [string]$Case.FlashAttention -and [bool]$priorCase.MTP -eq [bool]$Case.MTP -and
                [int]$priorCase.MtpN -eq [int]$Case.MtpN -and [string]$priorCase.TestType -eq [string]$Case.TestType)
            if (-not $same) { continue }
            $rows = @(Get-Content -LiteralPath $resultsPath -Raw | ConvertFrom-Json)
            $prior = @($rows | Where-Object { [string]$_.CaseId -eq [string]$Case.Id } | Select-Object -Last 1)[0]
            if (-not $prior) { continue }
            if ([string]$prior.Status -notin @('PASS','REUSED_PRIOR_MATRIX')) { continue }
            if ([string]$prior.PromptSHA256 -ne $PromptHash) { continue }
            $copy = $prior | ConvertTo-Json -Depth 30 | ConvertFrom-Json
            $copy.Status = 'REUSED_PRIOR_MATRIX'
            $copy.OutputDirectory = $caseDir
            return [pscustomobject]@{ Row = $copy; PreviousRun = $previousRun.FullName }
        } catch {}
    }
    return $null
}

function Add-ReusedPreviousMatrixResult {
    param($Previous)
    if ($Previous.Row.CaseId -eq 'q4q4-128k-b512-u128-t6-fit1024-faon' -and
        [double]$Previous.Row.PrefillTokensPerSec -gt 0 -and [double]$Previous.Row.DecodeTokensPerSec -gt 0) {
        $script:Q4Baseline = [pscustomobject]@{
            PrefillTokensPerSec = [double]$Previous.Row.PrefillTokensPerSec
            DecodeTokensPerSec = [double]$Previous.Row.DecodeTokensPerSec
        }
        $Previous.Row.DeltaVsQ4BasePrefillPercent = 0.0
        $Previous.Row.DeltaVsQ4BaseDecodePercent = 0.0
        $Previous.Row.ScoreVsQ4Base = 1.0
    }
    $null = $script:Results.Add($Previous.Row)
    Write-MatrixLog "Reusing completed case $($Previous.Row.CaseId) from previous matrix run $($Previous.PreviousRun); no repeat inference." 'PASS'
    Save-MatrixProgress
    return $Previous.Row
}

function Invoke-OneMatrixCase {
    param($Case, [string]$Prompt, [int]$MaxTokens = 192, $Baseline = $null, [object[]]$ExpectedNeedles = @())
    $caseDir = Join-Path (Join-Path $runDir 'cases') $Case.Id
    New-Item -ItemType Directory -Force -Path $caseDir | Out-Null
    $script:CurrentCase = $Case
    $script:CurrentCaseDir = $caseDir
    $script:TelemetryRows = New-Object System.Collections.ArrayList
    $promptPath = Join-Path $caseDir 'prompt.txt'
    Set-Content -LiteralPath $promptPath -Value $Prompt -Encoding UTF8
    $promptHash = Get-QwenSha256 -Text $Prompt
    $caseMetadata = [pscustomobject]@{
        SchemaVersion = '128K-Matrix-v2'; ModelAlias = $alias; BackendCommit = [string]$baselineFile.backend_commit
        Case = $Case; StartedAt = (Get-Date).ToString('o'); PromptSHA256 = $promptHash; PromptChars = $Prompt.Length
        ExpectedBaselinePromptTokens = if ($Baseline) { [int]$Baseline.prompt_tokens } else { $null }
        MaxTokens = $MaxTokens; Temperature = 0; Thinking = $false; SampleIntervalSeconds = $SampleIntervalSeconds
        RequestTimeoutSeconds = $RequestTimeoutSeconds; ConfigFileModified = $false
    }
    Save-MatrixJson -Path (Join-Path $caseDir 'case.json') -Value $caseMetadata
    $response = $null; $status = 'FAIL'; $errorText = $null; $wall = $null
    $promptTokens = 0; $completionTokens = 0; $promptMs = 0.0; $decodeMs = 0.0; $prefillTps = 0.0; $decodeTps = 0.0
    $qualityStatus = ''
    $toolCallStatus = 'NOT_APPLICABLE'
    $requestSent = $false
    try {
        $profile = Start-QwenMatrixProfile -Case $Case
        try { Copy-QwenServerLogs -Label 'startup' | Out-Null } catch {}
        $preflightSample = Add-CaseTelemetry -Stage 'candidate-ready'
        $unsafeReasons = New-Object System.Collections.Generic.List[string]
        if ($null -eq $preflightSample.FreeRAM_GB) {
            $unsafeReasons.Add('RAM telemetry unavailable; refusing unattended inference')
        } elseif ([double]$preflightSample.FreeRAM_GB -lt 3.0) {
            $unsafeReasons.Add("free RAM $($preflightSample.FreeRAM_GB) GB < 3.0 GB")
        }
        if ($null -eq $preflightSample.GPU_Free_MiB) {
            $unsafeReasons.Add('GPU telemetry unavailable; refusing unattended inference')
        } elseif ([double]$preflightSample.GPU_Free_MiB -lt 350) {
            $unsafeReasons.Add("free VRAM $($preflightSample.GPU_Free_MiB) MiB < 350 MiB")
        }
        if ($unsafeReasons.Count -gt 0) {
            $status = 'SKIPPED_UNSAFE_MEMORY'
            $errorText = ($unsafeReasons -join '; ')
            Write-MatrixLog "Skipping inference for $($Case.Id): $errorText. The managed server will be replaced by the next profile." 'WARN'
        } else {
            Add-CaseTelemetry -Stage 'before-inference' | Out-Null
            Write-MatrixLog "Inference started: $($Case.Id); prompt chars=$($Prompt.Length); max_tokens=$MaxTokens."
            $requestSent = $true
            $request = Invoke-QwenMatrixRequest -Prompt $Prompt -MaxTokens $MaxTokens
            $response = $request.Response; $wall = $request.WallSeconds
        }
        if ($requestSent) {
            if ($response.usage) { $promptTokens = [int]$response.usage.prompt_tokens; $completionTokens = [int]$response.usage.completion_tokens }
            if ($response.timings) {
                $promptMs = [double]$response.timings.prompt_ms; $prefillTps = [double]$response.timings.prompt_per_second
                $decodeMs = [double]$response.timings.predicted_ms; $decodeTps = [double]$response.timings.predicted_per_second
            }
            Add-CaseTelemetry -Stage 'after-inference' | Out-Null
        }
        if ($requestSent) {
            $logPath = Get-QwenLatestLogPath
            $timing = Get-QwenTimingFromLog -LogPath $logPath
            if ($promptMs -le 0 -and $timing -and $timing.Prompt) { $promptMs = $timing.Prompt.Ms; $prefillTps = $timing.Prompt.TPS; if ($promptTokens -le 0) { $promptTokens = $timing.Prompt.Tokens } }
            if ($decodeMs -le 0 -and $timing -and $timing.Decode) { $decodeMs = $timing.Decode.Ms; $decodeTps = $timing.Decode.TPS; if ($completionTokens -le 0) { $completionTokens = $timing.Decode.Tokens } }
            if ($timing) { @($timing.PromptLine, $timing.DecodeLine) | Set-Content -LiteralPath (Join-Path $caseDir 'timing-lines.txt') -Encoding UTF8 }
            Save-MatrixJson -Path (Join-Path $caseDir 'response.json') -Value $response
            try { Copy-QwenServerLogs -Label 'completed' | Out-Null } catch {}
            if ($promptMs -le 0 -or $decodeMs -le 0 -or $prefillTps -le 0 -or $decodeTps -le 0) { throw 'Inference returned but valid prefill/decode timings were not found in API response or server log.' }
            $promptComparable = $false
            if ($Baseline -and $promptTokens -gt 0) { $promptComparable = ([math]::Abs($promptTokens - [int]$Baseline.prompt_tokens) -le 100) }
            if ($Baseline -and -not $promptComparable) { Write-MatrixLog "$($Case.Id): prompt tokens $promptTokens differ from expected $($Baseline.prompt_tokens); speed comparison will be marked non-identical." 'WARN' }
            if ($Case.MTP) {
                $toolCallStatus = Invoke-QwenToolSmoke -CaseDir $caseDir
                Write-MatrixLog "$($Case.Id) tool-call smoke: $toolCallStatus" $(if ($toolCallStatus -eq 'PASS') { 'PASS' } else { 'WARN' })
            }
            if ($ExpectedNeedles.Count -gt 0) {
                $content = ''
                try { $content = [string]$response.choices[0].message.content } catch {}
                if ($promptTokens -lt 100000 -or $promptTokens -gt 125000) {
                    $qualityStatus = 'INVALID_CONTEXT_FILL_' + $promptTokens
                } else {
                    $missing = New-Object System.Collections.Generic.List[string]
                    foreach ($needleItem in $ExpectedNeedles) {
                        $field = if ($needleItem.Field) { [string]$needleItem.Field } else { 'AUDIT_KEY' }
                        $needlePattern = '(?im)Module\s+' + [regex]::Escape([string]$needleItem.Module) + '\s*:\s*.*?' + [regex]::Escape($field) + '\s*=\s*' + [regex]::Escape([string]$needleItem.Value)
                        if ($content -notmatch $needlePattern) { $missing.Add([string]$needleItem.Module) }
                    }
                    if ($missing.Count -eq 0) { $qualityStatus = 'PASS' }
                    else { $qualityStatus = 'FAIL_MISSING_MODULES_' + ($missing -join '_') }
                }
                Set-Content -LiteralPath (Join-Path $caseDir 'quality-response.txt') -Value $content -Encoding UTF8
                Write-MatrixLog "$($Case.Id) retrieval gate: $qualityStatus (prompt tokens=$promptTokens)" $(if ($qualityStatus -eq 'PASS') { 'PASS' } else { 'WARN' })
            }
            $status = 'PASS'
            Write-MatrixLog "$($Case.Id) completed: prompt=$promptTokens, prefill=$prefillTps tok/s, decode=$decodeTps tok/s, wall=$wall sec." 'PASS'
        }
    } catch {
        $errorText = $_.Exception.Message
        Write-MatrixLog "$($Case.Id) failed: $errorText" 'ERROR'
        if (-not $requestSent) {
            $currentManaged = Get-QwenManagedServer
            $currentListeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
            $currentPortListening = @($currentListeners | Where-Object { $_.Port -eq [int]$config.Port }).Count -gt 0
            if ($currentPortListening -and -not $currentManaged) {
                $script:FatalStop = $true
                $script:FatalReason = "A listener appeared on port $($config.Port) after failed startup, but it is not this package's managed Qwen4 process. Matrix stopped without touching it."
            }
        }
        if ($script:RequestTimedOut) {
            $script:FatalStop = $true
            $script:FatalReason = "Request timed out during $($Case.Id); server left untouched to avoid interrupting inference."
        } elseif ($requestSent) {
            $busyAfterError = Get-QwenSlotBusy
            if ($busyAfterError -eq $true -or $null -eq $busyAfterError) {
                $script:FatalStop = $true
                $script:FatalReason = "Request failed during $($Case.Id) and the backend did not prove the slot idle; matrix stopped without restarting the server."
            }
        }
        try { Copy-QwenServerLogs -Label 'failed' | Out-Null } catch {}
    }
    $stats = Get-CaseTelemetryStats
    $row = New-ResultRow -Case $Case -Status $status -CaseDir $caseDir -Response $response -Baseline $Baseline -PromptHash $promptHash `
        -PromptTokens $promptTokens -CompletionTokens $completionTokens -PromptMs $promptMs -DecodeMs $decodeMs `
        -PrefillTps $prefillTps -DecodeTps $decodeTps -WallSeconds $wall -Stats $stats -ErrorText $errorText `
        -PromptComparable ($Baseline -and $promptTokens -gt 0 -and [math]::Abs($promptTokens - [int]$Baseline.prompt_tokens) -le 100) -QualityStatus $qualityStatus -ToolCallStatus $toolCallStatus
    if ($Case.Id -eq 'q4q4-128k-b512-u128-t6-fit1024-faon' -and $status -eq 'PASS' -and $prefillTps -gt 0 -and $decodeTps -gt 0) {
        $script:Q4Baseline = [pscustomobject]@{ PrefillTokensPerSec = $prefillTps; DecodeTokensPerSec = $decodeTps }
        $row.DeltaVsQ4BasePrefillPercent = 0.0
        $row.DeltaVsQ4BaseDecodePercent = 0.0
        $row.ScoreVsQ4Base = 1.0
    }
    $null = $script:Results.Add($row)
    Save-MatrixProgress
    if (-not $script:FatalStop -and $status -eq 'PASS') {
        $busy = Get-QwenSlotBusy
        if ($busy -eq $true) {
            $idleDeadline = (Get-Date).AddMinutes(5)
            while ($busy -eq $true -and (Get-Date) -lt $idleDeadline) { Start-Sleep -Seconds 5; $busy = Get-QwenSlotBusy }
            if ($busy -eq $true) { $script:FatalStop = $true; $script:FatalReason = "Server still reports a busy slot after $($Case.Id). Matrix stopped to avoid interrupting inference." }
        } elseif ($null -eq $busy) { Start-Sleep -Seconds 5 }
    }
    return $row
}

function Get-ExistingQ4_128KResult {
    $dirs = @(Get-ChildItem -LiteralPath $benchRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -like '*-optimize-q4_0-q4_0-128k' } | Sort-Object LastWriteTime -Descending)
    foreach ($dir in $dirs) {
        $path = Join-Path $dir.FullName 'summary.json'
        if (-not (Test-Path -LiteralPath $path)) { continue }
        try {
            $s = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
            $expectedHash = [string]($baselineByContext['131072'].prompt_sha256)
            $hashMatches = (-not $expectedHash) -or ([string]$s.PromptSHA256 -eq $expectedHash)
            $tokensMatch = ($null -ne $s.CandidatePromptTokens -and [math]::Abs([int]$s.CandidatePromptTokens - 109421) -le 100)
            $metaPath = Join-Path $dir.FullName 'run-metadata.json'
            $meta = if (Test-Path -LiteralPath $metaPath) { Get-Content -LiteralPath $metaPath -Raw | ConvertFrom-Json } else { $null }
            $profileMatches = $false
            if ($meta) {
                $profileMatches = ([int]$meta.BatchSize -eq 512 -and [int]$meta.UBatchSize -eq 128 -and [int]$meta.Threads -eq 6 -and
                    -not [bool]$meta.MTP -and [string]$meta.FitMode -eq 'on' -and [string]$meta.LoadMode -eq 'mmap' -and [string]$meta.LazyMode -eq 'on')
            }
            if ([string]$s.Status -eq 'PASS' -and [string]$s.RollbackStatus -eq 'RESTORED_Q8_0' -and [bool]$s.PromptTokenCountComparable -and
                [int]$s.ContextSize -eq 131072 -and $hashMatches -and $tokensMatch -and $profileMatches) {
                return [pscustomobject]@{ Summary = $s; Directory = $dir.FullName; Metadata = $meta; PleEvidence = $null }
            }
        } catch {}
    }

    # The user's completed Q4/Q4 run was supplied as a benchmark archive. Reuse its
    # verified summary if the local expanded benchmark folder is unavailable.
    $referencePath = Join-Path $PSScriptRoot 'references\existing-q4q4-128k-reference.json'
    if (Test-Path -LiteralPath $referencePath) {
        try {
            $reference = Get-Content -LiteralPath $referencePath -Raw | ConvertFrom-Json
            $s = $reference.Summary
            $meta = $reference.Metadata
            $expectedHash = [string]($baselineByContext['131072'].prompt_sha256)
            $valid = ([string]$s.Status -eq 'PASS' -and [string]$s.RollbackStatus -eq 'RESTORED_Q8_0' -and
                [bool]$s.PromptTokenCountComparable -and [int]$s.ContextSize -eq 131072 -and
                [string]$s.PromptSHA256 -eq $expectedHash -and [int]$s.CandidatePromptTokens -eq 109421 -and
                [int]$meta.BatchSize -eq 512 -and [int]$meta.UBatchSize -eq 128 -and [int]$meta.Threads -eq 6 -and
                -not [bool]$meta.MTP -and [string]$meta.FitMode -eq 'on' -and [string]$meta.LoadMode -eq 'mmap' -and [string]$meta.LazyMode -eq 'on')
            if ($valid) {
                return [pscustomobject]@{
                    Summary = $s; Directory = [string]$reference.Source; Metadata = $meta
                    PleEvidence = [string]$reference.PleEvidence
                }
            }
        } catch {}
    }
    return $null
}

function Add-ExistingQ4ResultToMatrix {
    param($Existing)
    $s = $Existing.Summary
    $baseline = $baselineByContext['131072']
    $p = if ($null -ne $s.CandidatePrefillTokensPerSec) { [double]$s.CandidatePrefillTokensPerSec } else { 0.0 }
    $d = if ($null -ne $s.CandidateDecodeTokensPerSec) { [double]$s.CandidateDecodeTokensPerSec } else { 0.0 }
    $score = Get-CaseScore -Prefill $p -Decode $d -Baseline $baseline
    $script:Q4Baseline = [pscustomobject]@{ PrefillTokensPerSec = $p; DecodeTokensPerSec = $d }
    $row = [pscustomobject]@{
        CaseId = 'q4q4-128k-b512-u128-t6-existing'; Status = 'REUSED_EXISTING'; TestType = 'performance'; ContextSize = 131072; PromptLines = 3600
        CacheK = 'q4_0'; CacheV = 'q4_0'; Batch = 512; UBatch = 128; Threads = 6; ThreadsBatch = 0
        FitTarget_MiB = 1024; FlashAttention = 'on'; MTP = $false; MtpDraftNMax = 1
        PromptTokens = $s.CandidatePromptTokens; ExpectedPromptTokens = 109421; PromptComparable = $true; PromptSHA256 = $s.PromptSHA256
        PrefillTokensPerSec = $p; DecodeTokensPerSec = $d; PrefillDeltaPercent = $s.PrefillDeltaPercent; DecodeDeltaPercent = $s.DecodeDeltaPercent
        BalancedScoreVsQ8 = $score; DeltaVsQ4BasePrefillPercent = 0.0; DeltaVsQ4BaseDecodePercent = 0.0; ScoreVsQ4Base = 1.0
        PromptMs = $s.CandidatePromptMs; DecodeMs = $s.CandidateDecodeMs; CompletionTokens = $s.CandidateCompletionTokens
        WallSeconds = $s.CandidateWallSeconds; TelemetrySamples = $s.TelemetrySamples; MinFreeRAM_GB = $s.MinFreeRAM_GB
        MinGPUFree_MiB = $s.MinGPUFree_MiB; PeakWorkingSet_GB = $s.PeakWorkingSet_GB; PeakPrivateMemory_GB = $s.PeakPrivateMemory_GB
        PeakGPUUsed_MiB = $s.PeakGPUUsed_MiB; AverageGPUUtilization_pct = $null; PeakPagesPerSec = $null
        MemorySafe = ([double]$s.MinFreeRAM_GB -ge 3.0 -and [double]$s.MinGPUFree_MiB -ge 350)
        QualityStatus = 'NOT_TESTED'; ToolCallStatus = 'NOT_APPLICABLE'; Error = ''; OutputDirectory = $Existing.Directory
    }
    $null = $script:Results.Add($row)
    if ($Existing.Directory -and (Test-Path -LiteralPath $Existing.Directory -PathType Container)) {
        $script:ExistingQ4Directory = $Existing.Directory
    }
    if ($Existing.PleEvidence) { $script:PleEvidence = [string]$Existing.PleEvidence }
    Write-MatrixLog "Reusing completed Q4_0/Q4_0 128K result from $($Existing.Directory); no repeat run." 'PASS'
    Save-MatrixProgress
}

function Add-Q8BaselineRow {
    $b = $baselineByContext['131072']
    $m = $b.memory_final_snapshot
    $row = [pscustomobject]@{
        CaseId = 'baseline-q8q8-128k-existing'; Status = 'REUSED_BASELINE'; TestType = 'baseline'; ContextSize = 131072; PromptLines = 3600
        CacheK = 'q8_0'; CacheV = 'q8_0'; Batch = 512; UBatch = 128; Threads = 6; ThreadsBatch = 0
        FitTarget_MiB = 1024; FlashAttention = 'on'; MTP = $false; MtpDraftNMax = 1
        PromptTokens = [int]$b.prompt_tokens; ExpectedPromptTokens = [int]$b.prompt_tokens; PromptComparable = $true; PromptSHA256 = [string]$b.prompt_sha256
        PrefillTokensPerSec = [double]$b.prefill_tokens_per_sec; DecodeTokensPerSec = [double]$b.decode_tokens_per_sec
        PrefillDeltaPercent = 0.0; DecodeDeltaPercent = 0.0; BalancedScoreVsQ8 = 1.0
        DeltaVsQ4BasePrefillPercent = $null; DeltaVsQ4BaseDecodePercent = $null; ScoreVsQ4Base = $null
        PromptMs = [double]$b.prompt_ms; DecodeMs = [double]$b.decode_ms; CompletionTokens = [int]$b.completion_tokens
        WallSeconds = [double]$b.wall_seconds_approx; TelemetrySamples = 0
        MinFreeRAM_GB = $null; MinGPUFree_MiB = $null
        PeakWorkingSet_GB = $null; PeakPrivateMemory_GB = $null; PeakGPUUsed_MiB = $null
        BaselineFinalFreeRAM_GB = [double]$m.free_ram_gb; BaselineFinalGPUFree_MiB = [double]$m.gpu_free_mib
        AverageGPUUtilization_pct = $null; PeakPagesPerSec = $null
        MemorySafe = ([double]$m.free_ram_gb -ge 3.0 -and [double]$m.gpu_free_mib -ge 350)
        QualityStatus = 'NOT_TESTED'; ToolCallStatus = 'NOT_APPLICABLE'; Error = ''; OutputDirectory = [string]$b.source
    }
    $null = $script:Results.Add($row)
    Write-MatrixLog 'Reusing the completed Q8_0/Q8_0 128K baseline; no performance baseline will be repeated.' 'PASS'
    Save-MatrixProgress
}

function New-NeedlePrompt {
    $needles = @(
        [pscustomobject]@{ Module = 80; Field = 'AUDIT_KEY'; Value = 'Q4NEEDLE-A7K2-M9PX' },
        [pscustomobject]@{ Module = 900; Field = 'AUDIT_KEY'; Value = 'Q4NEEDLE-B4R8-T2VW' },
        [pscustomobject]@{ Module = 1800; Field = 'AUDIT_KEY'; Value = 'Q4NEEDLE-C6N3-H8JD' },
        [pscustomobject]@{ Module = 2700; Field = 'AUDIT_KEY'; Value = 'Q4NEEDLE-D9F5-P1LC' },
        [pscustomobject]@{ Module = 3550; Field = 'AUDIT_KEY'; Value = 'Q4NEEDLE-E2W7-Z6QS' },
        [pscustomobject]@{ Module = 1420; Field = 'ROUTE_TO'; Value = 'Module 2870' },
        [pscustomobject]@{ Module = 2870; Field = 'CHAIN_VALUE'; Value = 'Q4CHAIN-R8V3-N5KD' }
    )
    $items = New-Object System.Collections.Generic.List[string]
    for ($i = 1; $i -le 3600; $i++) {
        $line = "Module $i : service_$($i) processes requests, validates configuration, checks dependencies, records execution status and returns diagnostic information."
        $needle = $needles | Where-Object { $_.Module -eq $i -and $_.Field -eq 'AUDIT_KEY' } | Select-Object -First 1
        if ($needle) { $line += " AUDIT_KEY=$($needle.Value)." }
        if ($i -eq 1420) { $line += " ROUTE_TO=Module 2870." }
        if ($i -eq 2870) { $line += " CHAIN_VALUE=Q4CHAIN-R8V3-N5KD." }
        $items.Add($line)
    }
    $payload = $items -join "`n"
    $prompt = "$payload`n`nRetrieve the five AUDIT_KEY values from Modules 80, 900, 1800, 2700 and 3550. Then follow ROUTE_TO from Module 1420 to the referenced module and retrieve its CHAIN_VALUE. Return exactly seven lines: Module N: FIELD=VALUE. Do not guess or add commentary."
    return [pscustomobject]@{ Prompt = $prompt; Expected = $needles }
}

function Write-MatrixFinalReport {
    $perf = @($script:Results | Where-Object {
        $_.TestType -eq 'performance' -and $_.ContextSize -eq 131072 -and
        $_.PromptComparable -and $_.Status -in @('PASS','REUSED_EXISTING','REUSED_PRIOR_MATRIX')
    })
    $ranked = @($perf | Where-Object {
        -not $_.MTP -and $_.MemorySafe -and $null -ne $_.BalancedScoreVsQ8
    } | Sort-Object { [double]$_.BalancedScoreVsQ8 } -Descending)
    $mtpRow = @($script:Results | Where-Object { $_.TestType -eq 'performance' -and $_.MTP } | Select-Object -Last 1)[0]
    $qualityRows = @($script:Results | Where-Object { $_.TestType -eq 'quality' })
    $q8Quality = @($qualityRows | Where-Object { $_.CacheK -eq 'q8_0' -and $_.CacheV -eq 'q8_0' } | Select-Object -Last 1)[0]
    $candidateQuality = @($qualityRows | Where-Object { $_.CacheK -ne 'q8_0' -or $_.CacheV -ne 'q8_0' } | Select-Object -Last 1)[0]
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add('# Qwen4 — 128K optimization matrix')
    $lines.Add('')
    $lines.Add("- Run: $runId")
    $lines.Add('- Engine: llama.cpp only; Strata excluded.')
    $lines.Add('- Model: Qwen4-35B-A3B Abliterated UD-IQ4_XS.')
    $lines.Add('- Hardware target: Ryzen 5 5600X, 32 GB RAM, GTX 1080 Ti 11 GB.')
    $lines.Add('- **Every inference profile uses context size 131072.** No 16K/32K/64K sweeps are scheduled.')
    $lines.Add('- Performance prompt: exact 3,600-line baseline prompt, expected 109,421 tokens.')
    $lines.Add('- Existing Q8_0/Q8_0 baseline and completed Q4_0/Q4_0 128K run are reused; neither is repeated.')
    $lines.Add('- Q8 baseline memory is a single final snapshot only; new matrix candidates receive five-second telemetry during loading and inference.')
    $lines.Add('- Unattended memory guard: skip inference below 3 GB free RAM or 350 MiB free VRAM; candidate eligibility also requires both minimums to stay above these thresholds.')
    $lines.Add('- Flash Attention off is tested last; PLE lazy/mmap stays on because its 10.9 GiB lazy-read behavior is already evidenced.')
    $lines.Add('- config/qwen4.psd1 modified: no.')
    $lines.Add("- Completed result rows: $($script:Results.Count)")
    $lines.Add("- Fatal stop: $($script:FatalStop) $($script:FatalReason)")
    $lines.Add('')
    $lines.Add('## Existing performance references')
    $lines.Add('')
    $lines.Add('| Profile | Prefill tok/s | Decode tok/s | Δ prefill | Δ decode | Score | Source |')
    $lines.Add('|---|---:|---:|---:|---:|---:|---|')
    foreach ($r in @($script:Results | Where-Object { $_.Status -in @('REUSED_BASELINE','REUSED_EXISTING') })) {
        $sourceLabel = if ($r.TestType -eq 'baseline') { 'Q8 baseline; reused' } else { 'Completed Q4 run; reused' }
        $lines.Add("| $($r.CaseId) | $($r.PrefillTokensPerSec) | $($r.DecodeTokensPerSec) | $($r.PrefillDeltaPercent)% | $($r.DecodeDeltaPercent)% | $($r.BalancedScoreVsQ8) | $sourceLabel |")
    }
    $lines.Add('')
    $lines.Add('## 128K performance ranking')
    $lines.Add('')
    $lines.Add('| Profile | Status | KV K/V | Batch/Ubatch | Threads / batch-threads | Fit target MiB | Flash | Prefill tok/s | Decode tok/s | Δ vs Q8 prefill | Δ vs Q8 decode | Score vs Q8 | Δ vs Q4 prefill | Δ vs Q4 decode | Score vs Q4 | Min RAM GB | Min VRAM MiB |')
    $lines.Add('|---|---|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|')
    foreach ($r in $ranked) {
        $tb = if ([int]$r.ThreadsBatch -gt 0) { [string]$r.ThreadsBatch } else { 'default' }
        $lines.Add("| $($r.CaseId) | $($r.Status) | $($r.CacheK)/$($r.CacheV) | $($r.Batch)/$($r.UBatch) | $($r.Threads)/$tb | $($r.FitTarget_MiB) | $($r.FlashAttention) | $($r.PrefillTokensPerSec) | $($r.DecodeTokensPerSec) | $($r.PrefillDeltaPercent)% | $($r.DecodeDeltaPercent)% | $($r.BalancedScoreVsQ8) | $($r.DeltaVsQ4BasePrefillPercent)% | $($r.DeltaVsQ4BaseDecodePercent)% | $($r.ScoreVsQ4Base) | $($r.MinFreeRAM_GB) | $($r.MinGPUFree_MiB) |")
    }
    $lines.Add('')
    $lines.Add('The Q8 score is the geometric mean of prefill and decode speed ratios against Q8_0/Q8_0. The Q4 score compares each profile with the already completed Q4_0/Q4_0 512/128/6 reference. Both are ranking aids, not quality metrics.')
    $lines.Add('')
    $lines.Add('## Long-context quality gate')
    $lines.Add('')
    $lines.Add('- The retrieval prompt contains five hidden keys distributed near the beginning, quarter, middle, three-quarter and end positions of the 128K context.')
    $lines.Add('- It also includes a two-hop lookup: Module 1420 points to Module 2870, where the chain value is stored.')
    $lines.Add("- Q8_0/Q8_0 control: $(if ($q8Quality) { $q8Quality.QualityStatus } else { 'NOT_RUN' })")
    $lines.Add("- Selected non-baseline candidate: $(if ($candidateQuality) { $candidateQuality.CaseId } else { 'NOT_RUN' })")
    $lines.Add("- Candidate retrieval result: $(if ($candidateQuality) { $candidateQuality.QualityStatus } else { 'NOT_RUN' })")
    $lines.Add('- A quality result is valid only when the actual prompt size is between 100,000 and 125,000 tokens and all seven expected values are returned.')
    $lines.Add('')
    $lines.Add('## MTP experiment')
    $lines.Add('')
    if ($mtpRow) {
        $lines.Add("- Status: $($mtpRow.Status)")
        $lines.Add("- Decode: $($mtpRow.DecodeTokensPerSec) tok/s")
        $lines.Add("- Tool-call smoke: $($mtpRow.ToolCallStatus)")
        if ($mtpRow.Error) { $lines.Add("- Error: $($mtpRow.Error)") }
        $lines.Add('- MTP is informational only and is not automatically selected as the final profile.')
    } else { $lines.Add('MTP skipped or not reached.') }
    $lines.Add('')
    $lines.Add('## PLE and memory placement')
    $lines.Add('')
    $pleText = if ($script:PleEvidence) { [string]$script:PleEvidence } else { 'Existing startup log not found; no new PLE placement experiment was run.' }
    if (-not $script:PleEvidence -and $script:ExistingQ4Directory) {
        $pleLog = Join-Path $script:ExistingQ4Directory 'server-logs\server-candidate-startup.err.log'
        if (Test-Path -LiteralPath $pleLog) {
            $pleLine = Select-String -LiteralPath $pleLog -Pattern 'per_layer_token_embd\.weight.*lazy read enabled' | Select-Object -Last 1
            if ($pleLine) { $pleText = [string]$pleLine.Line.Trim() }
        }
    }
    $lines.Add("- Existing PLE evidence: $pleText")
    $lines.Add('- The 10.9 GiB PLE tensor was already observed using lazy mapped reads. Manual tensor override is not part of this matrix because the earlier run showed a conflict with automatic fit.')
    $lines.Add('- Lazy mode remains on and load mode remains mmap. Disabling lazy reads or mlock-ing the full mapping is deliberately excluded on this 32 GB system.')
    $lines.Add('')
    $lines.Add('## Final profile')
    $lines.Add('')
    if ($script:FinalChoice) {
        $lines.Add("- Selected: $($script:FinalChoice.CaseId)")
        $lines.Add("- Reason: $($script:FinalChoice.Reason)")
        $lines.Add("- Final server start: $($script:FinalChoice.StartStatus)")
    } else { $lines.Add('No final profile was selected because the matrix stopped in a potentially active request.') }
    $lines.Add('- Experimental settings are launch-time overrides only. config/qwen4.psd1 remains unchanged.')
    $lines.Add('')
    $lines.Add('## All cases')
    $lines.Add('')
    $lines.Add('| Case | Status | Type | Context | KV | Batch/Ubatch | Threads / batch-threads | Fit | Flash | MTP | Prompt tokens | Prefill | Decode | Δ vs Q8 | Δ vs Q4 | Quality | Tool | Error |')
    $lines.Add('|---|---|---|---:|---|---:|---:|---:|---|---|---:|---:|---:|---:|---:|---|---|---|')
    foreach ($r in $script:Results) {
        $tb = if ([int]$r.ThreadsBatch -gt 0) { [string]$r.ThreadsBatch } else { 'default' }
        $err = ([string]$r.Error -replace '\|','/')
        $lines.Add("| $($r.CaseId) | $($r.Status) | $($r.TestType) | $($r.ContextSize) | $($r.CacheK)/$($r.CacheV) | $($r.Batch)/$($r.UBatch) | $($r.Threads)/$tb | $($r.FitTarget_MiB) | $($r.FlashAttention) | $($r.MTP) | $($r.PromptTokens) | $($r.PrefillTokensPerSec) | $($r.DecodeTokensPerSec) | $($r.BalancedScoreVsQ8) | $($r.ScoreVsQ4Base) | $($r.QualityStatus) | $($r.ToolCallStatus) | $err |")
    }
    $lines.Add('')
    $lines.Add('## Files')
    $lines.Add('- matrix-results.csv / matrix-results.json — all measurements and status.')
    $lines.Add('- cases/<case-id>/telemetry.csv — RAM, commit, pagefile, process memory, VRAM and GPU utilization every five seconds, including model loading.')
    $lines.Add('- cases/<case-id>/server-logs/ — llama.cpp logs.')
    $lines.Add('- cases/<case-id>/response.json and quality-response.txt — model outputs.')
    $lines.Add('- matrix-state.json — incremental progress.')
    $lines.Add('')
    $reportPath = Join-Path $runDir 'report.md'
    Set-Content -LiteralPath $reportPath -Value ($lines -join "`r`n") -Encoding UTF8
    $final = [pscustomobject]@{
        RunId = $runId; StartedAt = $script:MatrixStartedAt; FinishedAt = (Get-Date).ToString('o')
        Engine = 'llama.cpp'; ModelAlias = $alias; BackendCommit = [string]$baselineFile.backend_commit
        StrataIncluded = $false; ContextSize = 131072; LowerContextSweep = $false
        PerformancePromptSHA256 = [string]$baselineByContext['131072'].prompt_sha256
        ConfigFileModified = $false; CompletedCases = $script:Results.Count; FatalStop = $script:FatalStop
        FatalReason = $script:FatalReason; FinalChoice = $script:FinalChoice
        Results = $script:Results.ToArray(); OutputDirectory = $runDir
    }
    Save-MatrixJson -Path (Join-Path $runDir 'final.json') -Value $final
    return $final
}

if ([string]$config.ModelAlias -ne [string]$baselineFile.model_alias) {
    throw "Model alias mismatch: config/qwen4.psd1 has '$($config.ModelAlias)' but the baseline was recorded for '$($baselineFile.model_alias)'."
}
foreach ($requiredModelFile in @($paths.Shard1, $paths.Shard2)) {
    if (-not (Test-Path -LiteralPath $requiredModelFile -PathType Leaf)) { throw "Required GGUF shard not found: $requiredModelFile" }
}
$backendVersionText = (& $paths.Server --version 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0) { throw 'Could not read the current llama-server version; refusing to compare against a potentially different backend.' }
if ($baselineFile.backend_commit -and $backendVersionText -notmatch [regex]::Escape([string]$baselineFile.backend_commit)) {
    throw "Backend commit mismatch. Baseline expects $($baselineFile.backend_commit), current backend reports: $backendVersionText"
}

Write-MatrixLog "Starting fixed-128K Qwen4 optimization matrix. Output: $runDir"
Write-MatrixLog 'Strata excluded. Context is fixed at 131072. Existing Q8 and Q4 measurements will be reused; config/qwen4.psd1 will not be edited.'
Write-MatrixLog ("Backend version confirmed against baseline: " + ($backendVersionText.Trim() -replace '\r?\n', ' ')) 'PASS'
Save-MatrixProgress
Enable-QwenSystemAwake
Wait-ForCurrentExperiment

$baseline = $baselineByContext['131072']
$performancePrompt = New-QwenPrompt -Lines 3600
$performancePromptHash = Get-QwenSha256 -Text $performancePrompt
if ($performancePromptHash -ne [string]$baseline.prompt_sha256) {
    throw "128K performance prompt SHA256 mismatch. Expected $($baseline.prompt_sha256), got $performancePromptHash. No test was started."
}
Add-Q8BaselineRow

$existingQ4 = Get-ExistingQ4_128KResult
if ($existingQ4) {
    Add-ExistingQ4ResultToMatrix -Existing $existingQ4
} else {
    Write-MatrixLog 'No verified completed Q4_0/Q4_0 128K summary was found. The baseline Q4_0/Q4_0 profile will be measured once.' 'WARN'
}

$cases = New-Object System.Collections.ArrayList
function Add-MatrixCase {
    param(
        [string]$Id, [string]$K, [string]$V,
        [int]$Batch = 512, [int]$UBatch = 128,
        [int]$Threads = 6, [int]$ThreadsBatch = 0,
        [int]$FitTarget = 1024, [string]$Flash = 'on',
        [bool]$MTP = $false, [int]$MtpN = 3
    )
    $null = $cases.Add([pscustomobject]@{
        Id = $Id; TestType = 'performance'; ContextSize = 131072; PromptLines = 3600
        K = $K; V = $V; Batch = $Batch; UBatch = $UBatch; Threads = $Threads
        ThreadsBatch = $ThreadsBatch; FitTarget = $FitTarget; FlashAttention = $Flash
        MTP = $MTP; MtpN = $MtpN
    })
}

# Reuse the completed Q4/Q4 baseline; only measure it if no valid completed result exists.
if (-not $existingQ4) {
    Add-MatrixCase 'q4q4-128k-b512-u128-t6-fit1024-faon' 'q4_0' 'q4_0'
}

# KV cache matrix — context and prompt remain exactly 128K / 109,421 tokens.
Add-MatrixCase 'q8q4-128k-b512-u128-t6' 'q8_0' 'q4_0'
Add-MatrixCase 'q4q8-128k-b512-u128-t6' 'q4_0' 'q8_0'
Add-MatrixCase 'q8q5-128k-b512-u128-t6' 'q8_0' 'q5_0'
Add-MatrixCase 'q5q8-128k-b512-u128-t6' 'q5_0' 'q8_0'
Add-MatrixCase 'q5q5-128k-b512-u128-t6' 'q5_0' 'q5_0'

# Batch / ubatch matrix. Each case changes only the pair from the Q4/Q4 reference.
Add-MatrixCase 'q4q4-128k-b256-u64-t6' 'q4_0' 'q4_0' 256 64
Add-MatrixCase 'q4q4-128k-b512-u256-t6' 'q4_0' 'q4_0' 512 256
Add-MatrixCase 'q4q4-128k-b768-u128-t6' 'q4_0' 'q4_0' 768 128

# CPU thread matrix: generation threads and batch/prefill threads are isolated.
Add-MatrixCase 'q4q4-128k-b512-u128-t8-tb6' 'q4_0' 'q4_0' 512 128 8 6
Add-MatrixCase 'q4q4-128k-b512-u128-t12-tb6' 'q4_0' 'q4_0' 512 128 12 6
Add-MatrixCase 'q4q4-128k-b512-u128-t6-tb12' 'q4_0' 'q4_0' 512 128 6 12

# Automatic GPU-fit margin. Lower margin may offload more; higher margin is the safer comparison.
Add-MatrixCase 'q4q4-128k-fit768' 'q4_0' 'q4_0' 512 128 6 0 768
Add-MatrixCase 'q4q4-128k-fit1280' 'q4_0' 'q4_0' 512 128 6 0 1280

# MTP is informational only; it is never auto-selected without a separate OpenCode check.
if (-not $SkipMtp) {
    Add-MatrixCase 'q4q4-128k-mtp3' 'q4_0' 'q4_0' 512 128 6 0 1024 'on' $true 3
}

# Flash attention off is last because it may need more memory. Pre-inference RAM/VRAM guards apply.
if (-not $SkipFlashOff) {
    Add-MatrixCase 'q4q4-128k-flashoff' 'q4_0' 'q4_0' 512 128 6 0 1024 'off'
}

foreach ($case in $cases) {
    if ($script:FatalStop) { break }
    $prior = Get-PreviousMatrixResult -Case $case -PromptHash $performancePromptHash
    if ($prior) {
        Add-ReusedPreviousMatrixResult -Previous $prior | Out-Null
    } else {
        Invoke-OneMatrixCase -Case $case -Prompt $performancePrompt -MaxTokens 192 -Baseline $baseline | Out-Null
    }
    if ($script:FatalStop) { break }
}

$bestNonBaseline = $null
if (-not $script:FatalStop) {
    $candidateRows = @($script:Results | Where-Object {
        $_.TestType -eq 'performance' -and $_.Status -in @('PASS','REUSED_EXISTING','REUSED_PRIOR_MATRIX') -and
        $_.PromptComparable -and $_.MemorySafe -and -not $_.MTP -and
        ($_.CacheK -ne 'q8_0' -or $_.CacheV -ne 'q8_0') -and
        $null -ne $_.BalancedScoreVsQ8
    } | Sort-Object { [double]$_.BalancedScoreVsQ8 } -Descending)
    if ($candidateRows.Count -gt 0) { $bestNonBaseline = $candidateRows[0] }
}

$q8QualityStatus = 'NOT_RUN'
$candidateQualityStatus = 'NOT_RUN'
if (-not $script:FatalStop -and -not $SkipQualityGate) {
    Write-MatrixLog 'Starting the 128K retrieval gate: Q8/Q8 control, then the best safe non-baseline profile selected by measured performance.'
    $needle = New-NeedlePrompt
    $q8Case = [pscustomobject]@{
        Id = 'quality-needle-q8q8-128k-control'; TestType = 'quality'; ContextSize = 131072; PromptLines = 3600
        K = 'q8_0'; V = 'q8_0'; Batch = 512; UBatch = 128; Threads = 6; ThreadsBatch = 0
        FitTarget = 1024; FlashAttention = 'on'; MTP = $false; MtpN = 3
    }
    $needleHash = Get-QwenSha256 -Text $needle.Prompt
    $priorQ8Quality = Get-PreviousMatrixResult -Case $q8Case -PromptHash $needleHash
    if ($priorQ8Quality) {
        $q8QualityRow = Add-ReusedPreviousMatrixResult -Previous $priorQ8Quality
    } else {
        $q8QualityRow = Invoke-OneMatrixCase -Case $q8Case -Prompt $needle.Prompt -MaxTokens 192 -Baseline $null -ExpectedNeedles $needle.Expected
    }
    $q8QualityStatus = [string]$q8QualityRow.QualityStatus

    if (-not $script:FatalStop -and $bestNonBaseline) {
        $candidateCase = [pscustomobject]@{
            Id = "quality-needle-candidate-$($bestNonBaseline.CaseId)"; TestType = 'quality'; ContextSize = 131072; PromptLines = 3600
            K = [string]$bestNonBaseline.CacheK; V = [string]$bestNonBaseline.CacheV
            Batch = [int]$bestNonBaseline.Batch; UBatch = [int]$bestNonBaseline.UBatch
            Threads = [int]$bestNonBaseline.Threads; ThreadsBatch = [int]$bestNonBaseline.ThreadsBatch
            FitTarget = [int]$bestNonBaseline.FitTarget_MiB; FlashAttention = [string]$bestNonBaseline.FlashAttention
            MTP = $false; MtpN = 3
        }
        $priorCandidateQuality = Get-PreviousMatrixResult -Case $candidateCase -PromptHash $needleHash
        if ($priorCandidateQuality) {
            $candidateQualityRow = Add-ReusedPreviousMatrixResult -Previous $priorCandidateQuality
        } else {
            $candidateQualityRow = Invoke-OneMatrixCase -Case $candidateCase -Prompt $needle.Prompt -MaxTokens 192 -Baseline $null -ExpectedNeedles $needle.Expected
        }
        $candidateQualityStatus = [string]$candidateQualityRow.QualityStatus
        $bestNonBaseline.QualityStatus = $candidateQualityStatus
    } elseif (-not $bestNonBaseline) {
        Write-MatrixLog 'No safe, completed non-baseline profile is available for the candidate retrieval gate.' 'WARN'
    }
}

# Select a final temporary launch profile. A non-baseline profile is eligible only if it is faster overall,
# memory-safe, and passes retrieval while the Q8 control also passes.
$finalCase = [pscustomobject]@{
    Id = 'final-q8q8-128k-baseline'; TestType = 'final'; ContextSize = 131072; PromptLines = 3600
    K = 'q8_0'; V = 'q8_0'; Batch = 512; UBatch = 128; Threads = 6; ThreadsBatch = 0
    FitTarget = 1024; FlashAttention = 'on'; MTP = $false; MtpN = 3
}
$finalReason = 'Keep the proven Q8_0/Q8_0 baseline: no non-baseline candidate has both a score above 1.0 and a passing 128K retrieval comparison.'
if ($bestNonBaseline -and [double]$bestNonBaseline.BalancedScoreVsQ8 -gt 1.0 -and
    $q8QualityStatus -eq 'PASS' -and $candidateQualityStatus -eq 'PASS') {
    $finalCase = [pscustomobject]@{
        Id = "final-$($bestNonBaseline.CaseId)"; TestType = 'final'; ContextSize = 131072; PromptLines = 3600
        K = [string]$bestNonBaseline.CacheK; V = [string]$bestNonBaseline.CacheV
        Batch = [int]$bestNonBaseline.Batch; UBatch = [int]$bestNonBaseline.UBatch
        Threads = [int]$bestNonBaseline.Threads; ThreadsBatch = [int]$bestNonBaseline.ThreadsBatch
        FitTarget = [int]$bestNonBaseline.FitTarget_MiB; FlashAttention = [string]$bestNonBaseline.FlashAttention
        MTP = $false; MtpN = 3
    }
    $finalReason = "Candidate exceeded Q8 baseline score ($($bestNonBaseline.BalancedScoreVsQ8)) and passed the 128K retrieval gate."
}

if (-not $script:FatalStop) {
    $script:CurrentCase = $finalCase
    $script:CurrentCaseDir = Join-Path (Join-Path $runDir 'cases') 'final-selected-profile'
    $script:TelemetryRows = New-Object System.Collections.ArrayList
    New-Item -ItemType Directory -Force -Path $script:CurrentCaseDir | Out-Null
    $startStatus = 'PASS'
    try {
        Start-QwenMatrixProfile -Case $finalCase | Out-Null
        Add-CaseTelemetry -Stage 'final-server-ready' | Out-Null
        Write-MatrixLog "Final temporary server is ready: $($finalCase.Id). config/qwen4.psd1 remains unchanged." 'PASS'
    } catch {
        $startStatus = 'FAILED: ' + $_.Exception.Message
        Write-MatrixLog "Could not start selected final profile: $($_.Exception.Message)" 'ERROR'
        if ($finalCase.K -ne 'q8_0' -or $finalCase.V -ne 'q8_0') {
            $fallback = [pscustomobject]@{
                Id = 'final-q8q8-128k-fallback'; TestType = 'final'; ContextSize = 131072; PromptLines = 3600
                K = 'q8_0'; V = 'q8_0'; Batch = 512; UBatch = 128; Threads = 6; ThreadsBatch = 0
                FitTarget = 1024; FlashAttention = 'on'; MTP = $false; MtpN = 3
            }
            $script:CurrentCase = $fallback
            $script:CurrentCaseDir = Join-Path (Join-Path $runDir 'cases') 'final-q8-fallback'
            $script:TelemetryRows = New-Object System.Collections.ArrayList
            New-Item -ItemType Directory -Force -Path $script:CurrentCaseDir | Out-Null
            try {
                Start-QwenMatrixProfile -Case $fallback | Out-Null
                Add-CaseTelemetry -Stage 'final-fallback-ready' | Out-Null
                $finalCase = $fallback
                $finalReason += ' Candidate final launch failed; restored Q8 baseline.'
                $startStatus = 'FALLBACK_Q8_STARTED'
            } catch {
                $startStatus += '; Q8 fallback failed: ' + $_.Exception.Message
                Write-MatrixLog "Q8 fallback could not be started: $($_.Exception.Message)" 'ERROR'
            }
        }
    }
    $script:FinalChoice = [pscustomobject]@{
        CaseId = $finalCase.Id; Reason = $finalReason; StartStatus = $startStatus
        CacheK = $finalCase.K; CacheV = $finalCase.V; Batch = $finalCase.Batch; UBatch = $finalCase.UBatch
        Threads = $finalCase.Threads; ThreadsBatch = $finalCase.ThreadsBatch; FitTarget_MiB = $finalCase.FitTarget
        FlashAttention = $finalCase.FlashAttention
    }
}

$finalReport = Write-MatrixFinalReport
$resultsBundle = Join-Path $benchRoot "$runId-results.zip"
try {
    $bundleScript = Join-Path $paths.ProjectRoot 'tools\project_transfer\package_evidence.py'
    $embeddedPython = Join-Path $paths.ProjectRoot 'core\python313\python.exe'
    if (-not (Test-Path -LiteralPath $bundleScript -PathType Leaf)) { throw 'Evidence ZIP packager is missing.' }
    if (-not (Test-Path -LiteralPath $embeddedPython -PathType Leaf)) { throw 'Embedded Python is missing; refusing unchecked results bundle.' }
    $bundleOutput = & $embeddedPython -I -B $bundleScript --source $runDir --output $resultsBundle --project-root $paths.ProjectRoot 2>&1
    $bundleExit = $LASTEXITCODE
    $bundleOutput | ForEach-Object { Write-MatrixLog ([string]$_) $(if ($bundleExit -eq 0) { 'INFO' } else { 'ERROR' }) }
    if ($bundleExit -ne 0) { throw "Evidence ZIP packager returned exit code $bundleExit." }
    Add-Content -LiteralPath (Join-Path $runDir 'report.md') -Value "`r`n- Results bundle: $resultsBundle" -Encoding UTF8
    if ($finalReport) {
        $finalReport | Add-Member -NotePropertyName ResultsBundlePath -NotePropertyValue $resultsBundle -Force
        Save-MatrixJson -Path (Join-Path $runDir 'final.json') -Value $finalReport
    }
    Write-MatrixLog "Created complete results bundle: $resultsBundle" 'PASS'
} catch {
    Write-MatrixLog "Could not create results bundle: $($_.Exception.Message). Individual result files remain in $runDir." 'WARN'
    $resultsBundle = $null
}
Disable-QwenSystemAwake
Write-MatrixLog "Matrix finished. Cases=$($script:Results.Count); fatalStop=$($script:FatalStop); output=$runDir" $(if ($script:FatalStop) { 'WARN' } else { 'PASS' })
Write-Host ''
Write-Host "Matrix output: $runDir" -ForegroundColor Cyan
Write-Host "Results CSV:   $resultsCsv"
Write-Host "Final report:  $(Join-Path $runDir 'report.md')"
if ($resultsBundle) { Write-Host "Results ZIP:   $resultsBundle" }
if ($script:FatalStop) { Write-Host "Stopped safely: $($script:FatalReason)" -ForegroundColor Yellow; exit 2 }
