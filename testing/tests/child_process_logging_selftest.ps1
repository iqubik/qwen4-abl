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
    Write-Host 'Child-process logging contract self-test PASS.' -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $childPath,$logPath -Force -ErrorAction SilentlyContinue
}
