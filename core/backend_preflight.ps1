function ConvertTo-QwenProcessArgument {
    param([AllowEmptyString()][string]$Value)
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    $result = New-Object System.Text.StringBuilder
    $null = $result.Append('"')
    $slashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') {
            $slashes++
        } elseif ($character -eq '"') {
            $null = $result.Append(('\' * (2 * $slashes + 1))).Append('"')
            $slashes = 0
        } else {
            if ($slashes -gt 0) { $null = $result.Append(('\' * $slashes)) }
            $null = $result.Append($character)
            $slashes = 0
        }
    }
    if ($slashes -gt 0) { $null = $result.Append(('\' * (2 * $slashes))) }
    $null = $result.Append('"')
    return $result.ToString()
}

function Invoke-QwenNativeProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Executable,
        [string[]]$Arguments = @()
    )
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $Executable
    $startInfo.Arguments = (@($Arguments | ForEach-Object {
        ConvertTo-QwenProcessArgument -Value ([string]$_)
    }) -join ' ')
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    try {
        try {
            if (-not $process.Start()) { throw 'Process.Start returned false.' }
        } catch {
            throw "Could not start backend process '$Executable': $($_.Exception.Message)"
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        return [pscustomobject]@{
            ExitCode = [int]$process.ExitCode
            StdOut = $stdoutTask.GetAwaiter().GetResult()
            StdErr = $stderrTask.GetAwaiter().GetResult()
        }
    } finally {
        $process.Dispose()
    }
}

function Assert-QwenBackendPreflightContract {
    param(
        [Parameter(Mandatory)][string]$VersionText,
        [Parameter(Mandatory)][string]$HelpText,
        [Parameter(Mandatory)][int]$MinimumBuild,
        [switch]$EnableMtp
    )
    $commitMatch = [regex]::Match($VersionText, '(?i)\bcommit\s+([0-9a-f]{7,40})')
    $commit = if ($commitMatch.Success) { $commitMatch.Groups[1].Value.ToLowerInvariant() } else { '' }
    $knownCommitBuilds = @{ '59b7165' = 12973 }
    if (-not $commit -or -not $knownCommitBuilds.ContainsKey($commit)) {
        throw "Backend version did not report a supported commit: $VersionText"
    }
    $effectiveBuild = [int]$knownCommitBuilds[$commit]
    if ($effectiveBuild -lt $MinimumBuild) {
        throw "Backend b$effectiveBuild is older than required b$MinimumBuild."
    }
    if ([string]::IsNullOrWhiteSpace($HelpText)) {
        throw 'Could not read llama-server --help. Check the backend executable and DLL dependencies.'
    }
    $requiredOptions = @(
        '--ctx-size', '--cache-type-k', '--cache-type-v', '--jinja',
        '--no-webui', '--parallel', '--batch-size', '--ubatch-size',
        '--threads', '--load-mode', '--lazy-mode', '--fit', '--fit-target',
        '--verbose'
    )
    if ($EnableMtp) { $requiredOptions += @('--spec-type', '--spec-draft-n-max') }
    $missing = @($requiredOptions | Where-Object {
        $HelpText.IndexOf($_, [StringComparison]::OrdinalIgnoreCase) -lt 0
    })
    if ($missing.Count -gt 0) {
        throw ('Backend is missing required options: ' + ($missing -join ', '))
    }
    return [pscustomobject]@{
        Commit = $commit
        BuildInfo = "upstream-equivalent b$effectiveBuild (commit $commit)"
        ApiKeyFileSupported = $HelpText.IndexOf('--api-key-file', [StringComparison]::OrdinalIgnoreCase) -ge 0
        ApiKeyEnvSupported = $HelpText.IndexOf('LLAMA_API_KEY', [StringComparison]::OrdinalIgnoreCase) -ge 0
    }
}
