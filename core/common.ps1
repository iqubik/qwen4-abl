Set-StrictMode -Version Latest

# common.ps1 lives in <project>\core. All relative paths are resolved from the
# project root, never from whichever functional folder launched the script.
$script:Qwen4ProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))

function Get-QwenConfig {
    param([ValidateSet('lmstudio','upstream')][string]$BackendId = '')
    $path = Join-Path $script:Qwen4ProjectRoot "config\qwen4.psd1"
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Config not found: $path"
    }
    $config = Import-PowerShellDataFile -Path $path
    if (-not $config.ContainsKey('ActiveBackend')) {
        # Backward compatibility for test fixtures and older copied configs.
        $config.ActiveBackend = 'lmstudio'
    }
    if ([string]::IsNullOrWhiteSpace($BackendId)) { $BackendId = [string]$config.ActiveBackend }
    if ($BackendId -notin @('lmstudio','upstream')) { throw "Unsupported active backend '$BackendId'." }
    $prefix = if ($BackendId -eq 'lmstudio') { 'LMStudio' } else { 'Upstream' }
    if ($prefix -eq 'LMStudio' -and -not $config.ContainsKey('LMStudioBackendDirectory') -and $config.ContainsKey('BackendDirectory')) {
        $config.LMStudioBackendDirectory = $config.BackendDirectory
        $config.LMStudioCudaVendorDirectory = $config.CudaVendorDirectory
        $config.LMStudioMinimumLlamaCppBuild = 12971
        $config.LMStudioExpectedCommit = '59b7165'
    }
    foreach ($field in @('BackendDirectory','CudaVendorDirectory','MinimumLlamaCppBuild','ExpectedCommit')) {
        $key = $prefix + $field
        if (-not $config.ContainsKey($key)) {
            throw "Config is missing $key for backend '$BackendId'."
        }
    }
    $config.BackendId = $BackendId
    $config.BackendName = if ($BackendId -eq 'lmstudio') { 'LM Studio' } else { 'Upstream llama.cpp' }
    $config.BackendDirectory = $config[$prefix + 'BackendDirectory']
    $config.CudaVendorDirectory = $config[$prefix + 'CudaVendorDirectory']
    $config.MinimumLlamaCppBuild = [int]$config[$prefix + 'MinimumLlamaCppBuild']
    $config.ExpectedBackendCommit = [string]$config[$prefix + 'ExpectedCommit']
    return $config
}

function Set-QwenActiveBackend {
    param([Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$BackendId)
    $path = Join-Path $script:Qwen4ProjectRoot 'config\qwen4.psd1'
    Set-QwenActiveBackendInFile -Path $path -BackendId $BackendId
}

function Set-QwenActiveBackendInFile {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$BackendId)
    $bytes = [IO.File]::ReadAllBytes($Path)
    $content = [IO.File]::ReadAllText($Path)
    $pattern = '(?m)^([ \t]*)ActiveBackend[ \t]*=[ \t]*"(?:lmstudio|upstream)"([ \t]*)(\r?)$'
    $matches = [regex]::Matches($content, $pattern)
    if ($matches.Count -ne 1) { throw 'Config must contain exactly one valid ActiveBackend selector.' }
    $updated = [regex]::Replace($content, $pattern, [System.Text.RegularExpressions.MatchEvaluator]{
        param($match)
        return $match.Groups[1].Value + 'ActiveBackend = "' + $BackendId + '"' +
            $match.Groups[2].Value + $match.Groups[3].Value
    }, 1)
    $hasBom = $bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF
    $encoding = New-Object Text.UTF8Encoding($hasBom)
    $updatedBytes = $encoding.GetBytes($updated)
    if ($hasBom) { $updatedBytes = @($encoding.GetPreamble()) + @($updatedBytes) }
    Write-QwenConfigAtomically -Path $Path -Bytes $updatedBytes
    $verified = Import-PowerShellDataFile -Path $Path
    if (-not $verified.ContainsKey('ActiveBackend') -or $verified.ActiveBackend -ne $BackendId) {
        throw 'Config selector verification failed after atomic write.'
    }
}

function Write-QwenConfigAtomically {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][byte[]]$Bytes)
    $directory = Split-Path -Parent $Path
    $temp = Join-Path $directory ('.qwen-config-' + [guid]::NewGuid().ToString('N') + '.tmp')
    $backup = $temp + '.bak'
    try {
        [IO.File]::WriteAllBytes($temp, $Bytes)
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temp, $Path, $backup) }
        else { [IO.File]::Move($temp, $Path) }
    } finally {
        if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
        if ([IO.File]::Exists($backup)) { [IO.File]::Delete($backup) }
    }
}

function Restore-QwenConfigSnapshot {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][byte[]]$Bytes)
    Write-QwenConfigAtomically -Path $Path -Bytes $Bytes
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

function Get-QwenBackendProcessPath {
    param([hashtable]$Config, [pscustomobject]$Paths, [string]$BasePath = $env:PATH)
    $managedRaw = @()
    foreach ($key in @('LMStudioBackendDirectory','LMStudioCudaVendorDirectory','UpstreamBackendDirectory','UpstreamCudaVendorDirectory')) {
        if ($Config.ContainsKey($key) -and $Config[$key]) { $managedRaw += $Config[$key] }
    }
    $managed = @($managedRaw | ForEach-Object { (Resolve-QwenPath $_).TrimEnd('\') })
    $rest = @($BasePath -split ';' | Where-Object {
        $entry = $_.Trim().TrimEnd('\')
        $entry -and -not ($managed | Where-Object { [string]::Equals($_,$entry,[StringComparison]::OrdinalIgnoreCase) }) -and
            $entry -notmatch '(?i)\\\.lmstudio\\(extensions\\backends|bin)(?:\\|$)'
    })
    return (@($Paths.VendorDirectory,$Paths.BackendDirectory) + $rest | Where-Object { $_ } | Select-Object -Unique) -join ';'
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

function Get-QwenBackendNameForProcess {
    param($ProcessInfo)

    foreach ($backendId in @('lmstudio','upstream')) {
        $config = Get-QwenConfig -BackendId $backendId
        $paths = Get-QwenPaths -Config $config
        if (Test-QwenManagedProcess -ProcessInfo $ProcessInfo -ServerPath $paths.Server -Shard1Path $paths.Shard1) {
            return $config.BackendName
        }
    }
    return 'внешний / не определён'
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
