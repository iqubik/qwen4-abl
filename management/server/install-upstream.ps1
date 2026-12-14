$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\core\common.ps1')
. (Join-Path $PSScriptRoot '..\..\core\backend_preflight.ps1')

$script:QwenUpstreamRelease = @{
    Tag = 'b13145'
    Directory = 'b13145-efa8709'
    Commit = 'efa8709c5421c9c9303aeab8e3a30efa5534c118'
    Binary = 'llama-b13145-bin-win-cuda-12.4-x64.zip'
    BinarySha256 = '6f442388f1c6c97cebe249298d46b9b3dd34314b48532a1a2ab3c569b2c8d5ed'
    Cuda = 'cudart-llama-bin-win-cuda-12.4-x64.zip'
    CudaSha256 = '8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6'
}

function Test-QwenUpstreamFiles {
    param([string]$BackendDirectory, [string]$VendorDirectory)
    $required = @(
        (Join-Path $BackendDirectory 'llama-server.exe'),
        (Join-Path $BackendDirectory 'llama-server-impl.dll'),
        (Join-Path $BackendDirectory 'llama.dll'),
        (Join-Path $BackendDirectory 'ggml.dll'),
        (Join-Path $BackendDirectory 'ggml-base.dll'),
        (Join-Path $BackendDirectory 'ggml-cuda.dll'),
        (Join-Path $VendorDirectory 'cublas64_12.dll'),
        (Join-Path $VendorDirectory 'cublasLt64_12.dll'),
        (Join-Path $VendorDirectory 'cudart64_12.dll'),
        (Join-Path $BackendDirectory 'BUILD_INFO.txt')
    )
    foreach ($path in $required) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
    }
    $info = Get-Content -LiteralPath (Join-Path $BackendDirectory 'BUILD_INFO.txt') -Raw
    return ($info.Contains("Tag commit: $($script:QwenUpstreamRelease.Commit)") -and
        $info.Contains("Binary archive SHA256: $($script:QwenUpstreamRelease.BinarySha256)") -and
        $info.Contains("CUDA DLL archive SHA256: $($script:QwenUpstreamRelease.CudaSha256)"))
}

function Assert-QwenUpstreamContract {
    param([hashtable]$Config, [string]$BackendDirectory, [string]$VendorDirectory)
    $oldPath = $env:PATH
    try {
        $probePaths = [pscustomobject]@{ BackendDirectory = $BackendDirectory; VendorDirectory = $VendorDirectory }
        $env:PATH = Get-QwenBackendProcessPath -Config $Config -Paths $probePaths
        $exe = Join-Path $BackendDirectory 'llama-server.exe'
        $version = Invoke-QwenNativeProcess -Executable $exe -Arguments @('--version')
        $help = Invoke-QwenNativeProcess -Executable $exe -Arguments @('--help')
        if ($version.ExitCode -ne 0 -or $help.ExitCode -ne 0) { throw 'llama-server --version/--help failed to load.' }
        $null = Assert-QwenBackendPreflightContract -VersionText ($version.StdOut + "`n" + $version.StdErr) `
            -HelpText ($help.StdOut + "`n" + $help.StdErr) -MinimumBuild ([int]$Config.UpstreamMinimumLlamaCppBuild) `
            -ExpectedCommit ([string]$Config.UpstreamExpectedCommit) -EnableVision:([bool]$Config.VisionProjector) -EnableMtp
    } finally { $env:PATH = $oldPath }
}

function Test-QwenUpstreamInstalled {
    param([hashtable]$Config, [string]$BackendDirectory, [string]$VendorDirectory)
    if (-not (Test-QwenUpstreamFiles -BackendDirectory $BackendDirectory -VendorDirectory $VendorDirectory)) { return $false }
    try {
        Assert-QwenUpstreamContract -Config $Config -BackendDirectory $BackendDirectory -VendorDirectory $VendorDirectory
        return $true
    } catch { return $false }
}

function Save-QwenUpstreamAsset {
    param([string]$Name, [string]$Destination)
    $url = "https://github.com/ggml-org/llama.cpp/releases/download/$($script:QwenUpstreamRelease.Tag)/$Name"
    Write-QwenConsoleLine "Загрузка $Name ..."
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $Destination
}

function Get-QwenUpstreamArchiveRoot {
    param([string]$ExtractionDirectory, [string]$RequiredFile)
    $matches = @(Get-ChildItem -LiteralPath $ExtractionDirectory -Filter $RequiredFile -File -Recurse)
    if ($matches.Count -ne 1) { throw "В официальном архиве ожидался один файл $RequiredFile, найдено: $($matches.Count)." }
    return $matches[0].DirectoryName
}

function Assert-QwenUpstreamArchiveHash {
    param([string]$Path, [string]$Expected)
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -cne $Expected) { throw "SHA256 не совпал для $(Split-Path -Leaf $Path): $actual" }
}

function Install-QwenUpstreamBackend {
    param([hashtable]$Config, [pscustomobject]$Paths)
    $root = [IO.Path]::GetFullPath((Join-Path $Paths.ProjectRoot ('backends\upstream\' + $script:QwenUpstreamRelease.Directory)))
    $vendor = Join-Path $root 'cudart'
    if ([IO.Path]::GetFullPath($Paths.BackendDirectory) -ine $root -or [IO.Path]::GetFullPath($Paths.VendorDirectory) -ine [IO.Path]::GetFullPath($vendor)) {
        throw "Upstream config paths must point to the managed release directory $root and its cudart folder."
    }
    if ($Config.UpstreamMinimumLlamaCppBuild -ne 13145 -or $Config.UpstreamExpectedCommit -ne $script:QwenUpstreamRelease.Commit) {
        throw 'Configured upstream version does not match the pinned and verified release b13145.'
    }
    if (Test-QwenUpstreamInstalled -Config $Config -BackendDirectory $root -VendorDirectory $vendor) {
        Write-QwenConsoleLine 'Upstream b13145 уже установлен и прошёл проверку. Загрузка не нужна.'
        return
    }

    $running = @(Get-CimInstance Win32_Process -Filter "Name = 'llama-server.exe'" -ErrorAction Stop |
        Where-Object { [string]::Equals([string]$_.ExecutablePath, (Join-Path $root 'llama-server.exe'), [StringComparison]::OrdinalIgnoreCase) })
    if ($running.Count -gt 0) { throw 'Upstream запущен, но проверка установки не прошла; отказ от изменения используемых файлов.' }

    $parent = Split-Path -Parent $root
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $stage = Join-Path $parent ('.install-' + [guid]::NewGuid().ToString('N'))
    $backup = $root + '.rollback-' + [guid]::NewGuid().ToString('N')
    $movedOld = $false
    $installed = $false
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {
        $binaryZip = Join-Path $stage $script:QwenUpstreamRelease.Binary
        $cudaZip = Join-Path $stage $script:QwenUpstreamRelease.Cuda
        Save-QwenUpstreamAsset -Name $script:QwenUpstreamRelease.Binary -Destination $binaryZip
        Save-QwenUpstreamAsset -Name $script:QwenUpstreamRelease.Cuda -Destination $cudaZip
        Assert-QwenUpstreamArchiveHash -Path $binaryZip -Expected $script:QwenUpstreamRelease.BinarySha256
        Assert-QwenUpstreamArchiveHash -Path $cudaZip -Expected $script:QwenUpstreamRelease.CudaSha256

        $binaryExtract = Join-Path $stage 'binary'
        $cudaExtract = Join-Path $stage 'cuda'
        Expand-Archive -LiteralPath $binaryZip -DestinationPath $binaryExtract
        Expand-Archive -LiteralPath $cudaZip -DestinationPath $cudaExtract
        $binaryRoot = Get-QwenUpstreamArchiveRoot -ExtractionDirectory $binaryExtract -RequiredFile 'llama-server.exe'
        $cudaRoot = Get-QwenUpstreamArchiveRoot -ExtractionDirectory $cudaExtract -RequiredFile 'cublas64_12.dll'
        foreach ($required in @('llama-server-impl.dll','llama.dll','ggml.dll','ggml-base.dll','ggml-cuda.dll')) {
            if (-not (Test-Path -LiteralPath (Join-Path $binaryRoot $required) -PathType Leaf)) { throw "В бинарном архиве нет $required." }
        }
        foreach ($required in @('cublasLt64_12.dll','cudart64_12.dll')) {
            if (-not (Test-Path -LiteralPath (Join-Path $cudaRoot $required) -PathType Leaf)) { throw "В CUDA архиве нет $required." }
        }

        $stagedRoot = Join-Path $stage 'install'
        New-Item -ItemType Directory -Path $stagedRoot | Out-Null
        Get-ChildItem -LiteralPath $binaryRoot -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $stagedRoot -Recurse
        }
        $stagedVendor = Join-Path $stagedRoot 'cudart'
        New-Item -ItemType Directory -Path $stagedVendor | Out-Null
        $cudaDlls = @(Get-ChildItem -LiteralPath $cudaRoot -Filter '*.dll' -File)
        if ($cudaDlls.Count -lt 3) { throw 'CUDA архив содержит слишком мало DLL.' }
        if (@($cudaDlls | Group-Object Name | Where-Object { $_.Count -gt 1 }).Count -gt 0) {
            throw 'CUDA архив содержит повторяющиеся имена DLL; безопасная установка невозможна.'
        }
        foreach ($dll in $cudaDlls) { Copy-Item -LiteralPath $dll.FullName -Destination (Join-Path $stagedVendor $dll.Name) }
        $buildInfo = @(
            "Source: https://github.com/ggml-org/llama.cpp/releases/tag/$($script:QwenUpstreamRelease.Tag)"
            "Tag commit: $($script:QwenUpstreamRelease.Commit)"
            'Built from official Windows x64 CUDA 12.4 release assets; not locally compiled.'
            "Binary archive SHA256: $($script:QwenUpstreamRelease.BinarySha256)"
            "CUDA DLL archive SHA256: $($script:QwenUpstreamRelease.CudaSha256)"
            'CUDA 13 was not used. GTX 1080 Ti target: Pascal SM 6.1.'
        ) -join "`r`n"
        [IO.File]::WriteAllText((Join-Path $stagedRoot 'BUILD_INFO.txt'), $buildInfo + "`r`n", (New-Object Text.UTF8Encoding($false)))
        if (-not (Test-QwenUpstreamFiles -BackendDirectory $stagedRoot -VendorDirectory $stagedVendor)) { throw 'Staged release is incomplete.' }
        Assert-QwenUpstreamContract -Config $Config -BackendDirectory $stagedRoot -VendorDirectory $stagedVendor

        if (Test-Path -LiteralPath $root) { Move-Item -LiteralPath $root -Destination $backup; $movedOld = $true }
        Move-Item -LiteralPath $stagedRoot -Destination $root
        $installed = $true
        Assert-QwenUpstreamContract -Config $Config -BackendDirectory $root -VendorDirectory $vendor
        Write-QwenConsoleLine 'Upstream b13145 скачан, SHA256 сверены, preflight успешен.'
    } catch {
        $failure = $_.Exception.Message
        if ($installed -and (Test-Path -LiteralPath $root)) { Remove-Item -LiteralPath $root -Recurse -Force }
        if ($movedOld -and (Test-Path -LiteralPath $backup)) { Move-Item -LiteralPath $backup -Destination $root }
        throw "Установка upstream не завершена: $failure"
    } finally {
        if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    }
    if ($movedOld -and (Test-Path -LiteralPath $backup)) {
        Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    . (Join-Path $PSScriptRoot '..\..\core\lifecycle.ps1')
    $lease = Open-QwenLifecycleLease
    try {
        $config = Get-QwenConfig -BackendId upstream
        $paths = Get-QwenPaths -Config $config
        Install-QwenUpstreamBackend -Config $config -Paths $paths
    } finally { $lease.Handle.Dispose() }
}
