[CmdletBinding()]
param([switch]$EnableMtp)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")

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

$versionText = (& $paths.Server --version 2>&1 | Out-String).Trim()
$helpText = (& $paths.Server --help 2>&1 | Out-String)
if ([string]::IsNullOrWhiteSpace($helpText)) {
    throw "Could not read llama-server --help. Check the backend executable and DLL dependencies."
}

$requiredOptions = @(
    "--ctx-size", "--cache-type-k", "--cache-type-v", "--jinja",
    "--no-webui", "--parallel", "--batch-size", "--ubatch-size",
    "--threads", "--load-mode", "--lazy-mode", "--fit", "--fit-target",
    "--verbose"
)
$missing = @()
foreach ($option in $requiredOptions) {
    if ($helpText.IndexOf($option, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
        $missing += $option
    }
}
if ($EnableMtp) {
    foreach ($option in @("--spec-type", "--spec-draft-n-max")) {
        if ($helpText.IndexOf($option, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
            $missing += $option
        }
    }
}
if ($missing.Count -gt 0) {
    throw ("Backend is missing required options: " + ($missing -join ", "))
}

$apiKeyFileSupported = $helpText.IndexOf("--api-key-file", [StringComparison]::OrdinalIgnoreCase) -ge 0
$apiKeyEnvSupported = $helpText.IndexOf("LLAMA_API_KEY", [StringComparison]::OrdinalIgnoreCase) -ge 0
if (-not $apiKeyFileSupported -and -not $apiKeyEnvSupported) {
    Write-Warning "Backend help did not advertise --api-key-file or LLAMA_API_KEY. API authentication will need separate review."
}

# This LM Studio build reports local build 1, but commit 59b7165 maps to upstream b12973.
$commitMatch = [regex]::Match($versionText, "(?i)\bcommit\s+([0-9a-f]{7,40})")
$commit = if ($commitMatch.Success) { $commitMatch.Groups[1].Value.ToLowerInvariant() } else { "" }
$knownCommitBuilds = @{ "59b7165" = 12973 }
$buildInfo = "unknown (commit not mapped)"
if ($commit -and $knownCommitBuilds.ContainsKey($commit)) {
    $effectiveBuild = [int]$knownCommitBuilds[$commit]
    $buildInfo = "upstream-equivalent b$effectiveBuild (commit $commit)"
    if ($effectiveBuild -lt [int]$config.MinimumLlamaCppBuild) {
        throw "Backend b$effectiveBuild is older than required b$($config.MinimumLlamaCppBuild)."
    }
} else {
    Write-Warning "Could not map this backend commit to an upstream build. Actual model load remains the compatibility test."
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
