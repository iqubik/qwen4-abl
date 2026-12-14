[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$BackendId,
    [switch]$ConfirmRunningRestart,
    [string]$MenuSwitchTicket = ''
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\core\common.ps1')
. (Join-Path $PSScriptRoot '..\..\core\lifecycle.ps1')
. (Join-Path $PSScriptRoot '..\..\core\server_profile.ps1')
. (Join-Path $PSScriptRoot '..\..\core\backend_preflight.ps1')

function Assert-QwenSwitchLaunchSettings {
    param([System.Collections.IDictionary]$Config, [System.Collections.IDictionary]$Overrides)
    Assert-QwenLaunchTokens -Config $Config
    if ($Config['UseApiKey'] -isnot [bool] -or ($Config['UseApiKey'] -and
            ([string]::IsNullOrWhiteSpace($Config['ApiKeyFile']) -or
             [string]::IsNullOrWhiteSpace($Config['ApiKeyEnvironmentVariable'])))) {
        throw 'Missing or invalid API key configuration.'
    }
    $timeout = $Config['StartupTimeoutSeconds']
    if ($Config['VerboseLogging'] -isnot [bool] -or $timeout -isnot [int] -or $timeout -lt 1 -or $timeout -gt 3600) {
        throw 'Invalid verbosity or startup timeout in server configuration.'
    }
    # Проверяем те же пределы и условные значения, которые применяет лаунчер.
    $ranges = [ordered]@{
        ContextSize = @(4096,1048576); Port = @(1,65535); BatchSize = @(1,2048)
        UBatchSize = @(1,2048); Threads = @(1,128); ThreadsBatch = @(0,128)
        FitTarget = @(0,8192); MtpDraftNMax = @(1,16)
    }
    $effective = @{}
    foreach ($name in $ranges.Keys) {
        if ($name -eq 'MtpDraftNMax' -and -not $Overrides['EnableMtp']) { continue }
        $value = if ($Overrides.Contains($name)) { $Overrides[$name] }
                 elseif ($name -in @('ThreadsBatch','FitTarget')) { 0 }
                 else { $Config[$name] }
        if ($value -isnot [int] -or $value -lt $ranges[$name][0] -or $value -gt $ranges[$name][1]) {
            throw "Invalid effective launch parameter: $name."
        }
        $effective[$name] = $value
    }
    Assert-QwenLocalLaunchEndpoint -Address $Config.Host -Port $effective.Port
    if ($effective.UBatchSize -gt $effective.BatchSize) { throw 'UBatchSize cannot exceed BatchSize.' }
    foreach ($name in 'CacheTypeK','CacheTypeV') {
        $value = if ($Overrides.Contains($name)) { $Overrides[$name] } else { $Config[$name] }
        if ($value -notin @('q4_0','q5_0','q8_0')) { throw "Invalid effective launch parameter: $name." }
    }
}

function Invoke-QwenSwitchPreflight {
    param([string]$TargetBackend, [bool]$EnableMtp, [int]$ThreadsBatch=0)
    $config = Get-QwenConfig -BackendId $TargetBackend
    $null = Get-QwenLoraArguments -Config $config
    $args = @{ BackendId = $TargetBackend; Quiet = $true }
    if ($EnableMtp) { $args.EnableMtp = $true }
    $checked = & (Join-Path $PSScriptRoot '..\..\testing\smoke\test-backend.ps1') @args
    if ($ThreadsBatch -gt 0 -and -not (Test-QwenBackendOption -HelpText $checked.HelpText -Option '--threads-batch')) {
        throw "Backend '$TargetBackend' cannot preserve --threads-batch."
    }
}

function Get-QwenSwitchStartParameters {
    param([pscustomobject]$Profile)
    if (-not $Profile.CommandLineAvailable) { throw 'Cannot preserve launch profile: process command line is unavailable.' }

    $map = [ordered]@{}
    $numeric = [ordered]@{
        ContextSize = 'Context'; Port = 'Port'; BatchSize = 'Batch'; UBatchSize = 'UBatch'
        Threads = 'Threads'; ThreadsBatch = 'ThreadsBatch'; FitTarget = 'FitTarget'
    }
    foreach ($parameter in $numeric.Keys) {
        $value = [string]$Profile.PSObject.Properties[$numeric[$parameter]].Value
        if ($value -eq 'unknown') { throw "Cannot safely switch: live $($numeric[$parameter]) setting is not parseable." }
        if ($value -match '^\d+$') { $map[$parameter] = [int]$value }
    }
    foreach ($parameter in @('CacheTypeK','CacheTypeV')) {
        $field = if ($parameter -eq 'CacheTypeK') { 'CacheK' } else { 'CacheV' }
        $value = [string]$Profile.PSObject.Properties[$field].Value
        if ($value -eq 'unknown') { throw "Cannot safely switch: live $field setting is not parseable." }
        if ($value -ne 'not set') { $map[$parameter] = $value }
    }
    $flash = [string]$Profile.Flash
    if ($flash -eq 'unknown') { throw 'Cannot safely switch: live Flash Attention setting is not parseable.' }
    if ($flash -in @('on','off')) { $map.FlashAttention = $flash }

    $specType = [string]$Profile.SpecType
    if ($specType -eq 'unknown') { throw 'Cannot safely switch: live speculative decoding setting is not parseable.' }
    if ($specType -eq 'draft-mtp') {
        $draftMax = [string]$Profile.MtpDraftMax
        if ($draftMax -eq 'unknown') { throw 'Cannot safely switch: live MTP draft limit is not parseable.' }
        $map.EnableMtp = $true
        if ($draftMax -match '^\d+$') { $map.MtpDraftNMax = [int]$draftMax }
    } elseif ($specType -ne 'not set') {
        throw "Cannot safely switch: speculative mode '$specType' is not supported by the project launcher."
    }
    return $map
}

function Start-QwenSwitchTarget {
    param(
        [System.Collections.IDictionary]$StartParameters,
        [int]$StartupTimeoutSeconds,
        [string]$StartScriptPath = '',
        [ValidateRange(0,3600)][int]$WrapperTimeoutOverrideSeconds = 0,
        [string]$LogDirectoryOverride = '',
        [string]$ParentLeaseToken = ''
    )
    $startScript = if ($StartScriptPath) { $StartScriptPath } else { Join-Path $PSScriptRoot 'start-qwen4-abliterated.ps1' }
    $args = @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$startScript,'-StopOnStartupFailure')
    foreach ($name in $StartParameters.Keys) {
        $value = $StartParameters[$name]
        if ($value -is [bool]) { if ($value) { $args += ('-' + $name) } }
        else {
            $args += ('-' + $name)
            $args += [string]$value
        }
    }
    $shell = (Get-Process -Id $PID -ErrorAction Stop).Path
    $argLine = (@($args | ForEach-Object { ConvertTo-QwenProcessArgument ([string]$_) }) -join ' ')
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $logRoot = if ($LogDirectoryOverride) { $LogDirectoryOverride } else { Join-Path $script:Qwen4ProjectRoot 'data\logs' }
    New-Item -ItemType Directory -Force -Path $logRoot | Out-Null
    $outLog = Join-Path $logRoot "backend-switch-$stamp.out.log"
    $errLog = Join-Path $logRoot "backend-switch-$stamp.err.log"
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($outLog, '', $utf8)
    [IO.File]::WriteAllText($errLog, '', $utf8)
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $shell
    $startInfo.Arguments = $argLine
    $startInfo.WorkingDirectory = $script:Qwen4ProjectRoot
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    if ($ParentLeaseToken) { $startInfo.EnvironmentVariables["QWEN_LIFECYCLE_PARENT_LEASE"] = $ParentLeaseToken }
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = $utf8
    $startInfo.StandardErrorEncoding = $utf8
    $child = New-Object System.Diagnostics.Process
    $child.StartInfo = $startInfo
    $processStarted = $false
    try {
        $wrapperTimeoutSeconds = if ($WrapperTimeoutOverrideSeconds -gt 0) {
            $WrapperTimeoutOverrideSeconds
        } else {
            Get-QwenSwitchWrapperTimeoutSeconds -StartupTimeoutSeconds $StartupTimeoutSeconds
        }
        $timeoutMs = $wrapperTimeoutSeconds * 1000
        if (-not $child.Start()) { throw "Could not start backend launcher process '$shell'." }
        $processStarted = $true
        $stdoutTask = $child.StandardOutput.ReadToEndAsync()
        $stderrTask = $child.StandardError.ReadToEndAsync()
        if (-not $child.WaitForExit($timeoutMs)) {
            $terminated = $false
            try { $child.Kill(); $terminated = $child.WaitForExit(2000) } catch {}
            try { $null = [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($stdoutTask,$stderrTask), 2000) } catch {}
            $stdout = ''
            $stderr = ''
            if ($stdoutTask.IsCompleted) { try { $stdout = [string]$stdoutTask.GetAwaiter().GetResult() } catch {} }
            if ($stderrTask.IsCompleted) { try { $stderr = [string]$stderrTask.GetAwaiter().GetResult() } catch {} }
            [IO.File]::WriteAllText($outLog, $stdout, $utf8)
            [IO.File]::WriteAllText($errLog, $stderr, $utf8)
            $termination = if ($terminated) { 'the owned launcher process was stopped' } else { 'termination could not be confirmed' }
            throw "Startup wrapper exceeded $wrapperTimeoutSeconds seconds; PID $($child.Id); $termination."
        }
        if (-not [System.Threading.Tasks.Task]::WaitAll([System.Threading.Tasks.Task[]]@($stdoutTask,$stderrTask), 2000)) {
            throw "Startup wrapper PID $($child.Id) exited, but stdout/stderr did not close within 2 seconds."
        }
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        [IO.File]::WriteAllText($outLog, $stdout, $utf8)
        [IO.File]::WriteAllText($errLog, $stderr, $utf8)
        $exitCode = [int]$child.ExitCode
        if ($exitCode -ne 0 -or $stdout -notmatch 'Server is READY') {
            throw "Startup wrapper exited $exitCode. stdout: $($stdout.Trim()) stderr: $($stderr.Trim())"
        }
        return $stdout.Trim()
    } catch {
        if ($processStarted) {
            $exited = $false
            try {
                $exited = $child.HasExited
                if (-not $exited) {
                    $child.Kill()
                    $exited = $child.WaitForExit(2000)
                }
            } catch {
                try { $exited = $child.HasExited } catch {}
            }
            if (-not $exited) {
                $failure = [InvalidOperationException]::new('Launcher exit could not be verified.', $_.Exception)
                $failure.Data['QwenChildExitUnconfirmed'] = $true
                throw $failure
            }
        }
        throw
    } finally { $child.Dispose() }
}

function Confirm-QwenSwitchServerReady {
    param([hashtable]$Config, [pscustomobject]$Paths, [int]$Port, [int]$Context)
    $target = Get-QwenLifecycleTarget -Paths $Paths -Port $Port -RecoverListener
    if (-not $target.Process -or $target.Process.HasExited) {
        if ($target.Process) { $target.Process.Dispose() }
        return $false
    }
    try {
        Assert-QwenListenerOwner -Port $Port -ExpectedId $target.ProcessId
        $key = Get-QwenApiKey -Config $Config -Paths $Paths
        $health = Invoke-QwenApi -Uri "http://$($Config.Host):$Port/health" -ApiKey $key -TimeoutSec 5
        if ($health.status -isnot [string] -or $health.status -cne 'ok') { return $false }
        Assert-QwenListenerOwner -Port $Port -ExpectedId $target.ProcessId
        $models = Invoke-QwenApi -Uri "http://$($Config.Host):$Port/v1/models" -ApiKey $key -TimeoutSec 5
        Assert-QwenListenerOwner -Port $Port -ExpectedId $target.ProcessId
        $slotResponse = Invoke-QwenApi -Uri "http://$($Config.Host):$Port/slots" -ApiKey $key -TimeoutSec 5
        $slots = @($slotResponse)
        return ($health.status -eq 'ok' -and (Get-QwenListenerOwner -Port $Port) -eq $target.ProcessId -and
            @($models.data | Where-Object { $null -ne $_ -and $_.id -is [string] -and $_.id -ceq $Config.ModelAlias }).Count -eq 1 -and
            $slots.Count -gt 0 -and @($slots | Where-Object { $null -eq $_ -or ($_.n_ctx -isnot [int] -and $_.n_ctx -isnot [long]) -or $_.n_ctx -ne $Context }).Count -eq 0)
    } catch { return $false }
    finally { $target.Process.Dispose() }
}

function Invoke-QwenBackendSwitch {
    param(
        [Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$TargetBackendId,
        [switch]$ConfirmRunningRestart,
        [string]$MenuSwitchTicket = ''
    )

    $backendSwitchLease = Open-QwenLifecycleLease
    try {
    $configPath = Get-QwenConfigPath
    $configSnapshot = [IO.File]::ReadAllBytes($configPath)
    $previous = Get-QwenConfig
    if ($TargetBackendId -eq $previous.BackendId) {
        Write-Host "$($previous.BackendName) уже выбран. Перезапуск не требуется."
        return
    }
    $previousPaths = Get-QwenPaths -Config $previous
    $targetConfig = Get-QwenConfig -BackendId $TargetBackendId
    $targetPaths = Get-QwenPaths -Config $targetConfig
    $expectedSelection = Get-QwenBackendSelectorBytes -Bytes $configSnapshot -BackendId $TargetBackendId

    $null = Get-QwenVisionPath -Config $targetConfig
    foreach ($required in @($targetPaths.Server,$targetPaths.Shard1,$targetPaths.Shard2)) {
        if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Backend file is missing: $required" }
    }

    $startParameters = @{}
    $mtpEnabled = $false
    $oldContext = [int]$previous.ContextSize
    $oldPort = [int]$previous.Port
    $oldTarget = Get-QwenLifecycleTarget -Paths $previousPaths -Port $oldPort
    try {
        $oldTicket = Get-QwenStartTargetIdentity -Target $oldTarget -RequestedPort $oldTarget.Port
        # Между подтверждением меню и захватом блокировки процесс мог смениться.
        if ($MenuSwitchTicket -and $MenuSwitchTicket -cne $oldTicket) {
            throw 'The server state changed after menu confirmation. Reopen the switch action.'
        }
        $wasRunning = $oldTicket -cne 'stopped'
        if ($wasRunning) {
            $oldInfo = Get-QwenProcessById -ProcessId $oldTarget.ProcessId
            if (-not $oldInfo) { throw 'Cannot verify the running server command line; switch was not started.' }
            $oldProfile = Get-QwenLaunchProfile -CommandLine ([string]$oldInfo.CommandLine)
            $startParameters = Get-QwenSwitchStartParameters -Profile $oldProfile
            $mtpEnabled = [bool]$startParameters['EnableMtp']
            if ($startParameters.Contains('ContextSize')) { $oldContext = [int]$startParameters.ContextSize }
            $oldPort = $oldTarget.Port
            $startParameters['Port'] = $oldPort
        }
    } finally { if ($oldTarget.Process) { $oldTarget.Process.Dispose() } }
    if ($wasRunning) {
        Write-QwenConsoleLine "Текущий сервер будет перезапущен; активный KV-кэш сбросится. История OpenCode сохранится. MTP: $(if($mtpEnabled){'ON'}else{'OFF'})."
        if (-not $ConfirmRunningRestart) {
            while ($true) {
                try { $answer = Read-Host 'Продолжить переключение? (y/N)' }
                catch { Write-Host 'Переключение отменено.'; return }
                if ([string]::IsNullOrWhiteSpace($answer) -or $answer.Trim() -match '^(?i:n|no|н|нет)$') {
                    Write-Host 'Переключение отменено.'
                    return
                }
                if ($answer.Trim() -match '^(?i:y|yes|д|да)$') { break }
                Write-Host 'Введите Y или N.' -ForegroundColor Yellow
            }
        }
    }

    Assert-QwenSwitchLaunchSettings -Config $targetConfig -Overrides $startParameters
    if ($wasRunning) {
        Assert-QwenSwitchLaunchSettings -Config $previous -Overrides $startParameters
        $null = Get-QwenVisionPath -Config $previous
        Invoke-QwenSwitchPreflight -TargetBackend $previous.BackendId -EnableMtp $mtpEnabled -ThreadsBatch ([int]$startParameters['ThreadsBatch'])
    }
    Invoke-QwenSwitchPreflight -TargetBackend $TargetBackendId -EnableMtp $mtpEnabled -ThreadsBatch ([int]$startParameters['ThreadsBatch'])
    $modelJournal = Join-Path (Split-Path -Parent $targetPaths.Shard1) '.hf-qwen4-download\publication.json'
    if (Test-Path -LiteralPath $modelJournal) {
        throw 'Model publication is incomplete. Recover it in the Hugging Face model manager before switching backends.'
    }


    # Отказ до начала изменения не является откатом: иначе сервер,
    # вышедший сам во время preflight, был бы запущен без нового подтверждения.
    $oldTarget = Get-QwenLifecycleTarget -Paths $previousPaths -Port $oldPort
    try {
        Assert-QwenMenuStartTicket -Target $oldTarget -RequestedPort $oldPort -Ticket $oldTicket -Restart $wasRunning
        if (-not (Test-QwenSameConfigBytes ([IO.File]::ReadAllBytes($previousPaths.ConfigFile)) $configSnapshot)) {
            throw 'Config changed after backend switch preflight. No process was stopped.'
        }
    } catch { if ($oldTarget.Process) { $oldTarget.Process.Dispose() }; throw }
    $targetLaunchAttempted = $false
    try {
        if ($wasRunning) {
            Stop-QwenLifecycleTarget -Target $oldTarget -Paths $previousPaths
            if (Test-QwenPortListening -Port $oldPort) { throw "Old server port $oldPort was not released." }
        }

        Set-QwenActiveBackendInFile -Path $previousPaths.ConfigFile -BackendId $TargetBackendId -ExpectedBytes $configSnapshot
        $selected = Get-QwenConfig
        if ($selected.BackendId -ne $TargetBackendId) { throw 'Config verification failed: target backend was not selected.' }

        if ($wasRunning) {
            $targetLaunchAttempted = $true
            $started = Start-QwenSwitchTarget -StartParameters $startParameters -StartupTimeoutSeconds ([int]$selected.StartupTimeoutSeconds) -ParentLeaseToken $backendSwitchLease.Token
            if (-not (Confirm-QwenSwitchServerReady -Config $selected -Paths $targetPaths -Port $oldPort -Context $oldContext)) {
                throw 'Target backend did not pass the post-start readiness and ownership check.'
            }
        }
        # Загрузка модели может идти долго. Проверка при записи не доказывает,
        # что пользователь не изменил конфигурацию до завершения запуска.
        if (-not (Test-QwenSameConfigBytes ([IO.File]::ReadAllBytes($previousPaths.ConfigFile)) $expectedSelection)) {
            throw 'Configuration changed before backend switch completion.'
        }
        if ($wasRunning) { Write-Host $started }
        Write-QwenConsoleLine "Выбран backend: $($targetConfig.BackendName); $(if($wasRunning){'сервер READY'}else{'сервер оставлен остановленным'})."
    } catch {
        if ($_.Exception.Data['QwenChildExitUnconfirmed']) {
            throw 'Backend switch interrupted: launcher exit is unconfirmed. No automatic rollback was attempted; inspect the server and logs before retrying.'
        }
        $failure = $_.Exception.Message
        $rollback = [System.Collections.Generic.List[string]]::new()
        $targetCleanupOk = $true

        if ($targetLaunchAttempted) {
            try {
                $targetCurrent = Get-QwenLifecycleTarget -Paths $targetPaths -Port $oldPort -RecoverListener
                if ($targetCurrent.Process -and -not $targetCurrent.Process.HasExited) {
                    Stop-QwenLifecycleTarget -Target $targetCurrent -Paths $targetPaths
                } elseif ($targetCurrent.Process) { $targetCurrent.Process.Dispose() }
            } catch {
                $targetCleanupOk = $false
                $rollback.Add("new backend cleanup failed: $($_.Exception.Message)")
            }
        }

        $configRestored = $false
        try {
            $actualBytes = [IO.File]::ReadAllBytes($previousPaths.ConfigFile)
            if (-not (Test-QwenSameConfigBytes $actualBytes $configSnapshot)) {
                if (-not (Test-QwenSameConfigBytes $actualBytes $expectedSelection)) {
                    throw 'Configuration was edited outside this switch; the external version was preserved.'
                }
                Restore-QwenConfigSnapshot -Path $previousPaths.ConfigFile -Bytes $configSnapshot -ExpectedBytes $expectedSelection
            }
            if (-not (Test-QwenSameConfigBytes ([IO.File]::ReadAllBytes($previousPaths.ConfigFile)) $configSnapshot)) {
                throw 'Rollback configuration no longer matches the original bytes.'
            }
            $verified = Get-QwenConfig
            if ($verified.BackendId -ne $previous.BackendId) { throw 'active selector does not match the previous backend' }
            $configRestored = $true
        } catch { $rollback.Add("previous config restore failed: $($_.Exception.Message)") }

        $previousServerReady = $false
        $previousServerDetail = 'the server was stopped before this operation'
        if ($wasRunning -and $configRestored -and $targetCleanupOk) {
            try {
                $previousCurrent = Get-QwenLifecycleTarget -Paths $previousPaths -Port $oldPort -RecoverListener
                if ($previousCurrent.Process -and -not $previousCurrent.Process.HasExited) {
                    $previousServerReady = Confirm-QwenSwitchServerReady -Config $previous -Paths $previousPaths -Port $oldPort -Context $oldContext
                    $previousCurrent.Process.Dispose()
                    if (-not $previousServerReady) { throw 'the existing previous server is alive but failed readiness/ownership verification' }
                    $previousServerDetail = 'previous server remained running and READY'
                } else {
                    if ($previousCurrent.Process) { $previousCurrent.Process.Dispose() }
                    if (Test-QwenPortListening -Port $oldPort) {
                        throw "port $oldPort is occupied by a process that is not the previous managed server; no process was terminated"
                    }
                    $started = Start-QwenSwitchTarget -StartParameters $startParameters -StartupTimeoutSeconds ([int]$previous.StartupTimeoutSeconds) -ParentLeaseToken $backendSwitchLease.Token
                    $previousServerReady = Confirm-QwenSwitchServerReady -Config $previous -Paths $previousPaths -Port $oldPort -Context $oldContext
                    if (-not $previousServerReady) { throw 'previous backend start returned without passing readiness/ownership verification' }
                    $previousServerDetail = 'previous server was restarted and is READY'
                }
            } catch {
                $previousServerReady = $false
                $rollback.Add("previous server restore failed: $($_.Exception.Message)")
            }
        }

        $activeNow = 'unknown'
        try { $activeNow = [string](Get-QwenConfig).BackendId } catch {}
        if (-not $wasRunning) {
            if ($configRestored) { $rollback.Add('previous backend restored; server remains stopped as it was before the operation') }
            else { $rollback.Add("server was initially stopped; current selector is $activeNow") }
        } elseif ($previousServerReady) {
            $rollback.Add("previous backend verified; $previousServerDetail")
        } else {
            $rollback.Add("previous backend is not confirmed READY; current selector is $activeNow")
        }
        throw "Backend switch failed: $failure. Rollback result: $($rollback -join '; ')"
    }
    } finally { $backendSwitchLease.Handle.Dispose() }
}

if ($MyInvocation.InvocationName -ne '.') {
    Invoke-QwenBackendSwitch -TargetBackendId $BackendId -ConfirmRunningRestart:$ConfirmRunningRestart -MenuSwitchTicket $MenuSwitchTicket
}
