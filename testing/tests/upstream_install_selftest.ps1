$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\management\server\install-upstream.ps1')

$script:ContractCalls = 0
$script:DownloadCalls = 0
function Assert-QwenUpstreamContract {
    param([hashtable]$Config, [string]$BackendDirectory, [string]$VendorDirectory)
    $script:ContractCalls++
}
function Save-QwenUpstreamAsset {
    param([string]$Name, [string]$Destination)
    $script:DownloadCalls++
    throw 'Downloader should not run for a verified installation.'
}

$temp = Join-Path ([IO.Path]::GetTempPath()) ('qwen-upstream-install-' + [guid]::NewGuid().ToString('N'))
try {
    $backend = Join-Path $temp 'backends\upstream\b13145-efa8709'
    $vendor = Join-Path $backend 'cudart'
    New-Item -ItemType Directory -Force -Path $backend,$vendor | Out-Null
    foreach ($name in @('llama-server.exe','llama-server-impl.dll','llama.dll','ggml.dll','ggml-base.dll','ggml-cuda.dll')) {
        [IO.File]::WriteAllText((Join-Path $backend $name),'test')
    }
    foreach ($name in @('cublas64_12.dll','cublasLt64_12.dll','cudart64_12.dll')) {
        [IO.File]::WriteAllText((Join-Path $vendor $name),'test')
    }
    @(
        "Tag commit: $($script:QwenUpstreamRelease.Commit)"
        "Binary archive SHA256: $($script:QwenUpstreamRelease.BinarySha256)"
        "CUDA DLL archive SHA256: $($script:QwenUpstreamRelease.CudaSha256)"
    ) | Set-Content -LiteralPath (Join-Path $backend 'BUILD_INFO.txt') -Encoding UTF8

    if (-not (Test-QwenUpstreamFiles -BackendDirectory $backend -VendorDirectory $vendor)) { throw 'Complete fixture was not recognized.' }
    Remove-Item -LiteralPath (Join-Path $vendor 'cublas64_12.dll')
    if (Test-QwenUpstreamFiles -BackendDirectory $backend -VendorDirectory $vendor) { throw 'Missing runtime DLL was accepted.' }
    [IO.File]::WriteAllText((Join-Path $vendor 'cublas64_12.dll'),'test')

    $hashFile = Join-Path $temp 'asset.zip'
    [IO.File]::WriteAllText($hashFile,'known bytes')
    $hash = (Get-FileHash -LiteralPath $hashFile -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-QwenUpstreamArchiveHash -Path $hashFile -Expected $hash
    $hashRejected = $false
    try { Assert-QwenUpstreamArchiveHash -Path $hashFile -Expected ('0' * 64) } catch { $hashRejected = $true }
    if (-not $hashRejected) { throw 'A mismatched archive hash was accepted.' }

    $config = @{
        UpstreamMinimumLlamaCppBuild = 13145
        UpstreamExpectedCommit = $script:QwenUpstreamRelease.Commit
        VisionProjector = 'mmproj.gguf'
    }
    $paths = [pscustomobject]@{
        ProjectRoot = $temp
        BackendDirectory = $backend
        VendorDirectory = $vendor
    }
    Install-QwenUpstreamBackend -Config $config -Paths $paths
    if ($script:ContractCalls -ne 1 -or $script:DownloadCalls -ne 0) {
        throw "Idempotent install did not verify-and-skip: contract=$script:ContractCalls downloads=$script:DownloadCalls"
    }

    Write-Host 'Upstream installer self-test PASS (SHA256, file completeness, idempotent skip).' -ForegroundColor Green
} finally {
    Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
}
