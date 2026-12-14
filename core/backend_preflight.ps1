$script:QwenBackendDiagnosticTimeoutSeconds = 30
$script:QwenStartupApiTimeoutSeconds = 3
$script:QwenStartupPollDelaySeconds = 3
$script:QwenStartupInferenceTimeoutSeconds = 120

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
        [string[]]$Arguments = @(),
        [ValidateRange(1,600)][int]$TimeoutSeconds = $script:QwenBackendDiagnosticTimeoutSeconds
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
        if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
            $terminated = $false
            try {
                $process.Kill()
                $terminated = $process.WaitForExit(2000)
            } catch {}
            try { $null = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($stdoutTask,$stderrTask), 2000) } catch {}
            $command = (@($Arguments | ForEach-Object { ConvertTo-QwenProcessArgument -Value ([string]$_) }) -join ' ')
            $termination = if ($terminated) { 'the owned process was stopped' } else { 'termination could not be confirmed' }
            throw "Backend diagnostic command '$Executable $command' exceeded $TimeoutSeconds seconds; $termination."
        }
        if (-not [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($stdoutTask,$stderrTask), 2000)) {
            throw "Backend diagnostic command '$Executable' exited, but stdout/stderr did not close within 2 seconds."
        }
        return [pscustomobject]@{
            ExitCode = [int]$process.ExitCode
            StdOut = $stdoutTask.GetAwaiter().GetResult()
            StdErr = $stderrTask.GetAwaiter().GetResult()
        }
    } finally {
        $process.Dispose()
    }
}

function Test-QwenBackendOption {
    param([string]$HelpText, [string]$Option)
    # --fit-target не подтверждает наличие --fit, как и --threads-batch не заменяет --threads.
    return $HelpText -match ('(?<![\w-])' + [regex]::Escape($Option) + '(?![\w-])')
}

function Assert-QwenBackendPreflightContract {
    param(
        [Parameter(Mandatory)][string]$VersionText,
        [Parameter(Mandatory)][string]$HelpText,
        [Parameter(Mandatory)][int]$MinimumBuild,
        [string]$ExpectedCommit = '59b7165',
        [switch]$EnableVision,
        [switch]$EnableMtp
    )
    $commitMatch = [regex]::Match($VersionText, '(?i)\bcommit\s+([0-9a-f]{7,40})')
    if (-not $commitMatch.Success) {
        # Upstream release binaries commonly print `b13145 (efa8709)` rather than `commit ...`.
        $commitMatch = [regex]::Match($VersionText, '(?i)\bb\d{4,6}\s*\(([0-9a-f]{7,40})\)')
    }
    $commit = if ($commitMatch.Success) { $commitMatch.Groups[1].Value.ToLowerInvariant() } else { '' }
    $expected = $ExpectedCommit.ToLowerInvariant()
    if (-not $commit -or -not $expected -or -not $expected.StartsWith($commit) -and -not $commit.StartsWith($expected)) {
        throw "Backend reported commit '$commit'; selected backend expects '$ExpectedCommit'."
    }
    $buildMatch = [regex]::Match($VersionText, '(?i)\bb(\d{4,6})\b|\bbuild\s+(\d{4,6})\b')
    $buildValue = if ($buildMatch.Groups[1].Success) { $buildMatch.Groups[1].Value } elseif ($buildMatch.Groups[2].Success) { $buildMatch.Groups[2].Value } else { '' }
    $effectiveBuild = if ($buildValue) { [int]$buildValue } elseif ($commit -eq '59b7165') { 12973 } else { 0 }
    if ($effectiveBuild -le 0) { throw "Backend version did not report a verifiable upstream build: $VersionText" }
    if ($effectiveBuild -lt $MinimumBuild) {
        throw "Backend b$effectiveBuild is older than required b$MinimumBuild."
    }
    if ([string]::IsNullOrWhiteSpace($HelpText)) {
        throw 'Could not read llama-server --help. Check the backend executable and DLL dependencies.'
    }
    $requiredOptions = @(
        '--ctx-size', '--cache-type-k', '--cache-type-v', '--jinja',
        '--no-webui', '--parallel', '--batch-size', '--ubatch-size',
        '--threads', '--load-mode', '--lazy-mode', '--fit', '--fit-target', '--flash-attn',
        '--verbose'
    )
    if ($EnableMtp) { $requiredOptions += @('--spec-type', '--spec-draft-n-max') }
    if ($EnableVision) { $requiredOptions += @('--mmproj', '--no-mmproj-offload') }
    $missing = @($requiredOptions | Where-Object {
        -not (Test-QwenBackendOption -HelpText $HelpText -Option $_)
    })
    if ($missing.Count -gt 0) {
        throw ('Backend is missing required options: ' + ($missing -join ', '))
    }
    if (-not (Test-QwenBackendOption -HelpText $HelpText -Option '--api-key-file') -and
        -not (Test-QwenBackendOption -HelpText $HelpText -Option 'LLAMA_API_KEY')) {
        throw 'Backend is missing API authentication support (--api-key-file or LLAMA_API_KEY).'
    }
    return [pscustomobject]@{
        Commit = $commit
        Build = $effectiveBuild
        BuildInfo = "b$effectiveBuild (commit $commit)"
        ApiKeyFileSupported = (Test-QwenBackendOption -HelpText $HelpText -Option '--api-key-file')
        ApiKeyEnvSupported = (Test-QwenBackendOption -HelpText $HelpText -Option 'LLAMA_API_KEY')
    }
}

function Get-QwenSwitchWrapperTimeoutSeconds {
    param(
        [Parameter(Mandatory)][ValidateRange(1,3600)][int]$StartupTimeoutSeconds,
        [ValidateRange(1,600)][int]$DiagnosticTimeoutSeconds = $script:QwenBackendDiagnosticTimeoutSeconds,
        [ValidateRange(1,60)][int]$ReadinessApiTimeoutSeconds = $script:QwenStartupApiTimeoutSeconds,
        [ValidateRange(1,60)][int]$ReadinessPollDelaySeconds = $script:QwenStartupPollDelaySeconds,
        [ValidateRange(1,3600)][int]$InferenceTimeoutSeconds = $script:QwenStartupInferenceTimeoutSeconds,
        [ValidateRange(0,600)][int]$StopTimeoutSeconds = $script:QwenLifecycleStopTimeoutSeconds,
        [ValidateRange(0,600)][int]$PortReleaseTimeoutSeconds = $script:QwenLifecyclePortReleaseTimeoutSeconds,
        [ValidateRange(0,300)][int]$SafetyMarginSeconds = 30,
        [switch]$RestartWithFailureCleanup
    )
    # Budget both preflight commands, the final readiness poll (sleep plus 3 API calls),
    # smoke, one stop (restart or cleanup), and process/logging margin.
    # Matrix can stop both the previous server and a failed replacement.
    $stopBudget = $StopTimeoutSeconds + $PortReleaseTimeoutSeconds
    if ($RestartWithFailureCleanup) { $stopBudget *= 2 }
    return ($StartupTimeoutSeconds + 2 * $DiagnosticTimeoutSeconds +
        $ReadinessPollDelaySeconds + 3 * $ReadinessApiTimeoutSeconds +
        $InferenceTimeoutSeconds + $stopBudget + $SafetyMarginSeconds)
}
