Set-StrictMode -Version Latest

# common.ps1 lives in <project>\core. All relative paths are resolved from the
# project root, never from whichever functional folder launched the script.
$script:Qwen4ProjectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))

function Test-QwenConsoleColor {
    param([bool]$OutputRedirected = [Console]::IsOutputRedirected, [bool]$NoColor = (Test-Path Env:NO_COLOR))
    return (-not $OutputRedirected -and -not $NoColor)
}

function Get-QwenConsoleHighlight {
    param([AllowEmptyString()][string]$Line)
    # Match only known, human-facing labels/values. Paths, JSON, server payloads
    # and lines that merely contain a status word are not reformatted.
    $colors = @{
        PASS='Green'; OK='Green'; READY='Green'; VERIFIED='Green'; DOWNLOADED='Green'
        UPDATED='Green'; MATCH='Green'; IN_SYNC='Green'; UNINSTALLED='Green'; 'UP TO DATE'='Green'
        FAIL='Red'; ERROR='Red'; FAILED='Red'; FATAL='Red'; unreachable='Red'
        WARN='Yellow'; WARNING='Yellow'; SKIP='Yellow'; UNVERIFIED='Yellow'
        INCOMPLETE='Yellow'; BLOCKED='Yellow'; TIMEOUT='Yellow'; DIFFERENT='Yellow'; DRIFT='Yellow'
        INFO='Cyan'; CHANGED='Cyan'; 'DRY RUN ONLY'='Cyan'; DRY_RUN='Cyan'; 'not set'='DarkGray'
    }
    $match = [regex]::Match($Line, '^\s*(?:\[\d{4}-\d{2}-\d{2}[T ][0-9:.+Z-]+\]\s+)?(?<tag>\[(?<key>[A-Za-z_ ]+?)(?: \(check mode(?:, not written)?\))?\]|(?<key>ERROR|FAIL|WARNING):)')
    if (-not $match.Success) {
        $match = [regex]::Match($Line, '^\s*(?:Health\s*:|Optimization experiment:|Backend preflight:|Decision:|chat:\s*)\s*(?<tag>(?<key>[A-Za-z_]+))(?=$|\s|[.,;])')
    }
    if ($match.Success -and $colors.ContainsKey($match.Groups['key'].Value)) {
        $part = $match.Groups['tag']
        return [pscustomobject]@{Start=$part.Index; Length=$part.Length; Color=$colors[$match.Groups['key'].Value]}
    }
    $match = [regex]::Match($Line, '^\s*(?:\[\d{4}-\d{2}-\d{2}[T ][0-9:.+Z-]+\]\s+)?(?<tag>\[\d+/\d+\]|={3,} [^\r\n]+? ={3,}|DRY RUN ONLY|(?:Starting Qwen4|Running a short text-generation smoke test|Checking health|Checking model inventory|Sending a (?:short text-generation|required tool-call) request)\.\.\.|(?:Final plan|Stage|Cases|Run directory|V4 screening cases|V4 combination-screen cases|Matched ABBA validation cases|Matrix output|Results ZIP|Completed cases|Выбран backend):|Загрузка\b|(?<ready>Server is READY|Inference smoke PASS|Tool API smoke test PASS|Text API (?:smoke test completed|contract self-test PASS)|PASS(?= —)|Upstream b13145 (?:уже установлен|скачан)|A new API key was generated|Latest timing pair saved|Capture complete|Benchmark complete|Qwen4 fixed-128K optimization matrix launched)|(?<fail>Server did not become ready|Server started and API readiness passed, but inference smoke failed|llama-server exited with code|Matrix runner exited during startup|Error:)|(?<warn>Matrix incomplete|Stopped safely:|Launcher has not confirmed exit:|Текущий сервер будет перезапущен|The previous key must no longer be used|Interrupted\.)|(?<inactive>Qwen4 Abliterated server is not running))')
    if ($match.Success) {
        $part = $match.Groups['tag']
        $color = if ($match.Groups['ready'].Success) { 'Green' } elseif ($match.Groups['fail'].Success) { 'Red' } elseif ($match.Groups['warn'].Success) { 'Yellow' } elseif ($match.Groups['inactive'].Success) { 'DarkGray' } else { 'Cyan' }
        return [pscustomobject]@{Start=$part.Index; Length=$part.Length; Color=$color}
    }
    $match = [regex]::Match($Line, '^\s*(?:\[\d{4}-\d{2}-\d{2}[T ][0-9:.+Z-]+\]\s+)?[A-Za-z0-9_.-]+:\s+(?<value>PASS|FAIL|ERROR|INCOMPLETE|BLOCKED)(?=\s|$)')
    if ($match.Success) {
        $part = $match.Groups['value']
        return [pscustomobject]@{Start=$part.Index; Length=$part.Length; Color=$colors[$part.Value]}
    }
    $match = [regex]::Match($Line, ': \d+ characters; \d+ answers; (?<tag>tokens unmeasured)$')
    if ($match.Success) {
        $part = $match.Groups['tag']
        return [pscustomobject]@{Start=$part.Index; Length=$part.Length; Color='Yellow'}
    }
    $match = [regex]::Match($Line, '^\s*(?:context|KV|batch|threads(?:-batch)?|fit|endpoint|prefill|decode|candidate KV|prompt tokens|rollback|MTP|LaunchCtx|LaunchBatch|LaunchUBatch|SlotContext|LaunchCacheK|LaunchCacheV|Model|provider|PID)\s*:\s*(?<tag>[^\r\n]+)$', 'IgnoreCase')
    if ($match.Success) {
        $part = $match.Groups['tag']
        $color = if ($part.Value -in @('not set','OFF','backend default')) { 'DarkGray' }
                 elseif ($Line -match '^\s*MTP\s*:' -and $part.Value -match '^ON\b') { 'Yellow' }
                 else { 'Cyan' }
        return [pscustomobject]@{Start=$part.Index; Length=$part.Length; Color=$color}
    }
}

function Write-QwenConsoleLine {
    param([AllowEmptyString()][string]$Line, [bool]$UseColor = (Test-QwenConsoleColor))
    $span = if ($UseColor) { Get-QwenConsoleHighlight $Line } else { $null }
    if (-not $span) { Write-Host $Line; return }
    if ($span.Start -gt 0) { Write-Host -NoNewline $Line.Substring(0,$span.Start) }
    Write-Host -NoNewline $Line.Substring($span.Start,$span.Length) -ForegroundColor $span.Color
    Write-Host $Line.Substring($span.Start + $span.Length)
}

function Get-QwenConfigPath {
    return (Join-Path $script:Qwen4ProjectRoot 'config\qwen4.psd1')
}

function Get-QwenConfig {
    param([ValidateSet('lmstudio','upstream')][string]$BackendId = '')
    $path = Get-QwenConfigPath
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Config not found: $path"
    }
    $config = Import-PowerShellDataFile -LiteralPath $path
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
    $BackendId = $BackendId.ToLowerInvariant()
    $config.BackendId = $BackendId
    $config.BackendName = if ($BackendId -eq 'lmstudio') { 'LM Studio' } else { 'Upstream llama.cpp' }
    $config.BackendDirectory = $config[$prefix + 'BackendDirectory']
    $config.CudaVendorDirectory = $config[$prefix + 'CudaVendorDirectory']
    $config.MinimumLlamaCppBuild = [int]$config[$prefix + 'MinimumLlamaCppBuild']
    $config.ExpectedBackendCommit = [string]$config[$prefix + 'ExpectedCommit']
    return $config
}

function Get-QwenEffectiveFitTarget {
    param([int]$FitTarget = 0)
    if ($FitTarget -gt 0) { return $FitTarget }
    return 1024
}

function Set-QwenActiveBackend {
    param([Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$BackendId)
    $path = Join-Path $script:Qwen4ProjectRoot 'config\qwen4.psd1'
    Set-QwenActiveBackendInFile -Path $path -BackendId $BackendId
}

function Get-QwenBackendSelectorBytes {
    param([Parameter(Mandatory)][byte[]]$Bytes, [Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$BackendId)
    $BackendId = $BackendId.ToLowerInvariant()
    $hasBom = $Bytes.Length -ge 3 -and $Bytes[0] -eq 0xEF -and $Bytes[1] -eq 0xBB -and $Bytes[2] -eq 0xBF
    $encoding = [Text.UTF8Encoding]::new($hasBom, $true)
    $offset = if ($hasBom) { 3 } else { 0 }
    $content = $encoding.GetString($Bytes, $offset, $Bytes.Length - $offset)
    $pattern = '(?im)^([ \t]*ActiveBackend[ \t]*=[ \t]*)(["''])(?:lmstudio|upstream)\2([ \t]*(?:;[ \t]*)?(?:#[^\r\n]*)?\r?)$'
    $matches = [regex]::Matches($content, $pattern)
    if ($matches.Count -ne 1) { throw 'Config must contain exactly one valid ActiveBackend selector on its own line.' }
    # Строка в блочном комментарии, here-string или вложенной таблице не выбирает backend.
    # Сверяем позицию литерала именно с ключом корневой таблицы PSD1 до остановки сервера.
    $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseInput($content,[ref]$null,[ref]$errors)
    $statements = $ast.EndBlock.Statements
    if ($errors -or $statements.Count -ne 1 -or $statements[0] -isnot [Management.Automation.Language.PipelineAst] -or
        $statements[0].PipelineElements.Count -ne 1 -or
        $statements[0].PipelineElements[0] -isnot [Management.Automation.Language.CommandExpressionAst] -or
        $statements[0].PipelineElements[0].Expression -isnot [Management.Automation.Language.HashtableAst]) {
        throw 'Expected a single root hashtable in the backend configuration.'
    }
    $selector = @($statements[0].PipelineElements[0].Expression.KeyValuePairs | Where-Object {
        $_.Item1 -is [Management.Automation.Language.StringConstantExpressionAst] -and $_.Item1.Value -eq 'ActiveBackend'
    })
    if ($selector.Count -ne 1 -or $selector[0].Item2.Extent.StartOffset -ne $matches[0].Groups[2].Index) {
        throw 'ActiveBackend must be a real top-level configuration setting.'
    }
    $updated = [regex]::Replace($content, $pattern, [System.Text.RegularExpressions.MatchEvaluator]{
        param($match)
        return $match.Groups[1].Value + $match.Groups[2].Value + $BackendId +
            $match.Groups[2].Value + $match.Groups[3].Value
    }, 1)
    [byte[]]$newBytes = $encoding.GetBytes($updated)
    if ($hasBom) { $newBytes = [byte[]](@($encoding.GetPreamble()) + @($newBytes)) }
    return ,$newBytes
}

function Test-QwenSameConfigBytes {
    param([byte[]]$Left,[byte[]]$Right)
    return ([Convert]::ToBase64String($Left) -ceq [Convert]::ToBase64String($Right))
}

function Set-QwenActiveBackendInFile {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][ValidateSet('lmstudio','upstream')][string]$BackendId,
          [byte[]]$ExpectedBytes)
    $bytes = [IO.File]::ReadAllBytes($Path)
    if ($PSBoundParameters.ContainsKey('ExpectedBytes') -and -not (Test-QwenSameConfigBytes $bytes $ExpectedBytes)) {
        throw 'Config changed after backend switch preflight; external edit preserved.'
    }
    $updatedBytes = Get-QwenBackendSelectorBytes -Bytes $bytes -BackendId $BackendId
    Write-QwenConfigAtomically -Path $Path -Bytes $updatedBytes -ExpectedBytes $bytes
    $verified = Import-PowerShellDataFile -LiteralPath $Path
    if (-not $verified.ContainsKey('ActiveBackend') -or $verified.ActiveBackend -ne $BackendId) {
        throw 'Config selector verification failed after atomic write.'
    }
}

function Write-QwenConfigAtomically {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][byte[]]$Bytes, [byte[]]$ExpectedBytes)
    $directory = Split-Path -Parent $Path
    $temp = Join-Path $directory ('.qwen-config-' + [guid]::NewGuid().ToString('N') + '.tmp')
    $backup = $temp + '.bak'
    try {
        [IO.File]::WriteAllBytes($temp, $Bytes)
        if ($PSBoundParameters.ContainsKey('ExpectedBytes') -and
            -not (Test-QwenSameConfigBytes ([IO.File]::ReadAllBytes($Path)) $ExpectedBytes)) {
            throw 'Config changed during atomic update; external edit preserved.'
        }
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temp, $Path, $backup) }
        else { [IO.File]::Move($temp, $Path) }
    } finally {
        if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) }
        if ([IO.File]::Exists($backup)) { [IO.File]::Delete($backup) }
    }
}

function Restore-QwenConfigSnapshot {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][byte[]]$Bytes, [byte[]]$ExpectedBytes)
    if ($PSBoundParameters.ContainsKey('ExpectedBytes')) {
        Write-QwenConfigAtomically -Path $Path -Bytes $Bytes -ExpectedBytes $ExpectedBytes
    } else { Write-QwenConfigAtomically -Path $Path -Bytes $Bytes }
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

function Get-QwenVisionPath {
    param([System.Collections.IDictionary]$Config)
    $path = Resolve-QwenPath $Config['VisionProjector']
    if ($path -and -not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw "Configured vision projector not found: $path"
    }
    return $path
}

function Get-QwenLoraArguments {
    param([hashtable]$Config)

    if ($Config.BackendId -ne 'upstream' -or -not $Config['UpstreamLora']) { return }
    $adapter = Resolve-QwenPath $Config['UpstreamLora']
    if (-not (Test-Path -LiteralPath $adapter -PathType Leaf)) {
        throw "Configured Upstream LoRA file not found: $adapter"
    }
    $presets = Get-Content -LiteralPath (Join-Path $script:Qwen4ProjectRoot 'config/lora-sampling.json') -Raw | ConvertFrom-Json
    # --lora uses scale 1.0.
    '--lora', ('"{0}"' -f $adapter)
    foreach ($setting in $presets.thinking.PSObject.Properties) {
        if ($setting.Name -eq 'temperature') { '--temp' }
        else { '--' + $setting.Name.Replace('_', '-') }
        ([IFormattable]$setting.Value).ToString($null, [Globalization.CultureInfo]::InvariantCulture)
    }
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
        $key = [IO.File]::ReadAllText($Paths.KeyFile).Trim()
        if (-not [string]::IsNullOrWhiteSpace($key)) {
            [Environment]::SetEnvironmentVariable($Config.ApiKeyEnvironmentVariable, $key, "Process")
            return $key
        }
    }

    if (-not $Create) { return "" }

    New-Item -ItemType Directory -Force -Path ([IO.Path]::GetDirectoryName($Paths.KeyFile)) | Out-Null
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

function Split-QwenWindowsCommandLine {
    param([AllowEmptyString()][string]$CommandLine)

    # Microsoft C/C++ argv rules: space/tab delimit arguments; backslashes only
    # escape quotes. Reject malformed or noncanonical argv[0] rather than guess.
    if ([string]::IsNullOrWhiteSpace($CommandLine) -or $CommandLine -match '[\x00-\x08\x0A-\x1F\x7F]') {
        throw 'Missing or invalid Windows command line.'
    }
    $program = [regex]::Match($CommandLine, '^(?:"[^"]+"|[^" \t]+)(?=[ \t]|$)')
    if (-not $program.Success -or [string]::IsNullOrWhiteSpace($program.Value.Trim('"'))) { throw 'Ambiguous Windows program name.' }
    $tokens = New-Object 'System.Collections.Generic.List[string]'
    $tokens.Add($program.Value.Trim('"'))
    $i = $program.Length
    while ($i -lt $CommandLine.Length) {
        while ($i -lt $CommandLine.Length -and ($CommandLine[$i] -eq ' ' -or $CommandLine[$i] -eq "`t")) { $i++ }
        if ($i -ge $CommandLine.Length) { break }
        $value = New-Object System.Text.StringBuilder
        $quoted = $false
        while ($i -lt $CommandLine.Length) {
            $ch = $CommandLine[$i]
            if (-not $quoted -and ($ch -eq ' ' -or $ch -eq "`t")) { break }
            $slashes = 0
            while ($i -lt $CommandLine.Length -and $CommandLine[$i] -eq '\') { $slashes++; $i++ }
            if ($i -lt $CommandLine.Length -and $CommandLine[$i] -eq '"') {
                [void]$value.Append([char]'\', [int][Math]::Floor($slashes / 2))
                if (($slashes % 2) -eq 1) {
                    [void]$value.Append('"')
                } else {
                    # Reject adjacent structural quotes inside a quoted argument:
                    # different Windows runtime parsers can disagree on this form.
                    if ($quoted -and $i + 1 -lt $CommandLine.Length -and $CommandLine[$i + 1] -eq '"') {
                        throw 'Ambiguous adjacent Windows quotes.'
                    }
                    $quoted = -not $quoted
                }
                $i++
                continue
            }
            [void]$value.Append([char]'\', $slashes)
            if ($i -ge $CommandLine.Length) { break }
            if (-not $quoted -and ($CommandLine[$i] -eq ' ' -or $CommandLine[$i] -eq "`t")) { break }
            [void]$value.Append($CommandLine[$i]); $i++
        }
        if ($quoted) { throw 'Unterminated Windows argument.' }
        $tokens.Add($value.ToString())
    }
    return $tokens.ToArray()
}

function Get-QwenLaunchIdentity {
    param([AllowEmptyString()][string]$CommandLine)

    try { $tokens = @(Split-QwenWindowsCommandLine -CommandLine $CommandLine) }
    catch { return $null }

    # Ownership is only claimed for the argument grammar of our launcher.
    # Unknown options/arity and duplicate identity options fail closed. In
    # particular, an option-looking value cannot become another option.
    $valueOptions = @('--model','-m','--port','--alias','--host','--fit','--fit-target',
        '--load-mode','--lazy-mode','--ctx-size','--cache-type-k','--cache-type-v',
        '--flash-attn','--batch-size','--ubatch-size','--threads','--threads-batch',
        '--parallel','--api-key-file','--lora','--mmproj','--spec-type','--spec-draft-n-max',
        '--temp','--top-p','--top-k','--min-p','--presence-penalty','--repeat-penalty')
    $switchOptions = @('--no-webui','--jinja','--no-mmproj-offload','--verbose')
    $model = $null
    $port = $null
    $keyFile = $null
    for ($i = 1; $i -lt $tokens.Count; $i++) {
        $option = $tokens[$i]
        if ($option -cin $switchOptions) { continue }
        if ($option -cnotin $valueOptions -or $i + 1 -ge $tokens.Count) { return $null }
        $value = $tokens[++$i]
        if ([string]::IsNullOrWhiteSpace($value) -or $value.StartsWith('-')) { return $null }
        if ($option -cin @('--model','-m')) {
            if ($null -ne $model) { return $null }
            $model = $value
        } elseif ($option -ceq '--port') {
            if ($null -ne $port -or $value -cnotmatch '^[0-9]{1,5}$') { return $null }
            $number = 0
            if (-not [int]::TryParse($value, [ref]$number) -or $number -lt 1 -or $number -gt 65535) { return $null }
            $port = $number
        } elseif ($option -ceq '--api-key-file') {
            if ($null -ne $keyFile) { return $null }
            $keyFile = $value
        }
    }
    if ($null -eq $model) { return $null }
    return [pscustomobject]@{ Model = $model; Port = $port; KeyFile = $keyFile }
}

function Test-QwenManagedProcess {
    param(
        $ProcessInfo,
        [string]$ServerPath,
        [string]$Shard1Path,
        [string]$ExpectedKeyFile = ''
    )

    if (-not $ProcessInfo) { return $false }
    try {
        $identity = Get-QwenLaunchIdentity -CommandLine ([string]$ProcessInfo.CommandLine)
        if (-not $identity) { return $false }
        if ($ExpectedKeyFile -and $identity.KeyFile -and
            ([IO.Path]::GetFullPath($identity.KeyFile) -ine [IO.Path]::GetFullPath($ExpectedKeyFile))) { return $false }
        $actualModel = $identity.Model
        $actualServer = [string]$ProcessInfo.ExecutablePath
        foreach ($actualPath in @($actualServer,$actualModel)) {
            if ([string]::IsNullOrWhiteSpace($actualPath) -or $actualPath.Contains('"')) { return $false }
            $pathRoot = [IO.Path]::GetPathRoot($actualPath)
            if (-not $pathRoot -or $pathRoot.Length -lt 3 -or -not ($pathRoot.EndsWith('\') -or $pathRoot.EndsWith('/'))) { return $false }
        }
        return [string]::Equals(
            [IO.Path]::GetFullPath($actualServer),
            [IO.Path]::GetFullPath($ServerPath),
            [StringComparison]::OrdinalIgnoreCase
        ) -and [string]::Equals(
            [IO.Path]::GetFullPath($actualModel),
            [IO.Path]::GetFullPath($Shard1Path),
            [StringComparison]::OrdinalIgnoreCase
        )
    } catch {
        return $false
    }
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

function Assert-QwenLaunchTokens {
    param([System.Collections.IDictionary]$Config)
    # Эти значения передаются без кавычек; каждый должен остаться одним аргументом.
    foreach ($name in 'ModelAlias','FitMode','LoadMode','LazyMode') {
        $value = $Config[$name]
        if ($value -isnot [string] -or -not $value -or $value -match '^-|[\s"\p{Cc}]') {
            throw "Missing or invalid server option: $name."
        }
    }
}

function Assert-QwenLocalLaunchEndpoint {
    param([string]$Address, [int]$Port)
    # Сервер и проверки готовности должны использовать один IPv4 loopback.
    # Иначе процесс уже может слушать сеть, пока локальная проверка не проходит.
    if ($Address -notin @('127.0.0.1','localhost')) { throw 'Qwen server must use Host 127.0.0.1 or localhost.' }
    if ($Port -lt 1 -or $Port -gt 65535 -or $Port -in @(18081,18083)) {
        throw "Qwen server port $Port is invalid or reserved."
    }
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
