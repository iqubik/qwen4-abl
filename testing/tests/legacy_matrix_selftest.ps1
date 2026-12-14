$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $root 'core\server_profile.ps1')
. (Join-Path $root 'core\backend_preflight.ps1')
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $root 'testing\acceptance\matrix\run-qwen4-matrix.ps1'), [ref]$tokens, [ref]$errors)
if ($errors) { throw ($errors -join '; ') }
foreach ($name in @('Measure-MatrixReply','Confirm-MatrixLaunchProfile','Get-QwenSlotBusy','Test-MatrixNeedles','Test-MatrixFallbackAllowed','Open-MatrixReservation','Get-MatrixQualityGateStatus','Test-MatrixMemorySample','Test-MatrixMemoryEvidence','Invoke-QwenToolSmoke','Assert-MatrixCanIgnorePriorQ4Request','Save-MatrixJson','Get-MatrixMemoryStatus','ConvertFrom-MatrixPhysicalMemory')) {
    $def = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }, $true)
    if (-not $def) { throw "Missing $name" }
    . ([scriptblock]::Create($def.Extent.Text))
}
function Assert-Throws([scriptblock]$Action,[string]$Expected) {
    try { & $Action | Out-Null } catch {
        if ($_.Exception.Message -like "*$Expected*") { return }
        throw
    }
    throw "Expected rejection: $Expected"
}

# Подставляем исходные строки; тесту не нужны реальный GPU, CIM или сервер.
& {
    Set-StrictMode -Version Latest
    $line = 'Mock, 1024, 600, 350, 32.5'
    $gpu = ConvertFrom-QwenGpuTelemetry @($line)
    if ($gpu.FreeMiB -ne 350 -or $gpu.Utilization -ne 32.5) { throw 'Valid GPU sample rejected' }
    if ($null -ne (ConvertFrom-QwenGpuTelemetry @($line,'Other, 1024, 1000, 24, 90'))) { throw 'Ambiguous GPU accepted' }
    foreach ($bad in 'Mock, 0, 0, 0, 0','Mock, 128, 30, 351, 0','Mock, 1024, -1, 351, 0',
        'Mock, 1024, 300, N/A, 0','Mock, 1024, 300, , 0','Mock, 1024, 300, NaN, 0') {
        if ($null -ne (ConvertFrom-QwenGpuTelemetry @($bad))) { throw "Bad GPU reading accepted: $bad" }
    }
    $unknown = ConvertFrom-QwenGpuTelemetry @('Mock, 1024, N/A, 500, N/A')
    if ($null -ne $unknown.UsedMiB -or $null -ne $unknown.Utilization -or $unknown.FreeMiB -ne 500) { throw 'Unknown sensor became zero' }
    foreach ($invalid in $null,-1,33MB) {
        if ($null -ne (ConvertFrom-MatrixPhysicalMemory ([pscustomobject]@{TotalVisibleMemorySize=32MB; FreePhysicalMemory=$invalid}))) { throw 'Bad RAM reading accepted' }
    }
    $cim = [pscustomobject]@{TotalVisibleMemorySize=32MB; FreePhysicalMemory=3MB-1}
    $r = [pscustomobject]@{FreeRAM_GB=(ConvertFrom-MatrixPhysicalMemory $cim).FreeGiB; GPU_Free_MiB=350}
    if ((Get-MatrixMemoryStatus $r) -ne 'SKIPPED_UNSAFE_MEMORY') { throw 'RAM rounded up before admission' }
    $cim.FreePhysicalMemory = 3MB
    $r.FreeRAM_GB = (ConvertFrom-MatrixPhysicalMemory $cim).FreeGiB
    if (-not (Test-MatrixMemorySample $r)) { throw 'Exact RAM and VRAM floor rejected' }
    $stats = [pscustomobject]@{RequiredSamplesComplete=$true; MinFreeRAM_GB=3; MinGPUFree_MiB=350}
    if (-not (Test-MatrixMemoryEvidence $stats)) { throw 'Safe smoke blocked' }
    $stats.MinGPUFree_MiB=349
    if (Test-MatrixMemoryEvidence $stats) { throw 'Smoke allowed after low VRAM' }
    $stats.MinGPUFree_MiB=350; $stats.RequiredSamplesComplete=$false
    if (Test-MatrixMemoryEvidence $stats) { throw 'Smoke allowed after telemetry gap' }
    $r.GPU_Free_MiB = $null
    if ((Get-MatrixMemoryStatus $r) -ne 'UNVERIFIED') { throw 'Missing sensor reported as measured low memory' }
}

if ((Get-MatrixQualityGateStatus ([pscustomobject]@{Status='PASS';QualityStatus='PASS';MemorySafe=$false})) -ne 'UNVERIFIED_QUALITY_MEMORY') { throw 'Unsafe quality case passed' }
if ((Get-MatrixQualityGateStatus ([pscustomobject]@{Status='PASS';QualityStatus='PASS';MemorySafe=$true})) -ne 'PASS') { throw 'Safe quality case failed' }

$reply = [pscustomobject]@{
    model='local'; choices=@([pscustomobject]@{finish_reason='length';message=[pscustomobject]@{content='ok'}})
    usage=[pscustomobject]@{prompt_tokens=109421;completion_tokens=192}
    timings=[pscustomobject]@{prompt_ms=800000;predicted_ms=12000;prompt_per_second=136.776;predicted_per_second=16;cache_n=0;predicted_n=192}
}
$strict = & { Set-StrictMode -Version Latest; Measure-MatrixReply $reply 'local' 192 $true }
if ($strict.Decode -ne 16) { throw 'request timing was not used' }
Assert-Throws { Measure-MatrixReply ([pscustomobject]@{model='local'}) 'local' 192 $true } 'single completed'
Assert-Throws { Measure-MatrixReply $reply 'other' 192 $true } 'single completed'
Assert-Throws { Measure-MatrixReply $reply 'local' 256 $true } 'budget'
$reply.usage.prompt_tokens=135000
Assert-Throws { Measure-MatrixReply $reply 'local' 192 $true } 'budget'
$reply.usage.prompt_tokens=109421
$reply.timings.predicted_per_second=[double]::NaN
Assert-Throws { Measure-MatrixReply $reply 'local' 192 $true } 'request-scoped timing'
$reply.timings.predicted_per_second=16
$reply.timings.cache_n=1
Assert-Throws { Measure-MatrixReply $reply 'local' 192 $true } 'uncached request'

$case = [pscustomobject]@{Id='test';ContextSize=131072;K='q4_0';V='q4_0';Batch=512;UBatch=128;Threads=6;ThreadsBatch=0;FitTarget=1024;FlashAttention='on';MTP=$false}
$cmd = 'server.exe --ctx-size 131072 --cache-type-k q4_0 --cache-type-v q4_0 --batch-size 512 --ubatch-size 128 --threads 6 --fit-target 1024 --flash-attn on'
Confirm-MatrixLaunchProfile (Get-QwenLaunchProfile $cmd) $case
Assert-Throws { Confirm-MatrixLaunchProfile (Get-QwenLaunchProfile ($cmd.Replace('--threads 6','--threads 60'))) $case } 'Threads'
Assert-Throws { Confirm-MatrixLaunchProfile (Get-QwenLaunchProfile ($cmd + ' --spec-type draft-mtp')) $case } 'Unexpected speculative'

function Invoke-QwenApi { ,$script:slotFixture }
$script:slotFixture = @([pscustomobject]@{is_processing=$false},$null)
if ($null -ne (Get-QwenSlotBusy)) { throw 'Partial state was accepted' }
$script:slotFixture = @([pscustomobject]@{is_processing='false'})
if ($null -ne (Get-QwenSlotBusy)) { throw 'Untrusted coercion' }
$script:slotFixture = @([pscustomobject]@{is_processing=$false})
if ((Get-QwenSlotBusy) -ne $false) { throw 'Explicit idle was not accepted' }
$script:slotFixture = @([pscustomobject]@{is_processing=$false},[pscustomobject]@{is_processing=$true})
if ((Get-QwenSlotBusy) -ne $true) { throw 'Busy slot was ignored' }
$expected = @([pscustomobject]@{Module=80;Value='ABC'})
$reply.choices[0].finish_reason='stop'
$reply.choices[0].message.content='Module 80: AUDIT_KEY=ABC'
if ((Test-MatrixNeedles $reply 110000 $expected) -ne 'PASS') { throw 'Exact retrieval rejected' }
$reply.choices[0].message.content='Module 80: AUDIT_KEY=ABCDEF'
if ((Test-MatrixNeedles $reply 110000 $expected) -eq 'PASS') { throw 'Retrieval accepted prefix only' }

$final = $ast.Find({ param($n)
    $n -is [System.Management.Automation.Language.IfStatementAst] -and
    $n.Extent.Text.StartsWith('if (-not $script:FatalStop)') -and
    $n.Extent.Text.Contains('$script:FinalChoice =')
},$true)
if (-not $final) { throw 'Missing real final launch branch' }
$runDir = Join-Path $root ('tmp\tests\matrix-' + [guid]::NewGuid().ToString('N'))
function Write-MatrixLog {}
function Add-CaseTelemetry { [pscustomobject]@{FreeRAM_GB=4;GPU_Free_MiB=700} }
function Start-QwenMatrixProfile($Case) {
    $script:starts++
    if ($script:starts -eq 1) {
        if ($script:terminal) { $script:FatalStop=$true; $script:FatalReason='unknown launcher' }
        throw 'stubbed launch failure'
    }
}
try {
    New-Item -ItemType Directory -Force -Path $runDir | Out-Null
    $singleton = Join-Path $runDir 'singleton.json'
    Save-MatrixJson -Path $singleton -Value @([pscustomobject]@{ ID = 'only' })
    if (-not (Get-Content -LiteralPath $singleton -Raw).TrimStart().StartsWith('[')) {
        throw 'A one-row matrix result must remain a JSON array.'
    }

    $script:priorTicket = 'stopped'
    function Get-QwenManagedStartTicket {
        if ($script:priorTicket -eq 'unknown') { throw 'unverified listener' }
        $script:priorTicket
    }
    Assert-MatrixCanIgnorePriorQ4Request -Paths @{} -Port 18082
    foreach ($script:priorTicket in @('12:34:18082','unknown')) {
        Assert-Throws { Assert-MatrixCanIgnorePriorQ4Request -Paths @{} -Port 18082 } 'not proven stopped'
    }

    & {
        $config = @{Port=18082}; $apiUri='http://127.0.0.1:18082/v1'; $apiKey=''; $alias='local'
        $script:smokeOwner = 777
        $script:smokeRequests = 0
        function Assert-QwenListenerOwner {
            param($Port,$ExpectedId)
            if ($Port -ne 18082 -or $ExpectedId -ne $script:smokeOwner) { throw 'listener changed' }
        }
        function Invoke-QwenApi { $script:smokeRequests++; $script:smokeResponse }
        $goodSmoke = '{"model":"local","choices":[{"finish_reason":"tool_calls","message":{"role":"assistant","tool_calls":[{"type":"function","function":{"name":"qwen4_ping","arguments":"{\"value\":\"ping\"}"}}]}}]}'
        $script:smokeResponse = $goodSmoke | ConvertFrom-Json
        if ((Invoke-QwenToolSmoke -CaseDir $runDir -ExpectedId 777) -ne 'PASS') { throw 'valid MTP tool smoke failed' }
        foreach ($raw in @(
            $goodSmoke.Replace('"model":"local"','"model":"wrong"'),
            $goodSmoke.Replace('"finish_reason":"tool_calls"','"finish_reason":"length"'),
            $goodSmoke.Replace('"role":"assistant"','"role":"user"'),
            $goodSmoke.Replace('"type":"function"','"type":"unexpected"'),
            $goodSmoke.Replace('"arguments":"{\"value\":\"ping\"}"','"arguments":{"value":"ping"}')
        )) {
            $script:smokeResponse = $raw | ConvertFrom-Json
            if ((Invoke-QwenToolSmoke -CaseDir $runDir -ExpectedId 777) -ne 'FAIL_PROTOCOL') { throw 'a malformed tool smoke passed' }
        }
        $script:smokeResponse = $goodSmoke | ConvertFrom-Json
        $script:smokeResponse.choices[0].message.tool_calls += $script:smokeResponse.choices[0].message.tool_calls[0]
        if ((Invoke-QwenToolSmoke -CaseDir $runDir -ExpectedId 777) -ne 'FAIL_PROTOCOL') { throw 'multiple tool calls passed' }
        $before = $script:smokeRequests
        $script:smokeOwner = 888
        if ((Invoke-QwenToolSmoke -CaseDir $runDir -ExpectedId 777) -ne 'ERROR' -or
                $script:smokeRequests -ne $before -or -not $script:FatalStop) { throw 'changed owner was not refused' }
    }

    $reserve = Open-MatrixReservation (Join-Path $runDir 'state')
    try {
        Assert-Throws { Open-MatrixReservation (Join-Path $runDir 'state') } 'Cannot reserve'
    } finally { $reserve.Dispose() }
    $reserve = Open-MatrixReservation (Join-Path $runDir 'state')
    $reserve.Dispose()
    Set-Content -LiteralPath (Join-Path $runDir 'state\matrix-launch.pending') -Value 'abandoned fixture'
    Assert-Throws { Open-MatrixReservation (Join-Path $runDir 'state') } 'previous launcher outcome is unconfirmed'
    foreach ($terminal in @($true,$false)) {
        $script:terminal=$terminal; $script:starts=0; $script:FatalStop=$false
        $finalCase = $case.PSObject.Copy(); $finalReason='test'
        . ([scriptblock]::Create($final.Extent.Text))
        if ($terminal -and ($script:starts -ne 1 -or $script:FinalChoice.StartStatus -notlike 'FAILED:*')) {
            throw 'Timeout initiated a second launch'
        }
        if (-not $terminal -and ($script:starts -ne 2 -or $script:FinalChoice.StartStatus -ne 'FALLBACK_Q8_STARTED')) {
            throw 'Ordinary confirmed launch failure did not enter guarded fallback'
        }
    }
} finally {
    $safe = [IO.Path]::GetFullPath((Join-Path $root 'tmp\tests')) + '\'
    if ($runDir.StartsWith($safe,[StringComparison]::OrdinalIgnoreCase) -and (Test-Path -LiteralPath $runDir)) {
        Remove-Item -LiteralPath $runDir -Recurse -Force
    }
}
'Legacy matrix self-test PASS.'

