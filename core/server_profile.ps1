# Read only the explicit, allowlisted llama-server launch options.
# Missing options are not inferred from config or presumed backend defaults.
function Get-QwenLaunchProfile {
    param([AllowEmptyString()][string]$CommandLine)

    $options = @{
        '--alias'='Alias'; '--host'='HostAddress'; '--port'='Port'
        '--ctx-size'='Context'; '-c'='Context'
        '--batch-size'='Batch'; '-b'='Batch'
        '--ubatch-size'='UBatch'; '-ub'='UBatch'
        '--threads'='Threads'; '-t'='Threads'
        '--threads-batch'='ThreadsBatch'; '-tb'='ThreadsBatch'
        '--cache-type-k'='CacheK'; '-ctk'='CacheK'
        '--cache-type-v'='CacheV'; '-ctv'='CacheV'
        '--flash-attn'='Flash'; '-fa'='Flash'
        '--fit'='Fit'; '--fit-target'='FitTarget'
        '--load-mode'='LoadMode'; '--lazy-mode'='LazyMode'
        '--parallel'='Parallel'; '-np'='Parallel'
        '--gpu-layers'='GpuLayers'; '--n-gpu-layers'='GpuLayers'; '-ngl'='GpuLayers'
        '--spec-type'='SpecType'; '--spec-draft-n-max'='MtpDraftMax'
        '--moe-cache-mib'='MoeCache'; '--n-cpu-moe'='CpuMoe'
    }
    $numeric = @('Port','Context','Batch','UBatch','Threads','ThreadsBatch','FitTarget','Parallel','MtpDraftMax','MoeCache','CpuMoe')
    $profile = [ordered]@{ LoraEnabled = $false; CommandLineAvailable = -not [string]::IsNullOrWhiteSpace($CommandLine) }
    foreach ($field in @($options.Values | Sort-Object -Unique)) {
        $profile[$field] = if ($profile.CommandLineAvailable) { 'not set' } else { 'unknown' }
    }
    if (-not $profile.CommandLineAvailable) { return [pscustomobject]$profile }

    # Разбираем аргументы по Windows-грамматике, как и проверка владельца.
    # Текст внутри кавычек, в том числе похожий на флаг, остаётся значением.
    if (-not (Get-Command Split-QwenWindowsCommandLine -CommandType Function -ErrorAction SilentlyContinue)) {
        . (Join-Path $PSScriptRoot 'common.ps1')
    }
    try { $tokens = @(Split-QwenWindowsCommandLine -CommandLine $CommandLine) }
    catch {
        $profile.CommandLineAvailable = $false
        foreach ($field in @($options.Values | Sort-Object -Unique)) { $profile[$field] = 'unknown' }
        return [pscustomobject]$profile
    }
    for ($i = 1; $i -lt $tokens.Count; $i++) {
        $token = $tokens[$i]
        $parts = $token -split '=', 2
        $option = $parts[0]
        # Never inspect/print API credentials or paths as profile values.
        if ($option -eq '--lora') { $profile.LoraEnabled = $true }
        if ($option -in @('--lora','--api-key','--api-key-file','--model','-m','--mmproj','--chat-template','--chat-template-file','--override-tensor','-ot')) {
            if ($parts.Count -eq 1 -and $i + 1 -lt $tokens.Count) { $i++ }
            continue
        }
        if (-not $options.ContainsKey($option)) { continue }
        $field = $options[$option]
        $value = ''
        if ($parts.Count -eq 2) { $value = $parts[1] }
        elseif ($i + 1 -lt $tokens.Count -and $tokens[$i+1] -notmatch '^--') { $i++; $value = $tokens[$i] }
        # Only bounded, simple values are displayed; never print the raw command line.
        if ($field -in $numeric) {
            if ($value -match '^\d{1,10}$') { $profile[$field] = $value } else { $profile[$field] = 'unknown' }
        } elseif ($field -eq 'HostAddress') {
            if ($value -match '^[a-zA-Z0-9.:\-]{1,253}$') { $profile[$field] = $value } else { $profile[$field] = 'unknown' }
        } elseif ($value -match '^[a-zA-Z0-9_./:+\-]{1,128}$' -and -not $value.StartsWith('--')) {
            $profile[$field] = $value
        } else { $profile[$field] = 'unknown' }
    }
    return [pscustomobject]$profile
}
