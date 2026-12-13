$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
. (Join-Path $projectRoot 'core\common.ps1')
. (Join-Path $projectRoot 'core\lifecycle.ps1')

$script:FixtureRoot = Join-Path $projectRoot ('tmp\tests\backend-lifecycle-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $script:FixtureRoot | Out-Null
$script:FakeProcessId = 9101
$script:FakeProcess = $null
$script:FakeProcessInfo = $null
$script:CimFailure = $false
$script:PortBusy = $false
$script:FakeKilled = $false
$script:FakeHandleAcquired = $false
$script:ScenarioCount = 0

function Get-Process {
    [CmdletBinding()]
    param([int]$Id, [string]$Name)
    if ($Id -eq $script:FakeProcessId) { return $script:FakeProcess }
    return $null
}
function Get-CimInstance {
    [CmdletBinding()]
    param([string]$ClassName, [string]$Filter)
    if (-not $script:FakeHandleAcquired) { throw 'Ownership queried before obtaining the process handle.' }
    if ($script:CimFailure) { throw 'injected process query failure' }
    return $script:FakeProcessInfo
}
function Test-QwenPortListening { param([int]$Port) return $script:PortBusy }
function Get-QwenListenerOwner { param([int]$Port) if ($script:PortBusy) { return $script:FakeProcessId }; return 0 }

function New-LifecycleProcess {
    $process = [pscustomobject]@{ Id=$script:FakeProcessId; HasExited=$false }
    $process | Add-Member -MemberType ScriptProperty -Name Handle -Value {
        $script:FakeHandleAcquired = $true
        return [IntPtr]::Zero
    }
    $process | Add-Member -MemberType ScriptMethod -Name Kill -Value {
        if (-not $script:FakeHandleAcquired) { throw 'Kill called without acquiring the test process handle.' }
        $this.HasExited = $true
        $script:FakeKilled = $true
    }
    $process | Add-Member -MemberType ScriptMethod -Name WaitForExit -Value { param($TimeoutMs) return [bool]$this.HasExited }
    $process | Add-Member -MemberType ScriptMethod -Name Dispose -Value {}
    return $process
}
function Reset-LifecycleScenario {
    param([string]$Executable, [string]$ModelPath, [int]$Port=18082, [bool]$CimUnavailable=$false)
    $script:FakeProcess = New-LifecycleProcess
    $script:FakeProcessInfo = [pscustomobject]@{
        ExecutablePath=$Executable
        CommandLine="`"$Executable`" --model `"$ModelPath`" --port $Port"
    }
    $script:CimFailure = $CimUnavailable
    $script:PortBusy = $false
    $script:FakeKilled = $false
    $script:FakeHandleAcquired = $false
    Set-Content -LiteralPath $script:PidFile -Value $script:FakeProcessId -Encoding ascii
}
function Assert-Lifecycle {
    param([bool]$Condition,[string]$Id,[string]$Message)
    if (-not $Condition) { throw "$Id failed: $Message" }
    $script:ScenarioCount++
    Write-Host "$Id PASS" -ForegroundColor Green
}
function Get-LifecycleTargetOrError {
    param($SelectedPaths,$OtherPaths,[int]$Port=18082)
    $errorText = ''
    $target = $null
    try { $target=Get-QwenLifecycleTarget -Paths $SelectedPaths -Port $Port -AdditionalPaths @($OtherPaths) } catch { $errorText=$_.Exception.Message }
    return [pscustomobject]@{ Target=$target; Error=$errorText }
}
function ConvertTo-LifecyclePowerShellLiteral([string]$Value) { return "'" + $Value.Replace("'", "''") + "'" }

$model = Join-Path $script:FixtureRoot 'models with spaces\qwen shard-00001-of-00002.gguf'
$lmDir = Join-Path $script:FixtureRoot 'lmstudio'
$upDir = Join-Path $script:FixtureRoot 'upstream'
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $model),$lmDir,$upDir,(Join-Path $script:FixtureRoot 'state') | Out-Null
$script:PidFile = Join-Path $script:FixtureRoot 'state\server.pid'
$lm = [pscustomobject]@{ Server=(Join-Path $lmDir 'llama-server.exe'); Shard1=$model; PidFile=$script:PidFile }
$up = [pscustomobject]@{ Server=(Join-Path $upDir 'llama-server.exe'); Shard1=$model; PidFile=$script:PidFile }

try {
    Reset-LifecycleScenario $lm.Server $model
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle ($result.Target.ProcessId -eq $script:FakeProcessId -and -not $result.Error) 'LC-01' 'selected LM Studio process is recognized'

    Reset-LifecycleScenario $up.Server $model
    $result=Get-LifecycleTargetOrError $up $lm
    Assert-Lifecycle ($result.Target.ProcessId -eq $script:FakeProcessId -and -not $result.Error) 'LC-02' 'selected upstream process is recognized'

    Reset-LifecycleScenario $up.Server $model
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle ($result.Target.ProcessId -eq $script:FakeProcessId -and -not $result.Error) 'LC-03' 'upstream process is recognized when LM Studio is selected'

    Reset-LifecycleScenario $lm.Server $model
    $result=Get-LifecycleTargetOrError $up $lm
    Assert-Lifecycle ($result.Target.ProcessId -eq $script:FakeProcessId -and -not $result.Error) 'LC-04' 'LM Studio process is recognized when upstream is selected'

    Reset-LifecycleScenario (Join-Path $script:FixtureRoot 'foreign\llama-server.exe') $model
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-05' 'foreign executable is rejected without termination'

    Reset-LifecycleScenario $up.Server (Join-Path $script:FixtureRoot 'models\other.gguf')
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-06' 'different model is rejected without termination'

    Reset-LifecycleScenario $up.Server ($model + '.backup')
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-12' 'a model path with the expected path only as a prefix is rejected'

    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine = "`"$($up.Server)`" --mmproj `"$model`" --port 18082"
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-13' 'the model path supplied to another option is not accepted'

    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine = "`"$($up.Server)`" --model `"$model`" --model `"$model`" --port 18082"
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-14' 'duplicate model arguments are treated as ambiguous'

    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine = "`"$($up.Server)`" --model --port 18082"
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-15' 'a missing model argument is rejected'

    Reset-LifecycleScenario $up.Server $model
    $relativeModel = $model.Substring($projectRoot.TrimEnd('\').Length + 1)
    $script:FakeProcessInfo.CommandLine = "`"$($up.Server)`" --model `"$relativeModel`" --port 18082"
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-19' 'a relative model path is rejected even when it resolves from the working directory'

    foreach ($protectedPort in @(18081,18083)) {
        Reset-LifecycleScenario $up.Server $model $protectedPort
        $result=Get-LifecycleTargetOrError $lm $up
        Assert-Lifecycle (-not $result.Target -and $result.Error -match 'protected' -and -not $script:FakeKilled) "LC-$protectedPort" 'protected port is refused'
    }

    # Pure argument parsing examples: no native command is launched.
    $parsed = @(Split-QwenWindowsCommandLine -CommandLine 'example.exe "a b c" "ab\"c" "\\" d')
    Assert-Lifecycle ($parsed.Count -eq 5 -and $parsed[1] -ceq 'a b c' -and $parsed[2] -ceq 'ab"c' -and $parsed[3] -ceq '\' -and $parsed[4] -ceq 'd') 'LC-20' 'Windows quote escapes and paired backslashes preserve argument boundaries'

    $parsed = @(Split-QwenWindowsCommandLine -CommandLine ('example.exe' + "`t" + 'a\\\"b d"e f"g ""'))
    Assert-Lifecycle ($parsed.Count -eq 4 -and $parsed[1] -ceq 'a\"b' -and $parsed[2] -ceq 'de fg' -and $parsed[3] -ceq '') 'LC-21' 'Windows odd backslashes, tabs, quoted segments and empty arguments are parsed'

    Reset-LifecycleScenario $up.Server $model
    # Full normal launcher grammar, including optional vision, MTP and key file.
    $script:FakeProcessInfo.CommandLine += ' --alias qwen4-abliterated-ud-iq4-xs --host 127.0.0.1 --no-webui --jinja --fit on --fit-target 1024 --load-mode mmap --lazy-mode on --ctx-size 131072 --cache-type-k q8_0 --cache-type-v q8_0 --flash-attn on --batch-size 1024 --ubatch-size 512 --threads 6 --parallel 1 --threads-batch 6 --api-key-file "C:\fixture directory\key.txt" --mmproj "C:\fixture directory\mmproj.gguf" --no-mmproj-offload --verbose --spec-type draft-mtp --spec-draft-n-max 1'
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle ($result.Target -and $result.Target.Port -eq 18082 -and -not $result.Error -and $script:FakeHandleAcquired) 'LC-22' 'normal full launcher command line remains manageable after handle acquisition'

    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine = ('"{0}" -m "{1}" --port "18082"' -f $up.Server,$model)
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle ($result.Target -and $result.Target.Port -eq 18082 -and -not $result.Error) 'LC-23' 'short model option and quoted port use their exact argument values'

    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine += ' --alias "fixture \"quoted text --model sample --port 12345"'
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle ($result.Target -and $result.Target.Port -eq 18082 -and -not $result.Error) 'LC-24' 'option-like text in a quoted value is not a second model or port'

    foreach ($protectedPort in @(18081,18083)) {
        Reset-LifecycleScenario $up.Server $model $protectedPort
        $script:FakeProcessInfo.CommandLine = ('"{0}" --alias "fixture text --port 12345" --model "{1}" --port {2}' -f $up.Server,$model,$protectedPort)
        $result=Get-LifecycleTargetOrError $lm $up
        Assert-Lifecycle (-not $result.Target -and $result.Error -match 'protected' -and -not $script:FakeKilled -and (Test-Path -LiteralPath $script:PidFile)) "LC-25-$protectedPort" 'only the real protected port is used; quoted value is not an option'
    }

    $rejectedArguments = @(
        @{ Id='LC-26'; Arguments=' --port 18082'; Why='duplicate port is ambiguous' },
        @{ Id='LC-27'; Arguments=' --alias "unterminated'; Why='unterminated quote is refused' },
        @{ Id='LC-28'; Arguments=' --alias "a""b"'; Why='runtime-dependent adjacent quotes are refused' },
        @{ Id='LC-29'; Arguments=' --alias --port'; Why='missing known option value is refused' },
        @{ Id='LC-30'; Arguments=' --unverified-option fixture'; Why='unverified option grammar is refused' }
    )
    foreach ($case in $rejectedArguments) {
        Reset-LifecycleScenario $up.Server $model
        $script:FakeProcessInfo.CommandLine += $case.Arguments
        $result=Get-LifecycleTargetOrError $lm $up
        Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled -and (Test-Path -LiteralPath $script:PidFile)) $case.Id $case.Why
    }
    foreach ($invalidPort in @('0','65536','18082extra')) {
        Reset-LifecycleScenario $up.Server $model
        $script:FakeProcessInfo.CommandLine = ('"{0}" --model "{1}" --port {2}' -f $up.Server,$model,$invalidPort)
        $result=Get-LifecycleTargetOrError $lm $up
        Assert-Lifecycle (-not $result.Target -and $result.Error -and -not $script:FakeKilled -and (Test-Path -LiteralPath $script:PidFile)) "LC-31-$invalidPort" 'invalid TCP port is refused'
    }
    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine = ('"{0}" --model "{1}"' -f $up.Server,$model)
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'explicit --port' -and -not $script:FakeKilled) 'LC-32' 'lifecycle requires an explicit port even for a recognized model'

    Reset-LifecycleScenario $up.Server $model
    $script:FakeProcessInfo.CommandLine = ('"{0}" --model "{1}" --port=18082' -f $up.Server,$model)
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -and -not $script:FakeKilled) 'LC-33' 'unverified assignment-form option is refused'

    Reset-LifecycleScenario 'llama-server.exe' $model
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'not this package' -and -not $script:FakeKilled) 'LC-34' 'relative executable identity is refused'

    Reset-LifecycleScenario $up.Server $model
    Remove-Item -LiteralPath $script:PidFile -Force
    $script:PortBusy = $true
    $recovered = Get-QwenLifecycleTarget -Paths $lm -Port 18082 -RecoverListener -AdditionalPaths @($up)
    Assert-Lifecycle ($recovered.ProcessId -eq $script:FakeProcessId -and $recovered.Port -eq 18082 -and (Test-Path -LiteralPath $script:PidFile) -and -not $script:FakeKilled) 'LC-35' 'verified isolated listener is tracked without killing it'

    Reset-LifecycleScenario $up.Server $model 18084
    Remove-Item -LiteralPath $script:PidFile -Force
    $script:PortBusy = $true
    $recoverError = ''
    try { $null = Get-QwenLifecycleTarget -Paths $lm -Port 18082 -RecoverListener -AdditionalPaths @($up) } catch { $recoverError = $_.Exception.Message }
    Assert-Lifecycle ($recoverError -match 'Listener port does not match' -and -not (Test-Path -LiteralPath $script:PidFile) -and -not $script:FakeKilled) 'LC-36' 'listener and parsed port must agree before tracking or termination'

    Reset-LifecycleScenario $up.Server $model -CimUnavailable $true
    $result=Get-LifecycleTargetOrError $lm $up
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'injected process query failure' -and -not $script:FakeKilled) 'LC-08' 'unavailable ownership data fails closed'

    Reset-LifecycleScenario $lm.Server $model
    $result=Get-LifecycleTargetOrError $lm $lm
    Assert-Lifecycle (-not $result.Target -and $result.Error -match 'ambiguous' -and -not $script:FakeKilled) 'LC-09' 'ambiguous backend identity is refused'

    Reset-LifecycleScenario $up.Server $model
    $result=Get-LifecycleTargetOrError $lm $up
    Stop-QwenLifecycleTarget -Target $result.Target -Paths $lm
    Assert-Lifecycle ($script:FakeKilled -and -not (Test-Path -LiteralPath $script:PidFile)) 'LC-10' 'verified alternate backend can be stopped through the process handle'

    $stopScript = Join-Path $projectRoot 'management\server\stop-qwen4-abliterated.ps1'
    $tokens=$null; $parseErrors=$null
    $stopAst=[System.Management.Automation.Language.Parser]::ParseFile($stopScript,[ref]$tokens,[ref]$parseErrors)
    $calls=@($stopAst.FindAll({ param($node) $node -is [System.Management.Automation.Language.CommandAst] -and $node.GetCommandName() -eq 'Get-QwenLifecycleTarget' },$true))
    $wired=@($calls | Where-Object { @($_.CommandElements | Where-Object { $_ -is [System.Management.Automation.Language.CommandParameterAst] -and $_.ParameterName -eq 'AdditionalPaths' }).Count -gt 0 }).Count -eq 1
    Assert-Lifecycle ($parseErrors.Count -eq 0 -and $wired) 'LC-11' 'the normal stop entry point supplies the alternate configured backend to the tested lifecycle resolver'

    $stopFixtureRoot = Join-Path $env:TEMP ('qwen-stop-entry-' + [guid]::NewGuid().ToString('N'))
    $testProcesses = New-Object 'System.Collections.Generic.List[System.Diagnostics.Process]'
    try {
    New-Item -ItemType Directory -Force -Path (Join-Path $stopFixtureRoot 'core'),(Join-Path $stopFixtureRoot 'management\server'),(Join-Path $stopFixtureRoot 'config') | Out-Null
    Copy-Item -LiteralPath (Join-Path $projectRoot 'core\common.ps1') -Destination (Join-Path $stopFixtureRoot 'core\common.ps1')
    Copy-Item -LiteralPath (Join-Path $projectRoot 'core\lifecycle.ps1') -Destination (Join-Path $stopFixtureRoot 'core\lifecycle.ps1')
    Copy-Item -LiteralPath $stopScript -Destination (Join-Path $stopFixtureRoot 'management\server\stop-qwen4-abliterated.ps1')
    $fixtureStopScript = Join-Path $stopFixtureRoot 'management\server\stop-qwen4-abliterated.ps1'
    $fixtureConfig = Join-Path $stopFixtureRoot 'config\qwen4.psd1'
    $fixtureModel = Join-Path $stopFixtureRoot 'models with spaces\qwen shard.gguf'
    $lmServer = Join-Path $stopFixtureRoot 'backend\lmstudio\llama-server.exe'
    $upServer = Join-Path $stopFixtureRoot 'backend\upstream\llama-server.exe'
    $stateDirectory = Join-Path $stopFixtureRoot 'data\state'
    $fixturePidFile = Join-Path $stateDirectory 'server.pid'
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $fixtureModel),(Split-Path -Parent $lmServer),(Split-Path -Parent $upServer),$stateDirectory | Out-Null
    Set-Content -LiteralPath $lmServer -Value ''
    Set-Content -LiteralPath $upServer -Value ''
    $portProbe = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback,0)
    $portProbe.Start(); $fixturePort = [int]$portProbe.LocalEndpoint.Port; $portProbe.Stop()
    $legacyConfig = @"
@{
    BackendDirectory = 'backend\lmstudio'
    CudaVendorDirectory = 'vendor\lmstudio'
    ModelDirectory = 'models with spaces'
    Shard1 = 'qwen shard.gguf'
    Shard2 = 'qwen shard-2.gguf'
    Port = $fixturePort
    ApiKeyFile = ''
}
"@
    $currentConfig = @"
@{
    ActiveBackend = 'upstream'
    LMStudioBackendDirectory = 'backend\lmstudio'
    LMStudioCudaVendorDirectory = 'vendor\lmstudio'
    LMStudioMinimumLlamaCppBuild = 12971
    LMStudioExpectedCommit = '59b7165'
    UpstreamBackendDirectory = 'backend\upstream'
    UpstreamCudaVendorDirectory = 'vendor\upstream'
    UpstreamMinimumLlamaCppBuild = 13145
    UpstreamExpectedCommit = 'efa8709c5421c9c9303aeab8e3a30efa5534c118'
    ModelDirectory = 'models with spaces'
    Shard1 = 'qwen shard.gguf'
    Shard2 = 'qwen shard-2.gguf'
    Port = $fixturePort
    ApiKeyFile = ''
}
"@
    $sleeperScript = Join-Path $stopFixtureRoot 'sleep.ps1'
    Set-Content -LiteralPath $sleeperScript -Value 'Start-Sleep -Seconds 60'
    $shellPath = [Diagnostics.Process]::GetCurrentProcess().MainModule.FileName
    $wrapperPath = Join-Path $stopFixtureRoot 'invoke-stop.ps1'
    $wrapperTemplate = @'
function Get-CimInstance {
    [CmdletBinding()]
    param([string]$ClassName,[string]$Filter)
    if ($Filter -ne ('ProcessId = ' + __PID__)) { throw 'Unexpected process ownership query.' }
    return [pscustomobject]@{ ProcessId=__PID__; ExecutablePath=__EXE__; CommandLine=__CMD__ }
}
& __STOP__
'@
    function Invoke-StopEntryFixture {
        param([int]$TargetProcessId,[string]$ExpectedServer,[string]$ExpectedModel)
        $commandLine = '"' + $ExpectedServer + '" --model "' + $ExpectedModel + '" --port ' + $fixturePort
        $wrapper = $wrapperTemplate.Replace('__PID__',[string]$TargetProcessId).
            Replace('__EXE__',(ConvertTo-LifecyclePowerShellLiteral $ExpectedServer)).
            Replace('__CMD__',(ConvertTo-LifecyclePowerShellLiteral $commandLine)).
            Replace('__STOP__',(ConvertTo-LifecyclePowerShellLiteral $fixtureStopScript))
        Set-Content -LiteralPath $wrapperPath -Value $wrapper -Encoding utf8
        $output = @(& $shellPath -NoLogo -NoProfile -ExecutionPolicy Bypass -File $wrapperPath 2>&1)
        return [pscustomobject]@{ ExitCode=[int]$LASTEXITCODE; Output=($output -join "`n") }
    }
        Set-Content -LiteralPath $fixtureConfig -Value $legacyConfig -Encoding utf8
        $result = Invoke-StopEntryFixture -TargetProcessId 999999 -ExpectedServer $lmServer -ExpectedModel $fixtureModel
        Assert-Lifecycle ($result.ExitCode -eq 0 -and $result.Output -match 'not running') 'LC-16' 'legacy LM Studio-only config exits normally when no server exists'

        $processArguments = '-NoLogo -NoProfile -ExecutionPolicy Bypass -File "' + $sleeperScript + '" --model "' + $fixtureModel + '" --port ' + $fixturePort
        $testProcess = Start-Process -FilePath $shellPath -ArgumentList $processArguments -WindowStyle Hidden -PassThru
        $testProcesses.Add($testProcess)
        Set-Content -LiteralPath $fixturePidFile -Value $testProcess.Id -Encoding ascii
        Set-Content -LiteralPath $fixtureConfig -Value $legacyConfig -Encoding utf8
        $result = Invoke-StopEntryFixture -TargetProcessId $testProcess.Id -ExpectedServer $lmServer -ExpectedModel $fixtureModel
        $testProcess.Refresh()
        Assert-Lifecycle ($result.ExitCode -eq 0 -and $result.Output -match 'TCP port' -and $testProcess.HasExited -and -not (Test-Path -LiteralPath $fixturePidFile)) 'LC-17' 'legacy LM Studio-only config stops its verified isolated process'

        $testProcess = Start-Process -FilePath $shellPath -ArgumentList $processArguments -WindowStyle Hidden -PassThru
        $testProcesses.Add($testProcess)
        Set-Content -LiteralPath $fixturePidFile -Value $testProcess.Id -Encoding ascii
        Set-Content -LiteralPath $fixtureConfig -Value $currentConfig -Encoding utf8
        $result = Invoke-StopEntryFixture -TargetProcessId $testProcess.Id -ExpectedServer $lmServer -ExpectedModel $fixtureModel
        $testProcess.Refresh()
        Assert-Lifecycle ($result.ExitCode -eq 0 -and $result.Output -match 'TCP port' -and $testProcess.HasExited -and -not (Test-Path -LiteralPath $fixturePidFile)) 'LC-18' 'current two-backend config stops the verified alternate backend from the entrypoint'
    } finally {
        foreach ($testProcess in $testProcesses) {
            try { $testProcess.Refresh(); if (-not $testProcess.HasExited) { $testProcess.Kill(); $null=$testProcess.WaitForExit(3000) } } catch {}
            try { $testProcess.Dispose() } catch {}
        }
        Remove-Item -LiteralPath $stopFixtureRoot -Recurse -Force -ErrorAction SilentlyContinue
    }

    Write-Host ('Backend lifecycle self-test PASS ({0} scenarios).' -f $script:ScenarioCount) -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $script:FixtureRoot -Recurse -Force -ErrorAction SilentlyContinue
}
