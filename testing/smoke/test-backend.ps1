[CmdletBinding()]
param(
    [switch]$EnableMtp,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\backend_preflight.ps1")

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config

foreach ($required in @($paths.Server, $paths.Shard1, $paths.Shard2)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) {
        throw "Required file not found: $required"
    }
}
foreach ($shard in @($paths.Shard1, $paths.Shard2)) {
    if ((Get-Item -LiteralPath $shard).Length -lt 1GB) {
        throw "GGUF shard looks incomplete (< 1 GiB): $shard"
    }
}

# LM Studio's llama-server needs DLLs from its vendor directory on PATH.
$runtimeDirs = [System.Collections.Generic.List[string]]::new()
foreach ($candidate in @($paths.VendorDirectory, $paths.BackendDirectory)) {
    if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Container) -and
        -not $runtimeDirs.Contains($candidate)) {
        $runtimeDirs.Add($candidate)
    }
}
foreach ($baseDir in @($paths.VendorDirectory, $paths.BackendDirectory)) {
    if (Test-Path -LiteralPath $baseDir -PathType Container) {
        $dll = Get-ChildItem -LiteralPath $baseDir -Filter "cudart64_110.dll" `
            -File -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($dll -and -not $runtimeDirs.Contains($dll.DirectoryName)) {
            $runtimeDirs.Insert(0, $dll.DirectoryName)
        }
    }
}
$existingPath = @($env:PATH -split ';' | Where-Object { $_ })
$prefix = @($runtimeDirs | Where-Object {
    $candidate = $_
    -not ($existingPath | Where-Object {
        [string]::Equals($_.TrimEnd('\'), $candidate.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase)
    })
})
$env:PATH = (@($prefix) + @($existingPath)) -join ';'

$runtimeDll = $null
foreach ($baseDir in @($paths.VendorDirectory, $paths.BackendDirectory)) {
    if (Test-Path -LiteralPath $baseDir -PathType Container) {
        $runtimeDll = Get-ChildItem -LiteralPath $baseDir -Filter "cudart64_110.dll" `
            -File -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($runtimeDll) { break }
    }
}
if ($runtimeDll) {
    Write-Host "CUDA runtime: $($runtimeDll.FullName)"
} else {
    Write-Warning "cudart64_110.dll not found in configured LM Studio folders. The backend may use a different runtime layout."
}

$versionResult = Invoke-QwenNativeProcess -Executable $paths.Server -Arguments @('--version')
if (-not $Quiet) {
    Write-Host 'llama-server --version stdout:'
    Write-Host $versionResult.StdOut
    Write-Host 'llama-server --version stderr:'
    Write-Host $versionResult.StdErr
}
if ($versionResult.ExitCode -ne 0) {
    throw "llama-server --version exited with code $($versionResult.ExitCode)."
}
$helpResult = Invoke-QwenNativeProcess -Executable $paths.Server -Arguments @('--help')
if (-not $Quiet) {
    Write-Host 'llama-server --help stdout:'
    Write-Host $helpResult.StdOut
    Write-Host 'llama-server --help stderr:'
    Write-Host $helpResult.StdErr
}
if ($helpResult.ExitCode -ne 0) {
    throw "llama-server --help exited with code $($helpResult.ExitCode)."
}
$versionText = ($versionResult.StdOut + "`n" + $versionResult.StdErr).Trim()
$helpText = $helpResult.StdOut + "`n" + $helpResult.StdErr
$contract = Assert-QwenBackendPreflightContract -VersionText $versionText `
    -HelpText $helpText -MinimumBuild ([int]$config.MinimumLlamaCppBuild) `
    -EnableMtp:$EnableMtp
$buildInfo = $contract.BuildInfo
$apiKeyFileSupported = $contract.ApiKeyFileSupported
$apiKeyEnvSupported = $contract.ApiKeyEnvSupported
if (-not $apiKeyFileSupported -and -not $apiKeyEnvSupported) {
    Write-Warning "Backend help did not advertise --api-key-file or LLAMA_API_KEY. API authentication will need separate review."
}

Write-Host ""
Write-Host "Backend preflight: PASS" -ForegroundColor Green
Write-Host "  Version:        $versionText"
Write-Host "  Build mapping:  $buildInfo"
Write-Host "  Server:         $($paths.Server)"
Write-Host "  Shard 1:        $($paths.Shard1)"
Write-Host "  Shard 2:        $($paths.Shard2)"
Write-Host "  PLE placement:  lazy GGUF tensor mapped to host (no manual -ot override)"
Write-Host "  PLE paging:     lazy-mode on + load-mode mmap"
Write-Host "  Fit mode:       on (auto-fit enabled)"
Write-Host "  GPU layers:     left unset for auto-fit selection"
Write-Host "  API key file:   $apiKeyFileSupported"
Write-Host "  MTP:            $(if ($EnableMtp) { 'requested (experimental)' } else { 'off (baseline)' })"
Write-Host ""
Write-Host "Preflight checks CLI options and files; it does not prove model-load or inference success."
if ($Quiet) {
    return [pscustomobject]@{
        HelpText = $helpText
        ApiKeyFileSupported = $apiKeyFileSupported
    }
}
