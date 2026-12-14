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
. (Join-Path $PSScriptRoot '..\..\..\core\server_profile.ps1')

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$apiKey = Get-QwenApiKey -Config $config -Paths $paths
$baseUri = "http://$($config.Host):$([int]$config.Port)"
$apiUri = "$baseUri/v1"
$alias = [string]$config.ModelAlias
$startScript = Join-Path $paths.ProjectRoot 'management\server\start-qwen4-abliterated.ps1'
$baselinePath = Join-Path $PSScriptRoot 'references\matrix-baseline-128k.json'
$benchRoot = $paths.BenchmarkDirectory
$runId = '{0}-{1}-matrix-128k-qwen4-optimization' -f (Get-Date -Format 'yyyyMMdd-HHmmss-fff'), $PID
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
$script:Q4Baseline = $null
$script:FinalChoice = $null
$script:MatrixStartedAt = (Get-Date).ToString('o')
$matrixLog = Join-Path $runDir 'matrix.log'
$resultsCsv = Join-Path $runDir 'matrix-results.csv'
$resultsJson = Join-Path $runDir 'matrix-results.json'

function Write-MatrixLog {
    param([string]$Message, [string]$Level = 'INFO')
    $line = '[{0}] [{1}] {2}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Message
    Add-Content -LiteralPath $matrixLog -Value $line -Encoding UTF8
    Write-QwenConsoleLine $line
}

function Save-MatrixJson {
    param([string]$Path, $Value)
    ConvertTo-Json -InputObject $Value -Depth 40 | Set-Content -LiteralPath $Path -Encoding UTF8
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
        $items = $response
        if ($response -and $response -isnot [array] -and $response.PSObject.Properties['slots']) { $items = $response.slots }
        elseif ($response -and $response -isnot [array] -and $response.PSObject.Properties['data']) { $items = $response.data }
        $items = @($items)
        if ($items.Count -eq 0) { return $null }
        $unknown = $false
        foreach ($item in $items) {
            if ($null -eq $item -or -not $item.PSObject.Properties['is_processing'] -or $item.is_processing -isnot [bool]) { $unknown = $true }
            elseif ($item.is_processing) { return $true }
        }
        if (-not $unknown) { return $false }
    } catch {}
    return $null
}

function Open-MatrixReservation {
    param([string]$StateDirectory)
    New-Item -ItemType Directory -Force -Path $StateDirectory | Out-Null
    $gatePath = Join-Path $StateDirectory 'matrix-runner.lock'
    $marker = Join-Path $StateDirectory 'matrix-launch.pending'
    try {
        $gate = [IO.File]::Open($gatePath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch { throw "Cannot reserve legacy matrix runner; another run may be active: $($_.Exception.Message)" }
    try {
        if (Test-Path -LiteralPath $marker) {
            throw "A previous launcher outcome is unconfirmed: $marker. Inspect its run and any launcher process before removing the marker."
        }
        return $gate
    } catch {
        $gate.Dispose()
        throw
    }
}

function Test-MatrixFallbackAllowed {
    param($Case)
    # Start-QwenMatrixProfile independently rechecks ownership, port and slots.
    return (-not $script:FatalStop -and ($Case.K -ne 'q8_0' -or $Case.V -ne 'q8_0'))
}

function Assert-MatrixRestartSafe {
    if ($script:FatalStop) { throw $script:FatalReason }
    try { $actualTicket = Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port) }
    catch { $actualTicket = $null }
    if (-not $actualTicket -or $actualTicket -cne $script:MatrixExpectedTicket) {
        $script:FatalStop = $true
        $script:FatalReason = 'Matrix restart withheld: active server instance changed or cannot be verified.'
        throw $script:FatalReason
    }
    $managed = Get-QwenManagedServer
    if ($managed) { Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $managed.PID }
    $portListening = @([System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() |
        Where-Object { $_.Port -eq [int]$config.Port }).Count -gt 0
    if (($managed -and (Get-QwenSlotBusy) -ne $false) -or (-not $managed -and $portListening)) {
        $script:FatalStop = $true
        $script:FatalReason = 'Matrix restart withheld: owned server slots are not proven idle or the port has an unknown owner.'
        throw $script:FatalReason
    }
}

function Test-PreviousOptimizerRunning {
    try {
        $items = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.ProcessId -ne $PID -and [string]$_.CommandLine -match '(?i)optimize-qwen4\.ps1'
        })
        return ($items.Count -gt 0)
    } catch { return $false }
}

function Assert-MatrixCanIgnorePriorQ4Request {
    param($Paths, [int]$Port)
    # Старый отчёт не доказывает активность. Игнорировать его можно лишь
    # если этот экземпляр действительно остановлен и порт свободен.
    $stopped = $false
    try { $stopped = (Get-QwenManagedStartTicket -Paths $Paths -Port $Port) -ceq 'stopped' }
    catch {}
    if (-not $stopped) {
        throw 'The previous Q4 experiment reports a possibly active request, and the server is not proven stopped. No restart.'
    }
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
    $priorQ4RequestUnknown = $false
    if ($oldRuns.Count -gt 0) {
        $completionPath = Join-Path $oldRuns[0].FullName 'completion.json'
        $summaryPath = Join-Path $oldRuns[0].FullName 'summary.json'
        foreach ($recordPath in @($summaryPath, $completionPath)) {
            if (-not (Test-Path -LiteralPath $recordPath)) { continue }
            try {
                $record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
                if ([string]$record.RollbackStatus -eq 'SKIPPED_POSSIBLY_ACTIVE_REQUEST') {
                    $priorQ4RequestUnknown = $true
                }
            } catch {}
        }
        if (-not (Test-Path -LiteralPath $completionPath) -and -not (Test-Path -LiteralPath $summaryPath)) {
            $latestOldRunIncomplete = $true
        }
    }

    if ($priorQ4RequestUnknown) {
        Assert-MatrixCanIgnorePriorQ4Request -Paths $paths -Port ([int]$config.Port)
        Write-MatrixLog 'Previous Q4 request outcome is unknown, but its server is stopped and the port is free.' 'WARN'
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
    if ($managed) {
        Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $managed.PID
    }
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
        if ($null -eq $busy) { throw 'The managed server slots could not be proven idle. Refusing to restart it.' }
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
        $physical = ConvertFrom-MatrixPhysicalMemory $os
        if ($null -ne $physical) { $totalRam = $physical.TotalGiB; $freeRam = $physical.FreeGiB }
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
    $gpu = Get-QwenGpuTelemetry
    if ($null -ne $gpu) {
        $gpuName = $gpu.Name; $gpuTotal = $gpu.TotalMiB; $gpuUsed = $gpu.UsedMiB
        $gpuFree = $gpu.FreeMiB; $gpuUtil = $gpu.Utilization
    }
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

function ConvertFrom-MatrixPhysicalMemory {
    param($Sample)
    # CIM отдаёт KiB. Не округляем перед порогом: 3 GiB минус 1 KiB не проходят.
    $total = 0L; $free = 0L
    if ($null -eq $Sample -or -not [long]::TryParse([string]$Sample.TotalVisibleMemorySize, [ref]$total) -or $total -le 0 -or
        -not [long]::TryParse([string]$Sample.FreePhysicalMemory, [ref]$free) -or $free -lt 0 -or $free -gt $total) { return $null }
    return [pscustomobject]@{ TotalGiB=$total/1MB; FreeGiB=$free/1MB }
}

function Get-MatrixMemoryStatus {
    param($Sample)
    if ($null -eq $Sample -or $null -eq $Sample.FreeRAM_GB -or $null -eq $Sample.GPU_Free_MiB) {
        return 'UNVERIFIED'
    }
    if ($Sample.FreeRAM_GB -lt 3.0 -or $Sample.GPU_Free_MiB -lt 350) { return 'SKIPPED_UNSAFE_MEMORY' }
    return 'READY'
}

function Test-MatrixMemorySample {
    param($Sample)
    return (Get-MatrixMemoryStatus $Sample) -eq 'READY'
}

function Test-MatrixMemoryEvidence {
    param($Stats)
    if (-not $Stats -or -not $Stats.RequiredSamplesComplete) { return $false }
    return Test-MatrixMemorySample ([pscustomobject]@{
        FreeRAM_GB = $Stats.MinFreeRAM_GB; GPU_Free_MiB = $Stats.MinGPUFree_MiB
    })
}

function Get-CaseTelemetryStats {
    $rows = $script:TelemetryRows.ToArray()
    $required = @($rows | Where-Object { $_.Stage -in @('before-inference','inference','after-inference') })
    $complete = @($required | Where-Object { (Get-MatrixMemoryStatus $_) -eq 'UNVERIFIED' }).Count -eq 0
    foreach ($stage in @('before-inference','inference','after-inference')) {
        if (-not @($required | Where-Object { $_.Stage -eq $stage }).Count) { $complete = $false }
    }
    $ram = @($rows | Where-Object { $_.FreeRAM_GB -match '^\d' } | ForEach-Object { [double]$_.FreeRAM_GB })
    $gpuFree = @($rows | Where-Object { $_.GPU_Free_MiB -match '^\d' } | ForEach-Object { [double]$_.GPU_Free_MiB })
    $ws = @($rows | Where-Object { $_.ServerWorkingSet_GB -match '^\d' } | ForEach-Object { [double]$_.ServerWorkingSet_GB })
    $private = @($rows | Where-Object { $_.ServerPrivateMemory_GB -match '^\d' } | ForEach-Object { [double]$_.ServerPrivateMemory_GB })
    $gpuUsed = @($rows | Where-Object { $_.GPU_Used_MiB -match '^\d' } | ForEach-Object { [double]$_.GPU_Used_MiB })
    $gpuUtil = @($rows | Where-Object { $_.GPU_Utilization_pct -match '^\d' } | ForEach-Object { [double]$_.GPU_Utilization_pct })
    $pages = @($rows | Where-Object { $_.PagesPerSec -match '^\d' } | ForEach-Object { [double]$_.PagesPerSec })
    [pscustomobject]@{
        Samples = $rows.Count
        RequiredSamplesComplete = $complete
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

function Measure-MatrixReply {
    param($Response, [string]$ExpectedModel, [int]$OutputLimit, [bool]$ExactBudget)
    if ($null -eq $Response -or -not $Response.PSObject.Properties['model'] -or
        $Response.model -isnot [string] -or $Response.model -cne $ExpectedModel -or
        -not $Response.PSObject.Properties['choices'] -or $Response.choices -isnot [array] -or $Response.choices.Count -ne 1) {
        throw 'Expected a single completed text choice from the configured model.'
    }
    $choice = $Response.choices[0]
    $message = $choice.message
    $role = $message.PSObject.Properties['role']
    $tools = $message.PSObject.Properties['tool_calls']
    if ($choice.finish_reason -isnot [string] -or $choice.finish_reason -cnotin @('stop','length') -or
        $message.content -isnot [string] -or [string]::IsNullOrWhiteSpace($message.content) -or
        ($role -and ($role.Value -isnot [string] -or $role.Value -cne 'assistant')) -or
        ($tools -and $null -ne $tools.Value -and ($tools.Value -isnot [array] -or $tools.Value.Count -ne 0))) {
        throw 'Expected a completed assistant text reply without tool calls.'
    }
    $usage = $Response.usage
    foreach ($field in @('prompt_tokens','completion_tokens')) {
        $value = $usage.$field
        if (($value -isnot [int] -and $value -isnot [long]) -or $value -lt 1 -or $value -gt [int]::MaxValue) {
            throw "Missing or invalid request token count: $field."
        }
    }
    if ($usage.completion_tokens -gt $OutputLimit -or ($ExactBudget -and $usage.completion_tokens -ne $OutputLimit) -or
        $usage.prompt_tokens -lt 100000 -or $usage.prompt_tokens -gt 125000 -or $usage.prompt_tokens -gt (131072 - $usage.completion_tokens)) {
        throw 'Measured output token count does not meet the case budget.'
    }
    $timings = $Response.timings
    foreach ($field in @('prompt_ms','predicted_ms','prompt_per_second','predicted_per_second')) {
        $value = $timings.$field
        if (($value -isnot [double] -and $value -isnot [decimal] -and $value -isnot [long] -and $value -isnot [int]) -or
            $value -le 0 -or [double]::IsNaN($value) -or [double]::IsInfinity($value)) {
            throw "Missing or invalid request-scoped timing: $field."
        }
    }
    # При наличии счётчиков они должны описывать тот же холодный запрос.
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
                throw 'Reply counters contradict an uncached request with the observed token budget.'
            }
        }
    }
    [pscustomobject]@{
        PromptTokens = [int]$usage.prompt_tokens; CompletionTokens = [int]$usage.completion_tokens
        PromptMs = [double]$timings.prompt_ms; DecodeMs = [double]$timings.predicted_ms
        Prefill = [double]$timings.prompt_per_second; Decode = [double]$timings.predicted_per_second
    }
}

function Test-MatrixNeedles {
    param($Response, [int]$PromptTokens, [object[]]$Expected)
    if ($PromptTokens -lt 100000 -or $PromptTokens -gt 125000) { return "INVALID_CONTEXT_FILL_$PromptTokens" }
    if ($Response.choices[0].finish_reason -ne 'stop') { return 'FAIL_FINISH_REASON' }
    $lines = @(([string]$Response.choices[0].message.content).Trim() -split '\r?\n')
    if ($lines.Count -ne $Expected.Count) { return 'FAIL_LINE_COUNT' }
    foreach ($item in $Expected) {
        $field = if ($item.PSObject.Properties['Field'] -and $item.Field) { [string]$item.Field } else { 'AUDIT_KEY' }
        $pattern = '^Module[ \t]+' + [regex]::Escape([string]$item.Module) + '[ \t]*:[ \t]*' +
            [regex]::Escape($field) + '[ \t]*=[ \t]*' + [regex]::Escape([string]$item.Value) + '[ \t]*$'
        if (@($lines | Where-Object { $_ -cmatch $pattern }).Count -ne 1) { return 'FAIL_NEEDLE_' + $item.Module }
    }
    return 'PASS'
}

function Confirm-MatrixLaunchProfile {
    param($Actual, $Case)
    $values = @{
        Context=$Case.ContextSize; CacheK=$Case.K; CacheV=$Case.V; Batch=$Case.Batch; UBatch=$Case.UBatch
        Threads=$Case.Threads; FitTarget=$Case.FitTarget; Flash=$Case.FlashAttention
        ThreadsBatch=$(if ([int]$Case.ThreadsBatch -gt 0) { $Case.ThreadsBatch } else { 'not set' })
    }
    if ($Case.MTP) {
        $values['SpecType'] = 'draft-mtp'; $values['MtpDraftMax'] = $Case.MtpN
    } elseif ($Actual.SpecType -notin @('not set','none')) {
        throw "Unexpected speculative mode for $($Case.Id): $($Actual.SpecType)."
    }
    foreach ($name in $values.Keys) {
        if ([string]$Actual.$name -cne [string]$values[$name]) {
            throw "Actual server option $name does not match $($Case.Id)."
        }
    }
}

function Get-MatrixInputStamp {
    $inputPaths = @($paths.Server,$paths.Shard1,$paths.Shard2,$paths.ConfigFile,$startScript)
    $vision = Get-QwenVisionPath -Config $config
    if ($vision) { $inputPaths += $vision }
    if ($config.BackendId -eq 'upstream' -and $config['UpstreamLora']) {
        $inputPaths += Resolve-QwenPath $config['UpstreamLora']
        $inputPaths += Join-Path $paths.ProjectRoot 'config\lora-sampling.json'
    }
    foreach ($path in $inputPaths) {
        $info = Get-Item -LiteralPath $path -ErrorAction Stop
        [pscustomobject]@{ Path=$info.FullName; Bytes=$info.Length; ModifiedUtc=$info.LastWriteTimeUtc.ToString('o') }
    }
}

function Start-QwenMatrixProfile {
    param($Case)
    Assert-MatrixRestartSafe
    if ((Get-MatrixInputStamp | ConvertTo-Json -Compress) -cne $matrixInputStampJson) {
        $script:FatalStop = $true
        $script:FatalReason = 'Executable, model shard or configuration changed during the matrix.'
        throw $script:FatalReason
    }
    $marker = Join-Path $paths.StateDirectory 'matrix-launch.pending'
    if (Test-Path -LiteralPath $marker) {
        $script:FatalStop = $true
        $script:FatalReason = "Previous launcher marker still present: $marker"
        throw $script:FatalReason
    }
    $psExe = Get-QwenPowerShellExe
    $stdout = Join-Path $script:CurrentCaseDir 'server-start.stdout.log'
    $stderr = Join-Path $script:CurrentCaseDir 'server-start.stderr.log'
    $childArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $startScript,
        '-ContextSize', [string]$Case.ContextSize, '-Port', [string]$config.Port,
        '-MenuStartTicket', $script:MatrixExpectedTicket, '-RequireIdleForRestart', '-EmitLaunchIdentity',
        '-CacheTypeK', [string]$Case.K, '-CacheTypeV', [string]$Case.V,
        '-BatchSize', [string]$Case.Batch, '-UBatchSize', [string]$Case.UBatch, '-Threads', [string]$Case.Threads,
        '-FitTarget', [string]$Case.FitTarget, '-FlashAttention', [string]$Case.FlashAttention,
        '-StopOnStartupFailure')
    if ($script:MatrixExpectedTicket -ne 'stopped') { $childArgs += '-Restart' }
    if ([int]$Case.ThreadsBatch -gt 0) { $childArgs += @('-ThreadsBatch', [string]$Case.ThreadsBatch) }
    if ($Case.MTP) { $childArgs += @('-EnableMtp', '-MtpDraftNMax', [string]$Case.MtpN) }
    $argLine = ($childArgs | ForEach-Object { Quote-QwenArgument ([string]$_) }) -join ' '
    Write-MatrixLog "Starting $($Case.Id): ctx=$($Case.ContextSize), KV=$($Case.K)/$($Case.V), batch=$($Case.Batch)/$($Case.UBatch), threads=$($Case.Threads), threads-batch=$($Case.ThreadsBatch), fit-target=$($Case.FitTarget), flash-attn=$($Case.FlashAttention), MTP=$($Case.MTP)."
    # Persist uncertainty before spawning; a killed runner must not permit
    # another matrix to launch while its detached wrapper may still be loading.
    New-Item -ItemType File -Path $marker -Value ("Run=$runId; case=$($Case.Id)") -ErrorAction Stop | Out-Null
    $launcher = $null
    $exitKnown = $false
    try {
        $launcher = Start-Process -FilePath $psExe -ArgumentList $argLine -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr -WindowStyle Hidden
        Add-Content -LiteralPath $marker -Value "LauncherPid=$($launcher.Id)" -Encoding ascii
        # Windows PowerShell 5.1 needs the handle retained to read ExitCode after exit.
        $null = $launcher.Handle
        $startupTimeout = [int]$config.StartupTimeoutSeconds
        $wrapperTimeout = Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds $startupTimeout -RestartWithFailureCleanup
        $clock = [Diagnostics.Stopwatch]::StartNew()
        $lastLoadingSample = 0.0
        do {
            $launcher.Refresh()
            if ($launcher.HasExited) {
                $exitCode = $launcher.ExitCode
                if ($null -eq $exitCode) { throw 'Launcher exited without a readable exit code.' }
                $exitKnown = $true
                break
            }
            if ($clock.Elapsed.TotalSeconds - $lastLoadingSample -ge $SampleIntervalSeconds) {
                Add-CaseTelemetry -Stage 'model-loading' | Out-Null
                $lastLoadingSample = $clock.Elapsed.TotalSeconds
            }
            Start-Sleep -Seconds 1
        } while ($clock.Elapsed.TotalSeconds -lt $wrapperTimeout)
        if (-not $exitKnown) { throw "Launcher exceeded $wrapperTimeout seconds." }
    } catch {
        if (-not $exitKnown) {
            $script:FatalStop = $true
            $launcherLabel = if ($launcher) { "PID $($launcher.Id)" } else { "PID not confirmed" }
            $script:FatalReason = "Launcher $launcherLabel outcome is unknown. No further launch: $($_.Exception.Message)"
        }
        throw
    } finally {
        if ($launcher) { $launcher.Dispose() }
    }
    Remove-Item -LiteralPath $marker -ErrorAction Stop
    if ($exitCode -ne 0) {
        try {
            $unchangedOrStopped = Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port)
            if ($unchangedOrStopped -eq 'stopped') { $script:MatrixExpectedTicket = 'stopped' }
            elseif ($unchangedOrStopped -cne $script:MatrixExpectedTicket) { throw 'unexpected running server' }
        } catch { $script:FatalStop = $true; $script:FatalReason = 'Failed launch left unverified server state; no fallback.' }
        $tail = @()
        if (Test-Path -LiteralPath $stderr) { $tail += Get-Content -LiteralPath $stderr -Tail 50 }
        if (Test-Path -LiteralPath $stdout) { $tail += Get-Content -LiteralPath $stdout -Tail 50 }
        throw "Start script failed for $($Case.Id) (exit $exitCode): $($tail -join ' | ')"
    }
    try {
        $ticket = Get-QwenLaunchReceipt -LogPath $stdout -Paths $paths -Port ([int]$config.Port)
        $serverPid = [int]($ticket.Split(':')[0])
        Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $serverPid
    } catch { $script:FatalStop = $true; $script:FatalReason = 'Could not verify the launched server instance; no fallback.'; throw }
    $script:MatrixExpectedTicket = $ticket
    $health = Invoke-QwenApi -Uri "$baseUri/health" -ApiKey $apiKey -TimeoutSec 10
    if ($health.status -ne 'ok') { throw "Server health failed after starting $($Case.Id)." }
    $info = Get-QwenProcessById -ProcessId $serverPid
    if (-not (Test-QwenManagedProcess -ProcessInfo $info -ServerPath $paths.Server -Shard1Path $paths.Shard1)) {
        throw "PID $serverPid is not the expected managed llama-server for $($Case.Id)."
    }
    $actual = Get-QwenLaunchProfile -CommandLine ([string]$info.CommandLine)
    Confirm-MatrixLaunchProfile -Actual $actual -Case $Case
    $expectedLora = $config.BackendId -eq 'upstream' -and -not [string]::IsNullOrWhiteSpace($config['UpstreamLora'])
    if ($actual.LoraEnabled -ne $expectedLora) { throw 'Actual LoRA enablement does not match the current profile.' }
    $commonLaunch = $actual | Select-Object Alias,HostAddress,Port,Context,Fit,LoadMode,LazyMode,Parallel,GpuLayers,MoeCache,CpuMoe,LoraEnabled
    $commonJson = ConvertTo-Json -InputObject $commonLaunch -Compress
    if ($script:MatrixCommonLaunch -and $script:MatrixCommonLaunch -cne $commonJson) {
        $script:FatalStop = $true
        $script:FatalReason = 'Common effective launch options changed within this matrix.'
        throw $script:FatalReason
    }
    $script:MatrixCommonLaunch = $commonJson
    Write-MatrixLog "Profile ready and verified: PID=$serverPid; $($Case.Id)." 'PASS'
    return [pscustomobject]@{ PID = $serverPid; LaunchProfile = $actual }
}

function Invoke-QwenMatrixRequest {
    param([string]$Prompt, [int]$MaxTokens = 192)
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
    $job = Start-Job -ArgumentList "$apiUri/chat/completions", $apiKey, $jsonBody, $RequestTimeoutSeconds -ScriptBlock {
        param($Uri, $Key, $JsonBody, $Timeout)
        $headers = @{}
        if (-not [string]::IsNullOrWhiteSpace([string]$Key)) { $headers['Authorization'] = "Bearer $Key" }
        try {
            $response = Invoke-RestMethod -Uri $Uri -Method Post -Headers $headers -ContentType 'application/json' -Body $JsonBody -TimeoutSec $Timeout -MaximumRedirection 0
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
    if (-not $jobResult) { $script:RequestTimedOut = $true; throw 'Background API request returned no structured result.' }
    if (-not $jobResult.Success) {
        $detail = [string]$jobResult.Error
        $script:RequestTimedOut = $true
        if ($jobResult.ResponseJson) { $detail += ' Response: ' + [string]$jobResult.ResponseJson }
        throw "API request failed: $detail"
    }
    return [pscustomobject]@{ Response = ($jobResult.ResponseJson | ConvertFrom-Json); WallSeconds = [math]::Round($clock.Elapsed.TotalSeconds, 2) }
}

function Invoke-QwenToolSmoke {
    param([string]$CaseDir, [int]$ExpectedId)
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
        Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $ExpectedId
        $result = Invoke-QwenApi -Uri "$apiUri/chat/completions" -ApiKey $apiKey -Method POST -Body $body -TimeoutSec 300
        Save-MatrixJson -Path (Join-Path $CaseDir 'mtp-tool-smoke-response.json') -Value $result
        try { Assert-QwenPingSmokeReply -Result $result -Alias $alias }
        catch {
            Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value ('FAIL: ' + $_.Exception.Message) -Encoding UTF8
            return 'FAIL_PROTOCOL'
        }
        Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value 'PASS: qwen4_ping(value=ping).' -Encoding UTF8
        return 'PASS'
    } catch {
        Set-Content -LiteralPath (Join-Path $CaseDir 'mtp-tool-smoke.txt') -Value ("ERROR: " + $_.Exception.Message) -Encoding UTF8
        $busy = $null
        try {
            Assert-QwenListenerOwner -Port ([int]$config.Port) -ExpectedId $ExpectedId
            $busy = Get-QwenSlotBusy
        } catch {}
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
    if ($PromptComparable -and $Baseline -and $Baseline.prefill_tokens_per_sec -gt 0 -and $PrefillTps -gt 0) { $prefillDelta = [math]::Round((($PrefillTps / [double]$Baseline.prefill_tokens_per_sec) - 1) * 100, 2) }
    if ($PromptComparable -and $Baseline -and $Baseline.decode_tokens_per_sec -gt 0 -and $DecodeTps -gt 0) { $decodeDelta = [math]::Round((($DecodeTps / [double]$Baseline.decode_tokens_per_sec) - 1) * 100, 2) }
    if ($PromptComparable) { $score = Get-CaseScore -Prefill $PrefillTps -Decode $DecodeTps -Baseline $Baseline }
    if ($PromptComparable -and $script:Q4Baseline -and $PrefillTps -gt 0 -and $DecodeTps -gt 0) {
        $q4PrefillDelta = [math]::Round((($PrefillTps / [double]$script:Q4Baseline.PrefillTokensPerSec) - 1) * 100, 2)
        $q4DecodeDelta = [math]::Round((($DecodeTps / [double]$script:Q4Baseline.DecodeTokensPerSec) - 1) * 100, 2)
        $q4Score = [math]::Round([math]::Sqrt(($PrefillTps / [double]$script:Q4Baseline.PrefillTokensPerSec) * ($DecodeTps / [double]$script:Q4Baseline.DecodeTokensPerSec)), 4)
    }
    $memorySafe = Test-MatrixMemoryEvidence $Stats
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

function Get-MatrixQualityGateStatus {
    param($Row)
    if ($Row.QualityStatus -ne 'PASS') { return [string]$Row.QualityStatus }
    if ($Row.Status -ne 'PASS' -or $Row.MemorySafe -ne $true) { return 'UNVERIFIED_QUALITY_MEMORY' }
    return 'PASS'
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
        SchemaVersion = '128K-Matrix-v3'; ModelAlias = $alias; Backend = $matrixBackend; Launch = $null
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
    $script:RequestTimedOut = $false
    try {
        $caseMetadata.Launch = Start-QwenMatrixProfile -Case $Case
        Save-MatrixJson -Path (Join-Path $caseDir 'case.json') -Value $caseMetadata
        try { Copy-QwenServerLogs -Label 'startup' | Out-Null } catch {}
        foreach ($stage in 'candidate-ready','before-inference') {
            $sample = Add-CaseTelemetry -Stage $stage
            $admission = Get-MatrixMemoryStatus $sample
            if ($admission -ne 'READY') {
                $status = $admission
                $errorText = if ($admission -eq 'UNVERIFIED') {
                    "RAM or GPU telemetry unavailable or ambiguous at $stage; refusing unattended inference."
                } else {
                    "Free RAM $($sample.FreeRAM_GB) GiB, free VRAM $($sample.GPU_Free_MiB) MiB at $stage; required: 3 GiB and 350 MiB."
                }
                Write-MatrixLog "Skipping inference for $($Case.Id): $errorText" 'WARN'
                break
            }
        }
        if ($admission -eq 'READY') {
            Write-MatrixLog "Inference started: $($Case.Id); prompt chars=$($Prompt.Length); max_tokens=$MaxTokens."
            $requestSent = $true
            $request = Invoke-QwenMatrixRequest -Prompt $Prompt -MaxTokens $MaxTokens
            $response = $request.Response; $wall = $request.WallSeconds
        }
        if ($requestSent) {
            Add-CaseTelemetry -Stage 'after-inference' | Out-Null
            Save-MatrixJson -Path (Join-Path $caseDir 'response.json') -Value $response
            try { Copy-QwenServerLogs -Label 'completed' | Out-Null } catch {}
            $status = 'UNVERIFIED'
            $m = Measure-MatrixReply -Response $response -ExpectedModel $alias -OutputLimit $MaxTokens -ExactBudget ($Case.TestType -ne 'quality')
            $promptTokens = $m.PromptTokens; $completionTokens = $m.CompletionTokens
            $promptMs = $m.PromptMs; $decodeMs = $m.DecodeMs; $prefillTps = $m.Prefill; $decodeTps = $m.Decode
            $promptComparable = $Baseline -and $promptTokens -eq [int]$Baseline.prompt_tokens
            if ($Baseline -and -not $promptComparable) {
                Write-MatrixLog "$($Case.Id): actual prompt token count differs from the same-run control; excluded from ranking." 'WARN'
            }
            if ($Case.MTP) {
                # Smoke — ещё один запрос: при нехватке памяти или пробеле измерений его не отправляем.
                $toolCallStatus = if (Test-MatrixMemoryEvidence (Get-CaseTelemetryStats)) {
                    Invoke-QwenToolSmoke -CaseDir $caseDir -ExpectedId $caseMetadata.Launch.PID
                } else { 'SKIPPED_MEMORY_GATE' }
                Write-MatrixLog "$($Case.Id) tool-call smoke: $toolCallStatus" $(if ($toolCallStatus -eq 'PASS') { 'PASS' } else { 'WARN' })
            }
            if ($ExpectedNeedles.Count -gt 0) {
                $content = [string]$response.choices[0].message.content
                $qualityStatus = Test-MatrixNeedles -Response $response -PromptTokens $promptTokens -Expected $ExpectedNeedles
                Set-Content -LiteralPath (Join-Path $caseDir 'quality-response.txt') -Value $content -Encoding UTF8
                Write-MatrixLog "$($Case.Id) retrieval gate: $qualityStatus (prompt tokens=$promptTokens)" $(if ($qualityStatus -eq 'PASS') { 'PASS' } else { 'WARN' })
            }
            $status = 'PASS'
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
    # Успешный ответ API не заменяет доказательство запаса памяти. Даже если
    # данных мало, проверку освобождения слота после запроса пропускать нельзя.
    $needsIdleCheck = $status -eq 'PASS'
    if ($needsIdleCheck -and -not $stats.RequiredSamplesComplete) {
        $status = 'UNVERIFIED'
        $errorText = 'Incomplete RAM/GPU samples before, during or after inference.'
        Write-MatrixLog "$($Case.Id): $errorText" 'WARN'
    } elseif ($needsIdleCheck) {
        Write-MatrixLog "$($Case.Id) completed: prompt=$promptTokens, prefill=$prefillTps tok/s, decode=$decodeTps tok/s, wall=$wall sec." 'PASS'
    }
    $row = New-ResultRow -Case $Case -Status $status -CaseDir $caseDir -Response $response -Baseline $Baseline -PromptHash $promptHash `
        -PromptTokens $promptTokens -CompletionTokens $completionTokens -PromptMs $promptMs -DecodeMs $decodeMs `
        -PrefillTps $prefillTps -DecodeTps $decodeTps -WallSeconds $wall -Stats $stats -ErrorText $errorText `
        -PromptComparable ($status -eq 'PASS' -and $Baseline -and $promptTokens -eq [int]$Baseline.prompt_tokens) -QualityStatus $qualityStatus -ToolCallStatus $toolCallStatus
    if ($Case.Id -eq 'q4q4-128k-b512-u128-t6-fit1024-faon' -and $row.PromptComparable -and $row.MemorySafe -and $prefillTps -gt 0 -and $decodeTps -gt 0) {
        $script:Q4Baseline = [pscustomobject]@{ PrefillTokensPerSec = $prefillTps; DecodeTokensPerSec = $decodeTps }
        $row.DeltaVsQ4BasePrefillPercent = 0.0
        $row.DeltaVsQ4BaseDecodePercent = 0.0
        $row.ScoreVsQ4Base = 1.0
    }
    $null = $script:Results.Add($row)
    if (-not $script:FatalStop -and $needsIdleCheck) {
        $busy = Get-QwenSlotBusy
        $idleDeadline = (Get-Date).AddMinutes(5)
        while ($busy -eq $true -and (Get-Date) -lt $idleDeadline) {
            Start-Sleep -Seconds 5
            $busy = Get-QwenSlotBusy
        }
        if ($busy -ne $false) {
            $script:FatalStop = $true
            $script:FatalReason = "Slots not proven idle after $($Case.Id); no more profiles will be started."
        }
    }
    Save-MatrixProgress
    return $row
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
        $_.PromptComparable -and $_.Status -eq 'PASS'
    })
    $ranked = @($perf | Where-Object {
        -not $_.MTP -and $_.MemorySafe -and $null -ne $_.BalancedScoreVsQ8
    } | Sort-Object @{Expression={ [double]$_.BalancedScoreVsQ8 }; Descending=$true}, CaseId)
    $mtpRow = $script:Results | Where-Object { $_.TestType -eq 'performance' -and $_.MTP } | Select-Object -Last 1
    $qualityRows = @($script:Results | Where-Object { $_.TestType -eq 'quality' })
    $q8Quality = $qualityRows | Where-Object { $_.CacheK -eq 'q8_0' -and $_.CacheV -eq 'q8_0' } | Select-Object -Last 1
    $candidateQuality = $qualityRows | Where-Object { $_.CacheK -ne 'q8_0' -or $_.CacheV -ne 'q8_0' } | Select-Object -Last 1
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add('# Qwen4 — 128K optimization matrix')
    $lines.Add('')
    $lines.Add("- Run: $runId")
    $lines.Add('- Engine: llama.cpp only; Strata excluded.')
    $lines.Add('- Model: Qwen4-35B-A3B Abliterated UD-IQ4_XS.')
    $lines.Add('- Hardware target: Ryzen 5 5600X, 32 GB RAM, GTX 1080 Ti 11 GB.')
    $lines.Add('- **Every inference profile uses context size 131072.** No 16K/32K/64K sweeps are scheduled.')
    $lines.Add("- Performance prompt: exact 3,600-line reference text; same-run control measured $($script:MatrixControlTokens) tokens.")
    $lines.Add('- Q8/Q8 and Q4/Q4 controls are measured in this run. Historical evidence is not used to rank or select.')
    $lines.Add('- Each case receives loading and inference telemetry; these are single measurements, not matched ABBA trials.')
    $lines.Add('- Unattended memory guard: skip inference below 3 GB free RAM or 350 MiB free VRAM; candidate eligibility also requires both minimums to stay above these thresholds.')
    $lines.Add('- Flash Attention off is tested last; PLE lazy/mmap stays on because its 10.9 GiB lazy-read behavior is already evidenced.')
    $lines.Add('- config/qwen4.psd1 modified: no.')
    $lines.Add("- Completed result rows: $($script:Results.Count)")
    $lines.Add("- Fatal stop: $($script:FatalStop) $($script:FatalReason)")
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
    $lines.Add("- Q8_0/Q8_0 control: $(if ($q8Quality) { Get-MatrixQualityGateStatus $q8Quality } else { 'NOT_RUN' })")
    $lines.Add("- Selected non-baseline candidate: $(if ($candidateQuality) { $candidateQuality.CaseId } else { 'NOT_RUN' })")
    $lines.Add("- Candidate retrieval result: $(if ($candidateQuality) { Get-MatrixQualityGateStatus $candidateQuality } else { 'NOT_RUN' })")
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
    $lines.Add('- No separate PLE placement experiment was run in this matrix.')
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
        SchemaVersion = '128K-Matrix-v3'; Engine = 'llama.cpp'; ModelAlias = $alias; Backend = $matrixBackend
        StrataIncluded = $false; ContextSize = 131072; LowerContextSweep = $false
        PerformancePromptSHA256 = [string]$baselineByContext['131072'].prompt_sha256
        ConfigFileModified = $false; CompletedCases = $script:Results.Count; FatalStop = $script:FatalStop
        FatalReason = $script:FatalReason; FinalChoice = $script:FinalChoice
        MatrixStatus = if ($script:FatalStop) { 'STOPPED' } elseif ($script:MatrixIncomplete) { 'INCOMPLETE' } else { 'COMPLETE' }
        Results = $script:Results.ToArray(); OutputDirectory = $runDir
    }
    Save-MatrixProgress
    Save-MatrixJson -Path (Join-Path $runDir 'final.json') -Value $final
    return $final
}

$reservation = Open-MatrixReservation -StateDirectory $paths.StateDirectory
try {
    Set-Content -LiteralPath $paths.MatrixPidFile -Value $PID -Encoding ascii
    if ([string]$config.ModelAlias -ne [string]$baselineFile.model_alias) {
        throw "Model alias mismatch: config/qwen4.psd1 has '$($config.ModelAlias)' but the baseline was recorded for '$($baselineFile.model_alias)'."
    }
    foreach ($requiredModelFile in @($paths.Shard1, $paths.Shard2)) {
        if (-not (Test-Path -LiteralPath $requiredModelFile -PathType Leaf)) { throw "Required GGUF shard not found: $requiredModelFile" }
    }
    $oldPath = $env:PATH
    try {
        $env:PATH = Get-QwenBackendProcessPath -Config $config -Paths $paths
        $backendVersion = Invoke-QwenNativeProcess -Executable $paths.Server -Arguments @('--version')
    } finally { $env:PATH = $oldPath }
    $backendVersionText = $backendVersion.StdOut + [Environment]::NewLine + $backendVersion.StdErr
    if ($backendVersion.ExitCode -ne 0) { throw 'Could not read the current llama-server version; refusing to compare against a potentially different backend.' }
    $matrixInputs = @(Get-MatrixInputStamp)
    $matrixInputStampJson = $matrixInputs | ConvertTo-Json -Compress
    $matrixBackend = [pscustomobject]@{
        Version = $backendVersionText.Trim()
        ExecutableSHA256 = (Get-FileHash -LiteralPath $paths.Server -Algorithm SHA256).Hash
        Inputs = $matrixInputs
        HistoricalReferenceCommit = [string]$baselineFile.backend_commit
        CrossRunReuse = $false
    }
    $script:MatrixCommonLaunch = $null
    $script:MatrixControlTokens = $null

    Write-MatrixLog "Starting fixed-128K Qwen4 optimization matrix. Output: $runDir"
    Write-MatrixLog 'No historical timings will be reused. Q8 and Q4 are measured against current launch inputs.'
    if ($ForceRepeat) { Write-MatrixLog '-ForceRepeat is retained for compatibility; all cases already run fresh.' }
    Write-MatrixLog ("Current backend version: " + ($backendVersionText.Trim() -replace '\r?\n', ' '))
    Save-MatrixProgress
    Enable-QwenSystemAwake
    Wait-ForCurrentExperiment
    $script:MatrixExpectedTicket = Get-QwenManagedStartTicket -Paths $paths -Port ([int]$config.Port)

    $performancePrompt = New-QwenPrompt -Lines 3600
    $performancePromptHash = Get-QwenSha256 -Text $performancePrompt
    if ($performancePromptHash -ne [string]$baselineByContext['131072'].prompt_sha256) {
        throw "128K performance prompt SHA256 mismatch. Expected $($baselineByContext['131072'].prompt_sha256), got $performancePromptHash. No test was started."
    }
    $controlCase = [pscustomobject]@{
        Id='q8q8-128k-live-control'; TestType='control'; ContextSize=131072; PromptLines=3600
        K='q8_0'; V='q8_0'; Batch=512; UBatch=128; Threads=6; ThreadsBatch=0
        FitTarget=1024; FlashAttention='on'; MTP=$false; MtpN=3
    }
    $control = Invoke-OneMatrixCase -Case $controlCase -Prompt $performancePrompt -MaxTokens 192
    $baseline = $null
    if ($control.Status -eq 'PASS' -and $control.MemorySafe) {
        $script:MatrixControlTokens = $control.PromptTokens
        $baseline = [pscustomobject]@{
            prompt_tokens=$control.PromptTokens; prefill_tokens_per_sec=$control.PrefillTokensPerSec
            decode_tokens_per_sec=$control.DecodeTokensPerSec
        }
    } elseif (-not $script:FatalStop) {
        $script:FatalStop = $true
        $script:FatalReason = 'No valid and memory-safe same-run Q8 control; ranking and final launch withheld.'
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

    Add-MatrixCase 'q4q4-128k-b512-u128-t6-fit1024-faon' 'q4_0' 'q4_0'

    # KV cache matrix: fixed 128K context and identical performance prompt.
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
        Invoke-OneMatrixCase -Case $case -Prompt $performancePrompt -MaxTokens 192 -Baseline $baseline | Out-Null
        if ($script:FatalStop) { break }
    }

    $bestNonBaseline = $null
    if (-not $script:FatalStop) {
        $candidateRows = @($script:Results | Where-Object {
            $_.TestType -eq 'performance' -and $_.Status -eq 'PASS' -and
            $_.PromptComparable -and $_.MemorySafe -and -not $_.MTP -and
            ($_.CacheK -ne 'q8_0' -or $_.CacheV -ne 'q8_0') -and
            $null -ne $_.BalancedScoreVsQ8
        } | Sort-Object @{Expression={ [double]$_.BalancedScoreVsQ8 }; Descending=$true}, CaseId)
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
        $q8QualityRow = Invoke-OneMatrixCase -Case $q8Case -Prompt $needle.Prompt -MaxTokens 192 -ExpectedNeedles $needle.Expected
        $q8QualityStatus = Get-MatrixQualityGateStatus -Row $q8QualityRow

        if (-not $script:FatalStop -and $bestNonBaseline) {
            $candidateCase = [pscustomobject]@{
                Id = "quality-needle-candidate-$($bestNonBaseline.CaseId)"; TestType = 'quality'; ContextSize = 131072; PromptLines = 3600
                K = [string]$bestNonBaseline.CacheK; V = [string]$bestNonBaseline.CacheV
                Batch = [int]$bestNonBaseline.Batch; UBatch = [int]$bestNonBaseline.UBatch
                Threads = [int]$bestNonBaseline.Threads; ThreadsBatch = [int]$bestNonBaseline.ThreadsBatch
                FitTarget = [int]$bestNonBaseline.FitTarget_MiB; FlashAttention = [string]$bestNonBaseline.FlashAttention
                MTP = $false; MtpN = 3
            }
            $candidateQualityRow = Invoke-OneMatrixCase -Case $candidateCase -Prompt $needle.Prompt -MaxTokens 192 -ExpectedNeedles $needle.Expected
            $candidateQualityStatus = Get-MatrixQualityGateStatus -Row $candidateQualityRow
            if ($candidateQualityStatus -eq 'PASS' -and $candidateQualityRow.PromptTokens -ne $q8QualityRow.PromptTokens) {
                $candidateQualityStatus = 'UNVERIFIED_CONTROL_PROMPT_TOKENS'
                $candidateQualityRow.QualityStatus = $candidateQualityStatus
            }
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
    $finalReason = 'Keep the measured Q8_0/Q8_0 control: no non-baseline candidate has both a score above 1.0 and a passing 128K retrieval comparison.'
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
            if (-not (Test-MatrixMemorySample (Add-CaseTelemetry -Stage 'final-server-ready'))) {
                $script:FatalStop = $true
                $script:FatalReason = 'Final memory limits could not be confirmed; no fallback restart.'
                throw $script:FatalReason
            }
            Write-MatrixLog "Final temporary server is ready: $($finalCase.Id). config/qwen4.psd1 remains unchanged." 'PASS'
        } catch {
            $startStatus = 'FAILED: ' + $_.Exception.Message
            Write-MatrixLog "Could not start selected final profile: $($_.Exception.Message)" 'ERROR'
            if (Test-MatrixFallbackAllowed -Case $finalCase) {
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
                    if (-not (Test-MatrixMemorySample (Add-CaseTelemetry -Stage 'final-fallback-ready'))) {
                        throw 'Fallback memory limits could not be confirmed.'
                    }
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

    $script:MatrixIncomplete = (-not $script:FinalChoice -or $script:FinalChoice.StartStatus -ne 'PASS' -or
        @($script:Results | Where-Object { $_.TestType -eq 'performance' -and -not $_.MTP -and $_.FlashAttention -ne 'off' -and
            ($_.Status -ne 'PASS' -or -not $_.PromptComparable -or -not $_.MemorySafe) }).Count -gt 0 -or
        (-not $SkipQualityGate -and ($q8QualityStatus -ne 'PASS' -or ($bestNonBaseline -and $candidateQualityStatus -ne 'PASS'))))
    $null = Write-MatrixFinalReport
    # До упаковки фиксируем последний статус. После неё файлы прогона не дописываем.
    Write-MatrixLog "Matrix finished. Cases=$($script:Results.Count); fatalStop=$($script:FatalStop); output=$runDir" $(if ($script:FatalStop -or $script:MatrixIncomplete) { 'WARN' } else { 'PASS' })
    $resultsBundle = Join-Path $benchRoot "$runId-results.zip"
    try {
        $bundleScript = Join-Path $paths.ProjectRoot 'tools\project_transfer\package_evidence.py'
        $embeddedPython = Join-Path $paths.ProjectRoot 'core\python313\python.exe'
        if (-not (Test-Path -LiteralPath $bundleScript -PathType Leaf)) { throw 'Evidence ZIP packager is missing.' }
        if (-not (Test-Path -LiteralPath $embeddedPython -PathType Leaf)) { throw 'Embedded Python is missing; refusing unchecked results bundle.' }
        $bundleOutput = & $embeddedPython -I -B $bundleScript --source $runDir --output $resultsBundle --project-root $paths.ProjectRoot 2>&1
        $bundleExit = $LASTEXITCODE
        $bundleOutput | ForEach-Object { Write-Host ([string]$_) }
        if ($bundleExit -ne 0) { throw "Evidence ZIP packager returned exit code $bundleExit." }
    } catch {
        Write-QwenConsoleLine "Could not create results bundle: $($_.Exception.Message). Individual result files remain in $runDir." -ForegroundColor Yellow
        $resultsBundle = $null
    }
    Write-Host ''
    Write-QwenConsoleLine "Matrix output: $runDir"
    Write-Host "Results CSV:   $resultsCsv"
    Write-Host "Final report:  $(Join-Path $runDir 'report.md')"
    if ($resultsBundle) { Write-Host "Results ZIP:   $resultsBundle" }
    if ($script:FatalStop) { Write-QwenConsoleLine "Stopped safely: $($script:FatalReason)" -ForegroundColor Yellow; exit 2 }
    if ($script:MatrixIncomplete) { Write-QwenConsoleLine 'Matrix incomplete; inspect final.json and case evidence.' -ForegroundColor Yellow; exit 1 }
} finally {
    try {
        Disable-QwenSystemAwake
        Remove-Item -LiteralPath $paths.MatrixPidFile -ErrorAction SilentlyContinue
    } finally { $reservation.Dispose() }
}
