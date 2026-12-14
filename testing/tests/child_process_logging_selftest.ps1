$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\core\child_process.ps1')

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$tempRoot = Join-Path $root 'tmp\tests\child-process-logging'
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
$stamp = [guid]::NewGuid().ToString('N')
$childPath = Join-Path $tempRoot ($stamp + '.ps1')
$logPath = Join-Path $tempRoot ($stamp + '.log')
$descendantPath = $null
$descendantLog = $null
$descendantPidPath = $null
function Get-RegressionDescendant([string]$ReceiptPath, [string]$ExpectedExecutable) {
    if (-not $ReceiptPath -or -not (Test-Path -LiteralPath $ReceiptPath)) { return $null }
    $receipt = (Get-Content -LiteralPath $ReceiptPath -Raw).Trim() -split ';',2
    if ($receipt.Count -ne 2 -or $receipt[0] -notmatch '^[1-9][0-9]*$' -or $receipt[1] -notmatch '^[1-9][0-9]*$') { return $null }
    try {
        $process = Get-Process -Id ([int]$receipt[0]) -ErrorAction Stop
        if ($process.Path -ieq $ExpectedExecutable -and $process.StartTime.ToUniversalTime().Ticks -eq [long]$receipt[1]) {
            return $process
        }
    } catch {}
    return $null
}

try {
    @(
        "Write-Output 'CHILD-STDOUT-REGRESSION'",
        "[Console]::Error.WriteLine('CHILD-STDERR-REGRESSION')",
        'exit 7'
    ) | Set-Content -LiteralPath $childPath -Encoding UTF8

    $currentProcess = Get-Process -Id $PID -ErrorAction Stop
    $executable = $currentProcess.Path
    $displayed = New-Object 'System.Collections.Generic.List[string]'
    $exitCode = Invoke-LoggedNativeCommand -Executable $executable `
        -Arguments @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$childPath) `
        -LogPath $logPath -CommandLabel 'child-process logging self-test' -DisplayLine {
            param($Line)
            $displayed.Add("display:$Line")
            'rendering must not contaminate the native exit code'
        }
    $content = Get-Content -LiteralPath $logPath -Raw
    if ($exitCode -ne 7) { throw "Expected child exit code 7, got $exitCode." }
    foreach ($expected in @('CHILD-STDOUT-REGRESSION','CHILD-STDERR-REGRESSION')) {
        if (-not $displayed.Contains("display:$expected")) { throw "Renderer missed '$expected'." }
    }
    if ($content.Contains('display:') -or $content.Contains('rendering must not contaminate')) { throw 'Renderer contaminated plain log.' }
    foreach ($expected in @('CHILD-STDOUT-REGRESSION','CHILD-STDERR-REGRESSION','EXIT_CODE: 7')) {
        if (-not $content.Contains($expected)) { throw "Child output log missed '$expected'. Content: $content" }
    }

    $capture = Invoke-LoggedNativeCommand -Executable $executable -Arguments @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$childPath) -LogPath $logPath -Capture
    if ($capture.ExitCode -ne 7 -or $capture.StdOut.Count -ne 1 -or $capture.StdErr.Count -ne 1 -or
        $capture.StdOut[0] -cne 'CHILD-STDOUT-REGRESSION' -or $capture.StdErr[0] -cne 'CHILD-STDERR-REGRESSION') {
        throw 'Machine-readable stdout contains stderr or an incorrect exit code.'
    }
    $slowPath = Join-Path $tempRoot ($stamp + '-slow.ps1')
    $slowLog = Join-Path $tempRoot ($stamp + '-slow.log')
    @('1..60 | ForEach-Object { Write-Output "LINE-$_" }', "Write-Output 'LAST-LINE'", 'exit 7') |
        Set-Content -LiteralPath $slowPath -Encoding UTF8
    try {
        $slowExit = Invoke-LoggedNativeCommand -Executable $executable -Arguments @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$slowPath) -LogPath $slowLog -DisplayLine { param($Line) Start-Sleep -Milliseconds 45 }
        $slowResult = Get-Content -LiteralPath $slowLog -Raw
        if ($slowExit -ne 7 -or $slowResult -notmatch 'LAST-LINE' -or
                ([regex]::Matches($slowResult, '(?m)^LINE-\d+')).Count -ne 60 -or
                $slowResult -match 'detached descendant') { throw 'Slow terminal caused output loss.' }
    } finally { Remove-Item -LiteralPath $slowPath,$slowLog -Force -ErrorAction SilentlyContinue }

    $descendantPath = Join-Path $tempRoot ($stamp + '-descendant.ps1')
    $descendantLog = Join-Path $tempRoot ($stamp + '-descendant.log')
    $descendantPidPath = Join-Path $tempRoot ($stamp + '-descendant.pid')
    @(
        '$current = Get-Process -Id $PID -ErrorAction Stop',
        '$startInfo = New-Object System.Diagnostics.ProcessStartInfo',
        '$startInfo.FileName = $current.Path',
        '$startInfo.Arguments = ''-NoLogo -NoProfile -Command "Start-Sleep -Seconds 12"''',
        '$startInfo.UseShellExecute = $false',
        '$startInfo.CreateNoWindow = $true',
        '$grandchild = [System.Diagnostics.Process]::Start($startInfo)',
        (("Set-Content -LiteralPath '{0}' -Value " -f $descendantPidPath) + '("{0};{1}" -f $grandchild.Id,$grandchild.StartTime.ToUniversalTime().Ticks)'),
        "Write-Output 'CHILD-EXITED-WITH-LIVE-DESCENDANT'",
        'exit 0'
    ) | Set-Content -LiteralPath $descendantPath -Encoding UTF8
    $startedAt = [Diagnostics.Stopwatch]::StartNew()
    $descendantExitCode = Invoke-LoggedNativeCommand -Executable $executable `
        -Arguments @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$descendantPath) `
        -LogPath $descendantLog -CommandLabel 'child-process inherited-handle regression'
    $startedAt.Stop()
    if ($descendantExitCode -ne 0) { throw "Expected descendant regression child exit code 0, got $descendantExitCode." }
    if (-not (Test-Path -LiteralPath $descendantPidPath)) { throw 'Descendant regression did not record its child PID.' }
    if ($startedAt.Elapsed.TotalSeconds -ge 5) { throw "Wrapper waited for an inherited output handle after its child exited ($([math]::Round($startedAt.Elapsed.TotalSeconds, 2)) seconds)." }
    $grandchild = Get-RegressionDescendant $descendantPidPath $executable
    if (-not $grandchild) {
        throw 'The output-holding descendant was not still alive when the wrapper returned.'
    }
    $descendantContent = Get-Content -LiteralPath $descendantLog -Raw
    foreach ($expected in @('CHILD-EXITED-WITH-LIVE-DESCENDANT','INFO: Child exited; a detached descendant retained redirected output','EXIT_CODE: 0')) {
        if (-not $descendantContent.Contains($expected)) { throw "Descendant log missed '$expected'. Content: $descendantContent" }
    }
    Write-Host 'Child-process logging contract self-test PASS.' -ForegroundColor Green
} finally {
    $descendant = Get-RegressionDescendant $descendantPidPath $executable
    if ($descendant) {
        Stop-Process -InputObject $descendant -Force -ErrorAction SilentlyContinue
        try { Wait-Process -InputObject $descendant -Timeout 3 -ErrorAction SilentlyContinue } catch {}
    }
    Remove-Item -LiteralPath $descendantPath,$descendantLog,$descendantPidPath -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $childPath,$logPath -Force -ErrorAction SilentlyContinue
}
