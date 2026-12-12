$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\..\core\common.ps1')
$lm = Get-QwenConfig -BackendId lmstudio
$upstream = Get-QwenConfig -BackendId upstream
$shared = @('ContextSize','BatchSize','UBatchSize','Threads','Parallel','CacheTypeK','CacheTypeV',
    'LoadMode','LazyMode','FitMode','GpuLayers','MtpDraftNMax','VisionProjector','UseApiKey','ApiKeyFile')
foreach ($key in $shared) {
    if ([string]$lm[$key] -cne [string]$upstream[$key]) { throw "Backend selection changed shared setting $key." }
}
$base = 'C:\Users\test\.lmstudio\extensions\backends\vendor;C:\Users\test\.lmstudio\bin;C:\Windows\System32'
$path = Get-QwenBackendProcessPath -Config $upstream -Paths (Get-QwenPaths $upstream) -BasePath $base
if ($path -match '(?i)\.lmstudio\\(extensions\\backends|bin)') { throw 'LM Studio DLL paths leaked into upstream process PATH.' }
if ($path -notmatch '(?i)backends\\upstream\\b13145-efa8709\\cudart' -or $path -notmatch 'C:\\Windows\\System32') {
    throw 'Upstream CUDA DLL directory or base system PATH is missing.'
}
if ($lm.BackendId -eq $upstream.BackendId -or $lm.BackendDirectory -eq $upstream.BackendDirectory) {
    throw 'Backend identifiers or executable roots are not independent.'
}
$lmPaths = Get-QwenPaths -Config $lm
$upstreamPaths = Get-QwenPaths -Config $upstream
$lmProcess = [pscustomobject]@{ ExecutablePath=$lmPaths.Server; CommandLine="`"$($lmPaths.Server)`" --model `"$($lmPaths.Shard1)`"" }
$upstreamProcess = [pscustomobject]@{ ExecutablePath=$upstreamPaths.Server; CommandLine="`"$($upstreamPaths.Server)`" --model `"$($upstreamPaths.Shard1)`"" }
if ((Get-QwenBackendNameForProcess $lmProcess) -ne 'LM Studio' -or
    (Get-QwenBackendNameForProcess $upstreamProcess) -ne 'Upstream llama.cpp') {
    throw 'Runtime backend identification does not match the process executable.'
}
$configTestRoot = Join-Path ([IO.Path]::GetTempPath()) ('qwen-config-switch-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $configTestRoot | Out-Null
try {
    $configPath = Join-Path $configTestRoot 'qwen4.psd1'
    $originalText = "`r`n@{`r`n    # Keep this comment and blank line.`r`n`r`n    ActiveBackend = `"lmstudio`"`r`n    ContextSize = 131072`r`n}`r`n"
    [IO.File]::WriteAllText($configPath,$originalText,(New-Object Text.UTF8Encoding($true)))
    $originalBytes = [IO.File]::ReadAllBytes($configPath)
    Set-QwenActiveBackendInFile -Path $configPath -BackendId upstream
    $expectedText = $originalText.Replace('ActiveBackend = "lmstudio"','ActiveBackend = "upstream"')
    $actualText = [IO.File]::ReadAllText($configPath)
    if ($actualText -cne $expectedText) { throw 'Backend update changed bytes outside the ActiveBackend value or altered newlines.' }
    Set-QwenActiveBackendInFile -Path $configPath -BackendId lmstudio
    if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($configPath)) -cne [Convert]::ToBase64String($originalBytes)) {
        throw 'Backend update round-trip did not preserve the original config bytes.'
    }
    Restore-QwenConfigSnapshot -Path $configPath -Bytes $originalBytes
} finally { Remove-Item -LiteralPath $configTestRoot -Recurse -Force -ErrorAction SilentlyContinue }
Write-Host 'Backend config and selection self-test PASS (shared profile, isolated DLL PATH, exact config round-trip).' -ForegroundColor Green
