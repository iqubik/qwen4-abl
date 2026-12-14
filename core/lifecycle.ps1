# Process and TCP-listener lifecycle helpers. Windows PowerShell / PowerShell 7.
# common.ps1 must be loaded first.
$script:QwenLifecycleStopTimeoutSeconds = 60
$script:QwenLifecyclePortReleaseTimeoutSeconds = 30

function Open-QwenLifecycleLease {
    param([string]$ProjectRoot = $script:Qwen4ProjectRoot, [string]$ParentToken = '')
    $directory = Join-Path $ProjectRoot 'data\state'
    New-Item -ItemType Directory -Force -Path $directory -ErrorAction Stop | Out-Null
    $path = Join-Path $directory 'server-operation.lock'
    $handoffPath = Join-Path $directory 'server-operation-child.lock'
    # Every entrant takes the handoff guard before inspecting the primary lock.
    # A standalone operation releases it only after publishing its primary token;
    # the delegated launcher keeps it until exit, even if the primary owner dies.
    $handoff = $null
    $keepHandoff = $false
    try {
        try { $handoff = [IO.File]::Open($handoffPath, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch [IO.IOException] { throw 'Another Qwen4 server operation is in progress; no process was touched.' }
        if ($ParentToken) {
            # No new primary owner can enter while we hold the handoff guard.
            # A matching token in an unlocked file is a stale handoff, not permission.
            $probe = $null
            try { $probe = [IO.File]::Open($path, 'Open', 'ReadWrite', 'Read') }
            catch [IO.IOException] {
                $reader = [IO.StreamReader]::new([IO.File]::Open($path, 'Open', 'Read', 'ReadWrite'))
                try { $actual = $reader.ReadToEnd() } finally { $reader.Dispose() }
                if ($actual -ceq $ParentToken) {
                    $keepHandoff = $true
                    return [pscustomobject]@{ Handle = $handoff; Token = '' }
                }
            } finally { if ($probe) { $probe.Dispose() } }
            throw 'Backend switch launcher lost its active operation lease.'
        }
        try { $stream = [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'Read') }
        catch [IO.IOException] { throw 'Another Qwen4 server operation is in progress; no process was touched.' }
        try {
            $token = [Guid]::NewGuid().ToString('N')
            $bytes = [Text.Encoding]::ASCII.GetBytes($token)
            $stream.SetLength(0)
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Flush()
            return [pscustomobject]@{ Handle = $stream; Token = $token }
        } catch { $stream.Dispose(); throw }
    } finally { if ($handoff -and -not $keepHandoff) { $handoff.Dispose() } }
}

function Get-QwenManagedStartTicket {
    param($Paths, [int]$Port)
    $target = Get-QwenLifecycleTarget -Paths $Paths -Port $Port
    try { return Get-QwenStartTargetIdentity -Target $target -RequestedPort $Port }
    finally { if ($target.Process) { $target.Process.Dispose() } }
}

function Get-QwenLiveLocalEndpoint {
    param($Config, $Paths)
    $target = Get-QwenLifecycleTarget -Paths $Paths -Port ([int]$Config.Port)
    try {
        if (-not $target.Process -or $target.Process.HasExited -or
                (Get-QwenListenerOwner -Port $target.Port) -ne $target.ProcessId) {
            throw 'Cannot verify an active listener owned by the configured Qwen4 server.'
        }
        $address = [string]$Config.Host
        if ($address -eq '0.0.0.0') { $address = '127.0.0.1' }
        if ($address -in @('::','[::]','::1')) { $address = '[::1]' }
        return [pscustomobject]@{ Host = $address; Port = $target.Port }
    } finally { if ($target.Process) { $target.Process.Dispose() } }
}

function Get-QwenLaunchReceipt {
    param([string]$LogPath, $Paths, [int]$Port)
    $log = Get-Content -LiteralPath $LogPath -Raw -ErrorAction Stop
    $matches = [regex]::Matches($log, '(?m)^QWEN_LAUNCH_IDENTITY=(\d+:\d+:\d+)\r?$')
    if ($matches.Count -ne 1) { throw 'Launcher did not produce exactly one process identity receipt.' }
    $ticket = $matches[0].Groups[1].Value
    if ((Get-QwenManagedStartTicket -Paths $Paths -Port $Port) -cne $ticket) {
        throw 'The server process changed after launch; refusing to use or restart it.'
    }
    return $ticket
}

function Assert-QwenSlotsIdle {
    param([string]$BaseUri, [string]$ApiKey)
    $response = Invoke-QwenApi -Uri "$BaseUri/slots" -ApiKey $ApiKey -TimeoutSec 10
    $slots = @($response)
    if ($slots.Count -lt 1 -or @($slots | Where-Object { $null -eq $_ -or $_.is_processing -isnot [bool] -or $_.is_processing }).Count -gt 0) {
        throw 'Cannot prove all server slots idle; no restart was attempted.'
    }
}

function Remove-QwenTrackedPid {
    param([string]$Path, [int]$ExpectedId)
    if ($ExpectedId -gt 0 -and (Test-Path -LiteralPath $Path -PathType Leaf)) {
        $actualId = 0
        if ([int]::TryParse([IO.File]::ReadAllText($Path).Trim(), [ref]$actualId) -and $actualId -eq $ExpectedId) {
            Remove-Item -LiteralPath $Path -Force -ErrorAction Stop
        }
    }
}

function Test-QwenPortListening {
    param([int]$Port)
    # Avoid stale/slow WMI snapshots when waiting for the listener to disappear.
    $listeners = [System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    return [bool](@($listeners | Where-Object { $_.Port -eq $Port }).Count -gt 0)
}

function Wait-QwenPortReleased {
    param([int]$Port, [int]$TimeoutSeconds = $script:QwenLifecyclePortReleaseTimeoutSeconds)
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $announced = $false
    while (Test-QwenPortListening -Port $Port) {
        if (-not $announced) {
            Write-Host "Waiting for TCP port $Port to be released..."
            $announced = $true
        }
        if ($clock.Elapsed.TotalSeconds -ge $TimeoutSeconds) {
            throw "TCP port $Port is still listening after $TimeoutSeconds seconds. No new server was started; any existing PID file was preserved."
        }
        Start-Sleep -Milliseconds 250
    }
}

function Get-QwenListenerOwner {
    param([int]$Port)
    $owners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
    if ($owners.Count -gt 1) {
        throw "TCP port $Port has multiple listener owners. Refusing automatic recovery."
    }
    if ($owners.Count -eq 1) { return [int]$owners[0] }
    return 0
}

function Assert-QwenListenerOwner {
    param([int]$Port, [int]$ExpectedId)
    # Токен API используется только после проверки владельца сокета.
    if ($ExpectedId -le 0 -or (Get-QwenListenerOwner -Port $Port) -ne $ExpectedId) {
        throw "Cannot verify the owner of the expected Qwen4 listener on port $Port."
    }
}

function Get-QwenLifecycleTarget {
    param(
        $Paths,
        [int]$Port,
        [switch]$RecoverListener,
        [object[]]$AdditionalPaths = @()
    )
    $hasPidFile = Test-Path -LiteralPath $Paths.PidFile -PathType Leaf
    $serverPid = 0
    if ($hasPidFile) {
        if (-not [int]::TryParse([IO.File]::ReadAllText($Paths.PidFile).Trim(), [ref]$serverPid) -or $serverPid -le 0) {
            throw "Invalid PID file: $($Paths.PidFile). Refusing to stop an unknown process."
        }
    } elseif ($RecoverListener -and (Test-QwenPortListening -Port $Port)) {
        # v3 could delete server.pid before its old listener was gone.
        $serverPid = Get-QwenListenerOwner -Port $Port
    }

    $proc = $null
    $info = $null
    $actualPort = $Port
    if ($serverPid -gt 0) {
        $proc = Get-Process -Id $serverPid -ErrorAction SilentlyContinue
        if ($proc) {
            # Acquire the process handle before checking identity. Kill/WaitForExit use this object.
            try {
                $null = $proc.Handle
            } catch {
                if (-not $proc.HasExited) { throw }
            }
            if (-not $proc.HasExited) {
                $info = Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $serverPid" -ErrorAction Stop
                if (-not $proc.HasExited) {
                    $knownPaths = @($Paths) + @($AdditionalPaths | Where-Object { $_ })
                    $matches = @($knownPaths | Where-Object {
                        $expectedKey = if ($_.PSObject.Properties['KeyFile']) { [string]$_.KeyFile }
                        Test-QwenManagedProcess -ProcessInfo $info -ServerPath $_.Server -Shard1Path $_.Shard1 -ExpectedKeyFile $expectedKey
                    })
                    if ($matches.Count -ne 1) {
                        if ($matches.Count -gt 1) {
                            throw "PID $serverPid matches multiple configured backend installations. Refusing to stop an ambiguous process."
                        }
                        throw "PID $serverPid is not this package's llama-server/model. It was NOT stopped."
                    }
                    $identity = Get-QwenLaunchIdentity -CommandLine ([string]$info.CommandLine)
                    if (-not $identity -or $null -eq $identity.Port) { throw 'Managed process has no unambiguous explicit --port; refusing recovery.' }
                    $actualPort = $identity.Port
                    if ($actualPort -in @(18081,18083)) { throw "PID $serverPid belongs to a protected original/lab port $actualPort. It was NOT stopped." }
                    if (-not $hasPidFile) {
                        if ($actualPort -ne $Port) { throw "Listener port does not match server command line; refusing recovery." }
                        # Recreate tracking before stopping a verified orphan.
                        Set-Content -LiteralPath $Paths.PidFile -Value $serverPid -Encoding ascii -ErrorAction Stop
                        Write-Host "Recovered managed server PID $serverPid from TCP port $Port."
                    }
                }
            }
        }
    }
    return [pscustomobject]@{
        Process = $proc
        ProcessId = $serverPid
        Port = $actualPort
    }
}

function Get-QwenStartTargetIdentity {
    param($Target, [int]$RequestedPort)
    if ($Target.Process -and -not $Target.Process.HasExited) {
        if ($Target.Port -ne $RequestedPort) {
            throw "Managed server is running on port $($Target.Port), not $RequestedPort. Select its port or stop it separately."
        }
        return ('{0}:{1}:{2}' -f $Target.ProcessId, $Target.Process.StartTime.ToUniversalTime().Ticks, $Target.Port)
    }
    if (Test-QwenPortListening -Port $RequestedPort) {
        throw "TCP port $RequestedPort is occupied by a listener that this start cannot verify. No process was stopped."
    }
    return 'stopped'
}

function Assert-QwenMenuStartTicket {
    param($Target, [int]$RequestedPort, [string]$Ticket, [bool]$Restart)
    $identity = Get-QwenStartTargetIdentity -Target $Target -RequestedPort $RequestedPort
    if ($identity -cne $Ticket -or ($Restart -ne ($identity -ne 'stopped'))) {
        throw 'The server state changed after menu confirmation. No server was stopped. Open the start action again.'
    }
}

function Stop-QwenLifecycleTarget {
    param($Target, $Paths, [int]$TimeoutSeconds = $script:QwenLifecycleStopTimeoutSeconds)
    $proc = $Target.Process
    if ($proc) {
        try {
            if (-not $proc.HasExited) {
                Write-Host "Stopping managed Qwen4 server (PID $($Target.ProcessId))..."
                try { $proc.Kill() } catch { if (-not $proc.HasExited) { throw } }
                if (-not $proc.WaitForExit($TimeoutSeconds * 1000)) {
                    throw "PID $($Target.ProcessId) did not exit within $TimeoutSeconds seconds. PID file preserved."
                }
            }
            if (-not $proc.HasExited) {
                throw "PID $($Target.ProcessId) is still running. PID file preserved."
            }
        } finally {
            $proc.Dispose()
        }
    }
    # A terminated process and a released TCP port are two separate conditions.
    Wait-QwenPortReleased -Port $Target.Port -TimeoutSeconds 30
    # Only remove tracking after both conditions have been verified.
    Remove-QwenTrackedPid -Path $Paths.PidFile -ExpectedId $Target.ProcessId
    Write-Host "Previous server stopped; TCP port $($Target.Port) is free." -ForegroundColor Green
}
