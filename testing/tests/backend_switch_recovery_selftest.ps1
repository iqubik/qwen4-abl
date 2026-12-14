$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
. (Join-Path $projectRoot 'management\server\switch-qwen-backend.ps1') -BackendId upstream -ConfirmRunningRestart
$script:RealStartQwenSwitchTarget = (Get-Command Start-QwenSwitchTarget).ScriptBlock
$script:FixtureRoot = Join-Path $projectRoot ('tmp\tests\backend-switch-recovery-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $script:FixtureRoot | Out-Null
$script:ConfigPath = Join-Path $script:FixtureRoot 'qwen4.psd1'

foreach ($backend in @('lmstudio','upstream')) {
    $dir = Join-Path $script:FixtureRoot $backend
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    foreach ($file in @('llama-server.exe','model-00001-of-00002.gguf','model-00002-of-00002.gguf')) {
        [IO.File]::WriteAllText((Join-Path $dir $file),'fixture')
    }
}

function Open-QwenLifecycleLease { [pscustomobject]@{Handle=[IO.MemoryStream]::new();Token=""} }
function New-SwitchFakeProcess {
    param([int]$Id,[string]$Backend)
    $process = [pscustomobject]@{ Id=$Id; HasExited=$false; BackendId=$Backend; StartTime=[datetime]::new(2026,1,1) }
    $process | Add-Member -MemberType ScriptMethod -Name Dispose -Value {}
    return $process
}
function Reset-SwitchState {
    param([string]$Active='lmstudio',[bool]$Running=$true,[string[]]$Failures=@(),[bool]$PortBusy=$false)
    Set-Content -LiteralPath $script:ConfigPath -Value @('@{', ('    ActiveBackend = "' + $Active + '"'), '}') -Encoding UTF8
    $script:SwitchState = [pscustomobject]@{
        Active=$Active; Running=$Running; LiveBackend=$(if($Running){$Active}else{''})
        Process=$(if($Running){New-SwitchFakeProcess -Id 9101 -Backend $Active}else{$null})
        Failures=@($Failures); PortBusy=$PortBusy; StopCalls=0; StartCalls=@(); PreflightCalls=0
        RestoreCalls=0; ConfigSetCalls=0; TargetChild=$null; TargetChildPid=0; ChildPidPath=(Join-Path $script:FixtureRoot 'target-child.pid')
    }
    Remove-Item -LiteralPath $script:SwitchState.ChildPidPath -Force -ErrorAction SilentlyContinue
}
function Has-SwitchFailure { param([string]$Name) return $script:SwitchState.Failures -contains $Name }
function Get-QwenConfigPath { $script:ConfigPath }
function Get-QwenConfig {
    param([ValidateSet('lmstudio','upstream')][string]$BackendId='')
    $id=if($BackendId){$BackendId}else{$script:SwitchState.Active}
    if ($script:SwitchState.Active -eq 'invalid') { throw 'injected invalid config' }
    return [ordered]@{
        VisionProjector=$(if ('missing-vision' -in $script:SwitchState.Failures) { Join-Path $script:FixtureRoot 'missing.gguf' })
        BackendId=$id; BackendName=$(if($id -eq 'lmstudio'){'LM Studio'}else{'Upstream llama.cpp'})
        BackendDirectory=(Join-Path $script:FixtureRoot $id); CudaVendorDirectory=(Join-Path $script:FixtureRoot $id)
        ModelDirectory=(Join-Path $script:FixtureRoot $id); Shard1='model-00001-of-00002.gguf'; Shard2='model-00002-of-00002.gguf'
        Port=18082; ContextSize=131072; ModelAlias='qwen4-test'; Host='127.0.0.1'
        StartupTimeoutSeconds=$(if (Has-SwitchFailure 'bad-timeout') { 0 } else { 2 })
        FitMode=$(if (Has-SwitchFailure 'bad-fit') { 'invalid mode' } else { 'on' }); LoadMode='mmap'; LazyMode='on'; VerboseLogging=$false; MtpDraftNMax=1
        UseApiKey=$false
        BatchSize=1024; UBatchSize=512; Threads=6; CacheTypeK='q8_0'; CacheTypeV='q8_0'
    }
}
function Get-QwenPaths {
    param([System.Collections.IDictionary]$Config)
    $dir=$Config.BackendDirectory
    return [pscustomobject]@{
        BackendId=$Config.BackendId; Server=(Join-Path $dir 'llama-server.exe')
        Shard1=(Join-Path $dir $Config.Shard1); Shard2=(Join-Path $dir $Config.Shard2)
        ConfigFile=$script:ConfigPath; PidFile=(Join-Path $script:FixtureRoot 'server.pid')
    }
}
function Get-QwenLifecycleTarget {
    param($Paths,[int]$Port,[switch]$RecoverListener)
    if ($script:SwitchState.Running -and $script:SwitchState.LiveBackend -eq $Paths.BackendId) {
        return [pscustomobject]@{ Process=$script:SwitchState.Process; ProcessId=$script:SwitchState.Process.Id; Port=$Port }
    }
    return [pscustomobject]@{ Process=$null; ProcessId=0; Port=$Port }
}
function Get-QwenProcessById { param([int]$ProcessId) return [pscustomobject]@{ CommandLine='llama-server.exe --port 18082 --ctx-size 131072 --cache-type-k q8_0 --cache-type-v q8_0 --batch-size 1024 --ubatch-size 512 --threads 6 --fit-target 1024 --flash-attn on ' + $(if (-not (Has-SwitchFailure 'no-mtp')) { '--spec-type draft-mtp --spec-draft-n-max 1' }) } }
function Invoke-QwenSwitchPreflight {
    param([string]$TargetBackend,[bool]$EnableMtp,[int]$ThreadsBatch)
    $script:SwitchState.PreflightCalls++
    if (Has-SwitchFailure 'preflight') { throw 'injected preflight failure' }
    if (Has-SwitchFailure 'edit-during-preflight') { Add-Content -LiteralPath $script:ConfigPath -Value '# manual preflight edit' -Encoding UTF8 }
    if (Has-SwitchFailure 'exit-during-preflight') { $script:SwitchState.Running=$false }
}
function Test-QwenPortListening { param([int]$Port) return $script:SwitchState.PortBusy }
function Get-QwenListenerOwner { param([int]$Port) return $script:SwitchState.Process.Id }
function Set-QwenActiveBackendInFile {
    param([string]$Path,[string]$BackendId,[byte[]]$ExpectedBytes)
    $script:SwitchState.ConfigSetCalls++
    if ((Has-SwitchFailure 'config-before-write') -and $BackendId -eq 'upstream') { throw 'injected config write failure' }
    [IO.File]::WriteAllBytes($Path,(Get-QwenBackendSelectorBytes -Bytes $ExpectedBytes -BackendId $BackendId))
    $script:SwitchState.Active=$BackendId
    if ((Has-SwitchFailure 'config-after-write') -and $BackendId -eq 'upstream') { throw 'injected post-write failure' }
}
function Restore-QwenConfigSnapshot {
    param([string]$Path,[byte[]]$Bytes,[byte[]]$ExpectedBytes)
    $script:SwitchState.RestoreCalls++
    if (Has-SwitchFailure 'config-restore') { throw 'injected config restore failure' }
    [IO.File]::WriteAllBytes($Path,$Bytes)
    $script:SwitchState.Active='lmstudio'
}
function Stop-QwenLifecycleTarget {
    param($Target,$Paths,[int]$TimeoutSeconds=60)
    $script:SwitchState.StopCalls++
    if ($Target.Process -is [Diagnostics.Process]) {
        try { if (-not $Target.Process.HasExited) { $Target.Process.Kill(); $Target.Process.WaitForExit(5000) } } finally { $Target.Process.Dispose() }
        if (Test-Path -LiteralPath $Paths.PidFile) { Remove-Item -LiteralPath $Paths.PidFile -Force }
        $script:SwitchState.Running=$false; $script:SwitchState.LiveBackend=''
        if (Has-SwitchFailure 'foreign-port') {
            $script:SwitchState.PortBusy=$true
            throw 'port 18082 is occupied by a foreign process'
        }
        return
    }
    if ($Target.Process.BackendId -eq 'lmstudio' -and (Has-SwitchFailure 'old-stop')) { throw 'injected stop error before process exit' }
    $Target.Process.HasExited=$true
    $script:SwitchState.Running=$false
    if ($Target.Process.BackendId -eq 'upstream' -and (Has-SwitchFailure 'foreign-port')) {
        $script:SwitchState.PortBusy=$true
        throw 'port 18082 is occupied by a foreign process'
    }
    $script:SwitchState.LiveBackend=''
}
function Start-QwenSwitchTarget {
    param([System.Collections.IDictionary]$StartParameters,[int]$StartupTimeoutSeconds,[string]$StartScriptPath='',[string]$ParentLeaseToken='')
    $script:SwitchState.StartCalls += [pscustomobject]@{ Backend=$script:SwitchState.Active; Parameters=@{} + $StartParameters }
    if ($script:SwitchState.Active -eq 'upstream' -and (Has-SwitchFailure 'target-exit-unknown')) {
        $err = [InvalidOperationException]::new('injected unconfirmed launcher exit')
        $err.Data['QwenChildExitUnconfirmed'] = $true
        throw $err
    }
    if ($script:SwitchState.Active -eq 'upstream' -and (Has-SwitchFailure 'external-edit')) {
        Add-Content -LiteralPath $script:ConfigPath -Value '# external change' -Encoding UTF8
        throw 'injected startup failure with external configuration edit'
    }
    if ($script:SwitchState.Active -eq 'upstream' -and (Has-SwitchFailure 'target-start')) { throw 'injected target start failure' }
    if ($script:SwitchState.Active -eq 'lmstudio' -and (Has-SwitchFailure 'server-restore')) { throw 'injected previous server start failure' }
    if ($script:SwitchState.Active -eq 'upstream' -and (Has-SwitchFailure 'target-ready')) {
        $child = Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList '-NoLogo -NoProfile -Command "Start-Sleep -Seconds 30"' -PassThru -WindowStyle Hidden
        Set-Content -LiteralPath $script:SwitchState.ChildPidPath -Value $child.Id
        $script:SwitchState.TargetChild=$child
        $script:SwitchState.TargetChildPid=$child.Id
        $script:SwitchState.Process=$child; $script:SwitchState.Running=$true; $script:SwitchState.LiveBackend='upstream'
        throw 'injected wrapper did not report READY'
    }
    $script:SwitchState.Process=New-SwitchFakeProcess -Id (9100+$script:SwitchState.StartCalls.Count) -Backend $script:SwitchState.Active
    $script:SwitchState.Running=$true; $script:SwitchState.LiveBackend=$script:SwitchState.Active
    return 'Server is READY (injected test process)'
}
function Confirm-QwenSwitchServerReady {
    param($Config,$Paths,[int]$Port,[int]$Context)
    if (Has-SwitchFailure 'edit-before-ready') { Add-Content -LiteralPath $script:ConfigPath -Value '# manual edit while starting' -Encoding UTF8 }
    return ($script:SwitchState.Running -and $script:SwitchState.LiveBackend -eq $Config.BackendId -and
        -not ($Config.BackendId -eq 'lmstudio' -and (Has-SwitchFailure 'old-not-ready')))
}

function Assert-SwitchTest { param([bool]$Condition,[string]$Message) if(-not $Condition){throw $Message} }
function Invoke-SwitchExpectFailure {
    param([string]$FailureName,[string[]]$Failures,[bool]$Running=$true)
    Reset-SwitchState -Failures $Failures -Running $Running
    $message=''
    try { Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart; throw 'expected switch failure did not occur' }
    catch { $message=$_.Exception.Message }
    Assert-SwitchTest ($message -match $FailureName) "Expected failure '$FailureName', got: $message"
    return $message
}

try {
    Reset-SwitchState -Failures @('missing-vision')
    try { Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart; throw 'Missing projector accepted' }
    catch { if ($_.Exception.Message -notmatch 'vision projector not found') { throw } }
    Assert-SwitchTest ($script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.ConfigSetCalls -eq 0) 'Missing projector disrupted server'
    # Между подтверждением в меню и стартом дочернего процесса сервер мог измениться.
    Reset-SwitchState
    $hotTicket=Get-QwenManagedStartTicket -Paths (Get-QwenPaths (Get-QwenConfig)) -Port 18082
    foreach ($change in 'appeared','replaced','reused-pid','disappeared') {
        Reset-SwitchState -Running:($change -ne 'disappeared')
        $ticket=if ($change -eq 'appeared') { 'stopped' } else { $hotTicket }
        if ($change -eq 'replaced') { $script:SwitchState.Process.Id++ }
        if ($change -eq 'reused-pid') { $script:SwitchState.Process.StartTime=$script:SwitchState.Process.StartTime.AddSeconds(1) }
        $message=''
        try { Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart -MenuSwitchTicket $ticket }
        catch { $message=$_.Exception.Message }
        Assert-SwitchTest ($message -match 'changed after menu confirmation' -and
            $script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.ConfigSetCalls -eq 0 -and
            $script:SwitchState.StartCalls.Count -eq 0) "Stale switch ticket accepted: $change"
    }
    # Successful switch preserves supported live overrides, including MTP.
    Reset-SwitchState
    Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart -MenuSwitchTicket $hotTicket
    Assert-SwitchTest ($script:SwitchState.Active -eq 'upstream' -and $script:SwitchState.Running) 'Successful switch did not leave upstream ready.'
    $successful=$script:SwitchState.StartCalls[0].Parameters
    foreach($key in @('ContextSize','Port','BatchSize','UBatchSize','Threads','FitTarget','CacheTypeK','CacheTypeV','FlashAttention','EnableMtp','MtpDraftNMax')) {
        if (-not $successful.Contains($key)) { throw "Switch did not carry live launch setting '$key'." }
    }

    Reset-SwitchState -Failures @('no-mtp')
    Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart
    Assert-SwitchTest ($script:SwitchState.Running -and -not $script:SwitchState.StartCalls[0].Parameters.ContainsKey('EnableMtp')) 'A live MTP-off profile must switch without reading a missing key.'

    # Preflight refuses without stopping the current server or touching config.
    $null=Invoke-SwitchExpectFailure 'injected preflight failure' @('preflight')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and $script:SwitchState.Running -and $script:SwitchState.StopCalls -eq 0) 'Preflight failure changed the original server/config.'

    $null=Invoke-SwitchExpectFailure 'changed after menu confirmation' @('exit-during-preflight')
    Assert-SwitchTest ($script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.ConfigSetCalls -eq 0 -and $script:SwitchState.StartCalls.Count -eq 0) 'A rejected switch restarted a vanished process.'

    $null=Invoke-SwitchExpectFailure 'invalid server option: FitMode' @('bad-fit')
    Assert-SwitchTest ($script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.ConfigSetCalls -eq 0) 'Invalid launch token caused an unnecessary stop.'
    foreach ($value in @('Qwen 4','-alias','q"uen',("q"+[char]1+"wen"))) {
        $badConfig=Get-QwenConfig
        $badConfig.FitMode='on'; $badConfig.ModelAlias=$value
        $rejected=$false
        try { Assert-QwenLaunchTokens -Config $badConfig } catch { $rejected=$_.Exception.Message -like '*ModelAlias*' }
        Assert-SwitchTest $rejected 'Malformed model alias accepted.'
    }
    foreach ($block in @(@('<#','#>'),@('Nested = @{','}'))) {
        Reset-SwitchState
        Set-Content -LiteralPath $script:ConfigPath -Value @('@{',$block[0]," ActiveBackend = 'lmstudio'",$block[1],'}') -Encoding UTF8
        $message=''
        try { Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart } catch { $message=$_.Exception.Message }
        Assert-SwitchTest ($message -like '*top-level*' -and $script:SwitchState.StopCalls -eq 0 -and
            $script:SwitchState.ConfigSetCalls -eq 0) 'A commented or nested selector was treated as active.'
    }
    $null=Invoke-SwitchExpectFailure 'startup timeout' @('bad-timeout')
    Assert-SwitchTest ($script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.Running) 'Bad startup timeout stopped the previous server.'
    $null=Invoke-SwitchExpectFailure 'changed after backend switch preflight' @('edit-during-preflight')
    Assert-SwitchTest ($script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.ConfigSetCalls -eq 0) 'Concurrent preflight edit was ignored.'
    $null=Invoke-SwitchExpectFailure 'Configuration changed before backend switch completion' @('edit-before-ready')
    Assert-SwitchTest ($script:SwitchState.RestoreCalls -eq 0 -and $script:SwitchState.StartCalls.Count -eq 1 -and
        [IO.File]::ReadAllText($script:ConfigPath).Contains('# manual edit while starting')) 'Replaced external edit after startup.'
    $message=Invoke-SwitchExpectFailure 'external version was preserved' @('external-edit')
    Assert-SwitchTest ($script:SwitchState.RestoreCalls -eq 0 -and $script:SwitchState.StartCalls.Count -eq 1) 'External edit was overwritten or server restarted using unverified configuration.'
    Assert-SwitchTest ([IO.File]::ReadAllText($script:ConfigPath).Contains('# external change')) 'External configuration edit was not preserved.'

    Reset-SwitchState -Running:$false
    $single = @('@{', "    ActiveBackend = 'lmstudio' # user note", '}')
    Set-Content -LiteralPath $script:ConfigPath -Value $single -Encoding UTF8
    Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart
    Assert-SwitchTest ([IO.File]::ReadAllText($script:ConfigPath).Contains("'upstream' # user note")) 'A valid selector with inline comment was not preserved.'

    # Failed config write after old-server stop restores the original server.
    $null=Invoke-SwitchExpectFailure 'injected config write failure' @('config-before-write')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and $script:SwitchState.Running -and $script:SwitchState.StartCalls.Count -eq 1) 'Config-write failure left the original server down.'

    # A write that changed the selector and then failed uses the byte snapshot.
    $null=Invoke-SwitchExpectFailure 'injected post-write failure' @('config-after-write')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and $script:SwitchState.Running -and $script:SwitchState.RestoreCalls -ge 1) 'Post-write failure did not restore the previous config/server.'

    # Start failure and READY failure both clean the attempted backend and restore old.
    $null=Invoke-SwitchExpectFailure 'injected target start failure' @('target-start')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and $script:SwitchState.Running -and $script:SwitchState.StartCalls.Count -eq 2) 'Failed target start did not restart previous backend.'
    $null=Invoke-SwitchExpectFailure 'injected wrapper did not report READY' @('target-ready')
    Assert-SwitchTest (-not (Get-Process -Id $script:SwitchState.TargetChildPid -ErrorAction SilentlyContinue)) 'Target child survived rollback cleanup.'
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and $script:SwitchState.Running) 'READY failure did not restore previous backend.'

    $null=Invoke-SwitchExpectFailure 'No automatic rollback was attempted' @('target-exit-unknown')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'upstream' -and $script:SwitchState.StartCalls.Count -eq 1 -and $script:SwitchState.StopCalls -eq 1 -and $script:SwitchState.RestoreCalls -eq 0) 'Unconfirmed launcher exit allowed concurrent cleanup, configuration restore or restart.'

    # Config restore failure never starts the old backend under a wrong selector.
    $null=Invoke-SwitchExpectFailure 'injected config restore failure' @('config-after-write','config-restore')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'upstream' -and $script:SwitchState.StartCalls.Count -eq 0) 'Started a backend after config restore failed.'

    # Server restore failure is reported honestly with the old selector retained.
    $message=Invoke-SwitchExpectFailure 'injected previous server start failure' @('target-start','server-restore')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and -not $script:SwitchState.Running -and $message -match 'not confirmed READY') 'Server restore failure was misreported.'

    # A server that was stopped stays stopped; selecting the active backend does not restart.
    Reset-SwitchState -Running:$false
    Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart -MenuSwitchTicket stopped
    Assert-SwitchTest ($script:SwitchState.Active -eq 'upstream' -and -not $script:SwitchState.Running -and $script:SwitchState.StartCalls.Count -eq 0) 'Stopped server was started by backend selection.'
    Reset-SwitchState
    Invoke-QwenBackendSwitch -TargetBackendId lmstudio -ConfirmRunningRestart
    Assert-SwitchTest ($script:SwitchState.StopCalls -eq 0 -and $script:SwitchState.StartCalls.Count -eq 0) 'Selecting current backend caused a restart.'

    # A stop error with the old server still alive verifies it instead of launching a duplicate.
    Reset-SwitchState -Failures @('old-stop') -PortBusy:$true
    $message=''
    try { Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart; throw 'expected old stop failure did not occur' }
    catch { $message=$_.Exception.Message }
    Assert-SwitchTest ($script:SwitchState.Running -and $script:SwitchState.PortBusy -and $script:SwitchState.StartCalls.Count -eq 0 -and $message -match 'previous server remained running and READY') `
        'Rollback did not recognize the READY old server that still owned the port.'

    Reset-SwitchState -Failures @('old-stop','old-not-ready') -PortBusy:$true
    $message=''
    try { Invoke-QwenBackendSwitch -TargetBackendId upstream -ConfirmRunningRestart; throw 'expected old readiness failure did not occur' }
    catch { $message=$_.Exception.Message }
    Assert-SwitchTest ($script:SwitchState.Running -and $script:SwitchState.PortBusy -and $script:SwitchState.StartCalls.Count -eq 0 -and $message -match 'alive but failed readiness/ownership verification') `
        'Rollback misstated a live non-ready previous server or launched a duplicate.'

    # A foreign listener blocks recovery; only the owned target child is stopped.
    $message=Invoke-SwitchExpectFailure 'port 18082 is occupied' @('target-ready','foreign-port')
    Assert-SwitchTest ($script:SwitchState.Active -eq 'lmstudio' -and -not $script:SwitchState.Running -and $message -match 'port 18082 is occupied') "Foreign port was mishandled during rollback: Active=$($script:SwitchState.Active), Running=$($script:SwitchState.Running), message=$message"

    # Exercise the real wrapper wait: caller returns while its lightweight child lives.
    $wrapperRoot=Join-Path $script:FixtureRoot 'wrapper'
    $wrapperLogs=Join-Path $wrapperRoot 'logs'
    New-Item -ItemType Directory -Force -Path $wrapperRoot,$wrapperLogs | Out-Null
    $fixture=Join-Path $wrapperRoot 'wrapper.ps1'; $childPath=Join-Path $wrapperRoot 'child.pid'
    @(
        'param([int]$ContextSize,[int]$Port,[switch]$EnableMtp)',
        '$shell=(Get-Process -Id $PID).Path',
        '$child=Start-Process -FilePath $shell -ArgumentList ''-NoLogo -NoProfile -Command "Start-Sleep -Seconds 30"'' -PassThru -WindowStyle Hidden',
        "Set-Content -LiteralPath '$childPath' -Value `$child.Id",
        "Write-Output ('Server is READY (wrapper behavior test; ctx={0}; port={1}; mtp={2})' -f `$ContextSize,`$Port,[bool]`$EnableMtp)"
    ) | Set-Content -LiteralPath $fixture -Encoding UTF8
    $timer=[Diagnostics.Stopwatch]::StartNew()
    $wrapperOutput=& $script:RealStartQwenSwitchTarget -StartParameters @{ContextSize=131072;Port=18082;EnableMtp=$true} -StartupTimeoutSeconds 10 -StartScriptPath $fixture -LogDirectoryOverride $wrapperLogs
    $timer.Stop()
    $childPid=[int](Get-Content -LiteralPath $childPath -Raw)
    $childProcess=Get-Process -Id $childPid -ErrorAction Stop
    Assert-SwitchTest ($timer.Elapsed.TotalSeconds -lt 5 -and $wrapperOutput -match 'Server is READY.*ctx=131072; port=18082; mtp=True' -and -not $childProcess.HasExited) 'Wrapper did not forward individual launch arguments or waited for its child.'
    $childProcess.Kill(); $null=$childProcess.WaitForExit(5000); $childProcess.Dispose()
    if (Get-Process -Id $childPid -ErrorAction SilentlyContinue) { throw 'Wrapper behavior test did not clean up its child process.' }

    $expectedBudget=Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds 5 -DiagnosticTimeoutSeconds 2 `
        -ReadinessApiTimeoutSeconds 1 -ReadinessPollDelaySeconds 1 -InferenceTimeoutSeconds 3 `
        -StopTimeoutSeconds 4 -PortReleaseTimeoutSeconds 2 -SafetyMarginSeconds 1
    Assert-SwitchTest ($expectedBudget -eq 23) 'Wrapper timeout formula omitted a bounded startup stage.'
    Assert-SwitchTest ((Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds 600) -eq 912) `
        'The default wrapper budget does not cover preflight, readiness, smoke, cleanup, and margin.'

    Assert-SwitchTest ((Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds 600 -RestartWithFailureCleanup) -eq 1002) 'Matrix must budget both stop operations.'

    $hangFixture=Join-Path $wrapperRoot 'hang.ps1'
    'Start-Sleep -Seconds 30' | Set-Content -LiteralPath $hangFixture -Encoding UTF8
    $control=Start-Process -FilePath (Get-Process -Id $PID).Path -ArgumentList '-NoLogo -NoProfile -Command "Start-Sleep -Seconds 30"' -PassThru -WindowStyle Hidden
    try {
        $timer=[Diagnostics.Stopwatch]::StartNew(); $timeoutMessage=''
        try { $null=& $script:RealStartQwenSwitchTarget -StartParameters @{} -StartupTimeoutSeconds 1 `
            -StartScriptPath $hangFixture -WrapperTimeoutOverrideSeconds 1 -LogDirectoryOverride $wrapperLogs }
        catch { $timeoutMessage=$_.Exception.Message }
        $timer.Stop()
        $controlAlive=$null -ne (Get-Process -Id $control.Id -ErrorAction SilentlyContinue)
        Assert-SwitchTest ($timeoutMessage -match 'exceeded 1 seconds' -and $timer.Elapsed.TotalSeconds -lt 10 -and $controlAlive) `
            'A hung startup wrapper was not stopped clearly, or an unrelated process was affected.'
    } finally {
        try { if(-not $control.HasExited){$control.Kill();$null=$control.WaitForExit(5000)} } catch {}
        $control.Dispose()
    }

    Write-Host 'Backend switch recovery self-test PASS (rollback, timeout budget, wrapper lifecycle).' -ForegroundColor Green
} finally {
    if ($script:SwitchState.TargetChildPid -gt 0) {
        try { $leftover=Get-Process -Id $script:SwitchState.TargetChildPid -ErrorAction SilentlyContinue; if($leftover){$leftover.Kill();$leftover.WaitForExit()} } catch {}
        try { if($script:SwitchState.TargetChild){$script:SwitchState.TargetChild.Dispose()} } catch {}
    }
    Remove-Item -LiteralPath $script:FixtureRoot -Recurse -Force -ErrorAction SilentlyContinue
}
