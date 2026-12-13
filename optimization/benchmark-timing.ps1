function ConvertFrom-QwenTimingLine {
    param([string]$Line)
    if ([string]::IsNullOrWhiteSpace($Line)) { return $null }
    $pattern = '(?:prompt eval time|eval time)\s*=\s*(?<ms>[0-9]+(?:\.[0-9]+)?)\s*ms\s*/\s*(?<tokens>[0-9]+)\s*tokens\s*\(\s*(?<mspt>[0-9]+(?:\.[0-9]+)?)\s*ms per token,\s*(?<tps>[0-9]+(?:\.[0-9]+)?)\s*tokens per second'
    $match = [regex]::Match($Line, $pattern)
    if (-not $match.Success) { return $null }
    $culture = [Globalization.CultureInfo]::InvariantCulture
    [pscustomobject]@{
        Milliseconds = [double]::Parse($match.Groups['ms'].Value, $culture)
        Tokens = [int]$match.Groups['tokens'].Value
        MillisecondsPerToken = [double]::Parse($match.Groups['mspt'].Value, $culture)
        TokensPerSecond = [double]::Parse($match.Groups['tps'].Value, $culture)
        RawLine = $Line
    }
}

function ConvertFrom-QwenTimingEvent {
    param([string]$Line)
    if ([string]::IsNullOrWhiteSpace($Line)) { return $null }
    $pattern = '(?i)\bslot\s+print_timing:\s*id\s+(?<slot>\d+)\s*\|\s*task\s+(?<task>-?\d+)\s*\|\s*(?<kind>prompt eval time|eval time)\s*='
    $match = [regex]::Match($Line, $pattern)
    if (-not $match.Success) { return $null }
    $timing = ConvertFrom-QwenTimingLine -Line $Line
    if (-not $timing) { return $null }
    [pscustomobject]@{
        SlotId = [int]$match.Groups['slot'].Value
        TaskId = [int]$match.Groups['task'].Value
        Kind = if ($match.Groups['kind'].Value -match '^prompt') { 'prompt' } else { 'decode' }
        Timing = $timing
        RawLine = $Line
    }
}

function Add-QwenTimingEvents {
    param(
        [AllowEmptyCollection()][string[]]$Lines,
        [Parameter(Mandatory)][hashtable]$PendingByTask
    )
    $pairs = New-Object System.Collections.Generic.List[object]
    foreach ($line in $Lines) {
        $event = ConvertFrom-QwenTimingEvent -Line $line
        if (-not $event) { continue }
        $key = '{0}:{1}' -f $event.SlotId,$event.TaskId
        if ($event.Kind -eq 'prompt') {
            $PendingByTask[$key] = $event
            continue
        }
        if (-not $PendingByTask.ContainsKey($key)) { continue }
        $prompt = $PendingByTask[$key]
        $null = $PendingByTask.Remove($key)
        $null = $pairs.Add([pscustomobject]@{
            SlotId = $event.SlotId
            TaskId = $event.TaskId
            PromptLine = $prompt.RawLine
            DecodeLine = $event.RawLine
            PromptTiming = $prompt.Timing
            DecodeTiming = $event.Timing
        })
    }
    return $pairs.ToArray()
}

function Open-QwenTimingReadStream {
    param([Parameter(Mandatory)][string]$Path)
    $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
    try {
        return [System.IO.File]::Open($Path, [System.IO.FileMode]::Open,
            [System.IO.FileAccess]::Read, $share)
    } catch {
        throw "Cannot read server timing log '$Path' while it is in use: $($_.Exception.Message)"
    }
}

function Read-QwenTimingFileBytes {
    param([Parameter(Mandatory)][string]$Path)
    $stream = Open-QwenTimingReadStream -Path $Path
    $memory = New-Object System.IO.MemoryStream
    try {
        $stream.CopyTo($memory)
        return ,$memory.ToArray()
    } finally {
        $stream.Dispose()
        $memory.Dispose()
    }
}

function Copy-QwenTimingLogEvidence {
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath
    )
    $parent = Split-Path -Parent $DestinationPath
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $source = Open-QwenTimingReadStream -Path $SourcePath
    $destination = $null
    try {
        $destination = [System.IO.File]::Open($DestinationPath,
            [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write,
            [System.IO.FileShare]::Read)
        $source.CopyTo($destination)
    } finally {
        if ($destination) { $destination.Dispose() }
        $source.Dispose()
    }
    return $DestinationPath
}

function Get-QwenTimingPairsFromFile {
    param([Parameter(Mandatory)][string]$LogPath)
    $pending = @{}
    $bytes = Read-QwenTimingFileBytes -Path $LogPath
    $text = [System.Text.Encoding]::UTF8.GetString($bytes)
    $lines = @($text -split "`n" | ForEach-Object { $_.TrimEnd("`r") })
    return @(Add-QwenTimingEvents -Lines $lines -PendingByTask $pending)
}

function New-QwenTimingCursor {
    param([Parameter(Mandatory)][string]$LogPath)
    $item = Get-Item -LiteralPath $LogPath -ErrorAction Stop
    $bytes = Read-QwenTimingFileBytes -Path $item.FullName
    $lastNewline = [Array]::LastIndexOf($bytes, [byte]10)
    $completeLength = $lastNewline + 1
    $pendingBytes = New-Object byte[] ($bytes.Length - $completeLength)
    if ($pendingBytes.Length -gt 0) {
        [Array]::Copy($bytes, $completeLength, $pendingBytes, 0, $pendingBytes.Length)
    }
    $pending = @{}
    if ($completeLength -gt 0) {
        $text = [System.Text.Encoding]::UTF8.GetString($bytes, 0, $completeLength)
        $lines = @($text -split "`n" | ForEach-Object { $_.TrimEnd("`r") })
        $null = Add-QwenTimingEvents -Lines $lines -PendingByTask $pending
    }
    [pscustomobject]@{
        Path = $item.FullName
        Offset = [long]$bytes.Length
        PendingBytes = $pendingBytes
        PendingByTask = $pending
        CreationTimeUtcTicks = $item.CreationTimeUtc.Ticks
    }
}

function Read-QwenTimingCursor {
    param([Parameter(Mandatory)]$Cursor)
    $item = Get-Item -LiteralPath $Cursor.Path -ErrorAction Stop
    if ($item.CreationTimeUtc.Ticks -ne $Cursor.CreationTimeUtcTicks) {
        throw 'The server log file was replaced while CaptureCurrent was waiting.'
    }
    if ($item.Length -lt $Cursor.Offset) {
        throw 'The server log was truncated while CaptureCurrent was waiting.'
    }

    $stream = Open-QwenTimingReadStream -Path $Cursor.Path
    $memory = New-Object System.IO.MemoryStream
    try {
        if ($stream.Length -lt $Cursor.Offset) {
            throw 'The server log was truncated while CaptureCurrent was waiting.'
        }
        $stream.Position = $Cursor.Offset
        $buffer = New-Object byte[] 65536
        while (($read = $stream.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $memory.Write($buffer, 0, $read)
        }
    } finally {
        $stream.Dispose()
    }
    $chunk = $memory.ToArray()
    $memory.Dispose()
    $Cursor.Offset += $chunk.Length

    $pendingBytes = [byte[]]$Cursor.PendingBytes
    $combined = New-Object byte[] ($pendingBytes.Length + $chunk.Length)
    if ($pendingBytes.Length -gt 0) {
        [Array]::Copy($pendingBytes, 0, $combined, 0, $pendingBytes.Length)
    }
    if ($chunk.Length -gt 0) {
        [Array]::Copy($chunk, 0, $combined, $pendingBytes.Length, $chunk.Length)
    }
    $lastNewline = [Array]::LastIndexOf($combined, [byte]10)
    if ($lastNewline -lt 0) {
        $Cursor.PendingBytes = $combined
        return @()
    }
    $completeLength = $lastNewline + 1
    $Cursor.PendingBytes = New-Object byte[] ($combined.Length - $completeLength)
    if ($Cursor.PendingBytes.Length -gt 0) {
        [Array]::Copy($combined, $completeLength, $Cursor.PendingBytes, 0, $Cursor.PendingBytes.Length)
    }
    $text = [System.Text.Encoding]::UTF8.GetString($combined, 0, $completeLength)
    $lines = @($text -split "`n" | ForEach-Object { $_.TrimEnd("`r") })
    return @(Add-QwenTimingEvents -Lines $lines -PendingByTask $Cursor.PendingByTask)
}

function Reset-QwenTimingCursorPending {
    param([Parameter(Mandatory)]$Cursor)
    $Cursor.PendingByTask.Clear()
    $Cursor.PendingBytes = New-Object byte[] 0
}

function Get-QwenFirstTimingPairSinceCursor {
    param([Parameter(Mandatory)]$Cursor)
    $pairs = @(Read-QwenTimingCursor -Cursor $Cursor)
    if ($pairs.Count -eq 0) { return $null }
    return $pairs[0]
}

function Get-QwenSlotContextValue {
    param([Parameter(Mandatory)]$Response)
    $slot = $Response
    while ($slot -is [System.Array]) {
        if ($slot.Count -eq 0) { return $null }
        $slot = $slot[0]
    }
    $context = $slot.PSObject.Properties['n_ctx']
    if ($context) { return [int]$context.Value }
    return $null
}
