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
    Assert-Equal $newFallbackPair.TaskId 71 'Matrix fallback selects a new post-cursor pair'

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

    Write-Host 'Benchmark timing contract self-test PASS.' -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $testRoot -Recurse -Force -ErrorAction SilentlyContinue
}
