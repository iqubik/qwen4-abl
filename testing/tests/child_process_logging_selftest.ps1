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
        '$startInfo = New-Object System.Diagnostics.ProcessStartInfo',
        '$startInfo.FileName = $current.Path',
        '$startInfo.Arguments = ''-NoLogo -NoProfile -Command "Start-Sleep -Seconds 12"''',
        '$startInfo.UseShellExecute = $false',
        '$startInfo.CreateNoWindow = $true',
        '$grandchild = [System.Diagnostics.Process]::Start($startInfo)',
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
    if (-not (Test-Path -LiteralPath $descendantPidPath)) { throw 'Descendant regression did not record its child PID.' }
    $grandchildProcessId = [int](Get-Content -LiteralPath $descendantPidPath -Raw)
    if ($startedAt.Elapsed.TotalSeconds -ge 5) { throw "Wrapper waited for an inherited output handle after its child exited ($([math]::Round($startedAt.Elapsed.TotalSeconds, 2)) seconds)." }
    $grandchild = Get-CimInstance Win32_Process -Filter "ProcessId=$grandchildProcessId" -ErrorAction SilentlyContinue
    if (-not $grandchild -or $grandchild.CommandLine -notmatch 'Start-Sleep -Seconds 12') {
        throw 'The output-holding descendant was not still alive when the wrapper returned.'
    }
    $descendantContent = Get-Content -LiteralPath $descendantLog -Raw
    foreach ($expected in @('CHILD-EXITED-WITH-LIVE-DESCENDANT','INFO: Child exited; a detached descendant retained redirected output','EXIT_CODE: 0')) {
        if (-not $descendantContent.Contains($expected)) { throw "Descendant log missed '$expected'. Content: $descendantContent" }
    }
    Write-Host 'Child-process logging contract self-test PASS.' -ForegroundColor Green
} finally {
    if (Test-Path -LiteralPath $descendantPidPath) {
        $descendantProcessId = [int](Get-Content -LiteralPath $descendantPidPath -Raw)
        $descendant = Get-CimInstance Win32_Process -Filter "ProcessId=$descendantProcessId" -ErrorAction SilentlyContinue
        if ($descendant -and $descendant.Name -in @('pwsh.exe','powershell.exe') -and $descendant.CommandLine -match 'Start-Sleep -Seconds 12') {
            Stop-Process -Id $descendantProcessId -Force -ErrorAction SilentlyContinue
            try { Wait-Process -Id $descendantProcessId -Timeout 3 -ErrorAction SilentlyContinue } catch {}
        }
    }
    Remove-Item -LiteralPath $descendantPath,$descendantLog,$descendantPidPath -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $childPath,$logPath -Force -ErrorAction SilentlyContinue
}
