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
    $writer = New-Object System.IO.StreamWriter($LogPath, $true, $utf8)
    $writer.AutoFlush = $true
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        # Windows PowerShell 5.1 promotes native stderr records under Stop; keep
        # capturing both streams without aborting the menu's outer error handler.
        # StreamWriter keeps the log encoding consistent across Windows PowerShell
        # 5.1 and PowerShell 7, whose Tee-Object defaults differ.
        $ErrorActionPreference = 'Continue'
        & $Executable @Arguments 2>&1 | ForEach-Object {
            $line = [string]$_
            $writer.WriteLine($line)
            Write-Host $line
        }
    } finally {
        $writer.Dispose()
        $ErrorActionPreference = $previousErrorActionPreference
    }
    $exitCode = $LASTEXITCODE
    $writer = New-Object System.IO.StreamWriter($LogPath, $true, $utf8)
    try { $writer.WriteLine("EXIT_CODE: $exitCode") } finally { $writer.Dispose() }
    return [int]$exitCode
}
