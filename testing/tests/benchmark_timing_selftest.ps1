$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $root 'optimization\benchmark-timing.ps1')

function Assert-Equal($Actual, $Expected, [string]$Label) {
    if ($Actual -ne $Expected) { throw "$Label expected '$Expected', got '$Actual'." }
}

function Get-TestLine([int]$Slot, [int]$Task, [string]$Kind, [int]$Tokens) {
    $metric = if ($Kind -eq 'prompt eval time') { 'prompt eval time' } else { 'eval time' }
    return "slot print_timing: id $Slot | task $Task | $metric = 100.0 ms / $Tokens tokens ( 1.0 ms per token, 10.0 tokens per second)"
}

function New-OpenTestWriter([string]$Path, [byte[]]$InitialBytes) {
    $stream = New-Object System.IO.FileStream($Path, [System.IO.FileMode]::Create,
        [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
    if ($InitialBytes.Length -gt 0) {
        $stream.Write($InitialBytes, 0, $InitialBytes.Length)
        $stream.Flush()
    }
    return $stream
}

function Write-TestBytes($Stream, [string]$Text) {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
    $Stream.Write($bytes, 0, $bytes.Length)
    $Stream.Flush()
}

function Write-TestRawBytes($Stream, [byte[]]$Bytes) {
    $Stream.Write($Bytes, 0, $Bytes.Length)
    $Stream.Flush()
}

$testRoot = Join-Path (Join-Path $root 'tmp\tests') ('qwen-timing-selftest-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $testRoot | Out-Null
try {
    $latestPath = Join-Path $testRoot 'latest.log'
    @(
        (Get-TestLine 0 10 'prompt eval time' 10),
        (Get-TestLine 0 10 'eval time' 5),
        (Get-TestLine 0 11 'prompt eval time' 11)
    ) | Set-Content -LiteralPath $latestPath -Encoding UTF8
    $latestPairs = @(Get-QwenTimingPairsFromFile -LogPath $latestPath)
    Assert-Equal $latestPairs.Count 1 'CaptureLatest complete-pair count'
    Assert-Equal $latestPairs[0].TaskId 10 'CaptureLatest task identity'
    Assert-Equal $latestPairs[0].PromptTiming.Tokens 10 'CaptureLatest prompt tokens'
    Assert-Equal $latestPairs[0].DecodeTiming.Tokens 5 'CaptureLatest decode tokens'
    $nestedSlots = New-Object object[] 1
    $nestedSlots[0] = @([pscustomobject]@{ n_ctx = 131072 })
    Assert-Equal (Get-QwenSlotContextValue -Response $nestedSlots) 131072 'slot context from nested API array'

    $cursorPath = Join-Path $testRoot 'current.log'
    @(
        (Get-TestLine 0 20 'prompt eval time' 20),
        (Get-TestLine 0 20 'eval time' 8),
        (Get-TestLine 0 21 'prompt eval time' 21)
    ) | Set-Content -LiteralPath $cursorPath -Encoding UTF8
    $cursor = New-QwenTimingCursor -LogPath $cursorPath
    Assert-Equal $cursor.Offset ([long](Get-Item -LiteralPath $cursorPath).Length) 'cursor offset is next unread byte'
    Add-Content -LiteralPath $cursorPath -Value (Get-TestLine 0 21 'eval time' 9) -Encoding UTF8
    Add-Content -LiteralPath $cursorPath -Value (Get-TestLine 0 22 'prompt eval time' 22) -Encoding UTF8
    Add-Content -LiteralPath $cursorPath -Value (Get-TestLine 0 22 'eval time' 7) -Encoding UTF8
    $newPairs = @(Read-QwenTimingCursor -Cursor $cursor)
    Assert-Equal $newPairs.Count 2 'CaptureCurrent multi-request poll count'
    Assert-Equal $newPairs[0].TaskId 21 'CaptureCurrent first completion identity'
    Assert-Equal $newPairs[1].TaskId 22 'CaptureCurrent second completion identity'

    $partialPath = Join-Path $testRoot 'partial.log'
    Set-Content -LiteralPath $partialPath -Value '' -NoNewline -Encoding UTF8
    $partialCursor = New-QwenTimingCursor -LogPath $partialPath
    $prompt = Get-TestLine 1 30 'prompt eval time' 30
    Add-Content -LiteralPath $partialPath -NoNewline -Value $prompt.Substring(0, 20) -Encoding UTF8
    Assert-Equal @(Read-QwenTimingCursor -Cursor $partialCursor).Count 0 'partial-line buffering'
    Add-Content -LiteralPath $partialPath -NoNewline -Value ($prompt.Substring(20) + "`n") -Encoding UTF8
    Add-Content -LiteralPath $partialPath -Value (Get-TestLine 1 30 'eval time' 6) -Encoding UTF8
    $partialPairs = @(Read-QwenTimingCursor -Cursor $partialCursor)
    Assert-Equal $partialPairs.Count 1 'partial-line completion count'
    Assert-Equal $partialPairs[0].TaskId 30 'partial-line task identity'

    $initialPartialPath = Join-Path $testRoot 'initial-partial.log'
    $initialPrompt = Get-TestLine 2 31 'prompt eval time' 31
    $utf8 = New-Object System.Text.UTF8Encoding($false)

    # Keep one writer open with FileShare.Read throughout each test. This matches
    # Start-Process stderr redirection and reproduces the original sharing failure.
    $openPath = Join-Path $testRoot 'open-writer.log'
    $openInitial = ((Get-TestLine 5 90 'prompt eval time' 90) + "`n" +
        (Get-TestLine 5 90 'eval time' 9) + "`n" +
        (Get-TestLine 5 91 'prompt eval time' 91) + "`n")
    $openWriter = New-OpenTestWriter $openPath ([System.Text.Encoding]::UTF8.GetBytes($openInitial))
    try {
        $legacyRejected = $false
        try { $null = [System.IO.File]::ReadAllLines($openPath, [System.Text.Encoding]::UTF8) }
        catch [System.IO.IOException] { $legacyRejected = $true }
        Assert-Equal $legacyRejected $true 'open-writer fixture reproduces the original exclusive-read failure'
        $openPairs = @(Get-QwenTimingPairsFromFile -LogPath $openPath)
        Assert-Equal $openPairs.Count 1 'BT-01 CaptureLatest reads while the writer is open'
        Assert-Equal $openPairs[0].TaskId 90 'BT-01 selected completed task'
        $openCursor = New-QwenTimingCursor -LogPath $openPath
        Assert-Equal $openCursor.Offset ([long](Get-Item -LiteralPath $openPath).Length) 'BT-02 cursor opens while writer is active'
        Write-TestBytes $openWriter ((Get-TestLine 5 91 'eval time' 8) + "`n" +
            (Get-TestLine 5 92 'prompt eval time' 92) + "`n" +
            (Get-TestLine 5 92 'eval time' 7) + "`n" +
            (Get-TestLine 5 93 'prompt eval time' 93) + "`n")
        $openPairs = @(Read-QwenTimingCursor -Cursor $openCursor)
        Assert-Equal $openPairs.Count 2 'BT-03 cursor reads appends while writer is active'
        Assert-Equal $openPairs[0].TaskId 91 'BT-06 first completion between polls'
        Assert-Equal $openPairs[1].TaskId 92 'BT-06 second completion between polls'
        Assert-Equal $openPairs[1].DecodeTiming.Tokens 7 'BT-07 latest unfinished prompt does not replace a completed pair'

        $copyPath = Join-Path $testRoot 'evidence\open-copy.log'
        Copy-QwenTimingLogEvidence -SourcePath $openPath -DestinationPath $copyPath | Out-Null
        $sourceBytes = [Convert]::ToBase64String((Read-QwenTimingFileBytes -Path $openPath))
        $copyBytes = [Convert]::ToBase64String((Read-QwenTimingFileBytes -Path $copyPath))
        Assert-Equal $copyBytes $sourceBytes 'BT-08 open server log copied to evidence'
    } finally {
        $openWriter.Dispose()
    }
    Remove-Item -LiteralPath $openPath,(Join-Path $testRoot 'evidence\open-copy.log') -Force

    $utf8OpenPath = Join-Path $testRoot 'open-utf8-partial.log'
    $utf8Prompt = 'diagnostic-ø-' + (Get-TestLine 6 94 'prompt eval time' 94) + "`n"
    $utf8PromptBytes = [System.Text.Encoding]::UTF8.GetBytes($utf8Prompt)
    $splitAt = [Array]::IndexOf($utf8PromptBytes, [byte]0xC3) + 1
    $utf8Writer = New-OpenTestWriter $utf8OpenPath `
        ([byte[]]$utf8PromptBytes[0..($splitAt - 1)])
    try {
        $utf8Cursor = New-QwenTimingCursor -LogPath $utf8OpenPath
        $utf8Tail = [System.Text.Encoding]::UTF8.GetBytes(
            (Get-TestLine 6 94 'eval time' 6) + "`n")
        $utf8Append = New-Object byte[] ($utf8PromptBytes.Length - $splitAt + $utf8Tail.Length)
        [Array]::Copy($utf8PromptBytes, $splitAt, $utf8Append, 0, $utf8PromptBytes.Length - $splitAt)
        [Array]::Copy($utf8Tail, 0, $utf8Append, $utf8PromptBytes.Length - $splitAt, $utf8Tail.Length)
        Write-TestRawBytes $utf8Writer $utf8Append
        $utf8Pairs = @(Read-QwenTimingCursor -Cursor $utf8Cursor)
        Assert-Equal $utf8Pairs.Count 1 'BT-04 partial line is completed without replay'
        Assert-Equal $utf8Pairs[0].TaskId 94 'BT-05 split UTF-8 bytes preserve timing event'
        Assert-Equal $utf8Pairs[0].PromptLine $utf8Prompt.TrimEnd("`n") 'BT-05 split UTF-8 sequence is reconstructed'
    } finally {
        $utf8Writer.Dispose()
    }
    Remove-Item -LiteralPath $utf8OpenPath -Force

    $missingError = $null
    try { $null = Get-QwenTimingPairsFromFile -LogPath (Join-Path $testRoot 'missing.log') }
    catch { $missingError = $_.Exception.Message }
    Assert-Equal ($missingError -match 'Cannot read server timing log') $true 'BT-09 missing log reports a clear read error'

    [System.IO.File]::WriteAllText($initialPartialPath, $initialPrompt.Substring(0, 20), $utf8)
    $initialPartialCursor = New-QwenTimingCursor -LogPath $initialPartialPath
    Add-Content -LiteralPath $initialPartialPath -NoNewline `
        -Value ($initialPrompt.Substring(20) + "`n") -Encoding UTF8
    Add-Content -LiteralPath $initialPartialPath -Value (Get-TestLine 2 31 'eval time' 6) -Encoding UTF8
    $initialPartialPairs = @(Read-QwenTimingCursor -Cursor $initialPartialCursor)
    Assert-Equal $initialPartialPairs.Count 1 'initial partial-line completion count'
    Assert-Equal $initialPartialPairs[0].TaskId 31 'initial partial-line task identity'
    Assert-Equal $initialPartialPairs[0].PromptLine $initialPrompt 'initial partial-line bytes are not replayed'

    $currentPath = Join-Path $testRoot 'capture-current-active-prompt.log'
    [System.IO.File]::WriteAllText($currentPath,
        (Get-TestLine 2 32 'prompt eval time' 32) + "`n", $utf8)
    $currentCursor = New-QwenTimingCursor -LogPath $currentPath
    Add-Content -LiteralPath $currentPath -Value (Get-TestLine 2 32 'eval time' 6) -Encoding UTF8
    $currentPairs = @(Read-QwenTimingCursor -Cursor $currentCursor)
    Assert-Equal $currentPairs.Count 1 'CaptureCurrent keeps an active pre-cursor prompt'
    Assert-Equal $currentPairs[0].TaskId 32 'CaptureCurrent active prompt task identity'

    $matrixBoundaryPath = Join-Path $testRoot 'matrix-request-boundary.log'
    $matrixOldPrompt = Get-TestLine 4 80 'prompt eval time' 80
    $matrixPartialPrompt = Get-TestLine 4 81 'prompt eval time' 81
    [System.IO.File]::WriteAllText($matrixBoundaryPath,
        $matrixOldPrompt + "`n" + $matrixPartialPrompt.Substring(0, 20), $utf8)
    $matrixCursor = New-QwenTimingCursor -LogPath $matrixBoundaryPath
    Reset-QwenTimingCursorPending -Cursor $matrixCursor
    Add-Content -LiteralPath $matrixBoundaryPath -NoNewline `
        -Value ($matrixPartialPrompt.Substring(20) + "`n") -Encoding UTF8
    Add-Content -LiteralPath $matrixBoundaryPath -Value (Get-TestLine 4 80 'eval time' 8) -Encoding UTF8
    Add-Content -LiteralPath $matrixBoundaryPath -Value (Get-TestLine 4 81 'eval time' 8) -Encoding UTF8
    $preRequestPairs = @(Read-QwenTimingCursor -Cursor $matrixCursor)
    Assert-Equal $preRequestPairs.Count 0 'Matrix discards unmatched/partial prompt events before its request'
    Add-Content -LiteralPath $matrixBoundaryPath -Value (Get-TestLine 4 82 'prompt eval time' 82) -Encoding UTF8
    Add-Content -LiteralPath $matrixBoundaryPath -Value (Get-TestLine 4 82 'eval time' 8) -Encoding UTF8
    $postRequestPairs = @(Read-QwenTimingCursor -Cursor $matrixCursor)
    Assert-Equal $postRequestPairs.Count 1 'Matrix accepts a pair started after its request boundary'
    Assert-Equal $postRequestPairs[0].TaskId 82 'Matrix post-request pair identity'

    $stalePairPath = Join-Path $testRoot 'fallback-stale-pair.log'
    @((Get-TestLine 3 70 'prompt eval time' 70), (Get-TestLine 3 70 'eval time' 7)) |
        Set-Content -LiteralPath $stalePairPath -Encoding UTF8
    $fallbackCursor = New-QwenTimingCursor -LogPath $stalePairPath
    $noNewPair = Get-QwenFirstTimingPairSinceCursor -Cursor $fallbackCursor
    Assert-Equal ($null -eq $noNewPair) $true 'Matrix fallback cannot reuse a pre-request timing pair'
    Add-Content -LiteralPath $stalePairPath -Value (Get-TestLine 3 71 'prompt eval time' 71) -Encoding UTF8
    Add-Content -LiteralPath $stalePairPath -Value (Get-TestLine 3 71 'eval time' 8) -Encoding UTF8
    $newFallbackPair = Get-QwenFirstTimingPairSinceCursor -Cursor $fallbackCursor
    Assert-Equal $newFallbackPair.TaskId 71 'cursor order alone cannot identify the Matrix request'

    $mismatch = @(Add-QwenTimingEvents -Lines @(
        (Get-TestLine 0 40 'prompt eval time' 40),
        (Get-TestLine 1 40 'eval time' 4)
    ) -PendingByTask @{})
    Assert-Equal $mismatch.Count 0 'slot mismatch must not pair'

    $truncatePath = Join-Path $testRoot 'truncate.log'
    Set-Content -LiteralPath $truncatePath -Value (Get-TestLine 0 50 'prompt eval time' 50) -Encoding UTF8
    $truncateCursor = New-QwenTimingCursor -LogPath $truncatePath
    Set-Content -LiteralPath $truncatePath -Value '' -NoNewline -Encoding UTF8
    $truncationDetected = $false
    try { $null = Read-QwenTimingCursor -Cursor $truncateCursor } catch { $truncationDetected = $_.Exception.Message -match 'truncated' }
    Assert-Equal $truncationDetected $true 'log truncation detection'

    $replacePath = Join-Path $testRoot 'replace.log'
    Set-Content -LiteralPath $replacePath -Value (Get-TestLine 0 60 'prompt eval time' 60) -Encoding UTF8
    $replaceCursor = New-QwenTimingCursor -LogPath $replacePath
    Remove-Item -LiteralPath $replacePath -Force
    Set-Content -LiteralPath $replacePath -Value (Get-TestLine 0 61 'prompt eval time' 61) -Encoding UTF8
    [System.IO.File]::SetCreationTimeUtc($replacePath, [datetime]::UtcNow.AddMinutes(-2))
    $replacementDetected = $false
    try { $null = Read-QwenTimingCursor -Cursor $replaceCursor } catch { $replacementDetected = $_.Exception.Message -match 'replaced' }
    Assert-Equal $replacementDetected $true 'log replacement detection'

    # Load production functions without executing the matrix.
    . (Join-Path $root 'core\server_profile.ps1')
    . (Join-Path $root 'core\lifecycle.ps1')
    . (Join-Path $root 'core\backend_preflight.ps1')
    $ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $root 'optimization\benchmark-qwen4.ps1'),[ref]$null,[ref]$null)
    foreach ($fn in $ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
        $n.Name -in @('Start-QwenForContext','Quote-QwenArgument','Get-QwenPowerShellExe','Save-QwenRunMetadata','Get-QwenBenchmarkMeasurement')},$false)) {
        . ([scriptblock]::Create($fn.Extent.Text))
    }
    $runDir = $testRoot
    $config = @{StartupTimeoutSeconds=2; Port=18082; BatchSize=512; UBatchSize=256; Threads=6}
    $paths = @{}
    $captureProfile = Get-QwenLaunchProfile 'server.exe --port 19001 --batch-size 2048 --ubatch-size 1024 --threads 8 --cache-type-k q4_0 --spec-type draft-mtp --lora "private path"'
    foreach ($mode in @('CaptureCurrent','CaptureLatest')) {
        Save-QwenRunMetadata -RunMode $mode -RunContexts @(131072)
        $meta = Get-Content (Join-Path $runDir 'run-metadata.json') -Raw | ConvertFrom-Json
        Assert-Equal $meta.BatchSize 2048 'live batch'
        Assert-Equal $meta.UBatchSize 1024 'live ubatch'
        Assert-Equal $meta.Threads 8 'live threads'
        Assert-Equal $meta.CacheTypeK 'q4_0' 'live KV'
        Assert-Equal $meta.LaunchProfile.SpecType 'draft-mtp' 'live MTP'
        Assert-Equal $meta.LaunchProfile.LoraEnabled $true 'live LoRA'
    }
    function Write-RunLog {}
    function Invoke-QwenApi { @{status='ok'} }
    function Get-QwenSlotContext { 4096 }
    function Get-QwenLatestLogPath { 'fixture' }
    function Get-QwenPidFromFile { 1 }
    $startScript = Join-Path $testRoot 'fixture launcher.ps1'
    Set-Content -LiteralPath $startScript -Value @'
param([switch]$Restart,[int]$ContextSize,[int]$Port,[string]$MenuStartTicket,[switch]$RequireIdleForRestart,[switch]$EmitLaunchIdentity)
if ($Restart -or $MenuStartTicket -ne 'stopped' -or -not $RequireIdleForRestart -or -not $EmitLaunchIdentity -or $ContextSize -ne 4096 -or $Port -ne 18082) { exit 7 }
$child = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList '-NoProfile -Command Start-Sleep 8' -WindowStyle Hidden -PassThru
Set-Content -LiteralPath (Join-Path $PSScriptRoot 'fixture.pid') -Value $child.Id
'@
    function Get-QwenLaunchReceipt { '1:2:18082' }
    $result = Start-QwenForContext -ContextSize 4096 -ExpectedTicket 'stopped'
    $descendant = Get-Process -Id ([int](Get-Content (Join-Path $testRoot 'fixture.pid'))) -ErrorAction Stop
    try {
        Assert-Equal $result.SlotContext 4096 'launcher returned before descendant exit'
    } finally { $descendant.Kill(); $descendant.WaitForExit(5000) | Out-Null; $descendant.Dispose() }

    & {
        Set-StrictMode -Version Latest
        $good = '{"model":"fixture","usage":{"prompt_tokens":70,"completion_tokens":7},"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"fixture"}}],"timings":{"prompt_ms":50,"prompt_per_second":1400,"predicted_ms":500,"predicted_per_second":14}}' | ConvertFrom-Json
        $invalid = '{"model":["fixture"],"usage":{"prompt_tokens":70,"completion_tokens":7},"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"fixture"}}],"timings":{"prompt_ms":50,"prompt_per_second":1400,"predicted_ms":500,"predicted_per_second":14}}' | ConvertFrom-Json
        $typed = Get-QwenBenchmarkMeasurement -Response $invalid -Model 'fixture' -OutputLimit 32 -RequestedContext 4096 -ActualContext 4096
        if ($null -ne $typed) { throw 'Array model accepted as a scalar.' }
        $measurement = Get-QwenBenchmarkMeasurement $good 'fixture' 192 4096 4096
        Assert-Equal $measurement.Decode 14 'valid response without optional tool_calls in StrictMode'
        $good.usage.prompt_tokens = 1.5
        Assert-Equal ($null -eq (Get-QwenBenchmarkMeasurement $good 'fixture' 192 4096 4096)) $true 'no fractional token counts'
    }

    # Exercise the actual Matrix loop with two complete, unrelated log pairs.
    & {
        $loop = $ast.Find({param($n) $n -is [Management.Automation.Language.ForEachStatementAst] -and
            $n.Variable.VariablePath.UserPath -eq 'contextSize'}, $false)
        $validContexts = @(4096)
        $expectedTicket = "stopped"; $alias = "fixture"; $MaxTokens = 192
        $promptDir = $testRoot
        $log = Join-Path $testRoot 'concurrent.log'
        $PromptUtilization = 0.5
        $TokensPerLine = 100
        $RequestTimeoutSeconds = 1
        function Start-QwenForContext { [pscustomobject]@{ PID=$PID; SlotContext=4096; ServerLog=$log; Ticket='42:100:18082' } }
        function Add-QwenTelemetry {}
        function Get-QwenPeakTelemetry { @{} }
        function Copy-QwenServerLogs {}
        function Assert-QwenCaptureSource {}
        function Add-QwenSummary { param($Row) $script:matrixRow = $Row }
        function Invoke-QwenBenchmarkRequest {
            foreach ($task in 91,92) {
                Add-Content $log (Get-TestLine 0 $task 'prompt eval time' 70)
                Add-Content $log (Get-TestLine 0 $task 'eval time' 7)
            }
            @{Response=$reply; WallSeconds=1}
        }
        foreach ($kind in 'missing','partial','wrong-model','missing-choice','fractional','tool','complete') {
            [IO.File]::WriteAllText($log,'')
            $abortRemaining = $false
            $script:matrixRow = $null
            $reply = '{"model":"fixture","usage":{"prompt_tokens":70,"completion_tokens":7},"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"fixture"}}]}' | ConvertFrom-Json
            if ($kind -eq 'wrong-model') { $reply.model = 'other' }
            if ($kind -eq 'missing-choice') { $reply.choices = @() }
            if ($kind -eq 'fractional') { $reply.usage.prompt_tokens = 1.5 }
            if ($kind -eq 'tool') { $reply.choices[0].message | Add-Member -NotePropertyName tool_calls -NotePropertyValue @('fixture') }
            if ($kind -ne 'missing') {
                $values = @{prompt_ms=50;prompt_per_second=1400;predicted_ms=500;predicted_per_second=14}
                if ($kind -eq 'partial') { $values.Remove('predicted_ms') }
                $reply | Add-Member -NotePropertyName timings -NotePropertyValue ([pscustomobject]$values)
            }
            . ([scriptblock]::Create($loop.Extent.Text))
            if ($kind -eq 'complete') {
                Assert-Equal $script:matrixRow.Status 'PASS' 'API timing attribution'
                Assert-Equal $script:matrixRow.DecodeTokensPerSec 14 'API timing preferred'
            } else {
                Assert-Equal $script:matrixRow.Status 'UNVERIFIED' "$kind API timings with concurrent requests"
                Assert-Equal ($null -eq $script:matrixRow.PrefillTokensPerSec) $true 'no unrelated log speed'
                Assert-Equal $abortRemaining $true 'no automatic restart after unverified measurement'
            }
        }
    }

    & {
        $parseErrors = $null
        $opt = [Management.Automation.Language.Parser]::ParseFile((Join-Path $root 'optimization\optimize-qwen4.ps1'),[ref]$null,[ref]$parseErrors)
        if ($parseErrors.Count) { throw ($parseErrors.Message -join '; ') }
        foreach ($fn in $opt.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $n.Name -in @('Start-QwenProfile','Invoke-QwenProfileRollback','Test-QwenSlotBusy')}, $false)) {
            . ([scriptblock]::Create($fn.Extent.Text))
        }
        $script:launchCalls = 0
        $script:LaunchStateUnknown = $false
        $initialTicket = "stopped"
        $script:CandidateTicket = $null
        $script:RequestTimedOut = $false
        $script:RequestStarted = $false
        $runStatus = 'FAIL'
        $ContextSize = 4096
        $script:launcherExited = $false
        function Get-QwenSwitchWrapperTimeoutSeconds { 0 }
        function Start-Process {
            $script:launchCalls++
            $fake = [pscustomobject]@{Handle=1;Id=98765;ExitCode=0}
            $fake | Add-Member ScriptMethod Dispose {}
            $fake | Add-Member ScriptMethod WaitForExit { param($ms) return $script:launcherExited }
            $fake
        }
        try { Start-QwenProfile -Label candidate; throw 'Timeout was not reported' }
        catch { if ($_.Exception.Message -notmatch 'did not exit') { throw } }
        Invoke-QwenProfileRollback
        Assert-Equal $script:launchCalls 1 'no second restart after launcher timeout'
        Assert-Equal $script:RollbackStatus 'SKIPPED_LAUNCH_STATE_UNKNOWN' 'launcher timeout reported'
        $script:LaunchStateUnknown = $false
        $script:launcherExited = $true
        function Get-QwenManagedStartTicket { $script:currentTicket }
        function Get-QwenLaunchReceipt { '1:2:18082' }
        $script:currentTicket = '1:2:18082'
        Invoke-QwenProfileRollback
        Assert-Equal $script:RollbackStatus 'SKIPPED_CANDIDATE_NOT_VERIFIED' 'did not launch candidate'
        $script:CandidateTicket = '1:3:18082'
        Invoke-QwenProfileRollback
        Assert-Equal $script:RollbackStatus 'SKIPPED_CANDIDATE_CHANGED' 'same PID with different start time'
        Assert-Equal $script:launchCalls 1 'no rollback for unverified process'
        $script:CandidateTicket = $script:currentTicket
        function Get-QwenProcessById { @{CommandLine='server --cache-type-k q8_0 --cache-type-v q8_0'} }
        function Test-QwenManagedProcess { $true }
        function Copy-QwenServerLogs {}
        $baseUri = 'http://127.0.0.1:1'
        $idle = [pscustomobject]@{is_processing=$false}
        $busy = [pscustomobject]@{is_processing=$true}
        function Invoke-QwenApi {
            param($Uri,$ApiKey,$TimeoutSec)
            if ($Uri -eq "$baseUri/health") { return @{status='ok'} }
            if ($Uri -ne "$baseUri/slots") { throw "Unexpected URI $Uri" }
            if ($scenario.Name -eq 'unavailable') { throw 'Fixture: /slots unavailable' }
            return ,$scenario.Slots
        }
        $unexpected = @()
        foreach ($scenario in @(
            @{Name='unavailable'},
            @{Name='partial'; Slots=@($idle,[pscustomobject]@{id=1})},
            @{Name='empty'; Slots=@()},
            @{Name='null'; Slots=@([pscustomobject]@{is_processing=$null})},
            @{Name='string'; Slots=@([pscustomobject]@{is_processing='false'})},
            @{Name='busy'; Slots=@($idle,$busy)},
            @{Name='before-request'; Slots=@([pscustomobject]@{id=0})},
            @{Name='idle'; Slots=@($idle,$idle); Restore=$true},
            @{Name='idle-before-request'; Slots=@($idle); Restore=$true}
        )) {
            $script:RequestStarted = $scenario.Name -notlike '*before-request'
            $script:RequestCompleted = $script:RequestStarted
            $script:RollbackStatus = 'NOT_ATTEMPTED'
            $before = $script:launchCalls
            Invoke-QwenProfileRollback
            $expected = if ($scenario.Restore) { 'RESTORED_Q8_0' }
                        elseif ($scenario.Name -eq 'busy') { 'SKIPPED_BUSY_SLOT' }
                        else { 'SKIPPED_SLOT_STATE_UNKNOWN' }
            $calls = $script:launchCalls - $before
            if ($calls -ne [int][bool]$scenario.Restore -or $script:RollbackStatus -ne $expected) {
                $unexpected += "$($scenario.Name) launches=$calls status=$script:RollbackStatus"
            }
        }
        if ($unexpected.Count) { throw ($unexpected -join '; ') }
        Write-Host 'Optimizer rollback slot checks PASS.'
    }

    & {
        Set-StrictMode -Version Latest
        $opt = [Management.Automation.Language.Parser]::ParseFile((Join-Path $root 'optimization\optimize-qwen4.ps1'),[ref]$null,[ref]$null)
        . (Join-Path $root 'core\server_profile.ps1')
        foreach ($fn in $opt.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
            $n.Name -in @('Measure-QwenOptimizationReply','Get-QwenOptimizationCandidateProfile')}, $false)) {
            . ([scriptblock]::Create($fn.Extent.Text))
        }
        $requestedProfile = [ordered]@{
            Alias='fixture'; Port=18082; Context=131072; CacheK='q4_0'; CacheV='q4_0'
            Batch=1024; UBatch=512; Threads=6; MTP=$false; LoraEnabled=$false
        }
        $matchingLine = 'server.exe --alias fixture --port 18082 --ctx-size 131072 --cache-type-k q4_0 --cache-type-v q4_0 --batch-size 1024 --ubatch-size 512 --threads 6'
        $check = Get-QwenOptimizationCandidateProfile -CommandLine $matchingLine -Requested $requestedProfile
        Assert-Equal $check.Mismatches.Count 0 'matching resume profile accepted'
        Assert-Equal $check.Observed.MTP $false 'observation covers disabled MTP'
        $mismatchingLine = ($matchingLine -replace '--batch-size 1024', '--batch-size 256' -replace '--ubatch-size 512', '--ubatch-size 128' -replace '--threads 6', '--threads 3') + ' --spec-type draft-mtp --spec-draft-n-max 1'
        $check = Get-QwenOptimizationCandidateProfile -CommandLine $mismatchingLine -Requested $requestedProfile
        Assert-Equal ($check.Mismatches -join ',') 'Batch,UBatch,Threads,MTP' 'resume compares actual launch knobs'
        Assert-Equal $check.Observed.Batch 256 'report retains actual batch, not requested'
        Assert-Equal $check.Observed.MTP $true 'report retains actual MTP, not requested'
        $lora = Get-QwenOptimizationCandidateProfile -CommandLine ($matchingLine+' --lora "C:\private\adapter.gguf"') -Requested $requestedProfile
        Assert-Equal $lora.Observed.LoraEnabled $true 'LoRA enabled is a Boolean observation'
        Assert-Equal (($lora.Observed | ConvertTo-Json -Compress) -match 'private') $false 'no adapter path leaked into observed profile'
        $missing = Get-QwenOptimizationCandidateProfile -CommandLine ($matchingLine -replace ' --threads 6','') -Requested $requestedProfile
        Assert-Equal ($null -eq $missing.Observed.Threads) $true 'missing launch numeric value stays unknown'
        $block = $opt.Find({param($n) $n -is [Management.Automation.Language.TryStatementAst] -and
            $n.Extent.Text.Contains('Candidate completed: prompt=') -and $n.Extent.Text.Contains('Sending one 128K optimization request')}, $false)
        $runDir=$testRoot; $script:ResumeCandidate=$false; $CacheTypeK='q4_0'; $CacheTypeV='q4_0'
        $PromptLines=3600; $prompt='fixture'; $baseline=@{prompt_tokens=109421}
        $alias='fixture'; $MaxTokens=192
        $foreign = Join-Path $testRoot 'foreign.log'
        Set-Content -LiteralPath $foreign -Value @(
            (Get-TestLine 0 42 'prompt eval time' 109421),
            (Get-TestLine 0 42 'eval time' 192)) -Encoding ascii
        $fixtureLine = $matchingLine
        $metadata=[pscustomobject]@{ObservedProfile=$null; ProfileMismatches=@()}
        function Start-QwenProfile { [pscustomobject]@{PID=-1; SlotContext=131072; Ticket="1:2:18082"; CommandLine=$fixtureLine} }
        function Copy-QwenServerLogs { $foreign }
        function Write-RunLog {}
        function Add-QwenTelemetry {}
        function Save-QwenJson {}
        function Get-QwenLatestLogPath { $foreign }
        function Invoke-QwenOptimizationRequest { [pscustomobject]@{Response=$reply;WallSeconds=1} }
        $fixtureLine = $mismatchingLine
        $script:requestCount = 0
        function Invoke-QwenOptimizationRequest {
            $script:requestCount++
            [pscustomobject]@{Response=$reply;WallSeconds=1}
        }
        $runStatus='FAIL'; $script:CandidateLogCopy=$null
        . ([scriptblock]::Create($block.Extent.Text))
        Assert-Equal $script:requestCount 0 'profile mismatch never reaches inference'
        Assert-Equal $metadata.ObservedProfile.Batch 256 'mismatch recorded in metadata'
        Assert-Equal $runStatus 'FAIL' 'profile mismatch never qualifies as measurement'
        $script:ResumeCandidate = $true
        $script:CandidateTicket = $null
        $initialTicket = '1:2:18082'
        $config = @{Port=18082}; $paths = [pscustomobject]@{Server='fixture';Shard1='fixture'}
        function Get-QwenManagedStartTicket { $initialTicket }
        function Get-QwenProcessById { [pscustomobject]@{CommandLine=$mismatchingLine} }
        function Test-QwenManagedProcess { $true }
        function Assert-QwenListenerOwner {}
        function Test-QwenSlotBusy { $false }
        function Get-QwenSlotContext { 131072 }
        . ([scriptblock]::Create($block.Extent.Text))
        Assert-Equal $script:requestCount 0 'resumed MTP and batch mismatch never reaches inference'
        Assert-Equal ($null -eq $script:CandidateTicket) $true 'mismatching resumed process cannot be rolled back'
        Assert-Equal ($metadata.ProfileMismatches -join ',') 'Batch,UBatch,Threads,MTP' 'resume mismatch names retained'
        $script:ResumeCandidate = $false
        $fixtureLine = $matchingLine
        foreach ($kind in 'missing','partial','short','wrong-model','zero','tool','complete') {
            $runStatus='FAIL'; $script:ErrorText=''; $script:CandidateLogCopy=$null
            $script:PromptMs=$null; $script:DecodeMs=$null; $script:PrefillTps=$null
            $reply = '{"model":"fixture","choices":[{"finish_reason":"length","message":{"content":"sample"}}],"usage":{"prompt_tokens":109421,"completion_tokens":192},"timings":{"prompt_ms":50,"prompt_per_second":1400,"predicted_ms":500,"predicted_per_second":14}}' | ConvertFrom-Json
            switch ($kind) {
                'missing' { $reply.PSObject.Properties.Remove('timings') }
                'partial' { $reply.timings.PSObject.Properties.Remove('predicted_ms') }
                'short' { $reply.usage.completion_tokens = 2 }
                'wrong-model' { $reply.model = 'other' }
                'zero' { $reply.timings.predicted_per_second = 0 }
                'tool' { $reply.choices[0].message | Add-Member -NotePropertyName tool_calls -NotePropertyValue @('fixture') }
            }
            . ([scriptblock]::Create($block.Extent.Text))
            if ($kind -eq 'complete') {
                Assert-Equal $runStatus 'PASS' 'optimizer uses only complete API result'
                Assert-Equal $script:DecodeTps 14 'optimizer decode from this request'
            } else {
                Assert-Equal $runStatus 'UNVERIFIED' "optimizer rejects $kind"
                Assert-Equal ($null -eq $script:PrefillTps) $true 'no stale server-log timings'
            }
        }
        Write-Host 'Optimizer request-scoped timing checks PASS.'
    }

    & {
        Set-StrictMode -Version Latest
        $startup = [Management.Automation.Language.Parser]::ParseFile((Join-Path $root 'management\server\start-qwen4-abliterated.ps1'),[ref]$null,[ref]$null)
        foreach ($name in 'Test-QwenStartupHealth','Assert-QwenStartupOwner','Confirm-QwenStartupSmoke') {
            $fn = $startup.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and
                $n.Name -eq $name}, $false)
            . ([scriptblock]::Create($fn.Extent.Text))
        }
        Assert-Equal (Test-QwenStartupHealth -Response @{status='ok'}) $true 'valid health'
        foreach ($value in @(@{status=@('ok','down')},@{status='OK'},@{status=$true},@{status=$null})) {
            Assert-Equal (Test-QwenStartupHealth -Response $value) $false 'malformed health'
        }
        . (Join-Path $root 'core\lifecycle.ps1')
        function Get-QwenListenerOwner { param([int]$Port) return $ownerId }
        $fake = [pscustomobject]@{Id=700; HasExited=$false; ExitCode=17}
        $fake | Add-Member ScriptMethod Refresh { $this.HasExited=$exitAtRefresh }
        $ownerId=700; $exitAtRefresh=$false
        Assert-QwenStartupOwner -Process $fake -Port 18082
        foreach ($ownerId in 0,800,700) {
            $exitAtRefresh=($ownerId -eq 700)
            $rejected=$false
            try { Assert-QwenStartupOwner -Process $fake -Port 18082 } catch { $rejected=$true }
            Assert-Equal $rejected $true 'missing or changed listener, or exit after smoke'
        }
        $good = '{"model":"fixture","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"QWEN4-STARTUP-OK"}}]}' | ConvertFrom-Json
        $results = @(Confirm-QwenStartupSmoke -Response $good -ExpectedModel 'fixture' -ElapsedSeconds 6.27 3>&1)
        Assert-Equal @($results | Where-Object { $_ -is [Management.Automation.WarningRecord] }).Count 1 'slow valid reply warns'
        Assert-Equal @($results | Where-Object { $_ -is [string] }).Count 1 'slow valid reply passes readiness'
        $good.choices[0].message.content='wrong'
        $rejected=$false
        try { $null = Confirm-QwenStartupSmoke -Response $good -ExpectedModel 'fixture' -ElapsedSeconds 0.1 }
        catch { $rejected=$true }
        Assert-Equal $rejected $true 'fast invalid reply still fails readiness'
        foreach ($raw in @(
            '{"model":[],"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"QWEN4-STARTUP-OK"}}]}',
            '{"model":"fixture","choices":[{"finish_reason":[],"message":{"role":"assistant","content":"QWEN4-STARTUP-OK"}}]}',
            '{"model":"fixture","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":["QWEN4-STARTUP-OK"]}}]}',
            '{"model":"fixture","choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"QWEN4-STARTUP-OK","tool_calls":[null]}}]}',
            '{"model":"fixture","choices":[{"finish_reason":"stop","message":[{"role":"assistant","content":"QWEN4-STARTUP-OK"}]}]}',
            '{"model":"fixture","choices":[{"finish_reason":"stop","message":{"role":"user","content":"QWEN4-STARTUP-OK"}}]}'
        )) {
            $rejected=$false
            try { $null = Confirm-QwenStartupSmoke -Response ($raw | ConvertFrom-Json) -ExpectedModel 'fixture' -ElapsedSeconds 0.1 }
            catch { $rejected=$true }
            Assert-Equal $rejected $true 'malformed startup reply fails readiness'
        }
        Write-Host 'Startup smoke readiness checks PASS.'
    }

    Write-Host 'Benchmark timing contract self-test PASS.' -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $testRoot -Recurse -Force -ErrorAction SilentlyContinue
}
