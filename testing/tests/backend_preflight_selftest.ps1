$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $root 'core\backend_preflight.ps1')
$testRoot = Join-Path (Join-Path $root 'tmp\tests\native child Ω') ([guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $testRoot | Out-Null
$childPath = Join-Path $testRoot 'fixture child.ps1'
$source = @'
param([string]$Mode, [string]$Value)
switch ($Mode) {
    'stdout' { [Console]::Out.WriteLine('version: 1.1.0-dev (build 1, commit 59b7165)') }
    'stderr' { [Console]::Error.WriteLine('version: 1.1.0-dev (build 1, commit 59b7165)') }
    'both' {
        [Console]::Out.WriteLine('version: 1.1.0-dev (build 1,')
        [Console]::Error.WriteLine('commit 59b7165)')
    }
    'warning-stderr' {
        [Console]::Out.WriteLine('version: 1.1.0-dev (build 1, commit 59b7165)')
        [Console]::Error.WriteLine('harmless native warning')
    }
    'nonzero' {
        [Console]::Out.WriteLine('version: 1.1.0-dev (build 1, commit 59b7165)')
        exit 1
    }
    'wrong-commit' { [Console]::Out.WriteLine('version: 1.1.0-dev (build 1, commit deadbee)') }
    'help-missing' { [Console]::Out.WriteLine('--ctx-size --batch-size') }
    'echo' { [Console]::Out.WriteLine($Value) }
    'sleep' { Start-Sleep -Seconds 30 }
}
'@
Set-Content -LiteralPath $childPath -Value $source -Encoding UTF8
$shellPath = (Get-Process -Id $PID -ErrorAction Stop).Path
if (-not $shellPath) { throw 'Could not resolve current PowerShell executable for native-process tests.' }
function Invoke-Fixture([string]$Mode, [string]$Value = '', [int]$TimeoutSeconds = 30) {
    Invoke-QwenNativeProcess -Executable $shellPath -Arguments @('-NoLogo','-NoProfile',
        '-ExecutionPolicy','Bypass','-File',$childPath,$Mode,$Value) -TimeoutSeconds $TimeoutSeconds
}
function Assert-Pf($Condition, [string]$Id, [string]$Message) {
    if (-not $Condition) { throw "$Id failed: $Message" }
    Write-Host "$Id PASS" -ForegroundColor Green
}
$help = @('--ctx-size','--cache-type-k','--cache-type-v','--jinja','--no-webui',
    '--parallel','--batch-size','--ubatch-size','--threads','--load-mode','--lazy-mode',
    '--fit','--fit-target','--verbose','--spec-type','--spec-draft-n-max',
    '--mmproj','--no-mmproj-offload','LLAMA_API_KEY') -join "`n"
try {
    $modes = @('stdout','stderr','both','warning-stderr')
    for ($i = 0; $i -lt $modes.Count; $i++) {
        $mode = $modes[$i]
        $result = Invoke-Fixture $mode
        $id = 'PF-{0:D2}' -f ($i + 1)
        $text = $result.StdOut + "`n" + $result.StdErr
        $valid = $false
        if ($result.ExitCode -eq 0) {
            try {
                $contract = Assert-QwenBackendPreflightContract -VersionText $text `
                    -HelpText $help -MinimumBuild 12971 -EnableMtp
                $valid = $contract.Commit -eq '59b7165'
            } catch { $valid = $false }
        }
        Assert-Pf $valid $id 'exit 0 and supported version accepted from either stream'
    }

    $result = Invoke-Fixture 'nonzero'
    Assert-Pf ($result.ExitCode -eq 1 -and $result.StdOut.Contains('commit 59b7165')) 'PF-05' 'nonzero exit overrides valid version output'

    $result = Invoke-Fixture 'wrong-commit'
    $commitRejected = $false
    try { $null = Assert-QwenBackendPreflightContract -VersionText $result.StdOut `
        -HelpText $help -MinimumBuild 12971 } catch { $commitRejected = $_.Exception.Message -match 'expects' }
    Assert-Pf $commitRejected 'PF-06' 'unsupported commit is rejected'

    $upstream = Assert-QwenBackendPreflightContract `
        -VersionText 'version: 1.1.1-dev (build 13145, commit efa8709c5)' `
        -HelpText $help -MinimumBuild 13145 -ExpectedCommit 'efa8709c5421c9c9303aeab8e3a30efa5534c118' -EnableVision -EnableMtp
    Assert-Pf ($upstream.Build -eq 13145 -and $upstream.Commit -eq 'efa8709c5') 'PF-07' 'upstream build and abbreviated official commit are accepted'
    $tooOldRejected = $false
    try { $null = Assert-QwenBackendPreflightContract -VersionText 'version: b13145 (efa8709c5)' -HelpText $help -MinimumBuild 13146 -ExpectedCommit 'efa8709c5421c9c9303aeab8e3a30efa5534c118' }
    catch { $tooOldRejected = $_.Exception.Message -match 'older than required' }
    Assert-Pf $tooOldRejected 'PF-08' 'minimum build is enforced for upstream'

    $validVersion = Invoke-Fixture 'stdout'
    $helpResult = Invoke-Fixture 'help-missing'
    $helpRejected = $false
    try { $null = Assert-QwenBackendPreflightContract -VersionText $validVersion.StdOut `
        -HelpText $helpResult.StdOut -MinimumBuild 12971 } catch { $helpRejected = $_.Exception.Message -match 'missing required options' }
    Assert-Pf $helpRejected 'PF-09' 'missing required option is rejected'

    $missingExeError = $null
    try { $null = Invoke-QwenNativeProcess -Executable (Join-Path $testRoot 'does not exist.exe') -Arguments @('--version') }
    catch { $missingExeError = $_.Exception.Message }
    Assert-Pf ($missingExeError -match 'Could not start backend process') 'PF-10' 'unavailable executable gives a clear error'

    $marker = Join-Path $testRoot 'argument path Ω with spaces.txt'
    $result = Invoke-Fixture 'echo' $marker
    Assert-Pf ($result.ExitCode -eq 0 -and $result.StdOut.Trim() -ceq $marker) 'PF-11' 'Unicode and spaces survive native argument quoting'

    $control = Start-Process -FilePath $shellPath -ArgumentList '-NoLogo -NoProfile -Command "Start-Sleep -Seconds 30"' -PassThru -WindowStyle Hidden
    try {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $timeoutError = ''
        try { $null = Invoke-Fixture 'sleep' '' 1 } catch { $timeoutError = $_.Exception.Message }
        $timer.Stop()
        $controlAlive = $null -ne (Get-Process -Id $control.Id -ErrorAction SilentlyContinue)
        Assert-Pf ($timeoutError -match 'exceeded 1 seconds' -and $timer.Elapsed.TotalSeconds -lt 8 -and $controlAlive) `
            'PF-12' 'a hung diagnostic child is stopped promptly without touching a control process'

        $afterTimeout = Invoke-Fixture 'stdout' '' 5
        Assert-Pf ($afterTimeout.ExitCode -eq 0 -and $afterTimeout.StdOut -match 'commit 59b7165') `
            'PF-13' 'a normal diagnostic call succeeds after timeout cleanup'
    } finally {
        try { if (-not $control.HasExited) { $control.Kill(); $null = $control.WaitForExit(5000) } } catch {}
        $control.Dispose()
    }
    Write-Host 'Backend preflight contract self-test PASS (13 scenarios).' -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $testRoot -Recurse -Force
}
