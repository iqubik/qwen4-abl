$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\core\child_process.ps1')

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$tempRoot = Join-Path $root 'tmp\tests\child-process-logging'
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null
$stamp = [guid]::NewGuid().ToString('N')
$childPath = Join-Path $tempRoot ($stamp + '.ps1')
$logPath = Join-Path $tempRoot ($stamp + '.log')
try {
    @(
        "Write-Output 'CHILD-STDOUT-REGRESSION'",
        "[Console]::Error.WriteLine('CHILD-STDERR-REGRESSION')",
        'exit 7'
    ) | Set-Content -LiteralPath $childPath -Encoding UTF8

    $currentProcess = Get-Process -Id $PID -ErrorAction Stop
    $executable = $currentProcess.Path
    $exitCode = Invoke-LoggedNativeCommand -Executable $executable `
        -Arguments @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$childPath) `
        -LogPath $logPath -CommandLabel 'child-process logging self-test'
    $content = Get-Content -LiteralPath $logPath -Raw
    if ($exitCode -ne 7) { throw "Expected child exit code 7, got $exitCode." }
    foreach ($expected in @('CHILD-STDOUT-REGRESSION','CHILD-STDERR-REGRESSION','EXIT_CODE: 7')) {
        if (-not $content.Contains($expected)) { throw "Child output log missed '$expected'. Content: $content" }
    }

    $descendantPath = Join-Path $tempRoot ($stamp + '-descendant.ps1')
    $descendantLog = Join-Path $tempRoot ($stamp + '-descendant.log')
    $descendantPidPath = Join-Path $tempRoot ($stamp + '-descendant.pid')
    @(
        '$current = Get-Process -Id $PID -ErrorAction Stop',
        '$grandchild = Start-Process -FilePath $current.Path -ArgumentList @(''-NoLogo'',''-NoProfile'',''-Command'',''Start-Sleep -Seconds 2'') -PassThru -WindowStyle Hidden',
        "Set-Content -LiteralPath '$descendantPidPath' -Value `$grandchild.Id",
        "Write-Output 'CHILD-EXITED-WITH-LIVE-DESCENDANT'",
        'exit 0'
    ) | Set-Content -LiteralPath $descendantPath -Encoding UTF8
    $startedAt = [Diagnostics.Stopwatch]::StartNew()
    $descendantExitCode = Invoke-LoggedNativeCommand -Executable $executable `
        -Arguments @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$descendantPath) `
        -LogPath $descendantLog -CommandLabel 'child-process inherited-handle regression'
    $startedAt.Stop()
    if ($descendantExitCode -ne 0) { throw "Expected descendant regression child exit code 0, got $descendantExitCode." }
    if ($startedAt.Elapsed.TotalSeconds -ge 1.5) { throw "Wrapper waited for a descendant after the child exited ($([math]::Round($startedAt.Elapsed.TotalSeconds, 2)) seconds)." }
    if (-not (Test-Path -LiteralPath $descendantPidPath)) { throw 'Descendant regression did not record its child PID.' }
    $grandchildPid = [int](Get-Content -LiteralPath $descendantPidPath -Raw)
    try { Wait-Process -Id $grandchildPid -Timeout 4 -ErrorAction SilentlyContinue } catch {}
    foreach ($path in @($descendantPath,$descendantLog,$descendantPidPath)) {
        Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    }
    Write-Host 'Child-process logging contract self-test PASS.' -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $childPath,$logPath -Force -ErrorAction SilentlyContinue
}
