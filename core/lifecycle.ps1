# Process and TCP-listener lifecycle helpers. Windows PowerShell / PowerShell 7.
# common.ps1 must be loaded first.
$script:QwenLifecycleStopTimeoutSeconds = 60
$script:QwenLifecyclePortReleaseTimeoutSeconds = 30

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
        if (-not [int]::TryParse((Get-Content -LiteralPath $Paths.PidFile -Raw).Trim(), [ref]$serverPid) -or $serverPid -le 0) {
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
                        Test-QwenManagedProcess -ProcessInfo $info -ServerPath $_.Server -Shard1Path $_.Shard1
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
    if (Test-Path -LiteralPath $Paths.PidFile) {
        Remove-Item -LiteralPath $Paths.PidFile -Force -ErrorAction Stop
    }
    Write-Host "Previous server stopped; TCP port $($Target.Port) is free." -ForegroundColor Green
}
