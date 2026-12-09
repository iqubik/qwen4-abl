Set-StrictMode -Version Latest

# common.ps1 lives in <project>\core. All relative paths are resolved from the
# project root, never from whichever functional folder launched the script.
$script:Qwen4ProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))

function Get-QwenConfig {
    $path = Join-Path $script:Qwen4ProjectRoot "config\qwen4.psd1"
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Config not found: $path"
    }
    return Import-PowerShellDataFile -Path $path
}

function Resolve-QwenPath {
    param([AllowEmptyString()][string]$Path)

    if ([string]::IsNullOrWhiteSpace($Path)) { return "" }
    $expanded = [Environment]::ExpandEnvironmentVariables($Path)
    if (-not [IO.Path]::IsPathRooted($expanded)) {
        $expanded = Join-Path $script:Qwen4ProjectRoot $expanded
    }
    return [IO.Path]::GetFullPath($expanded)
}

function Get-QwenPaths {
    param([hashtable]$Config)

    $backendDir = Resolve-QwenPath $Config.BackendDirectory
    $vendorDir  = Resolve-QwenPath $Config.CudaVendorDirectory
    $modelDir   = Resolve-QwenPath $Config.ModelDirectory
    $shard1     = Join-Path $modelDir $Config.Shard1
    $shard2     = Join-Path $modelDir $Config.Shard2
    $server     = Join-Path $backendDir "llama-server.exe"
    $keyFile    = Resolve-QwenPath $Config.ApiKeyFile
    $stateDir   = Join-Path $script:Qwen4ProjectRoot "data\state"
    $logDir     = Join-Path $script:Qwen4ProjectRoot "data\logs"
    $benchmarkDir = Join-Path $script:Qwen4ProjectRoot "data\benchmarks"
    $secretDir  = Join-Path $script:Qwen4ProjectRoot "data\secrets"

    [pscustomobject]@{
        ProjectRoot      = $script:Qwen4ProjectRoot
        ConfigFile       = Join-Path $script:Qwen4ProjectRoot "config\qwen4.psd1"
        BackendDirectory = $backendDir
        VendorDirectory  = $vendorDir
        ModelDirectory   = $modelDir
        Shard1           = $shard1
        Shard2           = $shard2
        Server           = $server
        KeyFile          = $keyFile
        StateDirectory   = $stateDir
        LogDirectory     = $logDir
        BenchmarkDirectory = $benchmarkDir
        SecretDirectory  = $secretDir
        PidFile          = Join-Path $stateDir "server.pid"
        MatrixPidFile    = Join-Path $stateDir "matrix-runner.pid"
        LatestLogFile    = Join-Path $stateDir "latest-log.txt"
    }
}

function Get-QwenApiKey {
    param(
        [hashtable]$Config,
        [pscustomobject]$Paths,
        [switch]$Create
    )

    if (-not $Config.UseApiKey) { return "" }

    if (Test-Path -LiteralPath $Paths.KeyFile) {
        $key = (Get-Content -LiteralPath $Paths.KeyFile -Raw).Trim()
        if (-not [string]::IsNullOrWhiteSpace($key)) {
            [Environment]::SetEnvironmentVariable($Config.ApiKeyEnvironmentVariable, $key, "Process")
            return $key
        }
    }

    if (-not $Create) { return "" }

    New-Item -ItemType Directory -Force -Path $Paths.SecretDirectory | Out-Null
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $key = [Convert]::ToBase64String($bytes).TrimEnd("=").Replace("+", "-").Replace("/", "_")
    [IO.File]::WriteAllText($Paths.KeyFile, $key, [Text.Encoding]::ASCII)

    # Persist for newly started OpenCode processes, and expose to this process.
    [Environment]::SetEnvironmentVariable($Config.ApiKeyEnvironmentVariable, $key, "User")
    [Environment]::SetEnvironmentVariable($Config.ApiKeyEnvironmentVariable, $key, "Process")
    return $key
}

function Get-QwenAuthHeaders {
    param([string]$ApiKey)
    $headers = @{}
    if (-not [string]::IsNullOrWhiteSpace($ApiKey)) {
        $headers["Authorization"] = "Bearer $ApiKey"
    }
    return $headers
}

function Get-QwenProcessById {
    param([int]$ProcessId)
    if ($ProcessId -le 0) { return $null }
    try {
        return Get-CimInstance -ClassName Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction Stop
    } catch {
        return $null
    }
}

function Test-QwenManagedProcess {
    param(
        $ProcessInfo,
        [string]$ServerPath,
        [string]$Shard1Path
    )

    if (-not $ProcessInfo) { return $false }
    $expectedServer = [IO.Path]::GetFullPath($ServerPath)
    $actualServer = [string]$ProcessInfo.ExecutablePath
    if ([string]::IsNullOrWhiteSpace($actualServer)) { return $false }

    if (-not [string]::Equals(
        [IO.Path]::GetFullPath($actualServer),
        $expectedServer,
        [StringComparison]::OrdinalIgnoreCase
    )) { return $false }

    $cmd = [string]$ProcessInfo.CommandLine
    return ($cmd.IndexOf($Shard1Path, [StringComparison]::OrdinalIgnoreCase) -ge 0)
}

function Invoke-QwenApi {
    param(
        [string]$Uri,
        [string]$ApiKey,
        [ValidateSet("GET", "POST")][string]$Method = "GET",
        $Body = $null,
        [int]$TimeoutSec = 10
    )

    $parsed = [Uri]$Uri
    if (-not $parsed.IsAbsoluteUri -or $parsed.Scheme -ne 'http' -or $parsed.Host -notin @('127.0.0.1','localhost') -or $parsed.UserInfo -or $parsed.Fragment) {
        throw 'Qwen API is restricted to local HTTP endpoints.'
    }
    $headers = Get-QwenAuthHeaders -ApiKey $ApiKey
    if ($Method -eq "POST") {
        $json = $Body | ConvertTo-Json -Depth 30 -Compress
        return Invoke-RestMethod -Uri $Uri -Method Post -Headers $headers `
            -ContentType "application/json" -Body $json -TimeoutSec $TimeoutSec -MaximumRedirection 0
    }
    return Invoke-RestMethod -Uri $Uri -Method Get -Headers $headers -TimeoutSec $TimeoutSec -MaximumRedirection 0
}
