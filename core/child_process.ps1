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
        [string]$CommandLabel = '',
        [scriptblock]$DisplayLine
    )

    $parent = Split-Path -Parent $LogPath
    if ($parent) { New-Item -ItemType Directory -Force -Path $parent | Out-Null }
    $command = if ($CommandLabel) { $CommandLabel } else { (@($Executable) + @($Arguments)) -join ' ' }
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($LogPath, "COMMAND: $command`r`nSTARTED: $((Get-Date).ToString('o'))`r`n", $utf8)

    $writer = $null
    $process = $null
    try {
        $argumentLine = (@($Arguments | ForEach-Object { ConvertTo-QwenProcessArgument -Value ([string]$_) }) -join ' ')
        $startInfo = New-Object System.Diagnostics.ProcessStartInfo
        $startInfo.FileName = $Executable
        $startInfo.Arguments = $argumentLine
        $startInfo.WorkingDirectory = (Get-Location).Path
        $startInfo.UseShellExecute = $false
        $startInfo.CreateNoWindow = $true
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $startInfo.StandardOutputEncoding = $utf8
        $startInfo.StandardErrorEncoding = $utf8
        $process = New-Object System.Diagnostics.Process
        $process.StartInfo = $startInfo
        if (-not $process.Start()) { throw "Could not start child process: $Executable" }
        $writer = New-Object System.IO.StreamWriter($LogPath, $true, $utf8)
        $writer.AutoFlush = $true

        $stdoutTask = $process.StandardOutput.ReadLineAsync()
        $stderrTask = $process.StandardError.ReadLineAsync()
        $stdoutDone = $false
        $stderrDone = $false
        $nextHeartbeat = (Get-Date).AddSeconds(15)
        $processExitDrainDeadline = $null
        while (-not ($process.HasExited -and $stdoutDone -and $stderrDone)) {
            if (-not $stdoutDone -and $stdoutTask.IsCompleted) {
                $line = $stdoutTask.GetAwaiter().GetResult()
                if ($null -eq $line) { $stdoutDone = $true }
                else {
                    $writer.WriteLine($line)
                    if ($DisplayLine) { & $DisplayLine $line | Out-Null }
                    else { [Console]::WriteLine($line) }
                    $stdoutTask = $process.StandardOutput.ReadLineAsync()
                }
            }
            if (-not $stderrDone -and $stderrTask.IsCompleted) {
                $line = $stderrTask.GetAwaiter().GetResult()
                if ($null -eq $line) { $stderrDone = $true }
                else {
                    $writer.WriteLine($line)
                    if ($DisplayLine) { & $DisplayLine $line | Out-Null }
                    else { [Console]::WriteLine($line) }
                    $stderrTask = $process.StandardError.ReadLineAsync()
                }
            }
            $pendingTasks = @()
            if (-not $stdoutDone) { $pendingTasks += $stdoutTask }
            if (-not $stderrDone) { $pendingTasks += $stderrTask }
            if ($pendingTasks.Count -gt 0) {
                $null = [System.Threading.Tasks.Task]::WaitAny([System.Threading.Tasks.Task[]]$pendingTasks, 1000)
            } elseif (-not $process.HasExited) {
                $null = $process.WaitForExit(1000)
            }
            if ($process.HasExited) {
                if ($null -eq $processExitDrainDeadline) {
                    $processExitDrainDeadline = (Get-Date).AddSeconds(2)
                } elseif ((Get-Date) -ge $processExitDrainDeadline) {
                    $writer.WriteLine('INFO: Child exited; a detached descendant retained redirected output, so draining ended after 2 seconds.')
                    break
                }
            }
            if ((Get-Date) -ge $nextHeartbeat) {
                Write-Host ("Дочерний процесс ещё работает (PID {0}); ожидание его завершения..." -f $process.Id) -ForegroundColor DarkGray
                $nextHeartbeat = (Get-Date).AddSeconds(15)
            }
        }
        $process.WaitForExit()
        $exitCode = [int]$process.ExitCode
        $writer.WriteLine("EXIT_CODE: $exitCode")
        return $exitCode
    } finally {
        if ($writer) { $writer.Dispose() }
        if ($process) { $process.Dispose() }
    }
}
