function ConvertTo-QwenProcessArgument {
    param([AllowEmptyString()][string]$Value)

    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    $slashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') { $slashes++; continue }
        if ($character -eq '"') {
            [void]$builder.Append(('\' * (2 * $slashes + 1)))
            [void]$builder.Append('"')
            $slashes = 0
            continue
        }
        if ($slashes -gt 0) { [void]$builder.Append(('\' * $slashes)); $slashes = 0 }
        [void]$builder.Append($character)
    }
    if ($slashes -gt 0) { [void]$builder.Append(('\' * (2 * $slashes))) }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Invoke-LoggedNativeCommand {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Executable,
        [string[]]$Arguments = @(),
        [Parameter(Mandatory)][string]$LogPath,
        [string]$CommandLabel = ''
    )

    $parent = Split-Path -Parent $LogPath
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $command = if ($CommandLabel) { $CommandLabel } else { (@($Executable) + @($Arguments)) -join ' ' }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($LogPath, "COMMAND: $command`r`nSTARTED: $((Get-Date).ToString('o'))`r`n", $utf8)

    $tempRoot = [IO.Path]::GetTempPath()
    $stamp = [guid]::NewGuid().ToString('N')
    $stdoutPath = Join-Path $tempRoot ($stamp + '.out')
    $stderrPath = Join-Path $tempRoot ($stamp + '.err')
    $writer = $null
    $process = $null
    try {
        $argumentLine = (@($Arguments | ForEach-Object { ConvertTo-QwenProcessArgument -Value ([string]$_) }) -join ' ')
        $process = Start-Process -FilePath $Executable -ArgumentList $argumentLine `
            -WorkingDirectory (Get-Location).Path -RedirectStandardOutput $stdoutPath `
            -RedirectStandardError $stderrPath -PassThru -WindowStyle Hidden
        $writer = New-Object System.IO.StreamWriter($LogPath, $true, $utf8)
        $writer.AutoFlush = $true

        $nextHeartbeat = (Get-Date).AddSeconds(15)
        while (-not $process.WaitForExit(1000)) {
            if ((Get-Date) -ge $nextHeartbeat) {
                Write-Host ("Дочерний процесс ещё работает (PID {0}); ожидание его завершения..." -f $process.Id) -ForegroundColor DarkGray
                $nextHeartbeat = (Get-Date).AddSeconds(15)
            }
        }
        $process.Refresh()
        foreach ($outputPath in @($stdoutPath, $stderrPath)) {
            foreach ($line in (Get-Content -LiteralPath $outputPath -ErrorAction SilentlyContinue)) {
                $writer.WriteLine([string]$line)
                Write-Host ([string]$line)
            }
        }
        $exitCode = [int]$process.ExitCode
        $writer.WriteLine("EXIT_CODE: $exitCode")
        return $exitCode
    } finally {
        if ($writer) { $writer.Dispose() }
        if ($process) { $process.Dispose() }
        Remove-Item -LiteralPath $stdoutPath,$stderrPath -Force -ErrorAction SilentlyContinue
    }
}
