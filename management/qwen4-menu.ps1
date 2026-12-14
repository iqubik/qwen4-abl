[CmdletBinding()]
param(
    [string]$Filter = '',
    [switch]$ListOnly,
    [switch]$SelfTest
)

# Qwen4 local lab dispatcher. PowerShell 5.1 compatible; no external modules.
$ErrorActionPreference = 'Stop'
$script:Root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$script:ProjectTemp = Join-Path $script:Root 'tmp\runtime'
New-Item -ItemType Directory -Force -Path $script:ProjectTemp | Out-Null
$env:QWEN_PROJECT_TEMP = $script:ProjectTemp
$env:TEMP = $script:ProjectTemp
$env:TMP = $script:ProjectTemp
$env:TMPDIR = $script:ProjectTemp
$script:Version = '1.2.6'
$script:InstallationReport = $null
# Canonical public URL; also available from source ZIPs without a Git remote.
$script:RepositoryUrl = 'https://github.com/iqubik/qwen4-abl'
. (Join-Path $PSScriptRoot '..\core\child_process.ps1')
. (Join-Path $PSScriptRoot '..\core\server_profile.ps1')
. (Join-Path $PSScriptRoot '..\core\common.ps1')
. (Join-Path $PSScriptRoot '..\core\lifecycle.ps1')

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch {}

function Get-QwenHeaderStatusParts {
    param([string]$RootPath, [string]$Version, [datetime]$Timestamp,
          [int]$Width = 0, [string]$HomePath = $env:USERPROFILE)
    $description = 'Сервер, тесты и утилиты'
    $stamp = $Timestamp.ToString('yyyy-MM-dd HH:mm:ss')
    $versionText = "v$Version"
    $path = $RootPath
    if ($Width -gt 0) {
        if ($Width -lt 65) { $description = 'Управление' }
        $available = [Math]::Max(1, $Width - 11 - $description.Length - $versionText.Length - $stamp.Length)
        if ($path.Length -gt $available -and $HomePath) {
            $prefix = $HomePath.TrimEnd('\','/') + '\'
            if ($path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
                $path = '~\' + $path.Substring($prefix.Length)
            }
        }
        if ($path.Length -gt $available) {
            $left = [Math]::Min(6, [int][Math]::Floor(($available - 1) / 2))
            $right = $available - 1 - $left
            $path = $path.Substring(0,$left) + '…' + $path.Substring($path.Length - $right)
        }
    }
    '  '
    New-QwenStatusPart $description 'Gray'
    ' | '
    New-QwenStatusPart $versionText 'Cyan'
    ' | '
    New-QwenStatusPart $path 'Gray'
    ' | '
    New-QwenStatusPart $stamp 'DarkGray'
}

function Clear-QwenMenuScreen {
    if (-not [Console]::IsOutputRedirected) { Clear-Host }
}

function Write-Header {
    Clear-QwenMenuScreen
    $width = 0
    if (-not [Console]::IsOutputRedirected) {
        try { $width = [Math]::Max(0, [Console]::WindowWidth - 1) } catch {}
    }
    $color = Test-QwenTestGateConsoleColor
    Write-Host ''
    Write-QwenStatusRow -UseColor $color -Parts @(
        '  ', (New-QwenStatusPart 'QWEN4 LOCAL LAB' 'Cyan'), ' | ',
        (New-QwenStatusPart $script:RepositoryUrl 'Gray'))
    Write-QwenStatusRow -UseColor $color -Parts @(Get-QwenHeaderStatusParts -RootPath $script:Root -Version $script:Version -Timestamp (Get-Date) -Width $width)
    $ruleWidth = if ($width -gt 3) { [Math]::Min(76, $width - 2) } else { 76 }
    Write-QwenStatusRow -UseColor $color -Parts @((New-QwenStatusPart ('  ' + ('-' * $ruleWidth)) 'DarkGray'))
}

function Get-CommonPrefix {
    param([string[]]$Items)
    if (-not $Items -or $Items.Count -eq 0) { return '' }
    $prefix = [string]$Items[0]
    foreach ($item in $Items | Select-Object -Skip 1) {
        while ($prefix.Length -gt 0 -and -not ([string]$item).StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            $prefix = $prefix.Substring(0, $prefix.Length - 1)
        }
        if ($prefix.Length -eq 0) { break }
    }
    return $prefix
}

function Get-PathCompletions {
    param([string]$Text)
    $value = [Environment]::ExpandEnvironmentVariables([string]$Text).Trim('"')
    if ([string]::IsNullOrWhiteSpace($value)) {
        $directory = '.'
        $leaf = ''
    } else {
        try { $directory = [System.IO.Path]::GetDirectoryName($value) } catch { $directory = '.' }
        try { $leaf = [System.IO.Path]::GetFileName($value) } catch { $leaf = $value }
        if ([string]::IsNullOrWhiteSpace($directory)) { $directory = '.' }
    }
    try {
        $items = @(Get-ChildItem -LiteralPath $directory -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name.StartsWith($leaf, [StringComparison]::OrdinalIgnoreCase) } |
            Select-Object -First 40)
        $result = @()
        foreach ($item in $items) {
            $candidate = Join-Path $directory $item.Name
            if ($item.PSIsContainer) { $candidate += '\' }
            $result += $candidate
        }
        return $result
    } catch { return @() }
}

function Complete-QwenMenuLine {
    param([AllowEmptyString()][string]$Text, [string]$Default, [switch]$HideDefault)
    if (-not [string]::IsNullOrWhiteSpace($Text)) { return $Text.Trim() }
    if ($Default -and -not $HideDefault) { Write-Host $Default }
    return $Default
}

function Read-MenuLine {
    param(
        [Parameter(Mandatory = $true)][string]$Prompt,
        [string[]]$Candidates = @(),
        [string]$Default = '',
        [switch]$PathCompletion,
        [switch]$HideDefault
    )

    $suffix = ''
    if (-not [string]::IsNullOrEmpty($Default) -and -not $HideDefault) { $suffix = ' [' + $Default + ']' }
    if ([Console]::IsInputRedirected) {
        Write-Host ($Prompt + $suffix)
        $raw = [Console]::ReadLine()
        if ($null -eq $raw) { return $null }
        return Complete-QwenMenuLine -Text $raw -Default $Default -HideDefault:$HideDefault
    }

    $buffer = ''
    Write-Host -NoNewline ($Prompt + $suffix + ' ')
    while ($true) {
        try { $key = [Console]::ReadKey($true) }
        catch {
            $raw = Read-Host ($Prompt + $suffix)
            if ($null -eq $raw) { return $null }
            return Complete-QwenMenuLine -Text $raw -Default $Default -HideDefault:$HideDefault
        }

        if ($key.Key -eq [ConsoleKey]::Enter) {
            if (-not [string]::IsNullOrWhiteSpace($buffer) -or -not $Default -or $HideDefault) { Write-Host '' }
            return Complete-QwenMenuLine -Text $buffer -Default $Default -HideDefault:$HideDefault
        }
        if ($key.Key -eq [ConsoleKey]::Escape) {
            Write-Host ''
            return $null
        }
        if ($key.Key -eq [ConsoleKey]::Backspace) {
            if ($buffer.Length -gt 0) { $buffer = $buffer.Substring(0, $buffer.Length - 1) }
            Write-Host -NoNewline ("`r" + $Prompt + $suffix + ' ' + $buffer + ' ')
            continue
        }
        if ($key.Key -eq [ConsoleKey]::Tab) {
            $pool = @()
            if ($PathCompletion) { $pool = @(Get-PathCompletions -Text $buffer) }
            elseif ($Candidates) { $pool = @($Candidates | Sort-Object -Unique) }
            if ($pool.Count -gt 0) {
                if ([string]::IsNullOrWhiteSpace($buffer)) {
                    $matches = $pool
                } else {
                    $matches = @($pool | Where-Object { $_.StartsWith($buffer, [StringComparison]::OrdinalIgnoreCase) })
                    if ($matches.Count -eq 0) {
                        $matches = @($pool | Where-Object { $_.IndexOf($buffer, [StringComparison]::OrdinalIgnoreCase) -ge 0 })
                    }
                }
                if ($matches.Count -eq 1) {
                    $buffer = [string]$matches[0]
                } elseif ($matches.Count -gt 1) {
                    $prefix = Get-CommonPrefix -Items $matches
                    if ($prefix.Length -gt $buffer.Length) { $buffer = $prefix }
                    Write-Host ''
                    Write-Host ('  Совпадения: ' + (($matches | Select-Object -First 16) -join ' | ')) -ForegroundColor DarkGray
                } else {
                    Write-Host ''
                    Write-Host '  Нет совпадений.' -ForegroundColor DarkGray
                }
            }
            Write-Host -NoNewline ("`r" + $Prompt + $suffix + ' ' + $buffer + ' ')
            continue
        }
        if ($key.KeyChar -eq [char]3) { throw [System.OperationCanceledException]::new('Отменено пользователем.') }
        if (-not [char]::IsControl($key.KeyChar)) {
            $buffer += $key.KeyChar
            Write-Host -NoNewline $key.KeyChar
        }
    }
}

function Read-YesNo {
    param([string]$Prompt, [bool]$Default = $true)

    # Standard Y/n notation: the capitalized choice is the Enter default.
    # Use explicit Default=$false for actions that change protected state, run live inference, or opt into experiments.
    $defaultText = if ($Default) { 'Y' } else { 'N' }
    $choiceText = if ($Default) { 'Y/n' } else { 'y/N' }

    while ($true) {
        $answer = Read-MenuLine -Prompt ($Prompt + ' (' + $choiceText + ')') -Candidates @('Y', 'yes', 'N', 'no') -Default $defaultText -HideDefault
        # Отмена не равна N: отрицательная ветка может запустить другое действие.
        if ($null -eq $answer) { throw [System.OperationCanceledException]::new('Ввод отменён.') }
        switch ($answer.Trim().ToLowerInvariant()) {
            'y'   { return $true }
            'yes' { return $true }
            'n'   { return $false }
            'no'  { return $false }
            default { Write-Host 'Введите Y или N; Tab покажет варианты.' -ForegroundColor Yellow }
        }
    }
}

function Read-RequiredText {
    param(
        [string]$Prompt,
        [string]$Default = '',
        [string[]]$Candidates = @(),
        [switch]$PathCompletion,
        [switch]$Required,
        [scriptblock]$Validate
    )
    while ($true) {
        $value = Read-MenuLine -Prompt $Prompt -Default $Default -Candidates $Candidates -PathCompletion:$PathCompletion
        if ($null -eq $value) { throw [System.OperationCanceledException]::new('Ввод отменён.') }
        if ([string]::IsNullOrWhiteSpace($value)) {
            if (-not $Required) { return '' }
            Write-Host 'Значение обязательно.' -ForegroundColor Yellow
            continue
        }
        if ($Validate) {
            $problem = & $Validate $value
            if ($problem) { Write-Host $problem -ForegroundColor Yellow; continue }
        }
        return $value
    }
}

function Read-QwenMenuInt {
    param([string]$Prompt,[int]$Default,[int]$Min,[int]$Max,[string[]]$Candidates=@(),[int[]]$Excluded=@())
    $value = Read-RequiredText -Prompt $Prompt -Default ([string]$Default) -Candidates $Candidates -Required -Validate {
        param($text)
        $number = 0
        if (-not [int]::TryParse($text,[ref]$number) -or $number -lt $Min -or $number -gt $Max) {
            return "Введите целое число от $Min до $Max."
        }
        if ($number -in $Excluded) { return "Значение $number зарезервировано. Выберите другое." }
    }
    return [int]$value
}

function Read-QwenMenuChoice {
    param([string]$Prompt,[string]$Default,[string[]]$Choices)
    $value = Read-RequiredText -Prompt $Prompt -Default $Default -Candidates $Choices -Required -Validate {
        param($text)
        if ($text -notin $Choices) { return ('Выберите: ' + ($Choices -join ', ') + '.') }
    }
    return ($Choices | Where-Object { $_ -eq $value } | Select-Object -First 1)
}

function Read-QwenMenuCommand {
    param([string]$Prompt,$Commands,[string]$Default,[switch]$AllowPrefix)
    $ids = @($Commands | ForEach-Object { $_.Id })
    while ($true) {
        $raw = Read-MenuLine -Prompt $Prompt -Candidates $ids -Default $Default
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        $exact = $Commands | Where-Object { $_.Id -eq $raw } | Select-Object -First 1
        if ($exact) { return $exact }
        $number = 0
        if ([int]::TryParse($raw,[ref]$number) -and $number -ge 1 -and $number -le $Commands.Count) {
            return $Commands[$number-1]
        }
        if ($AllowPrefix) {
            $matches = @($Commands | Where-Object { $_.Id.StartsWith($raw,[StringComparison]::OrdinalIgnoreCase) })
            if ($matches.Count -eq 1) { return $matches[0] }
        }
        Write-Host 'Неизвестная или неоднозначная команда. Выберите номер или полное имя.' -ForegroundColor Yellow
    }
}

function Read-QwenRunName {
    param([string]$Prompt,[string]$Default)
    Read-RequiredText -Prompt $Prompt -Default $Default -Required -Validate {
        param($name)
        if ($name -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$' -or $name.EndsWith('.') -or
            ($name -split '\.',2)[0] -match '^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$') {
            return 'Введите имя из 1–101 латинских букв, цифр, точек, дефисов или _. Начните с буквы/цифры; не используйте конечную точку или зарезервированное имя Windows.'
        }
    }
}

function Read-QwenMenuPath {
    param([string]$Prompt,[string]$Default,[ValidateSet('Leaf','Container','Any')][string]$Kind='Any',
        [switch]$Existing,[switch]$Required)
    $value = Read-RequiredText -Prompt $Prompt -Default $Default -PathCompletion -Required:$Required -Validate {
        param($text)
        $expanded = [Environment]::ExpandEnvironmentVariables($text)
        try {
            $provider = $null
            $drive = $null
            $native = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($expanded,[ref]$provider,[ref]$drive)
            if ($provider.Name -ne 'FileSystem' -or $native -match '[<>"|?*\x00-\x1f]' -or $native -notmatch '^(?:[A-Za-z]:|\\\\)[^:]*$') {
                return 'Введите корректный путь к файлу или папке Windows.'
            }
            if ($Existing -and -not (Test-Path -LiteralPath $native -PathType $Kind)) {
                return 'Не найден существующий путь нужного типа. Проверьте файл или папку.'
            }
            if (-not $Existing -and (Test-Path -LiteralPath $native) -and -not (Test-Path -LiteralPath $native -PathType $Kind)) {
                return 'По этому пути уже находится объект другого типа.'
            }
        } catch { return 'Введите корректный путь к файлу или папке Windows.' }
    }
    if ($value) { return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath([Environment]::ExpandEnvironmentVariables($value)) }
    return ''
}

function Get-ArgumentValue {
    param([string]$Text, [string]$TypeName, [string]$Name, $Definition)
    if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
    if ($TypeName -match '\[\]$') {
        $elementType = $TypeName -replace '\[\]$', ''
        $parts = @($Text -split '[,; ]+' | Where-Object { $_ })
        if ($elementType -match 'Int(16|32|64)') {
            $values = @()
            foreach ($part in $parts) {
                $n = 0
                if (-not [int]::TryParse($part, [ref]$n)) { throw "Параметр $Name должен содержать целые числа." }
                $values += $n
            }
            return ,([int[]]$values)
        }
        return ,([string[]]$parts)
    }
    if ($TypeName -match '^(System\.)?Int(16|32|64)$') {
        $n = 0
        if (-not [int]::TryParse($Text, [ref]$n)) { throw "Параметр $Name должен быть целым числом." }
        if ($Definition.Range -and ($n -lt $Definition.Range[0] -or $n -gt $Definition.Range[1])) {
            throw "Параметр $Name должен быть в диапазоне $($Definition.Range[0])–$($Definition.Range[1])."
        }
        return $n
    }
    if ($TypeName -match '^(System\.)?Double$|^(System\.)?Single$|^(System\.)?Decimal$') {
        $number = 0.0
        $style = [Globalization.NumberStyles]::Float
        $culture = [Globalization.CultureInfo]::InvariantCulture
        if (-not [double]::TryParse($Text, $style, $culture, [ref]$number) -or [double]::IsNaN($number) -or [double]::IsInfinity($number)) {
            throw "Параметр $Name должен быть конечным числом (например, 0.82)."
        }
        if ($Definition.Range -and ($number -lt [double]$Definition.Range[0] -or $number -gt [double]$Definition.Range[1])) {
            throw "Параметр $Name должен быть в диапазоне $($Definition.Range[0])–$($Definition.Range[1])."
        }
        return $number
    }
    if ($Definition.Range) {
        $number = 0.0
        if ([double]::TryParse($Text, [Globalization.NumberStyles]::Float, [Globalization.CultureInfo]::InvariantCulture, [ref]$number)) {
            if ($number -lt [double]$Definition.Range[0] -or $number -gt [double]$Definition.Range[1]) {
                throw "Параметр $Name должен быть в диапазоне $($Definition.Range[0])–$($Definition.Range[1])."
            }
        }
    }
    if ($Definition.ValidateSet.Count -gt 0) {
        $canonical = $Definition.ValidateSet | Where-Object { $_ -eq $Text } | Select-Object -First 1
        if ($null -eq $canonical) {
            throw "Недопустимое значение для $Name. Варианты: $($Definition.ValidateSet -join ', ')."
        }
        return $canonical
    }
    return $Text
}

function Get-AstLiteralValue {
    param($Node)
    if ($null -eq $Node) { return $null }
    try {
        if ($Node -is [System.Management.Automation.Language.ConstantExpressionAst] -or
            $Node -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
            return $Node.Value
        }
    } catch {}
    try { return $Node.SafeGetValue() } catch {}
    return $null
}

function Get-TopLevelParameterSchema {
    param([string]$Path)
    $tokens = $null
    $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$parseErrors)
    if ($parseErrors -and $parseErrors.Count -gt 0) {
        throw ('Не удалось разобрать PowerShell-скрипт: ' + ($parseErrors[0].Message))
    }
    $result = @()
    if (-not $ast.ParamBlock) { return $result }
    foreach ($parameter in $ast.ParamBlock.Parameters) {
        $name = $parameter.Name.VariablePath.UserPath
        $typeName = 'System.String'
        try { if ($parameter.StaticType -and $parameter.StaticType.FullName) { $typeName = $parameter.StaticType.FullName } } catch {}
        $isSwitch = $typeName -eq 'System.Management.Automation.SwitchParameter'
        $validateSet = @()
        $range = $null
        $mandatory = $false
        foreach ($attribute in $parameter.Attributes) {
            $attributeName = ''
            try { $attributeName = $attribute.TypeName.FullName } catch {}
            if ($attributeName -match '(^|\.)(ValidateSet|ValidateSetAttribute)$') {
                foreach ($argument in $attribute.PositionalArguments) {
                    try { $validateSet += [string](Get-AstLiteralValue -Node $argument) }
                    catch { $validateSet += ([string]$argument.Extent.Text).Trim("'`"") }
                }
            }
            if ($attributeName -match '(^|\.)(ValidateRange|ValidateRangeAttribute)$' -and $attribute.PositionalArguments.Count -ge 2) {
                try {
                    $min = Get-AstLiteralValue -Node $attribute.PositionalArguments[0]
                    $max = Get-AstLiteralValue -Node $attribute.PositionalArguments[1]
                    $range = @($min, $max)
                } catch {}
            }
            if ($attributeName -match '(^|\.)(Parameter|ParameterAttribute)$') {
                foreach ($named in $attribute.NamedArguments) {
                    if ($named.ArgumentName -eq 'Mandatory') {
                        try { $mandatory = [bool](Get-AstLiteralValue -Node $named.Argument) } catch {}
                    }
                }
            }
        }
        $defaultValue = $null
        $hasDefault = $false
        if ($parameter.DefaultValue) {
            $defaultValue = Get-AstLiteralValue -Node $parameter.DefaultValue
            # A script expression is not an argument value. Leave it to the child to evaluate.
            $hasDefault = $null -ne $defaultValue
        }
        $result += [pscustomobject]@{
            Name = $name; TypeName = $typeName; IsSwitch = $isSwitch; Mandatory = $mandatory
            ValidateSet = @($validateSet | Select-Object -Unique); Range = $range
            DefaultValue = $defaultValue; HasDefault = $hasDefault
        }
    }
    return $result
}

function New-EntryDefinition {
    param(
        [string]$Id, [string]$File, [string]$Title, [string]$Group,
        [string]$Description, [string]$Risk = 'ReadOnly', [string[]]$Aliases = @(),
        [hashtable]$Prompts = @{}, [string[]]$AskSwitches = @(),
        [switch]$GenericWizard, [switch]$Hidden, [int]$Order = 100
    )
    [pscustomobject]@{
        Id = $Id; File = $File; Title = $Title; Group = $Group; Description = $Description
        Risk = $Risk; Aliases = @($Aliases); Prompts = $Prompts; AskSwitches = @($AskSwitches)
        GenericWizard = [bool]$GenericWizard; Hidden = [bool]$Hidden; Kind = 'PowerShell'; Order = $Order
    }
}

function Get-EntryCatalog {
    $entries = New-Object System.Collections.ArrayList
    $kvChoices = @('q8_0','q5_0','q4_0')
    $kvAliases = @{ '8' = 'q8_0'; '5' = 'q5_0'; '4' = 'q4_0' }
    $definitions = @(
        (New-EntryDefinition -Id 'start' -File 'management/server/start-qwen4-abliterated.ps1' -Title 'Запустить / перезапустить сервер' -Group 'УПРАВЛЕНИЕ СЕРВЕРОМ' -Description 'Поднять локальный llama-server; контекст по умолчанию берётся из конфигурации.' -Risk 'ServerMutation' -Aliases @('start','запуск','сервер') -Order 1 -Prompts @{
            ContextSize = @{ Label = 'Размер контекста' }
            Port = @{ Label = 'Локальный порт' }
            BatchSize = @{ Label = 'Batch size'; Advanced = $true }
            UBatchSize = @{ Label = 'Micro-batch size'; Advanced = $true }
            Threads = @{ Label = 'Потоки CPU'; Advanced = $true }
            CacheTypeK = @{ Label = 'Тип K-cache (8/5/4)'; Choices = $kvChoices; ChoiceAliases = $kvAliases; Advanced = $true }
            CacheTypeV = @{ Label = 'Тип V-cache (8/5/4)'; Choices = $kvChoices; ChoiceAliases = $kvAliases; Advanced = $true }
            FitTarget = @{ Label = 'Запас VRAM для fit, MiB'; Advanced = $true }
            FlashAttention = @{ Label = 'Flash Attention'; Advanced = $true }
            EnableMtp = @{ Label = 'Включить MTP?'; Default = 'Y' }
        } -AskSwitches @('EnableMtp'))
        (New-EntryDefinition -Id 'stop' -File 'management/server/stop-qwen4-abliterated.ps1' -Title 'Остановить сервер' -Group 'УПРАВЛЕНИЕ СЕРВЕРОМ' -Description 'Останавливает только процесс, принадлежащий этому пакету.' -Risk 'ServerMutation' -Aliases @('stop','остановить') -Order 2)
        (New-EntryDefinition -Id 'status' -File 'management/server/status-qwen4-abliterated.ps1' -Title 'Статус сервера и памяти' -Group 'УПРАВЛЕНИЕ СЕРВЕРОМ' -Description 'Health, PID, фактические параметры запуска, слот, RAM, VRAM и pagefile.' -Risk 'ReadOnly' -Aliases @('status','состояние') -Order 3)
        (New-EntryDefinition -Id 'switch-backend' -File 'management/server/switch-qwen-backend.ps1' -Title 'Переключить backend' -Group 'УПРАВЛЕНИЕ СЕРВЕРОМ' -Description 'Штатно переключить LM Studio / upstream с безопасным rollback.' -Risk 'ServerMutation' -Aliases @('backend-switch','переключить backend','бэкенд') -Order 4 -Prompts @{ BackendId = @{ Label = 'Backend (lmstudio / upstream)'; Choices = @('lmstudio','upstream') } })
        (New-EntryDefinition -Id 'install-upstream' -File 'management/server/install-upstream.ps1' -Title 'Скачать / проверить upstream llama.cpp' -Group 'УПРАВЛЕНИЕ СЕРВЕРОМ' -Description 'Официальный b13145 CUDA 12.4 release; при корректной установке ничего не скачивает.' -Risk 'BackendInstall' -Aliases @('install-upstream','download-upstream','upstream-install') -Order 5)
        (New-EntryDefinition -Id 'rotate-key' -File 'management/server/rotate-api-key.ps1' -Title 'Ротация API-ключа' -Group 'УПРАВЛЕНИЕ СЕРВЕРОМ' -Description 'Создать новый локальный ключ; активный сервер будет остановлен.' -Risk 'ServerMutation' -Aliases @('key','api-key','ключ') -Order 5)
        (New-EntryDefinition -Id 'diagnose' -File 'management/diagnostics/diagnose-qwen4.ps1' -Title 'Диагностика RAM / GPU / логов' -Group 'ДИАГНОСТИКА' -Description 'Снимок памяти, nvidia-smi и релевантные строки последнего лога.' -Risk 'ReadOnly' -Aliases @('diagnose','диагностика') -Prompts @{ Tail = @{ Label = 'Сколько последних строк лога'; Default = '300'; Choices = @('100','300','500','1000') } })
        (New-EntryDefinition -Id 'backend' -File 'testing/smoke/test-backend.ps1' -Title 'Проверка backend / GGUF' -Group 'ДИАГНОСТИКА' -Description 'Preflight бинарника, DLL, архитектуры и параметров.' -Risk 'Preflight' -Aliases @('backend','preflight','бэкенд') -Prompts @{ EnableMtp = @{ Default = 'Y' } } -AskSwitches @('EnableMtp'))
        (New-EntryDefinition -Id 'api' -File 'testing/smoke/test-qwen4-api.ps1' -Title 'API smoke test: текст / tools' -Group 'ДИАГНОСТИКА' -Description 'Короткий запрос к работающему серверу; tools — отдельный тест.' -Risk 'Inference' -Aliases @('api','smoke','tools') -AskSwitches @('TestTools'))
        (New-EntryDefinition -Id 'matrix-launch' -File 'testing/acceptance/matrix/launch-qwen4-matrix.ps1' -Title 'Запустить матрицу приёмки 128K (в фоне)' -Group 'ПРИЁМКА / МАТРИЦА 128K' -Description 'Последовательный прогон; config.psd1 не меняет; Flash OFF пропускается.' -Risk 'LongRunning' -Aliases @('matrix','матрица','launch-matrix') -Prompts @{
            SkipFlashOff = @{ Label = 'Пропустить известную несовместимую ветку Flash Attention OFF'; Default = 'Y'; IsBoolean = $true }
            SkipMtp = @{ Label = 'Пропустить MTP-ветку'; Default = 'N'; IsBoolean = $true }
            SkipQualityGate = @{ Label = 'Пропустить quality gate (не рекомендуется)'; Default = 'N'; IsBoolean = $true }
            ForceRepeat = @{ Label = 'Принудительно повторить уже выполненные случаи'; Default = 'N'; IsBoolean = $true }
        })
        (New-EntryDefinition -Id 'matrix-run' -File 'testing/acceptance/matrix/run-qwen4-matrix.ps1' -Title 'Запустить матрицу 128K в текущем окне' -Group 'ПРИЁМКА / МАТРИЦА 128K' -Description 'Foreground runner; обычно удобнее запускать фоновый launcher.' -Risk 'LongRunning' -Aliases @('run-matrix','матрица foreground') -Prompts @{
            SampleIntervalSeconds = @{ Label = 'Интервал телеметрии, секунд'; Default = '5'; Choices = @('2','5','10') }
            RequestTimeoutSeconds = @{ Label = 'Таймаут одного запроса, секунд'; Default = '3600'; Choices = @('1800','3600','5400') }
            SkipFlashOff = @{ Label = 'Пропустить известную несовместимую ветку Flash Attention OFF'; Default = 'Y'; IsBoolean = $true }
            SkipMtp = @{ Label = 'Пропустить MTP-ветку'; Default = 'N'; IsBoolean = $true }
            SkipQualityGate = @{ Label = 'Пропустить quality gate'; Default = 'N'; IsBoolean = $true }
            ForceRepeat = @{ Label = 'Повторять ранее завершённые случаи'; Default = 'N'; IsBoolean = $true }
        })
        (New-EntryDefinition -Id 'matrix-status' -File 'testing/acceptance/matrix/status-qwen4-matrix.ps1' -Title 'Статус матрицы и текущего случая' -Group 'ПРИЁМКА / МАТРИЦА 128K' -Description 'Показывает прогресс, runner PID и последние строки matrix.log.' -Risk 'ReadOnly' -Aliases @('matrix-status','статус матрицы'))
        (New-EntryDefinition -Id 'benchmark' -File 'optimization/benchmark-qwen4.ps1' -Title 'Бенчмарк / захват последнего результата' -Group 'ОПТИМИЗАЦИЯ' -Description 'CaptureLatest рекомендуем для фиксации результата; старый Matrix не нужен для текущей приёмки.' -Risk 'LongRunning' -Aliases @('benchmark','бенчмарк') -Prompts @{
            Mode = @{ Label = 'Режим'; Default = 'CaptureLatest'; Choices = @('CaptureLatest','CaptureCurrent','Matrix') }
            TakeOverRunningServer = @{ Label = 'Разрешить захват/передачу управления работающим сервером'; Default = 'N'; IsBoolean = $true }
        })
        (New-EntryDefinition -Id 'optimize' -File 'optimization/optimize-qwen4.ps1' -Title 'Эксперимент Q4 / оптимизация KV' -Group 'ОПТИМИЗАЦИЯ' -Description 'Меняет серверный профиль на время эксперимента; по умолчанию должен вернуть Q8.' -Risk 'LongRunning' -Aliases @('optimize','q4','оптимизация') -AskSwitches @('TakeOverRunningServer','ResumeCurrentCandidate','KeepExperimentalServer'))
    )

    foreach ($definition in $definitions) {
        $path = Join-Path $script:Root $definition.File
        if (Test-Path -LiteralPath $path -PathType Leaf) { [void]$entries.Add($definition) }
    }

    # Python entry points are explicit: no duplicate root/v3-lab fallback aliases.
    $pythonDefinitions = @(
        @{ Id='v3-lab'; File='lab/dev1/lab.py'; Title='Dev1 Lab: планы, probe, screening, validation'; Group='DEV1 LAB'; Description='Офлайн-планирование по умолчанию; live требует отдельного EXECUTE.'; Kind='V3Lab'; Risk='ReadOnly'; Aliases=@('v3','v3-lab','lab') },
        @{ Id='quality-lab'; File='lab/dev1/quality_lab.py'; Title='Quality Lab: генератор / scorer'; Group='DEV1 LAB'; Description='Создание корпусов и строгая проверка ответов; offline.'; Kind='QualityLab'; Risk='ReadOnly'; Aliases=@('quality','corpus','quality-lab') },
        @{ Id='analyze-matrix'; File='optimization/analyze_matrix.py'; Title='Анализ исторических результатов матрицы'; Group='ОПТИМИЗАЦИЯ'; Description='Offline screening; не запускает inference.'; Kind='AnalyzeMatrix'; Risk='ReadOnly'; Aliases=@('analyze','screening') },
        @{ Id='mock-server'; File='testing/harness/mock_server.py'; Title='Mock backend (только тестовый HTTP/SSE сервер)'; Group='ТЕСТИРОВАНИЕ'; Description='Синтетический сервер для проверки runner; не загружает модель и не измеряет GPU.'; Kind='MockServer'; Risk='MockServer'; Aliases=@('mock','mock-server','fake-backend') },
        @{ Id='opencode-sync'; File='integrations/opencode/sync_opencode.py'; Title='OpenCode: синхронизировать актуальную модель'; Group='ИНТЕГРАЦИИ / OPENCODE'; Description='Рабочий provider qwen4-abl: sync, check и verify по данным живого сервера.'; Kind='OpenCodeSync'; Risk='ConfigMutation'; Aliases=@('opencode','opencode-sync','sync-opencode','open-code-sync') },
        @{ Id='hf-model-download'; File='tools/model_download/hf_model.py'; Title='Hugging Face: менеджер моделей'; Group='МОДЕЛИ / HUGGING FACE'; Description='Комплект GGUF, проверка SHA-256 и изолированное окружение HF.'; Kind='HFDownload'; Risk='LongRunning'; Aliases=@('hf','huggingface','download-model','model-download') },
        @{ Id='testgate'; File='testgate.bat'; Title='TestGate: Python tests + Menu SelfTest'; Group='ТЕСТИРОВАНИЕ'; Description='Полный локальный набор тестов и проверка PowerShell-меню; без запуска модели.'; Kind='TestGate'; Risk='LongRunning'; Aliases=@('test','tests','testgate') },
        @{ Id='capture-diff'; File='tools/project_transfer/capture_worktree_diff.py'; Title='Собрать diff.zip для передачи изменений'; Group='ПЕРЕДАЧА ПРОЕКТА'; Description='Git diff HEAD: staged, unstaged, новые файлы, бинарные изменения и дерево проекта; локальные данные исключены.'; Kind='ProjectTransfer'; Risk='ReadOnly'; Aliases=@('diff','diff.zip','capture-diff'); Order=1 },
        @{ Id='package-source'; File='tools/project_transfer/package_source_zip.py'; Title='Собрать source_дата-время.zip'; Group='ПЕРЕДАЧА ПРОЕКТА'; Description='Чистый снимок исходников с SHA256-манифестом и деревом; runtime, логи и секреты исключены.'; Kind='ProjectTransfer'; Risk='ReadOnly'; Aliases=@('source','source-zip','package-source'); Order=2 }
    )
    foreach ($item in $pythonDefinitions) {
        $path = Join-Path $script:Root $item.File
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $entryOrder = 100
            if ($item.ContainsKey('Order')) { $entryOrder = [int]$item.Order }
            [void]$entries.Add([pscustomobject]@{
                Id=$item.Id; File=$item.File; Title=$item.Title; Group=$item.Group; Description=$item.Description
                Risk=$item.Risk; Aliases=@($item.Aliases); Prompts=@{}; AskSwitches=@(); GenericWizard=$false; Hidden=$false; Kind=$item.Kind; Order=$entryOrder
            })
        }
    }

    # Discover future PowerShell entry points, but never expose shared helpers or data files.
    $excludedNames = @('common.ps1','lifecycle.ps1','qwen4-menu.ps1','benchmark-timing.ps1')
    $excludedDirectoryNames = @('.git','.venv','__pycache__','logs','benchmarks','runs','corpora','tests','test','core','config','data','archive','tmp')
    $knownPaths = @($entries | ForEach-Object { [IO.Path]::GetFullPath((Join-Path $script:Root $_.File)) })
    $files = @(Get-ChildItem -LiteralPath $script:Root -Filter '*.ps1' -File -Recurse -ErrorAction SilentlyContinue)
    foreach ($file in $files) {
        if ($file.Name -in $excludedNames) { continue }
        $relative = $file.FullName.Substring($script:Root.TrimEnd('\').Length).TrimStart('\')
        $segments = @($relative -split '[\\/]')
        if (@($segments | Where-Object { $_ -in $excludedDirectoryNames }).Count -gt 0) { continue }
        $full = [IO.Path]::GetFullPath($file.FullName)
        if ($knownPaths -contains $full) { continue }
        $schema = @()
        try { $schema = @(Get-TopLevelParameterSchema -Path $full) } catch {}
        $looksLikeEntryPoint = $file.Name -match '^(?i:start|stop|run|launch|test|status|diagnose|optimize|setup|benchmark|rotate|import|export|report|analyze)-'
        if ($schema.Count -eq 0 -and -not $looksLikeEntryPoint) { continue }
        $id = [IO.Path]::GetFileNameWithoutExtension($file.Name)
        $entry = New-EntryDefinition -Id $id -File $relative -Title ('Дополнительный скрипт: ' + $file.Name) -Group 'НАЙДЕННЫЕ СКРИПТЫ' -Description ('Автоматически обнаружен: ' + $relative) -Risk 'Unknown' -Aliases @($id,$file.Name) -GenericWizard
        [void]$entries.Add($entry)
    }
    # Keep the published action numbers independent of PS version and locale.
    # Missing optional scripts are omitted; newly discovered scripts stay last.
    $groupOrder = @('УПРАВЛЕНИЕ СЕРВЕРОМ','ДИАГНОСТИКА','ИНТЕГРАЦИИ / OPENCODE','ОПТИМИЗАЦИЯ','ПРИЁМКА / МАТРИЦА 128K','DEV1 LAB','ПЕРЕДАЧА ПРОЕКТА','ТЕСТИРОВАНИЕ','МОДЕЛИ / HUGGING FACE','НАЙДЕННЫЕ СКРИПТЫ')
    $actionOrder = @('start','stop','status','switch-backend','rotate-key','install-upstream',
        'diagnose','backend','api','opencode-sync','analyze-matrix','benchmark','optimize',
        'matrix-run','matrix-launch','matrix-status','v3-lab','quality-lab',
        'capture-diff','package-source','mock-server','testgate','hf-model-download')
    $sorted = @($entries | Sort-Object -Property @{ Expression = {
        $rank = [array]::IndexOf($groupOrder, [string]$_.Group)
        if ($rank -lt 0) { $groupOrder.Count } else { $rank }
    } }, @{ Expression = {
        $rank = [array]::IndexOf($actionOrder, [string]$_.Id)
        if ($rank -lt 0) { $actionOrder.Count } else { $rank }
    } }, Order, Title)
    $next = $actionOrder.Count + 1
    foreach ($entry in $sorted) {
        # Номер известного действия не зависит от того, какие скрипты есть на диске.
        $index = [array]::IndexOf($actionOrder, [string]$entry.Id)
        $number = if ($index -ge 0 -and -not $entry.GenericWizard) { $index + 1 } else { $next; $next++ }
        $entry | Add-Member -NotePropertyName ActionNumber -NotePropertyValue $number
    }
    return $sorted
}

function New-QwenProcessSnapshot {
    param(
        [AllowEmptyCollection()][object[]]$ProcessRecords = @(),
        [AllowEmptyCollection()][object[]]$ServerProcesses = @(),
        [bool]$ProcessScanAvailable
    )
    $all = @($ProcessRecords | Where-Object { $_ -and $_.PSObject.Properties['CommandLine'] })
    if ($all.Count -ne $ProcessRecords.Count) { $ProcessScanAvailable = $false }
    $matrix = @($all | Where-Object { [string]$_.CommandLine -match '(?i)run-qwen4-matrix\.ps1' })
    $optimizer = @($all | Where-Object { [string]$_.CommandLine -match '(?i)optimize-qwen4\.ps1' })
    $benchmark = @($all | Where-Object { [string]$_.CommandLine -match '(?i)benchmark-qwen4\.ps1' })
    $starter = @($all | Where-Object { [string]$_.CommandLine -match '(?i)start-qwen4-abliterated\.ps1' })
    $stopAndRotate = @($all | Where-Object { [string]$_.CommandLine -match '(?i)(?:stop-qwen4-abliterated|rotate-api-key)\.ps1' })
    $apiTest = @($all | Where-Object { [string]$_.CommandLine -match '(?i)test-qwen4-api\.ps1' })
    $mockServer = @($all | Where-Object { [string]$_.CommandLine -match '(?i)mock_server\.py' })
    $v3Live = @($all | Where-Object { [string]$_.CommandLine -match '(?i)lab\.py"?\s+(?:run|final-run)\b.*--execute' })
    $opencodeChat = @($all | Where-Object { [string]$_.CommandLine -match '(?i)verify_opencode\.py.*\s--chat(?:\s|$)' })
    $backendSwitch = @($all | Where-Object { [string]$_.CommandLine -match '(?i)switch-qwen-backend\.ps1' })
    $backendInstall = @($all | Where-Object { [string]$_.CommandLine -match '(?i)install-upstream\.ps1' })
    $llama = @($ServerProcesses)
    $llamaInfo = @($all | Where-Object { $_.Name -ieq 'llama-server.exe' -and $_.PSObject.Properties['ProcessId'] })
    foreach ($server in $llama) {
        if (-not ($llamaInfo | Where-Object { $_.ProcessId -eq $server.Id -and -not [string]::IsNullOrWhiteSpace($_.CommandLine) })) {
            $ProcessScanAvailable = $false
        }
    }
    [pscustomobject]@{
        Matrix = $matrix; Optimizer = $optimizer; Benchmark = $benchmark; Starter = $starter; ApiTest = $apiTest
        MockServer = $mockServer; V3Live = $v3Live; BackendSwitch = $backendSwitch; BackendInstall = $backendInstall
        Llama = $llama; LlamaInfo = $llamaInfo
        MatrixActive = ($matrix.Count -gt 0); V3Active = ($v3Live.Count -gt 0)
        Exclusive = @($matrix + $optimizer + $benchmark + $starter + $stopAndRotate + $apiTest + $mockServer + $v3Live + $opencodeChat + $backendSwitch + $backendInstall)
        AnyServer = ($llama.Count -gt 0); ProcessScanAvailable = $ProcessScanAvailable
    }
}

function Get-ProcessSnapshot {
    $all = @()
    $serverProcesses = @()
    $scanOk = $false
    try { $all = @(Get-CimInstance Win32_Process -ErrorAction Stop); $scanOk = $true } catch {}
    try { $serverProcesses = @(Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue) } catch {}
    return New-QwenProcessSnapshot -ProcessRecords $all -ServerProcesses $serverProcesses -ProcessScanAvailable $scanOk
}

function Test-EntryBlocked {
    param($Entry, $Snapshot)
    if (-not $Snapshot.ProcessScanAvailable -and $Entry.Risk -in @('ServerMutation','Inference','LongRunning','LiveV3','Unknown','MockServer','BackendInstall')) {
        return 'Не удалось проверить процессы Windows. Запуск конфликтующих действий заблокирован в безопасном режиме.'
    }
    if ($Snapshot.Exclusive.Count -gt 0 -and $Entry.Risk -in @('ServerMutation','Inference','LongRunning','LiveV3','Unknown','MockServer','BackendInstall')) {
        return 'Уже выполняется другой тест или управляющий процесс. Параллельный запуск может испортить измерения или состояние сервера.'
    }
    if ($Entry.Risk -eq 'LiveV3' -and $Snapshot.AnyServer) {
        return 'Обнаружен llama-server. Согласно протоколу v3, live v3 нельзя запускать параллельно с v2/LM Studio.'
    }
    if ($Entry.Risk -in @('Unknown','MockServer') -and $Snapshot.AnyServer) {
        return 'Обнаружен работающий llama-server; test harness не запускается параллельно с рабочим сервером.'
    }
    return ''
}

function Test-EntryAllowedImmediatelyBeforeLaunch {
    param($Entry)
    if ($Entry.Risk -eq 'ReadOnly') { return $true }
    $blocked = Test-EntryBlocked -Entry $Entry -Snapshot (Get-ProcessSnapshot)
    if ($blocked) {
        Write-Host ('  ЗАБЛОКИРОВАНО: ' + $blocked) -ForegroundColor Yellow
        return $false
    }
    return $true
}

function Get-EntryParameterSchema {
    param($Entry, [string]$Path)
    if ($Entry.Kind -ne 'PowerShell') { return @() }
    return @(Get-TopLevelParameterSchema -Path $Path)
}

function Get-PromptMeta {
    param($Entry, [string]$Name)
    if ($Entry.Prompts -and $Entry.Prompts.ContainsKey($Name)) { return $Entry.Prompts[$Name] }
    return $null
}

function Convert-ToBooleanDefault {
    param([string]$Value)
    return ($Value -match '^(?i:y|yes|true|1)$')
}

function Get-QwenMenuStartDefaults {
    param([System.Collections.IDictionary]$Config)
    $defaults = @{ FitTarget = Get-QwenEffectiveFitTarget }
    foreach ($name in @('ContextSize','Port','BatchSize','UBatchSize','Threads','CacheTypeK','CacheTypeV','MtpDraftNMax')) {
        $value = $Config[$name]
        if ($null -ne $value -and -not [string]::IsNullOrWhiteSpace([string]$value)) {
            $defaults[$name] = $value
        }
    }
    return $defaults
}

function Format-QwenMenuDefault {
    param($Value)
    if ($Value -is [array]) { return (($Value | ForEach-Object { Format-QwenMenuDefault $_ }) -join ',') }
    if ($Value -is [IFormattable]) { return $Value.ToString($null,[Globalization.CultureInfo]::InvariantCulture) }
    if ($Value -is [string]) { return $Value }
    return ''
}

function Get-EntryParameters {
    param($Entry, [string]$Path)
    $schema = @(Get-EntryParameterSchema -Entry $Entry -Path $Path)
    $values = @{}
    $startDefaults = @{}
    $editAdvanced = $false
    if ($Entry.Id -eq 'start') {
        $startDefaults = Get-QwenMenuStartDefaults -Config (Get-QwenConfig)
    }
    $askedAdvanced = $false
    foreach ($definition in $schema) {
        $name = [string]$definition.Name
        $meta = Get-PromptMeta -Entry $Entry -Name $name
        $ask = $Entry.GenericWizard -or $definition.Mandatory -or ($null -ne $meta) -or ($name -in $Entry.AskSwitches)
        if (-not $ask) { continue }

        if ($definition.IsSwitch) {
            $default = $false
            if ($meta -and $meta.ContainsKey('Default')) { $default = Convert-ToBooleanDefault -Value ([string]$meta.Default) }
            $label = if ($meta -and $meta.ContainsKey('Label')) { [string]$meta.Label } else { 'Включить параметр -' + $name + '?' }
            if (Read-YesNo -Prompt $label -Default $default) {
                $values[$name] = $true
                if ($Entry.Id -eq 'start' -and $name -eq 'EnableMtp') {
                    # CLI принимает 0 как сигнал взять глубину из профиля; в меню выбираем явную глубину.
                    $depthDefinition = $schema | Where-Object { $_.Name -eq 'MtpDraftNMax' } | Select-Object -First 1
                    $maxDepth = [int]$depthDefinition.Range[1]
                    $defaultDepth = 0
                    $depthDefault = if ([int]::TryParse((Format-QwenMenuDefault $startDefaults['MtpDraftNMax']), [ref]$defaultDepth) -and
                        $defaultDepth -ge 1 -and $defaultDepth -le $maxDepth) { [string]$defaultDepth } else { '' }
                    while ($true) {
                        $inputDepth = Read-RequiredText -Prompt "Глубина MTP (1–$maxDepth)" -Default $depthDefault -Required
                        $depth = 0
                        if ([int]::TryParse($inputDepth, [ref]$depth) -and $depth -ge 1 -and $depth -le $maxDepth) {
                            $values['MtpDraftNMax'] = $depth
                            break
                        }
                        Write-Host "Введите целое число от 1 до $maxDepth." -ForegroundColor Yellow
                    }
                }
            }
            continue
        }

        $defaultText = ''
        $choices = @()
        $label = $name
        $pathCompletion = $false
        $required = [bool]$definition.Mandatory
        if ($startDefaults.ContainsKey($name)) { $defaultText = Format-QwenMenuDefault $startDefaults[$name] }
        elseif ($definition.HasDefault) { $defaultText = Format-QwenMenuDefault $definition.DefaultValue }
        if ($meta) {
            if ($meta.ContainsKey('Default')) { $defaultText = Format-QwenMenuDefault $meta.Default }
            if ($meta.ContainsKey('Choices')) { $choices = @($meta.Choices) }
            if ($meta.ContainsKey('Label')) { $label = [string]$meta.Label }
            if ($meta.ContainsKey('Path')) { $pathCompletion = [bool]$meta.Path }
            if ($meta.ContainsKey('Required')) { $required = [bool]$meta.Required }
        }
        if ($definition.ValidateSet.Count -gt 0) { $choices = @($definition.ValidateSet) }
        if ($definition.ValidateSet.Count -eq 1 -and [string]::IsNullOrWhiteSpace($defaultText)) {
            $defaultText = [string]$definition.ValidateSet[0]
        }
        if ($meta -and $meta.ContainsKey('Advanced') -and $meta['Advanced']) {
            if (-not $askedAdvanced) {
                $editAdvanced = Read-YesNo -Prompt 'Изменить параметры профиля: KV, batch, потоки или запас VRAM?' -Default $false
                $askedAdvanced = $true
            }
            if (-not $editAdvanced) {
                if (-not [string]::IsNullOrWhiteSpace($defaultText)) {
                    $values[$name] = Get-ArgumentValue -Text $defaultText -TypeName $definition.TypeName -Name $name -Definition $definition
                }
                continue
            }
        }
        if ($name -match '(?i)path|file|dir|folder|source|imported|plan|profile|run_dir|out') { $pathCompletion = $true }
        if ($Entry.GenericWizard -and -not $meta -and $definition.TypeName -match 'Int32|Int64|Double') { $label += ' (число)' }
        if ($Entry.GenericWizard -and -not $meta -and -not $required -and [string]::IsNullOrWhiteSpace($defaultText)) {
            $label += ' (Enter — пропустить)'
        }
        while ($true) {
            $inputText = Read-RequiredText -Prompt $label -Default $defaultText -Candidates $choices -PathCompletion:$pathCompletion -Required:$required
            if ([string]::IsNullOrWhiteSpace($inputText)) { break }
            if ($meta -and $meta.ContainsKey('ChoiceAliases')) {
                $inputText = $inputText.Trim()
                if ($meta.ChoiceAliases.ContainsKey($inputText)) { $inputText = $meta.ChoiceAliases[$inputText] }
                $canonical = $choices | Where-Object { $_ -eq $inputText } | Select-Object -First 1
                if ($null -eq $canonical) {
                    Write-Host ('Допустимые значения: ' + ($choices -join ', ') + '.') -ForegroundColor Yellow
                    continue
                }
                $inputText = $canonical
            }
            try {
                # Ловим только ошибку преобразования: Esc обрабатывается выше и не считается неправильным значением.
                $parsed = Get-ArgumentValue -Text $inputText -TypeName $definition.TypeName -Name $name -Definition $definition
                if ($Entry.Id -eq 'start' -and $name -eq 'Port' -and $parsed -in @(18081,18083)) {
                    throw "Порт $parsed зарезервирован для другого сервера или Dev1 Lab."
                }
                if ($Entry.Id -eq 'start' -and $name -eq 'UBatchSize' -and $values.ContainsKey('BatchSize')) {
                    $effectiveBatch = if ($values.BatchSize -gt 0) { $values.BatchSize } else { $startDefaults.BatchSize }
                    $effectiveUBatch = if ($parsed -gt 0) { $parsed } else { $startDefaults.UBatchSize }
                    if ($effectiveUBatch -gt $effectiveBatch) {
                        throw "Micro-batch ($effectiveUBatch) не может превышать Batch ($effectiveBatch)."
                    }
                }
            } catch {
                Write-Host $_.Exception.Message -ForegroundColor Yellow
                continue
            }
            $values[$name] = $parsed
            break
        }
    }
    return $values
}

function Show-EntrySummary {
    param($Entry, $Parameters)
    Write-Host ''
    Write-Host ('  Действие: ' + $Entry.Title) -ForegroundColor Cyan
    Write-Host ('  Файл:     ' + $Entry.File) -ForegroundColor DarkGray
    if ($Parameters -and $Parameters.Count -gt 0) {
        Write-Host '  Параметры:' -ForegroundColor DarkGray
        foreach ($key in ($Parameters.Keys | Sort-Object)) {
            $value = $Parameters[$key]
            if ($value -is [array]) { $value = $value -join ',' }
            Write-QwenStatusRow -Parts @('    ', (New-QwenStatusPart ('-' + $key) 'Cyan'), (' ' + $value)) -UseColor (Test-QwenConsoleColor)
        }
    } else { Write-Host '  Параметры: значения скрипта по умолчанию.' -ForegroundColor DarkGray }
}

function ConvertTo-NativeArgument {
    param([string]$Value)
    if ($null -eq $Value) { return '""' }
    if ($Value.Length -gt 0 -and $Value -notmatch '[\s"]') { return $Value }
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    $slashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') { $slashes++; continue }
        if ($character -eq '"') {
            [void]$builder.Append(('\' * (2 * $slashes + 1)))
            [void]$builder.Append('"')
            $slashes = 0
            continue
        }
        if ($slashes -gt 0) { [void]$builder.Append(('\' * $slashes)); $slashes = 0 }
        [void]$builder.Append($character)
    }
    if ($slashes -gt 0) { [void]$builder.Append(('\' * (2 * $slashes))) }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Test-QwenEntryDefaultYes {
    param($Entry, [hashtable]$Parameters)
    if ($Entry.Risk -in @('ReadOnly','Preflight')) { return $true }
    # Accept the explicit, state-aware start/restart confirmation with Enter.
    if ($Entry.Id -eq 'start' -and $Entry.Risk -eq 'ServerMutation') { return $true }
    # The benchmark's capture modes collect existing evidence without running inference.
    return ($Entry.Id -eq 'benchmark' -and $Parameters -and
            $Parameters['Mode'] -in @('CaptureCurrent','CaptureLatest'))
}

function Get-QwenMenuStartPlan {
    param([hashtable]$Parameters, [switch]$ForBackendSwitch)
    $config = Get-QwenConfig
    $port = if ($Parameters.ContainsKey('Port')) { [int]$Parameters['Port'] } else { [int]$config.Port }
    if ($port -in @(18081,18083)) { throw "Порт $port зарезервирован для другого сервера или Dev1 Lab." }
    $target = Get-QwenLifecycleTarget -Paths (Get-QwenPaths -Config $config) -Port $port
    try {
        # При переключении сохраняется фактический порт, включая разовый -Port.
        if ($ForBackendSwitch) { $port = [int]$target.Port }
        $identity = Get-QwenStartTargetIdentity -Target $target -RequestedPort $port
        return [pscustomobject]@{ Identity=$identity; Restart=($identity -ne 'stopped'); ProcessId=$target.ProcessId; Port=$port }
    } finally {
        if ($target.Process) { $target.Process.Dispose() }
    }
}

function Read-QwenBenchmarkContexts {
    while ($true) {
        $text = Read-RequiredText -Prompt 'Контексты через запятую (по умолчанию только 131072)' -Default '131072' -Required
        $contexts = [System.Collections.Generic.List[int]]::new()
        $parts = $text -split ','
        foreach ($part in $parts) {
            $number = 0
            $token = $part.Trim()
            if ($token -notmatch '\A[0-9]{1,7}\z' -or
                -not [int]::TryParse($token, [Globalization.NumberStyles]::None,
                    [Globalization.CultureInfo]::InvariantCulture, [ref]$number) -or
                $number -lt 4096 -or $number -gt 1048576) { break }
            $contexts.Add($number)
        }
        if ($contexts.Count -eq $parts.Count) { return ,($contexts.ToArray()) }
        Write-Host 'Укажите один или несколько размеров от 4096 до 1048576 через запятую (цифры 0–9).' -ForegroundColor Yellow
    }
}

function Invoke-PowerShellEntry {
    param($Entry)
    $path = Join-Path $script:Root $Entry.File
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Точка входа не найдена: $path" }
    $parameters = Get-EntryParameters -Entry $Entry -Path $path

    if ($Entry.Id -eq 'benchmark' -and $parameters.ContainsKey('Mode') -and $parameters['Mode'] -eq 'Matrix') {
        Write-Host ''
        Write-Host '  ВНИМАНИЕ: Matrix — старый режим. Контексты ниже 128K противоречат текущему плану.' -ForegroundColor Yellow
        $parsedContexts = Read-QwenBenchmarkContexts
        if (@($parsedContexts | Where-Object { $_ -lt 131072 }).Count -gt 0) {
            $phrase = Read-MenuLine -Prompt 'Для запуска ниже 128K введите ALLOW-LOWER-CONTEXTS' -Candidates @('ALLOW-LOWER-CONTEXTS')
            if ($phrase -ne 'ALLOW-LOWER-CONTEXTS') { Write-Host 'Отменено.' -ForegroundColor Yellow; return }
        }
        $parameters['ContextsCsv'] = $parsedContexts -join ','
    }

    $startPlan = $null
    $switching = $Entry.Id -eq 'switch-backend'
    if ($switching -or $Entry.Id -eq 'start') {
        $startPlan = Get-QwenMenuStartPlan -Parameters $parameters -ForBackendSwitch:$switching
        if ($startPlan.Restart -and -not $switching) { $parameters['Restart'] = $true }
    }
    Show-EntrySummary -Entry $Entry -Parameters $parameters
    $riskPrompt = switch ($Entry.Risk) {
        'LongRunning' { 'Запустить длительный тест/эксперимент?' }
        'ServerMutation' { 'Выполнить действие над сервером?' }
        'ConfigMutation' { 'Изменить конфигурацию OpenCode?' }
        'BackendInstall' { 'Проверить и при необходимости скачать официальный upstream backend?' }
        'Inference' { 'Отправить inference-запрос на сервер?' }
        default { 'Запустить выбранный скрипт?' }
    }
    if ($switching) {
        $riskPrompt = if ($startPlan.Restart) {
            "Сменить backend? При смене сервер (PID $($startPlan.ProcessId), порт $($startPlan.Port)) перезапустится, активные запросы прервутся и KV-кэш сбросится."
        } else { 'Сменить backend? Сервер останется остановленным.' }
    } elseif ($startPlan) {
        if ($startPlan.Restart) {
            $riskPrompt = "Перезапустить Qwen4 (PID $($startPlan.ProcessId), порт $($startPlan.Port))? Активные запросы прервутся."
        } else {
            $riskPrompt = "Запустить Qwen4 на порту $($startPlan.Port)?"
        }
    }
    if (-not (Read-YesNo -Prompt $riskPrompt -Default (Test-QwenEntryDefaultYes $Entry $parameters))) { Write-Host 'Отменено.' -ForegroundColor Yellow; return }
    if ($Entry.Risk -eq 'Unknown') {
        $phrase = Read-MenuLine -Prompt 'Скрипт не классифицирован. Введите RUN-UNKNOWN для запуска' -Candidates @('RUN-UNKNOWN')
        if ($phrase -ne 'RUN-UNKNOWN') { Write-Host 'Отменено.' -ForegroundColor Yellow; return }
    }
    if (-not (Test-EntryAllowedImmediatelyBeforeLaunch -Entry $Entry)) {
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }

    if ($startPlan) {
        # The target can change while the menu waits for confirmation.
        $recheck = Get-QwenMenuStartPlan -Parameters $parameters -ForBackendSwitch:$switching
        if ($recheck.Identity -cne $startPlan.Identity -or $recheck.Port -ne $startPlan.Port) {
            throw 'Состояние сервера изменилось. Выберите действие заново.'
        }
        if ($switching) { $parameters['MenuSwitchTicket'] = $startPlan.Identity }
        else { $parameters['MenuStartTicket'] = $startPlan.Identity }
    }

    # Run every PowerShell entry point in a child process: several legacy scripts use `exit`,
    # which would otherwise close this menu's own PowerShell session. Capture the complete
    # combined child output into a per-run project log while keeping live console output.
    $currentProcess = Get-Process -Id $PID -ErrorAction Stop
    $psExe = $currentProcess.Path
    if (-not $psExe -or -not (Test-Path -LiteralPath $psExe -PathType Leaf)) {
        $command = Get-Command 'pwsh.exe' -ErrorAction SilentlyContinue
        if (-not $command) { $command = Get-Command 'powershell.exe' -ErrorAction SilentlyContinue }
        if (-not $command) { throw 'Не удалось определить исполняемый файл PowerShell.' }
        $psExe = $command.Source
    }
    $native = @('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$path)
    foreach ($key in ($parameters.Keys | Sort-Object)) {
        $value = $parameters[$key]
        if ($value -is [bool]) {
            if ($value) { $native += ('-' + $key) }
        } elseif ($value -is [array]) {
            $native += ('-' + $key)
            foreach ($item in $value) { $native += [string]$item }
        } else {
            $native += ('-' + $key)
            $native += [string]$value
        }
    }
    # The menu's ServerMutation confirmation authorizes the full switch. The
    # child process has redirected stdin, so it must not prompt a second time.
    if ($Entry.Id -eq 'switch-backend') {
        $native += '-ConfirmRunningRestart'
    }
    $argumentLine = (($native | ForEach-Object { ConvertTo-NativeArgument -Value ([string]$_) }) -join ' ')
    $logDirectory = Join-Path $script:Root 'data\dev1\launch-logs'
    New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
    $logStamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $childLog = Join-Path $logDirectory ($logStamp + '.powershell.log')
    Write-Host ''
    Write-Host ('  Каталог: ' + $script:Root) -ForegroundColor DarkGray
    Write-Host ('  ' + (ConvertTo-NativeArgument -Value $psExe) + ' ' + $argumentLine) -ForegroundColor DarkGray
    Write-Host ('  ' + ('-' * 76)) -ForegroundColor DarkGray
    $display = if (Test-QwenConsoleColor) { { param([AllowEmptyString()][string]$Line) Write-QwenConsoleLine $Line -UseColor $true } }
    $exitCode = Invoke-LoggedNativeCommand -Executable $psExe -Arguments $native -LogPath $childLog -CommandLabel "$psExe $argumentLine" -DisplayLine $display
    Write-Host ('  stdout/stderr: ' + $childLog) -ForegroundColor DarkGray
    if ($exitCode -ne 0) {
        Write-Host ('Скрипт завершился с кодом ' + $exitCode) -ForegroundColor Red
    } else {
        Write-Host 'Скрипт завершён.' -ForegroundColor Green
    }
    Write-Host ''
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Get-PythonCommand {
    # The repository always uses its own embedded CPython. A machine-wide
    # Python/py.exe may exist, but is deliberately neither detected nor used.
    $python = Join-Path $script:Root 'core\python313\python.exe'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        throw ('Embedded Python не найден: ' + $python + '. Проверьте содержимое core\python313.')
    }
    $probe = & $python -B -c "import sys; from core.runtime_contract import RUNTIME_IMPORT_PROBE; exec(RUNTIME_IMPORT_PROBE); print('%d.%d.%d|%d|%d|%d' % (sys.version_info[0],sys.version_info[1],sys.version_info[2],sys.flags.dont_write_bytecode,sys.flags.isolated,int('site' in sys.modules)))" 2>&1
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        throw ('Embedded Python не прошёл запуск: ' + ($probe -join ' '))
    }
    $runtimeState = (($probe | Select-Object -Last 1) -as [string]).Trim()
    if ($runtimeState -ne '3.13.3|1|1|0') {
        throw ('Embedded Python имеет неожиданный режим. Ожидалось 3.13.3|-B|isolated|site-startup-disabled; получено: ' + $runtimeState)
    }
    return [pscustomobject]@{ Exe=$python; Prefix=@('-B'); Version='3.13.3' }
}

function Get-QwenConfiguredKeyFile {
    $config = Get-QwenConfig
    if ($config.UseApiKey) { return [string](Get-QwenPaths -Config $config).KeyFile }
    return ''
}

function Get-QwenInstallationReport {
    $python = Join-Path $script:Root 'core\python313\python.exe'
    $check = Join-Path $script:Root 'core\startup_check.py'
    $issues = @()
    $keyFile = ''
    try { $keyFile = Get-QwenConfiguredKeyFile } catch {}
    try {
        if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Embedded Python не найден.' }
        $argsCheck = @('-B','-X','utf8',$check,'check')
        if ($keyFile) { $argsCheck += @('--api-key-file',$keyFile) }
        $output = @(& $python @argsCheck 2>&1)
        if ($LASTEXITCODE -ne 0) { throw 'Embedded Python не запускается.' }
        $report = ($output -join "`n") | ConvertFrom-Json
        $issues += @($report.issues)
    } catch {
        $issues += [pscustomobject]@{code='runtime'; action=$null; message='Не удалось проверить embedded Python. Распакуйте полный ZIP репозитория заново. Source ZIP для ревью не содержит runtime.'}
    }
    try {
        $config = Get-QwenConfig
        $paths = Get-QwenPaths -Config $config
        if (-not (Test-Path -LiteralPath $paths.Server -PathType Leaf)) {
            $action = if ($config.BackendId -eq 'upstream') { 'install-upstream' } else { $null }
            $issues += [pscustomobject]@{code='backend'; action=$action; message=('Не найден выбранный backend: ' + $paths.Server)}
        }
        $modelFiles = @($paths.Shard1,$paths.Shard2)
        foreach ($key in @('VisionProjector','UpstreamLora')) {
            if ($config[$key] -and ($key -ne 'UpstreamLora' -or $config.BackendId -eq 'upstream')) {
                $modelFiles += Resolve-QwenPath $config[$key]
            }
        }
        $missing = @($modelFiles | Where-Object { -not (Test-Path -LiteralPath $_ -PathType Leaf) })
        if ($missing.Count -gt 0) {
            $issues += [pscustomobject]@{code='models'; action='hf-model-download'; message=('Не найдены файлы модели: ' + (($missing | ForEach-Object { Split-Path -Leaf $_ }) -join ', '))}
        }
    } catch {
        $issues += [pscustomobject]@{code='config'; action=$null; message='Не удалось прочитать пути из config/qwen4.psd1. Проверьте конфигурацию проекта.'}
    }
    [pscustomobject]@{Issues=@($issues); KeyFile=$keyFile}
}

function Invoke-QwenInstallationRepair {
    param([object[]]$Entries)
    # Recheck on demand: user may have moved files or changed config after launch.
    $script:InstallationReport = Get-QwenInstallationReport
    Clear-QwenMenuScreen
    Write-Host ''
    Write-QwenConsoleLine '=== Проверка установки ==='
    if ($script:InstallationReport.Issues.Count -eq 0) {
        Write-QwenConsoleLine '[OK] Проблем с переносом не найдено.'
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }
    $choices = @()
    foreach ($item in $script:InstallationReport.Issues) {
        if ($item.action) {
            $choices += $item
            Write-QwenStatusRow -UseColor (Test-QwenConsoleColor) -Parts @(
                '  ', (New-QwenStatusPart ('[{0}]' -f $choices.Count) 'Cyan'), (' ' + $item.message))
        } else {
            Write-QwenConsoleLine ('  [WARN] ' + $item.message)
        }
    }
    if (-not $choices.Count) { [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата'); return }
    while ($true) {
        $raw = Read-MenuLine -Prompt 'Номер исправления (Enter или Esc — назад)'
        if ([string]::IsNullOrWhiteSpace($raw)) { return }
        $number = 0
        if ([int]::TryParse($raw,[ref]$number) -and $number -ge 1 -and $number -le $choices.Count) { break }
        Write-Host ('Введите номер от 1 до ' + $choices.Count + '.') -ForegroundColor Yellow
    }
    $action = $choices[$number-1].action
    if ($action -in @('install-upstream','hf-model-download')) {
        $entry = $Entries | Where-Object Id -eq $action | Select-Object -First 1
        if ($entry) { Invoke-Entry -Entry $entry }
    } elseif ($action -in @('hf','hf-recover','host','opencode')) {
        if ($action -eq 'hf') {
            $blocked = Test-EntryBlocked -Entry ([pscustomobject]@{Risk='LongRunning'}) -Snapshot (Get-ProcessSnapshot)
            if ($blocked) {
                Write-QwenConsoleLine ('[WARN] ' + $blocked)
                [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
                return
            }
        }
        $question = switch ($action) {
            'hf' { 'Сохранить старое окружение и скачать пакеты в новое .venv\hf?' }
            'hf-recover' { 'Вернуть старое HF-окружение и сохранить незавершённую копию? Интернет не нужен.' }
            'host' { 'Сохранить копию host.json и перенести только пути внутри старого проекта?' }
            'opencode' { 'Сохранить копию конфига OpenCode и заменить только ссылку на ключ Qwen4?' }
        }
        if (-not (Read-YesNo -Prompt $question -Default $false)) { return }
        $runtime = Get-PythonCommand
        $path = Join-Path $script:Root 'core\startup_check.py'
        $log = Join-Path $script:ProjectTemp ('startup-repair-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '.log')
        $display = if (Test-QwenConsoleColor) { { param([AllowEmptyString()][string]$Line) Write-QwenConsoleLine $Line -UseColor $true } }
        $repairArgs = @('-B','-X','utf8',$path,$action)
        if ($action -eq 'opencode') {
            $keyFile = Get-QwenConfiguredKeyFile
            if (-not $keyFile -or $keyFile -ine $script:InstallationReport.KeyFile) {
                throw 'ApiKeyFile изменился после проверки. Откройте R заново; конфигурация OpenCode не изменена.'
            }
            $repairArgs += @('--api-key-file',$keyFile)
        }
        $code = Invoke-LoggedNativeCommand -Executable $runtime.Exe -Arguments $repairArgs -LogPath $log -DisplayLine $display
        if ($code -ne 0) { Write-QwenConsoleLine ('[ERROR] Исправление не завершилось. Журнал: ' + $log) }
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
    }
    $script:InstallationReport = Get-QwenInstallationReport
}

function Format-NativeCommand {
    param([string]$Executable, [string[]]$Arguments = @())
    $all = @($Executable) + @($Arguments)
    return (($all | ForEach-Object { ConvertTo-NativeArgument -Value ([string]$_) }) -join ' ')
}

# Same executable, prefix and full script path that Invoke-PythonScript actually runs,
# so the preview can be pasted into a shell without guessing 'lab.py' or a short file name.
function Format-PythonCommand {
    param([string]$Path, [string[]]$Arguments = @())
    $python = Get-PythonCommand
    return (Format-NativeCommand -Executable $python.Exe -Arguments (@($python.Prefix) + @($Path) + @($Arguments)))
}

function Invoke-PythonScript {
    param([string]$Path, [string[]]$Arguments = @(), [int[]]$AllowedExitCodes = @(0))
    $python = Get-PythonCommand
    $all = @($python.Prefix) + @($Path) + @($Arguments)
    $logDirectory = Join-Path $script:Root 'data\dev1\launch-logs'
    New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
    $logStamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $outputLog = Join-Path $logDirectory ($logStamp + '.stdout.log')
    $display = if (Test-QwenConsoleColor) { { param([AllowEmptyString()][string]$Line) Write-QwenConsoleLine $Line -UseColor $true } }
    # У лаборатории отдельный сервер; после Ctrl+C ей нужно время закрыть процесс и записать checkpoint.
    $cancelOptions = @{}
    if ([IO.Path]::GetFileName($Path) -ieq 'lab.py') { $cancelOptions.CancelGraceMilliseconds = 15000 }
    $code = Invoke-LoggedNativeCommand -Executable $python.Exe -Arguments $all -LogPath $outputLog `
        -CommandLabel (Format-NativeCommand -Executable $python.Exe -Arguments $all) -DisplayLine $display -Foreground @cancelOptions
    Write-Host ('  stdout/stderr: ' + $outputLog) -ForegroundColor DarkGray
    if ($null -ne $code -and $code -ne 0 -and $AllowedExitCodes -notcontains [int]$code) { Write-Host ('Python завершился с кодом ' + $code) -ForegroundColor Red }
    if ($null -eq $code) { throw 'Не удалось получить код завершения Python.' }
    return [int]$code
}

function Invoke-PythonCapture {
    param([string]$Path, [string[]]$Arguments = @(), [switch]$Quiet)
    $python = Get-PythonCommand
    $all = @($python.Prefix) + @($Path) + @($Arguments)
    $logDirectory = Join-Path $script:Root 'data\dev1\launch-logs'
    New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
    $logStamp = (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '-' + [Guid]::NewGuid().ToString('N').Substring(0,8)
    $outputLog = Join-Path $logDirectory ($logStamp + '.stdout.log')
    # Предупреждения остаются в логе, а JSON разбирается только из stdout.
    $captured = Invoke-LoggedNativeCommand -Executable $python.Exe -Arguments $all -LogPath $outputLog -Capture -Foreground
    if (-not $Quiet) { Write-Host ('  stdout/stderr: ' + $outputLog) -ForegroundColor DarkGray }
    return [pscustomobject]@{ Output=$captured.StdOut; ExitCode=$captured.ExitCode; LogPath=$outputLog }
}

function Read-OutputPath {
    param([string]$Prompt, [string]$Default, [ValidateSet('Leaf','Container')][string]$Kind='Leaf')
    return Read-QwenMenuPath -Prompt $Prompt -Default $Default -Kind $Kind -Required
}

function Invoke-V4PreparationWizard {
    param([string]$ScriptPath, [string]$V3Directory)

    $hostPath = Join-Path $V3Directory 'host.json'
    $projectRoot = Split-Path -Parent (Split-Path -Parent $V3Directory)
    $plansDirectory = Join-Path $V3Directory 'plans'
    $probeDirectory = Join-Path $V3Directory 'capabilities'
    New-Item -ItemType Directory -Force -Path $plansDirectory,$probeDirectory | Out-Null
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'

    Write-Host ''
    Write-Host '  QWEN4 ADAPTIVE V4 — ПОШАГОВАЯ ПОДГОТОВКА' -ForegroundColor Cyan
    Write-Host '  Этот мастер создаёт локальную конфигурацию, проверяет backend и строит план.' -ForegroundColor DarkGray
    Write-Host '  Сам по себе мастер НЕ загружает модель и НЕ запускает инференс до отдельного подтверждения EXECUTE.' -ForegroundColor Green

    # Step 1: host.json is a local machine-path description, not a secret store.
    Write-Host ''
    Write-Host '  ШАГ 1/3 — host.json: локальные пути машины' -ForegroundColor Cyan
    Write-Host '  В файле находятся путь к llama-server.exe, два GGUF shard, CUDA vendor, корень проекта, порты и GPU index.' -ForegroundColor DarkGray
    Write-Host '  API-ключей и других секретов в host.json нет. Новый файл строится из config\qwen4.psd1.' -ForegroundColor DarkGray

    $needCreateHost = $false
    $originalHost = $null
    if (Test-Path -LiteralPath $hostPath -PathType Leaf) {
        $originalHost = [IO.File]::ReadAllBytes($hostPath)
        try { $hostData = Get-Content -LiteralPath $hostPath -Raw -Encoding UTF8 | ConvertFrom-Json }
        catch { $hostData = $null }
        $required = @('server','shard1','shard2','vendor','v2_root')
        $validHost = $hostData -is [pscustomobject] -and -not @($required | Where-Object {
            $field = $hostData.PSObject.Properties[$_]
            -not $field -or $field.Value -isnot [string] -or [string]::IsNullOrWhiteSpace($field.Value)
        }).Count
        if (-not $validHost) {
            Write-Host ('  Существующий host.json не читается или не содержит обязательных путей: ' + $hostPath) -ForegroundColor Yellow
            if (-not (Read-YesNo -Prompt 'Сохранить его backup и создать новый из config?' -Default $false)) { return }
            $needCreateHost = $true
        } else {
            Write-Host '  Найден существующий host.json:' -ForegroundColor Green
            Write-Host ('    Backend: ' + $hostData.server) -ForegroundColor DarkGray
            Write-Host ('    Shard 1: ' + $hostData.shard1) -ForegroundColor DarkGray
            Write-Host ('    Shard 2: ' + $hostData.shard2) -ForegroundColor DarkGray
            Write-Host ('    CUDA vendor: ' + $hostData.vendor) -ForegroundColor DarkGray
            Write-Host ('    Project root: ' + $hostData.v2_root) -ForegroundColor DarkGray
            $settings = @(foreach ($name in 'port','guard_port','gpu_index') {
                $field = $hostData.PSObject.Properties[$name]
                if ($field -and $null -ne $field.Value) { $field.Value } else { 'по умолчанию' }
            })
            Write-Host ('    Lab port / protected port: {0} / {1}; GPU index: {2}' -f $settings) -ForegroundColor DarkGray
            if (-not (Read-YesNo -Prompt 'Использовать существующий host.json? Выбирайте N, если меняли backend или каталог модели.' -Default $true)) {
                $needCreateHost = $true
            }
        }
    } else {
        $needCreateHost = $true
    }

    if ($needCreateHost) {
        # Старый host.json остаётся на месте до успешной проверки нового.
        $candidateHost = "$hostPath.$([Guid]::NewGuid().ToString('N')).tmp"
        try {
            Write-Host '  Создаю черновик host.json из текущего config/qwen4.psd1...' -ForegroundColor Cyan
            $pythonExit = Invoke-PythonScript -Path $ScriptPath -Arguments @('make-host','--out',$candidateHost)
            if ($pythonExit -ne 0 -or -not (Test-Path -LiteralPath $candidateHost -PathType Leaf)) {
                throw 'Не удалось создать host.json. Старый файл не изменён.'
            }
            $hostData = Get-Content -LiteralPath $candidateHost -Raw -Encoding UTF8 | ConvertFrom-Json
            $required = @('server','shard1','shard2','vendor','v2_root')
            if (-not $hostData -or @($required | Where-Object {
                -not $hostData.PSObject.Properties[$_] -or [string]::IsNullOrWhiteSpace([string]$hostData.$_)
            }).Count) { throw 'Новый host.json неполный. Старый файл не изменён.' }
            Write-Host '  Черновик host.json. Проверьте показанные пути:' -ForegroundColor Green
            Write-Host ('    Backend: ' + $hostData.server) -ForegroundColor DarkGray
            Write-Host ('    Shard 1: ' + $hostData.shard1) -ForegroundColor DarkGray
            Write-Host ('    Shard 2: ' + $hostData.shard2) -ForegroundColor DarkGray
            Write-Host ('    CUDA vendor: ' + $hostData.vendor) -ForegroundColor DarkGray
            if (-not (Read-YesNo -Prompt 'Пути соответствуют вашей установленной LM Studio и модели?' -Default $true)) {
                Write-Host 'Остановлено. Старый host.json не изменён.' -ForegroundColor Yellow
                return
            }
            if ($null -ne $originalHost) {
                if ([Convert]::ToBase64String([IO.File]::ReadAllBytes($hostPath)) -cne [Convert]::ToBase64String($originalHost)) {
                    throw 'host.json изменился во время работы мастера; перезапись отменена.'
                }
                $backup = $hostPath + '.backup-' + [Guid]::NewGuid().ToString('N')
                [IO.File]::Replace($candidateHost, $hostPath, $backup)
                Write-Host ('  Старый host.json сохранён: ' + $backup) -ForegroundColor Yellow
            } else { [IO.File]::Move($candidateHost, $hostPath) }
        } finally { [IO.File]::Delete($candidateHost) }
    }

    $hostProjectRoot = [string]$hostData.v2_root
    if (-not [string]::IsNullOrWhiteSpace($hostProjectRoot)) {
        try {
            $expectedRoot = [IO.Path]::GetFullPath($projectRoot).TrimEnd('\','/')
            $actualRoot = [IO.Path]::GetFullPath($hostProjectRoot).TrimEnd('\','/')
            if (-not [string]::Equals($expectedRoot,$actualRoot,[StringComparison]::OrdinalIgnoreCase)) {
                Write-Host ('  host.json указывает на другой project root: ' + $actualRoot) -ForegroundColor Red
                Write-Host ('  Текущий проект: ' + $expectedRoot) -ForegroundColor DarkGray
                Write-Host '  Откажусь запускать probe с чужим root, чтобы не перепутать PID/lock scope.' -ForegroundColor Yellow
                return
            }
        } catch { throw ('Не удалось нормализовать project root из host.json: ' + $_.Exception.Message) }
    }

    $missing = @()
    $requiredPaths = @(
        [pscustomobject]@{ Name='server'; Path=[string]$hostData.server },
        [pscustomobject]@{ Name='shard1'; Path=[string]$hostData.shard1 },
        [pscustomobject]@{ Name='shard2'; Path=[string]$hostData.shard2 },
        [pscustomobject]@{ Name='vendor'; Path=[string]$hostData.vendor },
        [pscustomobject]@{ Name='v2_root'; Path=[string]$hostData.v2_root }
    )
    foreach ($item in $requiredPaths) {
        if ([string]::IsNullOrWhiteSpace($item.Path) -or -not (Test-Path -LiteralPath $item.Path)) {
            $missing += ('{0}: {1}' -f $item.Name,$item.Path)
        }
    }
    if ($missing.Count -gt 0) {
        Write-Host '  Не найдены обязательные пути:' -ForegroundColor Red
        foreach ($item in $missing) { Write-Host ('    ' + $item) -ForegroundColor Red }
        Write-Host '  Probe не сможет пройти. Исправьте config/qwen4.psd1 / host.json и повторите мастер.' -ForegroundColor Yellow
        return
    }

    # Step 2: backend capability probe; --version/--help only, no model load/inference.
    Write-Host ''
    Write-Host '  ШАГ 2/3 — V4 capability probe' -ForegroundColor Cyan
    Write-Host '  Будут вызваны только llama-server.exe --version и --help.' -ForegroundColor DarkGray
    Write-Host '  Проверяются commit 59b7165, обязательные флаги, поддержка MTP и MoE cache. GGUF веса не загружаются; инференса нет.' -ForegroundColor DarkGray
    $capabilitiesPath = Join-Path $probeDirectory ('v4-capabilities-' + $stamp + '.json')
    $pythonExit = Invoke-PythonScript -Path $ScriptPath -Arguments @('v4-probe','--host',$hostPath,'--out',$capabilitiesPath)
    if ($pythonExit -ne 0 -or -not (Test-Path -LiteralPath $capabilitiesPath -PathType Leaf)) {
        throw 'Capability probe завершился ошибкой. План не создан; изучите сообщение backend выше.'
    }
    $caps = Get-Content -LiteralPath $capabilitiesPath -Raw -Encoding UTF8 | ConvertFrom-Json
    Write-Host ('  Backend: ' + $caps.backend_version.Trim()) -ForegroundColor Green
    Write-Host ('  MTP depth 1: ' + $caps.features.mtp_depth_1 + '; MTP depth 3: ' + $caps.features.mtp_depth_3) -ForegroundColor DarkGray
    Write-Host ('  MoE Expert Cache: ' + $caps.features.moe_cache) -ForegroundColor DarkGray
    Write-Host ('  Capability record: ' + $capabilitiesPath) -ForegroundColor DarkGray

    # Step 3: offline plan construction.
    Write-Host ''
    Write-Host '  ШАГ 3/3 — построение screening-плана' -ForegroundColor Cyan
    Write-Host '  Это офлайн-операция: она не запускает llama-server, не использует GPU и не меняет config/qwen4.psd1.' -ForegroundColor Green
    Write-Host '  Один случай — один холодный запрос примерно на 109421 входной токен и 192 выходных токена.' -ForegroundColor DarkGray
    Write-Host '  Screening ранжирует параметры; он не проверяет тёплые запросы, качество и полноценный OpenCode-сеанс.' -ForegroundColor DarkGray

    $maxCases = 18
    if ($caps.features.mtp_depth_1) { $maxCases++ }
    if ($caps.features.mtp_depth_3) { $maxCases++ }
    if ($caps.features.moe_cache) { $maxCases += 3 }
    if ($maxCases -gt 23) { $maxCases = 23 }
    $budgetChoices = @('8','12','18',[string]$maxCases) | Select-Object -Unique
    $budgetNumber = Read-QwenMenuInt -Prompt ('Число случаев, включая контроль (максимум ' + $maxCases + ')') -Default $maxCases -Min 1 -Max $maxCases -Candidates $budgetChoices
    $planPath = Join-Path $plansDirectory ('v4-screen-' + $stamp + '.json')
    $pythonExit = Invoke-PythonScript -Path $ScriptPath -Arguments @('v4-plan','--capabilities',$capabilitiesPath,'--budget',[string]$budgetNumber,'--out',$planPath)
    if ($pythonExit -ne 0 -or -not (Test-Path -LiteralPath $planPath -PathType Leaf)) { throw 'Не удалось создать V4 screening plan.' }
    $planData = Get-Content -LiteralPath $planPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $caseCount = @($planData.cases).Count
    Write-Host ''
    Write-Host ('  План готов: {0} случаев из доступных {1}.' -f $caseCount,$maxCases) -ForegroundColor Green
    Write-Host ('  Файл плана: ' + $planPath) -ForegroundColor DarkGray
    foreach ($caseItem in $planData.cases) {
        $profile = $caseItem.profile
        Write-Host ('    {0,-34} B={1,-4} U={2,-4} T={3,-2} MTP={4} MoE={5} Fit={6}' -f $caseItem.id,$profile.batch,$profile.ubatch,$profile.threads,$profile.mtp,$profile.moe_cache,$profile.fit_target) -ForegroundColor DarkGray
    }
    $baseMinutes = [math]::Ceiling($caseCount * 13.4)
    $highMinutes = [math]::Ceiling($baseMinutes * 1.25)
    Write-Host ('  Ориентир длительности: {0}–{1} минут (примерно {2:N1}–{3:N1} ч). Это грубая оценка по прошлому cold-прогону Q8 U256, не гарантия.' -f $baseMinutes,$highMinutes,($baseMinutes/60.0),($highMinutes/60.0)) -ForegroundColor Yellow
    Write-Host '  UBatch 768/1024 и MoE cache могут быть остановлены memory guard. Не обходите защиту.' -ForegroundColor Yellow
    Write-Host '  Рабочий config не меняется. Ни один screening-кандидат автоматически не становится production-профилем.' -ForegroundColor DarkGray

    if (-not (Read-YesNo -Prompt 'Запустить этот screening сейчас на реальном backend/GPU?' -Default $false)) {
        Write-Host ''
        Write-Host '  План сохранён, инференс не запускался.' -ForegroundColor Green
        Write-Host ('  Позже откройте Dev1 Lab → run и укажите: ' + $planPath) -ForegroundColor Cyan
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
        return
    }

    $snapshot = Get-ProcessSnapshot
    if (-not $snapshot.ProcessScanAvailable -or $snapshot.AnyServer -or $snapshot.Exclusive.Count -gt 0) {
        throw 'Live screening запрещён: остановите управляемый llama-server на 18082, legacy matrix и другие inference/optimizer процессы. Мастер ничего не запускал.'
    }
    $runName = Read-QwenRunName -Prompt 'Имя запуска' -Default ('v4-screen-' + $stamp)
    $timeout = Read-QwenMenuInt -Prompt 'Таймаут одного запроса, секунд' -Default 3600 -Min 30 -Max 14400 -Candidates @('3600','5400','7200')
    Write-Host ''
    Write-Host '  LIVE RUN: для каждого случая будет отдельно запущен и остановлен принадлежащий лаборатории backend.' -ForegroundColor Yellow
    Write-Host '  Перед стартом проверяются protected ports, backend/model/code provenance, свободная RAM/VRAM и telemetry.' -ForegroundColor DarkGray
    Write-Host '  Результаты и checkpoint будут в data\dev1\runs\' -ForegroundColor DarkGray
    $phrase = Read-MenuLine -Prompt 'Для запуска введите EXECUTE' -Candidates @('EXECUTE')
    if ($phrase -cne 'EXECUTE') { Write-Host 'Live-запуск отменён. План сохранён.' -ForegroundColor Yellow; return }

    $runArgs = @('run',$planPath,'--host',$hostPath,'--run-name',$runName,'--timeout',$timeout,'--execute')
    Write-Host ''
    Write-Host ('  Запускаю: ' + (Format-PythonCommand -Path $ScriptPath -Arguments $runArgs)) -ForegroundColor DarkGray
    $runCode = Invoke-PythonScript -Path $ScriptPath -Arguments $runArgs
    $runDirectory = Join-Path (Join-Path $V3Directory 'runs') $runName
    if ($runCode -ne 0) {
        Write-Host ('  Runner остановился с кодом ' + $runCode + '. Checkpoint и evidence сохранены: ' + $runDirectory) -ForegroundColor Red
        Write-Host '  После разбора причины используйте Dev1 Lab → run с тем же plan и --resume.' -ForegroundColor Yellow
    } else {
        Write-Host ('  Screening завершён. Run directory: ' + $runDirectory) -ForegroundColor Green
        if (Read-YesNo -Prompt 'Сформировать V4 JSON/Markdown report сейчас?' -Default $true) {
            $reports = Join-Path $V3Directory 'reports'
            New-Item -ItemType Directory -Force -Path $reports | Out-Null
            $reportPath = Join-Path $reports ('v4-screen-' + $stamp + '.json')
            $pythonExit = Invoke-PythonScript -Path $ScriptPath -Arguments @('v4-report',$runDirectory,'--out',$reportPath)
            if ($pythonExit -eq 0) { Write-Host ('  Отчёт: ' + $reportPath) -ForegroundColor Green }
        }
        Write-Host '  Следующий этап — измерить комбинации победителей разных измерений и лишь затем построить ABBA validation.' -ForegroundColor Cyan
    }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Invoke-V3LabMenu {
    param($Entry)
    $scriptPath = Join-Path $script:Root $Entry.File
    $v3Dir = Join-Path $script:Root 'data\dev1'
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) { throw 'lab/dev1/lab.py не найден.' }
    $commands = @(
        [pscustomobject]@{ Id='final-run'; Title='Финальная приёмка 128K (автоматический отбор и контроль)' },
        [pscustomobject]@{ Id='final-status'; Title='Статус финальной приёмки' },
        [pscustomobject]@{ Id='final-bundle'; Title='Экспорт финальной приёмки в ZIP' },
        [pscustomobject]@{ Id='v4-wizard'; Title='V4: пошаговая подготовка и запуск screening' },
        [pscustomobject]@{ Id='make-host'; Title='Создать host.json (локальные пути, без секретов)' },
        [pscustomobject]@{ Id='import-v2'; Title='Импортировать архив/каталог результатов v2' },
        [pscustomobject]@{ Id='plan-screen'; Title='Построить screening-план' },
        [pscustomobject]@{ Id='plan-probe'; Title='Построить короткий backend/API probe' },
        [pscustomobject]@{ Id='plan-pilot'; Title='Построить pilot-план' },
        [pscustomobject]@{ Id='plan-validate'; Title='Построить парный validation-план' },
        [pscustomobject]@{ Id='plan-mtp'; Title='Построить отдельный MTP-план' },
        [pscustomobject]@{ Id='v4-probe'; Title='V4: проверить возможности установленного backend (без инференса)' },
        [pscustomobject]@{ Id='v4-plan'; Title='V4: построить адаптивную матрицу оптимизации' },
        [pscustomobject]@{ Id='v4-combine-plan'; Title='V4: построить комбинации из измеренных победителей' },
        [pscustomobject]@{ Id='v4-refine-plan'; Title='V4: выбрать кандидата и построить ABBA validation' },
        [pscustomobject]@{ Id='v4-report'; Title='V4: отчёт по adaptive screening' },
        [pscustomobject]@{ Id='show-plan'; Title='Показать состав плана' },
        [pscustomobject]@{ Id='run'; Title='Запустить план (dry-run по умолчанию)' },
        [pscustomobject]@{ Id='status'; Title='Статус / checkpoint запуска' },
        [pscustomobject]@{ Id='report'; Title='Сформировать отчёт' },
        [pscustomobject]@{ Id='bundle'; Title='Упаковать результаты в ZIP' }
    )
    Clear-QwenMenuScreen
    Write-Host ''
    Write-Host '  DEV1 LAB — команды' -ForegroundColor Cyan
    for ($i=0; $i -lt $commands.Count; $i++) { Write-Host ('  [{0,2}] {1} — {2}' -f ($i+1),$commands[$i].Id,$commands[$i].Title) }
    $selected = Read-QwenMenuCommand -Prompt 'Команда (номер/имя, Tab — автодополнение)' -Commands $commands -AllowPrefix
    if (-not $selected) { return }
    $command = $selected.Id
    if ($command -eq 'v4-wizard') {
        Invoke-V4PreparationWizard -ScriptPath $scriptPath -V3Directory $v3Dir
        return
    }

    $cliArgs = @($command)
    switch ($command) {
        'final-run' {
            $source = Read-QwenMenuPath -Prompt 'ZIP или папка ЗАВЕРШЁННОЙ матрицы v2' -Kind Any -Existing -Required
            $runName = Read-QwenRunName -Prompt 'Имя финального прогона' -Default 'final-128k'
            $depth = '1'
            if (Read-YesNo -Prompt 'Испытать ранее измеренный MTP3 вместо осторожного MTP1? Экспериментально.' -Default $false) { $depth = '3' }
            $cliArgs += @($source,'--run-name',$runName,'--mtp-depth',$depth)
            if (Test-Path -LiteralPath (Join-Path $v3Dir 'host.json') -PathType Leaf) {
                if (Read-YesNo -Prompt 'Использовать существующий host.json?' -Default $true) { $cliArgs += @('--host',(Join-Path $v3Dir 'host.json')) }
            }
            if (Read-YesNo -Prompt 'Возобновить существующий прогон с тем же архивом и глубиной MTP?' -Default $false) {
                $cliArgs += '--resume'
                if (Read-YesNo -Prompt 'Повторить только технически не завершённый случай? После разбора причины.' -Default $false) { $cliArgs += '--retry-failed' }
            }
            if (Read-YesNo -Prompt 'Начать реальный финальный инференс? Enter — только план.' -Default $false) {
                $snapshot = Get-ProcessSnapshot
                if (-not $snapshot.ProcessScanAvailable -or $snapshot.AnyServer -or $snapshot.Exclusive.Count -gt 0) {
                    throw 'Финальный прогон требует остановить все llama-server, v2 и optimizer.'
                }
                $phrase = Read-MenuLine -Prompt 'Для запуска реального backend введите EXECUTE' -Candidates @('EXECUTE')
                if ($phrase -ne 'EXECUTE') { throw 'Live-запуск отменён.' }
                $cliArgs += '--execute'
            }
        }
        'final-status' {
            $runName = Read-QwenRunName -Prompt 'Имя финального прогона' -Default 'final-128k'
            $cliArgs += @('--run-name',$runName)
        }
        'final-bundle' {
            $runName = Read-QwenRunName -Prompt 'Имя финального прогона' -Default 'final-128k'
            $out = Read-OutputPath -Prompt 'ZIP результатов' -Default (Join-Path $v3Dir ('exports\' + $runName + '.zip'))
            $cliArgs += @('--run-name',$runName,'--out',$out)
        }
        'make-host' {
            $out = Read-OutputPath -Prompt 'Куда записать host.json' -Default (Join-Path $v3Dir 'host.json')
            $cliArgs += @('--out',$out)
        }
        'import-v2' {
            $source = Read-QwenMenuPath -Prompt 'ZIP или каталог результатов v2' -Kind Any -Existing -Required
            $out = Read-OutputPath -Prompt 'Файл импорта' -Default (Join-Path $v3Dir 'v2-import.json')
            $cliArgs += @($source,'--out',$out)
        }
        'plan-screen' {
            $source = Read-QwenMenuPath -Prompt 'Файл v2-import.json' -Default (Join-Path $v3Dir 'v2-import.json') -Kind Leaf -Existing -Required
            $budget = Read-QwenMenuInt -Prompt 'Максимум новых screening-профилей' -Default 8 -Min 1 -Max 24 -Candidates @('4','6','8')
            $out = Read-OutputPath -Prompt 'Файл плана' -Default (Join-Path $v3Dir 'plans\screen.json')
            $cliArgs += @($source,'--out',$out,'--budget',[string]$budget)
            if (Read-YesNo -Prompt 'Включить исследовательскую MoE-cache ветку?' -Default $false) { $cliArgs += '--include-moe' }
        }
        'plan-probe' {
            $profile = Read-QwenMenuPath -Prompt 'Profile JSON (Enter — профиль по умолчанию)' -Kind Leaf -Existing
            $out = Read-OutputPath -Prompt 'Файл плана' -Default (Join-Path $v3Dir 'plans\probe.json')
            if ($profile) { $cliArgs += @('--profile',$profile) }
            $cliArgs += @('--out',$out)
        }
        'plan-pilot' {
            $profile = Read-QwenMenuPath -Prompt 'Profile JSON (Enter — профиль по умолчанию)' -Kind Leaf -Existing
            $out = Read-OutputPath -Prompt 'Файл плана' -Default (Join-Path $v3Dir 'plans\pilot.json')
            if ($profile) { $cliArgs += @('--profile',$profile) }
            $cliArgs += @('--out',$out)
        }
        'plan-validate' {
            $mode = Read-QwenMenuChoice -Prompt 'Источник кандидата: profile или screen-run' -Choices @('profile','screen-run') -Default 'screen-run'
            if ($mode -eq 'profile') {
                $source = Read-QwenMenuPath -Prompt 'Profile JSON' -Kind Leaf -Existing -Required
                $cliArgs += @('--profile',$source)
            } else {
                $source = Read-QwenMenuPath -Prompt 'Каталог screen-run' -Kind Container -Existing -Required
                $cliArgs += @('--screen-run',$source)
            }
            $out = Read-OutputPath -Prompt 'Файл плана' -Default (Join-Path $v3Dir 'plans\validation.json')
            $cliArgs += @('--out',$out)
        }
        'plan-mtp' {
            $profile = Read-QwenMenuPath -Prompt 'Profile JSON' -Kind Leaf -Existing -Required
            $out = Read-OutputPath -Prompt 'Файл плана' -Default (Join-Path $v3Dir 'plans\mtp.json')
            $cliArgs += @('--profile',$profile,'--out',$out)
        }
        'v4-probe' {
            $hostConfigPath = Read-QwenMenuPath -Prompt 'host.json' -Default (Join-Path $v3Dir 'host.json') -Kind Leaf -Existing -Required
            $out = Read-OutputPath -Prompt 'Файл backend-capabilities' -Default (Join-Path $v3Dir 'capabilities.json')
            $cliArgs += @('--host',$hostConfigPath,'--out',$out)
        }
        'v4-plan' {
            $caps = Read-QwenMenuPath -Prompt 'Файл capabilities.json' -Default (Join-Path $v3Dir 'capabilities.json') -Kind Leaf -Existing -Required
            $budget = Read-QwenMenuInt -Prompt 'Бюджет screening (число случаев включая контроль; полный план — до 23)' -Default 23 -Min 1 -Max 23 -Candidates @('8','12','18','23')
            $out = Read-OutputPath -Prompt 'Файл плана' -Default (Join-Path $v3Dir ('plans\v4-screen-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json'))
            $cliArgs += @('--capabilities',$caps,'--budget',$budget,'--out',$out)
        }
        'v4-refine-plan' {
            $runDir = Read-QwenMenuPath -Prompt 'Каталог завершённого v4-screen либо v4-combination-screen запуска' -Kind Container -Existing -Required
            $candidate = Read-QwenMenuInt -Prompt 'Номер кандидата из top-3 отчёта' -Default 1 -Min 1 -Max 3 -Candidates @('1','2','3')
            $out = Read-OutputPath -Prompt 'Файл validation-плана' -Default (Join-Path $v3Dir ('plans\v4-validation-' + $candidate + '.json'))
            $cliArgs += @($runDir,'--candidate-index',$candidate,'--out',$out)
        }
        'v4-combine-plan' {
            $runDir = Read-QwenMenuPath -Prompt 'Каталог завершённого one-factor v4-screen запуска' -Kind Container -Existing -Required
            $budgetValue = Read-QwenMenuInt -Prompt 'Бюджет комбинаций, включая контроль' -Default 8 -Min 2 -Max 23 -Candidates @('4','6','8','12')
            $out = Read-OutputPath -Prompt 'Файл комбинационного плана' -Default (Join-Path $v3Dir ('plans\v4-combination-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json'))
            $cliArgs += @($runDir,'--budget',[string]$budgetValue,'--out',$out)
        }
        'v4-report' {
            $runDir = Read-QwenMenuPath -Prompt 'Каталог v4-screen или v4-combination-screen запуска' -Kind Container -Existing -Required
            $out = Read-OutputPath -Prompt 'JSON отчёта' -Default (Join-Path $v3Dir 'reports\v4-screen.json')
            $cliArgs += @($runDir,'--out',$out)
        }
        'show-plan' {
            $plan = Read-QwenMenuPath -Prompt 'Файл плана JSON' -Kind Leaf -Existing -Required
            $cliArgs += $plan
        }
        'run' {
            $plan = Read-QwenMenuPath -Prompt 'Файл плана JSON' -Kind Leaf -Existing -Required
            $hostConfigPath = Read-QwenMenuPath -Prompt 'host.json' -Default (Join-Path $v3Dir 'host.json') -Kind Leaf -Existing -Required
            $runName = Read-QwenRunName -Prompt 'Имя запуска' -Default ('menu-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
            $timeout = Read-QwenMenuInt -Prompt 'Таймаут одного запроса, секунд' -Default 3600 -Min 30 -Max 14400 -Candidates @('1800','3600','5400')
            $cliArgs += @($plan,'--host',$hostConfigPath,'--run-name',$runName,'--timeout',$timeout)
            if (Read-YesNo -Prompt 'Возобновить существующий запуск?' -Default $false) {
                $cliArgs += '--resume'
                if (Read-YesNo -Prompt 'Повторить FAILED cases? Только после разбора причин.' -Default $false) { $cliArgs += '--retry-failed' }
            }
            if (Read-YesNo -Prompt 'Выполнить LIVE inference? По умолчанию только DRY RUN.' -Default $false) {
                $snapshot = Get-ProcessSnapshot
                if (-not $snapshot.ProcessScanAvailable -or $snapshot.AnyServer -or $snapshot.Exclusive.Count -gt 0) {
                    throw 'Live v3 запрещён: обнаружен работающий llama-server / v2 matrix / optimizer. Сначала завершите предыдущую серию.'
                }
                $phrase = Read-MenuLine -Prompt 'Для запуска реального backend введите EXECUTE' -Candidates @('EXECUTE')
                if ($phrase -ne 'EXECUTE') { throw 'Live-запуск отменён.' }
                $cliArgs += '--execute'
            }
        }
        'status' {
            $runDir = Read-QwenMenuPath -Prompt 'Каталог запуска (например runs\screen01)' -Kind Container -Existing -Required
            $cliArgs += $runDir
        }
        'report' {
            $runDir = Read-QwenMenuPath -Prompt 'Каталог завершённого запуска' -Kind Container -Existing -Required
            $out = Read-OutputPath -Prompt 'JSON отчёта' -Default (Join-Path $v3Dir 'reports\report.json')
            $cliArgs += @($runDir,'--out',$out)
        }
        'bundle' {
            $runDir = Read-QwenMenuPath -Prompt 'Каталог завершённого запуска' -Kind Container -Existing -Required
            $out = Read-OutputPath -Prompt 'ZIP результатов' -Default (Join-Path $v3Dir 'exports\run-results.zip')
            $cliArgs += @($runDir,'--out',$out)
        }
    }

    Write-Host ''
    Write-Host ('  Каталог: ' + $script:Root) -ForegroundColor DarkGray
    Write-Host ('  ' + (Format-PythonCommand -Path $scriptPath -Arguments $cliArgs)) -ForegroundColor DarkGray
    if ($command -eq 'run' -and $cliArgs -notcontains '--execute') {
        Write-Host '  DRY RUN: backend, процессы и API не будут затронуты.' -ForegroundColor Green
    }
    $live = $cliArgs -contains '--execute'
    if (-not (Read-YesNo -Prompt 'Выполнить эту команду?' -Default (-not $live))) { return }
    if ($live -and -not (Test-EntryAllowedImmediatelyBeforeLaunch -Entry @{Risk='LiveV3'})) { return }
    if ($command -eq 'final-run' -and $live) {
        $python = Get-PythonCommand
        $all = @($python.Prefix) + @($scriptPath) + @($cliArgs)
        $native = ($all | ForEach-Object { ConvertTo-NativeArgument -Value ([string]$_) }) -join ' '
        $launchDir = Join-Path $v3Dir 'launch-logs'
        New-Item -ItemType Directory -Force -Path $launchDir | Out-Null
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        $stdout = Join-Path $launchDir ($stamp + '.stdout.log')
        $stderr = Join-Path $launchDir ($stamp + '.stderr.log')
        $process = Start-Process -FilePath $python.Exe -ArgumentList $native -WorkingDirectory $script:Root -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
        if ($process.WaitForExit(2500)) {
            Write-Host ('  Runner завершился при запуске. Exit: ' + $process.ExitCode) -ForegroundColor Yellow
            if (Test-Path -LiteralPath $stderr) { Get-Content -LiteralPath $stderr -Tail 30 }
        } else { Write-Host ('  Финальная приёмка запущена в фоне. PID: ' + $process.Id) -ForegroundColor Green }
        Write-Host ('  Статус: final-status. Лог: ' + $stdout)
        Write-Host ('  Ошибки: ' + $stderr)
    } else { [void](Invoke-PythonScript -Path $scriptPath -Arguments $cliArgs) }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Invoke-QualityLabMenu {
    param($Entry)
    $scriptPath = Join-Path $script:Root $Entry.File
    $commands = @('generate','score')
    Clear-QwenMenuScreen
    $cmd = Read-QwenMenuChoice -Prompt 'Quality Lab: generate или score' -Choices $commands -Default 'generate'
    $cliArgs = @($cmd)
    if ($cmd -eq 'generate') {
        $out = Read-OutputPath -Prompt 'Каталог корпуса' -Kind Container -Default (Join-Path (Join-Path $script:Root 'data\dev1') 'quality-corpus')
        $records = Read-QwenMenuInt -Prompt 'Число записей (это не число токенов)' -Default 2300 -Min 300 -Max ([int]::MaxValue) -Candidates @('2300','2500','2800')
        $cliArgs += @('--out',$out,'--records',$records)
    } else {
        $manifest = Read-QwenMenuPath -Prompt 'expected.json / manifest' -Kind Leaf -Existing -Required
        $response = Read-QwenMenuPath -Prompt 'Файл ответа модели/API' -Kind Leaf -Existing -Required
        $cliArgs += @($manifest,$response)
        if (Read-YesNo -Prompt 'Файл содержит полный API response?' -Default $true) { $cliArgs += '--api-response' }
        $out = Read-QwenMenuPath -Prompt 'Сохранить отчёт в файл (Enter — только экран)' -Kind Leaf
        if ($out) { $cliArgs += @('--out',$out) }
    }
    Write-Host ('  Каталог: ' + $script:Root) -ForegroundColor DarkGray
    Write-Host ('  ' + (Format-PythonCommand -Path $scriptPath -Arguments $cliArgs)) -ForegroundColor DarkGray
    if (Read-YesNo -Prompt 'Выполнить offline-команду?' -Default $true) { [void](Invoke-PythonScript -Path $scriptPath -Arguments $cliArgs) }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Invoke-AnalyzeMatrix {
    param($Entry)
    $scriptPath = Join-Path $script:Root $Entry.File
    $input = Read-QwenMenuPath -Prompt 'JSON/файл результатов матрицы' -Kind Leaf -Existing -Required
    $cliArgs = @($input)
    $out = Read-QwenMenuPath -Prompt 'Сохранить screening JSON (Enter — только экран)' -Kind Leaf
    if ($out) { $cliArgs += @('--out',$out) }
    Write-Host ('  Каталог: ' + $script:Root) -ForegroundColor DarkGray
    Write-Host ('  ' + (Format-PythonCommand -Path $scriptPath -Arguments $cliArgs)) -ForegroundColor DarkGray
    if (Read-YesNo -Prompt 'Выполнить offline-анализ?' -Default $true) { [void](Invoke-PythonScript -Path $scriptPath -Arguments $cliArgs) }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Invoke-MockServerMenu {
    param($Entry)
    $scriptPath = Join-Path $script:Root $Entry.File
    $port = Read-QwenMenuInt -Prompt 'Порт mock-сервера (только 127.0.0.1)' -Default 18084 -Min 1024 -Max 65535 -Candidates @('18084','18085') -Excluded @((Get-QwenConfig).Port,18081,18082,18083)
    $keyPath = Read-QwenMenuPath -Prompt 'Файл тестового API key' -Default (Join-Path $script:Root 'data\secrets\mock-api-key.txt') -Kind Leaf -Required
    $createKey = -not (Test-Path -LiteralPath $keyPath -PathType Leaf)
    if ($createKey -and -not (Read-YesNo -Prompt 'Файла нет. Создать локальный mock-only ключ при запуске?' -Default $true)) { return }
    $cacheK = Read-QwenMenuChoice -Prompt 'Тип K-cache' -Choices @('q8_0','q4_0') -Default 'q8_0'
    $mtp = Read-YesNo -Prompt 'Включить синтетические MTP counters?' -Default $false
    $cliArgs = @('--port',[string]$port,'--api-key-file',$keyPath,'--cache-type-k',$cacheK)
    if ($mtp) { $cliArgs += '--spec-type' }
    Write-Host ''
    Write-Host '  ВНИМАНИЕ: это fake backend. Он возвращает синтетические ответы и не является Qwen4.' -ForegroundColor Yellow
    Write-Host ('  Каталог: ' + $script:Root) -ForegroundColor DarkGray
    Write-Host ('  ' + (Format-PythonCommand -Path $scriptPath -Arguments $cliArgs)) -ForegroundColor DarkGray
    if (-not (Read-YesNo -Prompt 'Запустить mock-сервер в этом окне? Ctrl+C — остановить.' -Default $false)) { return }
    if ($createKey) {
        $parent = Split-Path -Parent $keyPath
        [void][IO.Directory]::CreateDirectory($parent)
        # Не перезаписываем файл, появившийся между вводом пути и подтверждением.
        $stream = [IO.File]::Open($keyPath,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write)
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes('mock-' + [Guid]::NewGuid().ToString('N'))
            $stream.Write($bytes,0,$bytes.Length)
        } finally { $stream.Dispose() }
        Write-Host ('Создан тестовый ключ: ' + $keyPath) -ForegroundColor DarkGray
    }
    [void](Invoke-PythonScript -Path $scriptPath -Arguments $cliArgs)
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Get-OpenCodeSyncEndpointArguments {
    $config = Get-QwenConfig
    $paths = Get-QwenPaths -Config $config
    $endpoint = Get-QwenLiveLocalEndpoint -Config $config -Paths $paths
    if ($endpoint.Host -notin @('127.0.0.1','localhost')) { throw 'OpenCode синхронизируется только с локальным IPv4-адресом сервера.' }
    $arguments = @('--host', $endpoint.Host, '--port', [string]$endpoint.Port)
    if ($config.UseApiKey) {
        if (-not (Test-Path -LiteralPath $paths.KeyFile -PathType Leaf)) { throw 'Файл ключа из конфигурации сервера не найден.' }
        $arguments += @('--key-file', $paths.KeyFile)
    } else { $arguments += '--no-api-key' }
    return $arguments
}

function Invoke-OpenCodeSyncMenu {
    param($Entry)
    $syncPath = Join-Path $script:Root 'integrations\opencode\sync_opencode.py'
    $verifyPath = Join-Path $script:Root 'integrations\opencode\verify_opencode.py'
    if (-not (Test-Path -LiteralPath $syncPath -PathType Leaf)) { throw 'sync_opencode.py не найден.' }
    $commands = @(
        [pscustomobject]@{ Id='sync'; Title='Прописать актуальную модель (запись, бэкап)'; File=$syncPath; Args=@(); Confirm='Изменить конфигурацию OpenCode?'; Allowed=@(0) },
        [pscustomobject]@{ Id='check'; Title='Проверить расхождения (ничего не пишет)'; File=$syncPath; Args=@('--check'); Confirm='Проверить конфигурацию OpenCode?'; Allowed=@(0,2) }
    )
    if (Test-Path -LiteralPath $verifyPath -PathType Leaf) {
        $commands += [pscustomobject]@{ Id='verify'; Title='Сверить конфиг с живым сервером'; File=$verifyPath; Args=@(); Confirm='Проверить подключение OpenCode?'; Allowed=@(0) }
        $commands += [pscustomobject]@{ Id='verify-chat'; Title='Сверить и выполнить короткий chat-запрос'; File=$verifyPath; Args=@('--chat'); Confirm='Отправить короткий inference-запрос?'; Allowed=@(0) }
    }
    Clear-QwenMenuScreen
    Write-Host ''
    Write-Host '  OPENCODE — синхронизация провайдера qwen4-abl' -ForegroundColor Cyan
    for ($i=0; $i -lt $commands.Count; $i++) {
        Write-Host ('  [{0,2}] {1} — {2}' -f ($i+1),$commands[$i].Id,$commands[$i].Title)
    }
    $command = Read-QwenMenuCommand -Prompt 'Действие (номер/имя, Tab — автодополнение)' -Default 'check' -Commands $commands
    if (-not $command) { return }
    $commandArguments = @($command.Args)
    $endpointArgs = @(Get-OpenCodeSyncEndpointArguments)
    if ($command.Id -in @('sync','check')) { $commandArguments += $endpointArgs }
    else { $commandArguments += @('--expected-port', $endpointArgs[3]) }
    Write-Host ''
    Write-Host ('  Каталог: ' + $script:Root) -ForegroundColor DarkGray
    Write-Host ('  ' + (Format-PythonCommand -Path $command.File -Arguments $commandArguments)) -ForegroundColor DarkGray
    $defaultYes = ($command.Id -notin @('sync','verify-chat'))
    if (-not (Read-YesNo -Prompt $command.Confirm -Default $defaultYes)) { Write-Host 'Отменено.' -ForegroundColor Yellow; return }
    # Проверяем ещё раз после подтверждения: сохранённый provider может
    # указывать на старый, теперь занятый другим приложением порт.
    if ((@(Get-OpenCodeSyncEndpointArguments) -join [char]0) -cne ($endpointArgs -join [char]0)) {
        throw 'Endpoint или режим авторизации изменился после подтверждения. Откройте OpenCode Sync заново.'
    }
    if ($command.Id -eq 'verify-chat') {
        $blocked = Test-EntryBlocked -Entry ([pscustomobject]@{Risk='Inference'}) -Snapshot (Get-ProcessSnapshot)
        if ($blocked) { Write-Host ('  ЗАБЛОКИРОВАНО: ' + $blocked) -ForegroundColor Yellow; return }
    }
    [void](Invoke-PythonScript -Path $command.File -Arguments $commandArguments -AllowedExitCodes $command.Allowed)
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Invoke-ProjectTransferEntry {
    param($Entry)
    $scriptPath = Join-Path $script:Root $Entry.File
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) { throw ('Инструмент передачи проекта не найден: ' + $scriptPath) }
    $arguments = @('--root', $script:Root)
    if ($Entry.Id -eq 'capture-diff') { $arguments += '--yes' }
    Write-Host ''
    Write-Host ('  Действие: ' + $Entry.Title) -ForegroundColor Cyan
    if ($Entry.Id -eq 'capture-diff') {
        Write-Host '  Результат: diff.zip (корень проекта)' -ForegroundColor DarkGray
        Write-Host '  Содержимое: Git diff HEAD (staged + unstaged), untracked, binary patch, status и дерево.' -ForegroundColor DarkGray
        Write-Host '  Секреты, data/* runtime и локальные логи исключаются.' -ForegroundColor DarkGray
        Write-Host '  Важно: перед отправкой всё равно проверьте diff.patch и WORKTREE_TREE.md.' -ForegroundColor Yellow
    } else {
        Write-Host '  Результат: source_ГГГГММДД-ЧЧММСС.zip (корень проекта)' -ForegroundColor DarkGray
        Write-Host '  Содержимое: чистые исходники, SOURCE_TREE_INDEX.txt, SOURCE_MANIFEST.json с SHA256.' -ForegroundColor DarkGray
        Write-Host '  Секреты, data/* runtime и локальные логи исключаются.' -ForegroundColor DarkGray
    }
    Write-Host ('  Команда: ' + (Format-PythonCommand -Path $scriptPath -Arguments $arguments)) -ForegroundColor DarkGray
    if (-not (Read-YesNo -Prompt 'Создать архив передачи проекта?' -Default $true)) {
        Write-Host 'Отменено.' -ForegroundColor Yellow
        return
    }
    $code = Invoke-PythonScript -Path $scriptPath -Arguments $arguments
    if ($null -ne $code -and [int]$code -ne 0) {
        Write-Host ('Экспорт завершился с кодом ' + $code) -ForegroundColor Red
    }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Show-HFManagerStatus {
    param($State, [switch]$Details, [string]$LogPath = '')
    $color = Test-QwenTestGateConsoleColor
    $runtime = $State.embedded_runtime
    $project = $State.project_venv
    $model = $State.model
    $files = @($model.files | Where-Object { $null -ne $_ })
    $validCount = @($files | Where-Object { $_.valid }).Count
    $sizeOnly = @($files | Where-Object { $_.valid -and (
        -not $_.PSObject.Properties['verification'] -or $_.verification -ne 'sha256') }).Count

    $runtimePart = if ($runtime.valid) { New-QwenStatusPart ('готов, CPython ' + $runtime.version) 'Green' }
                   else { New-QwenStatusPart 'не прошёл проверку' 'Red' }
    $projectPart = switch ($project.state) {
        'ready'            { New-QwenStatusPart ('готово, huggingface_hub ' + $project.package_version) 'Green' }
        'absent'           { New-QwenStatusPart 'не установлено' 'DarkGray' }
        'incomplete'       { New-QwenStatusPart 'установка неполная' 'Yellow' }
        'venv_without_hf'  { New-QwenStatusPart 'пакеты HF не установлены' 'Yellow' }
        'invalid_directory' { New-QwenStatusPart 'каталог не распознан как окружение' 'Red' }
        'unsafe_symlink'   { New-QwenStatusPart 'каталог является ссылкой' 'Red' }
        'invalid_runtime'  { New-QwenStatusPart 'неверный Python окружения' 'Red' }
        'repair_pending'   { New-QwenStatusPart 'незавершённый ремонт; откройте R' 'Yellow' }
        default            { New-QwenStatusPart ('неизвестное состояние: ' + $project.state) 'Red' }
    }
    $modelPart = switch ($model.state) {
        'installed'          { New-QwenStatusPart 'установлена' 'Green' }
        'partial_or_invalid' { New-QwenStatusPart 'комплект неполный или повреждён' 'Yellow' }
        'missing'            { New-QwenStatusPart 'не скачана' 'DarkGray' }
        'config_error'       { New-QwenStatusPart 'ошибка конфигурации' 'Red' }
        default              { New-QwenStatusPart ('неизвестное состояние: ' + $model.state) 'Red' }
    }
    $pending = $model.PSObject.Properties['publication_pending']
    if ($pending -and $pending.Value -eq 'publication') {
        $modelPart = New-QwenStatusPart 'публикация не завершена; пункт 5 восстанавливает без сети' 'Yellow'
    } elseif ($pending -and $pending.Value -eq 'fetching') {
        $modelPart = New-QwenStatusPart 'загрузка не завершена; сначала проверьте процесс HF' 'Yellow'
    }
    $modelRow = @('  Модель: ', $modelPart)
    if ($files.Count -gt 0) { $modelRow += ('  ({0}/{1} файлов прошли проверку)' -f $validCount,$files.Count) }
    Write-QwenStatusRow -Parts $modelRow -UseColor $color
    if ($sizeOnly -gt 0) {
        Write-Host '    Часть файлов проверена только по размеру. SHA-256 всех: пункт 7.'
    } elseif ($files.Count -gt 0 -and $validCount -eq $files.Count) {
        Write-Host '    SHA-256 совпал для всех файлов.'
    }
    Write-QwenStatusRow -Parts @('  HF (.venv\hf): ', $projectPart) -UseColor $color
    Write-QwenStatusRow -Parts @('  Встроенный Python: ', $runtimePart) -UseColor $color

    if (-not $Details) {
        if (-not $runtime.valid -or $model.state -eq 'config_error' -or
            $project.state -notin @('ready','absent','incomplete','venv_without_hf')) {
            Write-Host '  Причины и пути: пункт 1 (Enter).'
        }
        return
    }

    Write-Host ''
    Write-Host '  Диагностика'
    Write-Host ('    Встроенный Python: ' + $runtime.path)
    if (-not $runtime.valid) {
        foreach ($field in @('missing','invalid')) {
            if ($runtime.PSObject.Properties[$field] -and $runtime.$field) {
                $label = if ($field -eq 'missing') { 'Отсутствуют' } else { 'Не прошли проверку' }
                Write-Host ("    {0}: {1}" -f $label,($runtime.$field -join ', '))
            }
        }
        if ($runtime.PSObject.Properties['isolated_pth'] -and -not $runtime.isolated_pth) {
            Write-Host '    Не подтверждена изоляция встроенного Python.'
        }
    }
    Write-Host ('    Окружение HF: ' + $project.path)
    if ($project.PSObject.Properties['python_version'] -and $project.python_version) { Write-Host ('    Python окружения: ' + $project.python_version) }
    if ($project.cli) { Write-Host ('    Точка входа HF: ' + $project.cli.path) }
    if ($project.PSObject.Properties['error'] -and $project.error) { Write-Host ('    Причина: ' + $project.error) }
    if ($model.state -eq 'config_error') { Write-Host ('    Причина: ' + $model.error) }
    if ($model.target) { Write-Host ('    Каталог LM Studio: ' + $model.target) }
    if ($files.Count -gt 0) {
        Write-Host ''
        Write-Host '  Файлы комплекта'
        foreach ($file in $files) {
            $expected = '{0:N2} GiB' -f ($file.expected_bytes / 1GB)
            $mark = if ($null -eq $file.actual_bytes) {
                New-QwenStatusPart '[НЕТ ФАЙЛА]' 'Yellow'
            } elseif (-not $file.valid) {
                New-QwenStatusPart '[НЕ СОВПАЛ]' 'Red'
            } elseif ($file.PSObject.Properties['verification'] -and $file.verification -eq 'sha256') {
                New-QwenStatusPart '[SHA256 OK]' 'Green'
            } else {
                New-QwenStatusPart '[SIZE OK]' 'Green'
            }
            Write-QwenStatusRow -Parts @('    ', $mark, (' ' + $file.name)) -UseColor $color
            if ($null -eq $file.actual_bytes) { Write-Host ('      Ожидается: ' + $expected) }
            elseif (-not $file.valid) {
                $check = if ($file.actual_bytes -ne $file.expected_bytes) { 'размер' } else { 'SHA-256' }
                Write-Host ('      Не совпал {0}. Размер: {1:N2} GiB / ожидается {2}' -f $check,($file.actual_bytes / 1GB),$expected)
            } else {
                Write-Host ('      ' + $expected)
            }
        }
    }
    Write-Host ''
    Write-Host '  Пакеты HF изолированы в .venv\hf. Системный Python не используется.'
    if ($LogPath) { Write-Host ('  Журнал проверки: ' + $LogPath) }
}

function Get-HFManagerCommands {
    @(
        [pscustomobject]@{ Id='status'; Group='ПРОВЕРКА'; Title='Подробности: файлы, пути и журнал' },
        [pscustomobject]@{ Id='install'; Group='ОКРУЖЕНИЕ HF'; Title='Установить или обновить' },
        [pscustomobject]@{ Id='reinstall'; Group='ОКРУЖЕНИЕ HF'; Title='Переустановить с нуля' },
        [pscustomobject]@{ Id='uninstall'; Group='ОКРУЖЕНИЕ HF'; Title='Удалить только .venv\hf' },
        [pscustomobject]@{ Id='download-current'; Group='МОДЕЛИ'; Title='Скачать комплект Qwen4 IQ4_XS' },
        [pscustomobject]@{ Id='download-custom'; Group='МОДЕЛИ'; Title='Скачать файлы из другого репозитория' },
        [pscustomobject]@{ Id='verify-files'; Group='МОДЕЛИ'; Title='Сверить SHA-256 всех файлов комплекта' }
    )
}

function Show-HFManagerMenu {
    param($State, [object[]]$Commands)
    $color = Test-QwenTestGateConsoleColor
    Write-Host ''
    Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart 'HUGGING FACE' 'Cyan'), ' | Менеджер моделей') -UseColor $color
    Show-HFManagerStatus -State $State
    $group = ''
    for ($i=0; $i -lt $Commands.Count; $i++) {
        $command = $Commands[$i]
        if ($command.Group -ne $group) {
            $group = $command.Group
            Write-Host ''
            Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart $group 'Cyan')) -UseColor $color
        }
        Write-QwenStatusRow -Parts @('    ', (New-QwenStatusPart ('[{0}]' -f ($i+1)) 'Cyan'),
            (' {0,-40} ' -f $command.Title), (New-QwenStatusPart $command.Id 'DarkGray')) -UseColor $color
    }
    Write-Host ''
    Write-Host '  Enter: подробности   Tab: дополнить   Esc: назад'
}

function Invoke-HFDownloadMenu {
    param($Entry)
    $scriptPath = Join-Path $script:Root $Entry.File
    if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) { throw 'hf_model.py не найден.' }
    $statusResult = Invoke-PythonCapture -Path $scriptPath -Arguments @('status') -Quiet
    $statusOutput = @($statusResult.Output)
    if ($statusResult.ExitCode -ne 0) { throw ('Не удалось определить состояние Hugging Face. Лог: ' + $statusResult.LogPath) }
    try { $status = (($statusOutput | Out-String).Trim() | ConvertFrom-Json) }
    catch { throw ('hf_model.py вернул некорректный status JSON. Лог: ' + $statusResult.LogPath) }

    $commands = @(Get-HFManagerCommands)
    Clear-QwenMenuScreen
    Show-HFManagerMenu -State $status -Commands $commands
    $selected = Read-QwenMenuCommand -Prompt 'Номер или команда' -Default 'status' -Commands $commands
    if (-not $selected) { return }

    if ($selected.Id -eq 'status') {
        Show-HFManagerStatus -State $status -Details -LogPath $statusResult.LogPath
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }
    if ($selected.Id -eq 'verify-files') {
        if (-not (Read-YesNo -Prompt 'Полностью прочитать GGUF и сверить SHA-256? Файлы не изменятся.' -Default $true)) { return }
        Write-Host '  Сверяю SHA-256 всех файлов. Это может занять несколько минут.'
        $checked = Invoke-PythonCapture -Path $scriptPath -Arguments @('status','--verify-hashes') -Quiet
        if ($checked.ExitCode -notin @(0,3)) { throw ('Проверка SHA-256 не выполнена. Лог: ' + $checked.LogPath) }
        try { $verified = (($checked.Output | Out-String).Trim() | ConvertFrom-Json) }
        catch { throw ('Проверка SHA-256 вернула некорректный JSON. Лог: ' + $checked.LogPath) }
        Show-HFManagerStatus -State $verified -Details -LogPath $checked.LogPath
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }

    if (-not $status.embedded_runtime.valid) {
        throw 'Embedded Python неполный. Проверьте core\python313; HF venv не создавался.'
    }

    if ($selected.Id -eq 'install') {
        Write-Host ''
        Write-Host '  Будет создано / обновлено только .venv\hf.' -ForegroundColor Cyan
        Write-Host '  Используется core\python313. huggingface_hub, hf_xet и их зависимости останутся внутри репозитория в .venv\hf.' -ForegroundColor DarkGray
        Write-Host '  Системный Python, его пакеты, другие окружения, HF cache и модели не проверяются и не изменяются.' -ForegroundColor DarkGray
        Write-Host '  При первой установке bootstrap pip будет загружен с bootstrap.pypa.io через PowerShell.' -ForegroundColor DarkGray
        $verb = if ($status.project_venv.state -eq 'ready') {'обновить'} else {'установить'}
        if (-not (Read-YesNo -Prompt ('Подтвердить: ' + $verb + ' проектный HF venv?') -Default $false)) { return }
        $pythonExit = Invoke-PythonScript -Path $scriptPath -Arguments @('install')
        if ($pythonExit -eq 0) { Write-Host '[PASS] Изолированный HF venv готов.' -ForegroundColor Green }
        else { Write-Host ('[FAIL] Установка завершилась с кодом ' + $pythonExit) -ForegroundColor Red }
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }

    if ($selected.Id -eq 'reinstall') {
        Write-Host '  Будет заменён только распознанный .venv\hf.' -ForegroundColor Yellow
        Write-Host '  Перед установкой старое окружение переименуется в backup; при ошибке оно будет восстановлено.' -ForegroundColor DarkGray
        Write-Host '  Скачанные модели, HF cache, embedded runtime и системный Python не затрагиваются.' -ForegroundColor DarkGray
        $phrase = Read-MenuLine -Prompt 'Для переустановки введите REINSTALL HF VENV' -Candidates @('REINSTALL HF VENV')
        if ($phrase -cne 'REINSTALL HF VENV') { Write-Host 'Отменено.' -ForegroundColor Yellow; return }
        $pythonExit = Invoke-PythonScript -Path $scriptPath -Arguments @('reinstall','--yes')
        if ($pythonExit -eq 0) { Write-Host '[PASS] HF venv переустановлен.' -ForegroundColor Green }
        else { Write-Host ('[FAIL] Переустановка завершилась с кодом ' + $pythonExit) -ForegroundColor Red }
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }

    if ($selected.Id -eq 'uninstall') {
        if (-not $status.project_venv.exists) { Write-Host 'Проектный .venv\hf уже отсутствует.' -ForegroundColor Green; [void](Read-MenuLine -Prompt 'Нажмите Enter'); return }
        Write-Host ('  Будет удалён только: ' + $status.project_venv.path) -ForegroundColor Yellow
        Write-Host '  Не будут удалены: core\python313, системный Python, HF cache, скачанные модели и остальные файлы проекта.' -ForegroundColor DarkGray
        $phrase = Read-MenuLine -Prompt 'Для удаления введите REMOVE HF VENV' -Candidates @('REMOVE HF VENV')
        if ($phrase -cne 'REMOVE HF VENV') { Write-Host 'Отменено.' -ForegroundColor Yellow; return }
        $pythonExit = Invoke-PythonScript -Path $scriptPath -Arguments @('uninstall','--yes')
        if ($pythonExit -eq 0) { Write-Host '[PASS] Проектный HF venv удалён.' -ForegroundColor Green }
        else { Write-Host ('[FAIL] Удаление завершилось с кодом ' + $pythonExit) -ForegroundColor Red }
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }

    if ($selected.Id -eq 'download-current' -and $status.PSObject.Properties['model'] -and $status.model.PSObject.Properties['publication_pending']) {
        $pending = $status.model.publication_pending
        if ($pending -eq 'fetching') { throw 'Есть прерванная загрузка GGUF. Проверьте, что процесс HF завершён; автоматическая замена не запущена.' }
        if ($pending -eq 'publication') {
            if (-not (Read-YesNo -Prompt 'Закончить восстановление предыдущей публикации GGUF без сети?' -Default $false)) { return }
            if ((Invoke-PythonScript -Path $scriptPath -Arguments @('recover-current')) -ne 0) { throw 'Не удалось восстановить публикацию GGUF.' }
            [void](Read-MenuLine -Prompt 'Нажмите Enter и заново откройте пункт загрузки для свежего плана')
            return
        }
    }

    $hfArgs = @()
    $hfColor = Test-QwenTestGateConsoleColor
    if ($selected.Id -eq 'download-current') {
        $hfArgs = @('download-current','--dry-run','--max-workers','2','--verify-hashes')
        Write-Host ''
        Write-Host '  Сверяю SHA-256 установленных GGUF. Большие файлы могут проверяться несколько минут.' -ForegroundColor Cyan
        $verifiedResult = Invoke-PythonCapture -Path $scriptPath -Arguments @('status','--verify-hashes') -Quiet
        if ($verifiedResult.ExitCode -notin @(0,3)) { throw ('Проверка SHA-256 не завершилась. Лог: ' + $verifiedResult.LogPath) }
        $status = ((@($verifiedResult.Output) | Out-String).Trim() | ConvertFrom-Json)
        if ($status.model.state -eq 'config_error') { throw $status.model.error }
        if ([string]$status.model.plan_fingerprint -cnotmatch '^[a-f0-9]{64}$') {
            throw 'Не удалось зафиксировать проверенный план загрузки; начните заново.'
        }
        $hfArgs += @('--planned-target', [string]$status.model.target, '--planned-fingerprint', [string]$status.model.plan_fingerprint)
        Write-Host ('  Целевой каталог: ' + $status.model.target) -ForegroundColor DarkGray
        $plannedFiles = @($status.model.files | Where-Object { -not $_.valid })
        if ($plannedFiles.Count -eq 0) {
            if (-not (Read-YesNo -Prompt 'SHA-256 совпал у всего комплекта. Всё равно скачать и заменить все файлы?' -Default $false)) { return }
            $hfArgs += '--replace-all'
            $plannedFiles = @($status.model.files)
        } elseif (@($plannedFiles | Where-Object { $_.exists }).Count) {
            if (-not (Read-YesNo -Prompt 'Заменить только файлы, не прошедшие проверку SHA-256?' -Default $false)) { return }
            $hfArgs += '--overwrite'
        }
        foreach ($file in $plannedFiles) {
            $hfArgs += @('--planned-key', [string]$file.key)
            Write-Host ('  {0} — {1}' -f $file.name,$file.repo) -ForegroundColor DarkGray
        }
    } else {
        $repoDefault = 'Qwen/Qwen4-35B-A3B'
        $repo = Read-RequiredText -Prompt 'HF repo-id (owner/repository)' -Default $repoDefault -Required -Validate {
            param($text)
            if ($text -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$') {
                return 'Укажите репозиторий Hugging Face в формате owner/repository.'
            }
        }
        $validateMasks = {
            param($text)
            $parts = @($text -split ';' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
            if (-not $parts.Count -or @($parts | Where-Object { $_ -match '^/|[\\:]|(?:^|/)\.\.(?:/|$)' }).Count) {
                return 'Введите хотя бы одну относительную маску, без абсолютных путей и ..'
            }
        }
        if ($repo -eq $repoDefault) {
            Write-QwenStatusRow -Parts @('  Формат весов: ', (New-QwenStatusPart 'safetensors' 'Cyan'), ' (не GGUF).') -UseColor $hfColor
            Write-QwenStatusRow -Parts @('  По умолчанию: конфигурация и токенизатор, ', (New-QwenStatusPart 'без весов' 'Cyan'), '.') -UseColor $hfColor
            $includeText = Read-RequiredText -Prompt 'Маски файлов через ;' -Default 'config.json;tokenizer.json' -Required -Validate $validateMasks
        } else {
            $includeText = Read-RequiredText -Prompt 'Маски файлов через ; (например *.gguf; для буквальной [ используйте [[] )' -Required -Validate $validateMasks
        }
        $targetDefault = Join-Path (Join-Path (Join-Path $env:USERPROFILE '.lmstudio\models') ($repo.Split('/')[0])) ($repo.Split('/')[1])
        $target = Read-QwenMenuPath -Prompt 'Целевой каталог LM Studio' -Default $targetDefault -Kind Container -Required
        $hfArgs = @('download-custom','--repo-id',$repo,'--target',$target,'--max-workers','2','--dry-run')
        $patterns = @($includeText -split ';' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        foreach ($pattern in $patterns) { $hfArgs += @('--include',$pattern) }
        Write-Host ''
        Write-QwenStatusRow -Parts @('  Репозиторий: ', (New-QwenStatusPart $repo 'Cyan')) -UseColor $hfColor
        Write-QwenStatusRow -Parts @('  Маски: ', (New-QwenStatusPart ($patterns -join '; ') 'Cyan')) -UseColor $hfColor
        Write-QwenStatusRow -Parts @('  Куда: ', $target) -UseColor $hfColor
    }

    if ($status.project_venv.state -eq 'repair_pending') { throw 'Сначала завершите восстановление HF через R в главном меню.' }
    if ($status.project_venv.state -in @('invalid_directory','unsafe_symlink','invalid_runtime')) {
        throw ('Каталог .venv\hf не прошёл проверку безопасности: ' + $status.project_venv.state + '. Автоматическое удаление запрещено; используйте диагностику.')
    }
    if ($status.project_venv.state -ne 'ready') {
        Write-Host '  HF CLI ещё не готов. Сначала будет создано или восстановлено изолированное окружение .venv\hf.' -ForegroundColor Yellow
        if (-not (Read-YesNo -Prompt 'Установить / обновить HF venv сейчас?' -Default $true)) { return }
        $pythonExit = Invoke-PythonScript -Path $scriptPath -Arguments @('install')
        if ($pythonExit -ne 0) { throw 'Не удалось подготовить проектный HF venv.' }
        $statusResult = Invoke-PythonCapture -Path $scriptPath -Arguments @('status')
        $statusOutput = @($statusResult.Output)
        if ($statusResult.ExitCode -ne 0) { throw ('Не удалось повторно проверить HF venv. Лог: ' + $statusResult.LogPath) }
        $status = (($statusOutput | Out-String).Trim() | ConvertFrom-Json)
        if ($status.project_venv.state -ne 'ready') { throw ('HF venv после установки не готов: ' + $status.project_venv.state) }
    }

    Write-Host ''
    Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart 'ШАГ 1/2' 'Cyan'), '  Пробная проверка: без скачивания файлов.') -UseColor $hfColor
    if ($selected.Id -eq 'download-custom') {
        # Между показом и подтверждением основная ветка на HF может измениться.
        $preview = Invoke-PythonCapture -Path $scriptPath -Arguments ($hfArgs + '--plan-json')
        $pythonExit = $preview.ExitCode
        try {
            $plan = ((@($preview.Output) | Out-String).Trim() | ConvertFrom-Json)
            if ($pythonExit -ne 0) {
                if ($plan.status -eq 'error') { Write-Host ('  ' + $plan.message) -ForegroundColor Red }
            } elseif ($plan.status -ne 'dry_run' -or [string]$plan.plan_fingerprint -cnotmatch '^[a-f0-9]{64}$' -or
                    [string]$plan.revision -cnotmatch '^[a-f0-9]{40}$' -or @($plan.files).Count -lt 1) {
                throw 'Недостаточно данных HF.'
            } else {
                Write-Host ('  Ревизия: ' + $plan.revision) -ForegroundColor Cyan
                $selectedFiles = @($plan.files)
                $plannedBytes = ($selectedFiles | Measure-Object -Property size -Sum).Sum
                Write-Host ('  Файлов: {0}; суммарно до {1:N0} Б' -f $selectedFiles.Count,$plannedBytes)
                foreach ($item in ($selectedFiles | Select-Object -First 12)) {
                    Write-Host ('    {0:N0} Б  {1}' -f $item.size,$item.name)
                }
                if ($selectedFiles.Count -gt 12) { Write-Host ('    Остальные файлы перечислены в журнале: ' + $preview.LogPath) -ForegroundColor DarkGray }
                Write-Host '  Существующие файлы с другим содержимым не заменяются.'
                $hfArgs += @('--planned-fingerprint', [string]$plan.plan_fingerprint)
            }
        } catch {
            $pythonExit = 1
            Write-Host '  Не удалось прочитать план HF.' -ForegroundColor Red
        }
    } else {
        $pythonExit = Invoke-PythonScript -Path $scriptPath -Arguments $hfArgs
    }
    if ($pythonExit -ne 0) {
        Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart '[ОШИБКА]' 'Red'), ' Пробная проверка не прошла. Загрузка не началась.') -UseColor $hfColor
        [void](Read-MenuLine -Prompt 'Нажмите Enter')
        return
    }
    Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart '[OK]' 'Green'), ' Пробная проверка прошла.') -UseColor $hfColor
    Write-Host ''
    Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart 'ШАГ 2/2' 'Yellow'), '  Реальная загрузка.') -UseColor $hfColor
    Write-QwenStatusRow -Parts @('  Введите ', (New-QwenStatusPart 'DOWNLOAD' 'Yellow'), ' для загрузки. Enter или Esc отменяют.') -UseColor $hfColor
    Write-Host '  Ctrl+C запрашивает остановку. Перед повтором дождитесь завершения процесса загрузки.'
    $confirm = Read-MenuLine -Prompt 'Подтверждение' -Candidates @('DOWNLOAD')
    if ($confirm -cne 'DOWNLOAD') {
        Write-QwenStatusRow -Parts @('  ', (New-QwenStatusPart '[ОТМЕНА]' 'Yellow'), ' Загрузка не началась.') -UseColor $hfColor
        return
    }
    $hfArgs = @($hfArgs | Where-Object { $_ -ne '--dry-run' }) + '--execute'
    $pythonExit = Invoke-PythonScript -Path $scriptPath -Arguments $hfArgs
    if ($pythonExit -ne 0) { Write-Host ('Загрузчик завершился с кодом ' + $pythonExit) -ForegroundColor Red }
    else { Write-Host 'Команда загрузки завершилась без ошибок.' -ForegroundColor Green }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Test-QwenTestGateConsoleColor {
    param(
        [bool]$OutputRedirected = [Console]::IsOutputRedirected,
        [bool]$NoColor = (Test-Path Env:NO_COLOR)
    )
    # Native Windows console colors work even if a parent sets TERM=dumb.
    return (-not $OutputRedirected -and -not $NoColor)
}

function Get-QwenTestGateHighlights {
    param([AllowEmptyString()][string]$Line)
    # Mirror the TestGate Python formatter. Only the interactive renderer uses these spans.
    $statusColors = @{ PASS='Green'; FAIL='Red'; ERROR='Red'; UNEXPECTED_SUCCESS='Red'; SKIP='Yellow'; XFAIL='Yellow' }
    if ($Line -cmatch '^====|^CATEGORY |^TOP 10 SLOWEST TESTS') {
        return [pscustomobject]@{Start=0; End=$Line.Length; Color='Cyan'}
    }
    $tag = [regex]::Match($Line, '^\[(PASS|FAIL|ERROR|LAUNCH ERROR|WARN|HEARTBEAT|TESTGATE|TESTGATE LOG|TESTGATE TIMINGS|TEST TIMINGS JSON|TEST START|TEST DONE)\]')
    if ($tag.Success) {
        $color = switch ($tag.Groups[1].Value) {
            'TEST DONE' {
                if ($Line -cmatch ' status=(PASS|FAIL|ERROR|UNEXPECTED_SUCCESS|SKIP|XFAIL) ') { $statusColors[$Matches[1]] }
                else { 'Cyan' }
            }
            'PASS' { 'Green' }
            { $_ -in @('FAIL','ERROR','LAUNCH ERROR') } { 'Red' }
            { $_ -in @('WARN','HEARTBEAT') } { 'Yellow' }
            default { 'Cyan' }
        }
        return [pscustomobject]@{Start=0; End=$tag.Length; Color=$color}
    }
    $groups = [ordered]@{}
    $pattern = [regex]::Match($Line, '^(?:unit|integration|entrypoint)\s+\d+\s+(?<pass>\d+)\s+(?<fail>\d+)\s+(?<error>\d+)\s+(?<skip>\d+)\s+\d+\.\d+s$')
    if ($pattern.Success) {
        foreach ($name in @('pass','fail','error','skip')) {
            if ($pattern.Groups[$name].Value -match '[1-9]') { $groups[$name] = $statusColors[$name] }
        }
    } else {
        $pattern = [regex]::Match($Line, '^(?<label>ALL TESTS)\s+(?<count>\d+)\s+(?<seconds>\d+\.\d+s)$')
        if ($pattern.Success) { $groups = [ordered]@{label='Cyan'; count='Cyan'; seconds='Cyan'} }
        else {
            $pattern = [regex]::Match($Line, '^\s*\d+\.\s+(?<seconds>\d+\.\d+s)\s+\[(?:unit|integration|entrypoint)/(?<status>PASS|FAIL|ERROR|UNEXPECTED_SUCCESS|SKIP|XFAIL)\] ')
            if ($pattern.Success) {
                $groups = [ordered]@{seconds='Cyan'; status=$statusColors[$pattern.Groups['status'].Value]}
            } else {
                $pattern = [regex]::Match($Line, '^(?<label>\[TESTGATE SOURCE\]) (?<status>UNCHANGED|CHANGED|UNVERIFIED)$')
                if ($pattern.Success) {
                    $verdictColors = @{UNCHANGED='Green'; CHANGED='Red'; UNVERIFIED='Yellow'}
                    $groups = [ordered]@{label='Cyan'; status=$verdictColors[$pattern.Groups['status'].Value]}
                } else {
                    $pattern = [regex]::Match($Line, '^(?<label>Entries:)\s+\d+;\s+(?<ast>PowerShell AST checks:)\s+\d+;\s+failures:\s+(?<fail>\d+)$')
                    if ($pattern.Success) {
                        $groups = [ordered]@{label='Cyan'; ast='Cyan'}
                        if ($pattern.Groups['fail'].Value -match '[1-9]') { $groups['fail'] = 'Red' }
                    } else {
                        $pattern = [regex]::Match($Line, '^\s*(?<label>ЗАБЛОКИРОВАНО:)')
                        if ($pattern.Success) { $groups['label'] = 'Yellow' }
                    }
                }
            }
        }
    }
    foreach ($name in $groups.Keys) {
        $span = $pattern.Groups[$name]
        [pscustomobject]@{Start=$span.Index; End=($span.Index + $span.Length); Color=$groups[$name]}
    }
}

function Write-QwenTestGateConsoleLine {
    param([AllowEmptyString()][string]$Line)
    $pos = 0
    foreach ($span in (Get-QwenTestGateHighlights $Line)) {
        if ($span.Start -gt $pos) { Write-Host -NoNewline $Line.Substring($pos, $span.Start - $pos) }
        Write-Host -NoNewline $Line.Substring($span.Start, $span.End - $span.Start) -ForegroundColor $span.Color
        $pos = $span.End
    }
    if ($pos -eq 0) { [Console]::WriteLine($Line) }
    else { Write-Host $Line.Substring($pos) }
}

function Invoke-TestGateEntry {
    param($Entry)
    $path = Join-Path $script:Root 'testgate.bat'
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw 'testgate.bat не найден в корне проекта.' }
    Write-Host ''
    Write-Host '  TESTGATE: Python tests, затем PowerShell Menu SelfTest. Модель не запускается.' -ForegroundColor Cyan
    if (-not (Read-YesNo -Prompt 'Запустить полный TestGate?' -Default $true)) { return }
    $testLogDirectory = Join-Path $script:Root 'data\dev1\launch-logs'
    New-Item -ItemType Directory -Force -Path $testLogDirectory | Out-Null
    $testLog = Join-Path $testLogDirectory ((Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '.testgate.log')
    $previousNoninteractive = $env:QWEN_MENU_NONINTERACTIVE
    try {
        $env:QWEN_MENU_NONINTERACTIVE = '1'
        $display = $null
        if (Test-QwenTestGateConsoleColor) {
            # TestGate stdout is a pipe here; apply the palette in the interactive parent.
            $display = { param([AllowEmptyString()][string]$Line) Write-QwenTestGateConsoleLine $Line }
        }
        $code = Invoke-LoggedNativeCommand -Executable $path -LogPath $testLog -CommandLabel $path -DisplayLine $display -Foreground -CloseInput
    } finally {
        if ($null -eq $previousNoninteractive) { Remove-Item Env:QWEN_MENU_NONINTERACTIVE -ErrorAction SilentlyContinue }
        else { $env:QWEN_MENU_NONINTERACTIVE = $previousNoninteractive }
    }
    Write-Host ('  stdout/stderr: ' + $testLog) -ForegroundColor DarkGray
    if ($code -eq 0) { Write-Host '[PASS] TestGate завершён.' -ForegroundColor Green }
    else { Write-Host ('[FAIL] TestGate exit code: ' + $code) -ForegroundColor Red }
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата в меню')
}

function Invoke-Entry {
    param($Entry)
    $snapshot = Get-ProcessSnapshot
    $blocked = Test-EntryBlocked -Entry $Entry -Snapshot $snapshot
    if ($blocked) {
        Write-Host ''
        Write-Host ('  ЗАБЛОКИРОВАНО: ' + $blocked) -ForegroundColor Yellow
        [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
        return
    }
    switch ($Entry.Kind) {
        'V3Lab' { Invoke-V3LabMenu -Entry $Entry; return }
        'QualityLab' { Invoke-QualityLabMenu -Entry $Entry; return }
        'AnalyzeMatrix' { Invoke-AnalyzeMatrix -Entry $Entry; return }
        'MockServer' { Invoke-MockServerMenu -Entry $Entry; return }
        'OpenCodeSync' { Invoke-OpenCodeSyncMenu -Entry $Entry; return }
        'HFDownload' { Invoke-HFDownloadMenu -Entry $Entry; return }
        'TestGate' { Invoke-TestGateEntry -Entry $Entry; return }
        'ProjectTransfer' { Invoke-ProjectTransferEntry -Entry $Entry; return }
        default { Invoke-PowerShellEntry -Entry $Entry; return }
    }
}

function New-QwenStatusPart {
    param([string]$Text, [ConsoleColor]$Color = 'Gray', [string]$Unit = '')
    if ($Text -eq 'not set') {
        $Color = 'DarkGray'
    } elseif ($Text -eq 'unknown' -or [string]::IsNullOrWhiteSpace($Text)) {
        $Text = 'unknown'
        $Color = 'Yellow'
    } elseif ($Unit) {
        $Text += ' ' + $Unit
    }
    [pscustomobject]@{ Text=$Text; Color=$Color }
}

function Get-QwenBackendStatusPart {
    param([string]$Backend, [bool]$Running)
    if ($Backend -notin @('LM Studio','Upstream llama.cpp')) {
        if ([string]::IsNullOrWhiteSpace($Backend)) { $Backend = 'Backend неизвестен' }
        return New-QwenStatusPart $Backend 'Red'
    }
    $color = if ($Running) { 'Green' } else { 'DarkGray' }
    return New-QwenStatusPart $Backend $color
}

function Get-QwenConfiguredBackendStatusPart {
    try { return Get-QwenBackendStatusPart -Backend (Get-QwenConfig).BackendName -Running $false }
    catch { return Get-QwenBackendStatusPart -Backend 'Не удалось прочитать выбранный backend' -Running $false }
}

function Get-QwenServerStatusRows {
    param([int]$ProcessId, [string]$Backend, $Profile)
    $specColor = if ($Profile.SpecType -eq 'draft-mtp') { 'Magenta' } else { 'Gray' }
    [pscustomobject]@{ Parts=@(
        "  PID $ProcessId | ", (Get-QwenBackendStatusPart -Backend $Backend -Running $true),
        ' | Port ', (New-QwenStatusPart $Profile.Port 'Cyan'),
        ' | Ctx ', (New-QwenStatusPart $Profile.Context 'Cyan'),
        ' | B/U ', (New-QwenStatusPart $Profile.Batch 'Cyan'), '/', (New-QwenStatusPart $Profile.UBatch 'Cyan'),
        ' | KV ', (New-QwenStatusPart $Profile.CacheK 'Cyan'), '/', (New-QwenStatusPart $Profile.CacheV 'Cyan')
    ) }
    [pscustomobject]@{ Parts=@(
        '  Threads ', (New-QwenStatusPart $Profile.Threads), '/', (New-QwenStatusPart $Profile.ThreadsBatch),
        ' | Fit ', (New-QwenStatusPart $Profile.Fit), '/', (New-QwenStatusPart $Profile.FitTarget -Unit 'MiB'),
        ' | Flash ', (New-QwenStatusPart $Profile.Flash), ' | Parallel ', (New-QwenStatusPart $Profile.Parallel)
    ) }
    [pscustomobject]@{ Parts=@(
        '  Spec ', (New-QwenStatusPart $Profile.SpecType $specColor),
        ' / draft ', (New-QwenStatusPart $Profile.MtpDraftMax $specColor),
        ' | MoE cache ', (New-QwenStatusPart $Profile.MoeCache -Unit 'MiB'),
        ' | CPU MoE ', (New-QwenStatusPart $Profile.CpuMoe),
        ' | Load ', (New-QwenStatusPart $Profile.LoadMode), '/', (New-QwenStatusPart $Profile.LazyMode)
    ) }
}

function Write-QwenStatusRow {
    param([object[]]$Parts, [bool]$UseColor)
    if (-not $UseColor) {
        Write-Host (($Parts | ForEach-Object { if ($_ -is [string]) { $_ } else { $_.Text } }) -join '')
        return
    }
    for ($i=0; $i -lt $Parts.Count; $i++) {
        $part = $Parts[$i]
        $more = $i -lt ($Parts.Count - 1)
        if ($part -is [string]) { Write-Host $part -NoNewline:$more }
        else { Write-Host $part.Text -ForegroundColor $part.Color -NoNewline:$more }
    }
}

function Get-QwenServerPresenceParts {
    param($Snapshot)
    '  '
    if (-not $Snapshot.ProcessScanAvailable) {
        New-QwenStatusPart 'Не удалось прочитать статус llama-server.' 'Red'
        ' Опасные действия заблокированы.'
    } elseif ($Snapshot.AnyServer) {
        New-QwenStatusPart "llama-server обнаружен ($($Snapshot.Llama.Count) process)." 'Green'
        ' '
        New-QwenStatusPart 'Live v3 будет заблокирован.' 'Yellow'
    } else {
        New-QwenStatusPart 'llama-server не запущен.' 'DarkGray'
    }
}

function Get-QwenMenuFooterParts {
    param([switch]$InCategory, [switch]$ShowRepair)
    if ($InCategory) {
        '  '
        New-QwenStatusPart '[0/Esc]' 'Cyan'
        ' Назад  '
        New-QwenStatusPart '[Tab]' 'Cyan'
        ' Дополнить  '
        New-QwenStatusPart '[S]' 'Cyan'
        ' Поиск  '
        New-QwenStatusPart '[H]' 'Cyan'
        ' Справка  '
        New-QwenStatusPart '[Q]' 'Cyan'
        ' Выход'
        return
    }
    '  '
    New-QwenStatusPart '[S]' 'Cyan'
    ' Поиск  '
    New-QwenStatusPart '[A]' 'Cyan'
    if ($ShowRepair) { ' Все  ' } else { ' Все пункты  ' }
    New-QwenStatusPart '[H]' 'Cyan'
    ' Справка  '
    if ($ShowRepair) {
        New-QwenStatusPart '[R]' 'Cyan'
        ' Проверка  '
    }
    New-QwenStatusPart '[Tab]' 'Cyan'
    if ($ShowRepair) { ' Доп.  ' } else { ' Дополнить  ' }
    New-QwenStatusPart '[Q]' 'Cyan'
    ' Выход'
}

function Get-QwenMenuCategories {
    param([object[]]$Entries)
    $Entries | ForEach-Object { $_.Group } | Select-Object -Unique
}

function Resolve-QwenMenuCategory {
    param([string]$InputText, [string[]]$Categories)
    $number = 0
    if ($InputText -match '^\d+$' -and [int]::TryParse($InputText, [ref]$number)) {
        if ($number -ge 1 -and $number -le $Categories.Count) { return $Categories[$number-1] }
    } else {
        $Categories | Where-Object { $_ -eq $InputText } | Select-Object -First 1
    }
}

function Show-Menu {
    param([object[]]$Entries, [string]$Category = '')
    Write-Header
    $snapshot = Get-ProcessSnapshot
    $useStatusColor = Test-QwenTestGateConsoleColor
    $presence = @(Get-QwenServerPresenceParts $snapshot)
    if ($snapshot.ProcessScanAvailable -and -not $snapshot.AnyServer) {
        $presence += ' | '
        $presence += Get-QwenConfiguredBackendStatusPart
    }
    Write-QwenStatusRow -UseColor $useStatusColor -Parts $presence
    if ($snapshot.ProcessScanAvailable -and $snapshot.MatrixActive) {
        $pids = @($snapshot.Matrix | ForEach-Object { $_.ProcessId }) -join ', '
        Write-QwenStatusRow -UseColor $useStatusColor -Parts @(
            '  ', (New-QwenStatusPart 'MATRIX ACTIVE' 'Yellow'), " — PID $pids; управляющие действия временно заблокированы.")
    } elseif ($snapshot.ProcessScanAvailable -and $snapshot.Exclusive.Count -gt 0) {
        Write-QwenStatusRow -UseColor $useStatusColor -Parts @(
            '  ', (New-QwenStatusPart 'TEST / SERVER ACTION ACTIVE' 'Yellow'), ' — конкурирующие действия временно заблокированы.')
    }
    if ($snapshot.AnyServer) {
        foreach ($serverProcess in $snapshot.Llama) {
            $info = $snapshot.LlamaInfo | Where-Object { $_.ProcessId -eq $serverProcess.Id } | Select-Object -First 1
            if (-not $info -or [string]::IsNullOrWhiteSpace($info.CommandLine)) {
                Write-QwenStatusRow -UseColor $useStatusColor -Parts @(
                    "  PID $($serverProcess.Id) | ", (New-QwenStatusPart 'Backend неизвестен' 'Red'), ' | параметры запуска недоступны.')
                continue
            }
            $profile = Get-QwenLaunchProfile -CommandLine ([string]$info.CommandLine)
            try { $backendName = Get-QwenBackendNameForProcess -ProcessInfo $info }
            catch { $backendName = 'Backend неизвестен' }
            foreach ($row in (Get-QwenServerStatusRows -ProcessId $serverProcess.Id -Backend $backendName -Profile $profile)) {
                Write-QwenStatusRow -Parts $row.Parts -UseColor $useStatusColor
            }
        }
    }
    Write-Host ''
    if ($Category) {
        Write-QwenStatusRow -UseColor $useStatusColor -Parts @('  Раздел: ', (New-QwenStatusPart $Category 'Cyan'))
        Write-Host ''
        for ($i=0; $i -lt $Entries.Count; $i++) {
            $entry = $Entries[$i]
            if ($entry.Group -ne $Category) { continue }
            $parts = @('  ', (New-QwenStatusPart ('[{0,2}]' -f $entry.ActionNumber) 'Cyan'), (' ' + $entry.Title))
            if (Test-EntryBlocked -Entry $entry -Snapshot $snapshot) {
                $parts += @('  ', (New-QwenStatusPart '[занято]' 'Yellow'))
            }
            Write-QwenStatusRow -UseColor $useStatusColor -Parts $parts
            if ($entry.Description) {
                Write-QwenStatusRow -UseColor $useStatusColor -Parts @('       ', (New-QwenStatusPart $entry.Description 'DarkGray'))
            }
        }
    } else {
        if ($script:InstallationReport -and $script:InstallationReport.Issues.Count -gt 0) {
            Write-QwenConsoleLine ('  [WARN] Установка: замечаний ' + $script:InstallationReport.Issues.Count + '. Откройте R для проверки и исправления.')
            Write-Host ''
        }
        $categories = @(Get-QwenMenuCategories $Entries)
        $rule = @('  ', (New-QwenStatusPart ('-' * 34) 'DarkGray'))
        Write-QwenStatusRow -UseColor $useStatusColor -Parts $rule
        Write-QwenStatusRow -UseColor $useStatusColor -Parts @('  ', (New-QwenStatusPart 'КАТЕГОРИИ' 'Cyan'))
        for ($i=0; $i -lt $categories.Count; $i++) {
            $name = $categories[$i]
            $count = @($Entries | Where-Object { $_.Group -eq $name }).Count
            Write-QwenStatusRow -UseColor $useStatusColor -Parts @(
                '  ', (New-QwenStatusPart ('[{0}]' -f ($i+1)) 'Cyan'), (' ' + $name),
                ('  '), (New-QwenStatusPart ('({0})' -f $count) 'DarkGray'))
        }
        Write-QwenStatusRow -UseColor $useStatusColor -Parts $rule
    }
    Write-Host ''
    Write-QwenStatusRow -UseColor $useStatusColor -Parts @(Get-QwenMenuFooterParts -InCategory:([bool]$Category) -ShowRepair:([bool]$script:InstallationReport))
    return $snapshot
}

function Resolve-MenuEntry {
    param([string]$InputText, [object[]]$Entries, [string]$Category = '')
    if ($InputText -match '^\d+$') {
        $number = 0
        if ($Category -and [int]::TryParse($InputText, [ref]$number) -and $number -ge 1) {
            return $Entries | Where-Object { $_.Group -eq $Category -and $_.ActionNumber -eq $number } | Select-Object -First 1
        }
        return $null
    }

    $scope = if ($Category) { $Entries | Where-Object { $_.Group -eq $Category } } else { $Entries }
    $exact = @($scope | Where-Object { $_.Id -eq $InputText -or $_.Title -eq $InputText -or $_.Aliases -contains $InputText })
    $matches = if ($exact.Count -gt 0) { $exact } else {
        $scope | Where-Object {
            $_.Id.StartsWith($InputText,[StringComparison]::OrdinalIgnoreCase) -or
            $_.Title.IndexOf($InputText,[StringComparison]::OrdinalIgnoreCase) -ge 0 -or
            (@($_.Aliases | Where-Object { $_.IndexOf($InputText,[StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count -gt 0)
        }
    }
    $matches = @($matches | Where-Object { $null -ne $_ })
    if ($matches.Count -eq 1) { return $matches[0] }
    if ($matches.Count -gt 1) {
        Write-Host 'Несколько совпадений:' -ForegroundColor Yellow
        foreach ($item in $matches) { Write-Host ('  ' + $item.Id + ' — ' + $item.Title) }
    }
    return $null
}

function Show-DiscoveredEntries {
    param([object[]]$Entries)
    Write-Host ''
    Write-Host '  ОБНАРУЖЕННЫЕ ТОЧКИ ВХОДА' -ForegroundColor Cyan
    foreach ($entry in $Entries) {
        Write-Host ('  {0,-18} {1}' -f $entry.Id,$entry.File)
    }
    [void](Read-MenuLine -Prompt 'Нажмите Enter')
}

function Show-Help {
    Write-Host ''
    Write-Host '  КАК ПОЛЬЗОВАТЬСЯ' -ForegroundColor Cyan
    Write-Host '  • На главном экране номер открывает категорию. В разделе номера действий прежние.'
    Write-Host '  • Esc или 0 в разделе возвращает назад. Q выходит из меню.'
    Write-Host '  • С главного экрана можно вызвать действие коротким именем, например diagnose.'
    Write-Host '  • S ищет по всем разделам; A показывает все точки входа; R проверяет установку.'
    Write-Host '  • Tab дополняет названия пунктов, допустимые значения и пути к файлам.'
    Write-Host '  • Enter принимает значение по умолчанию; Esc отменяет текущий вопрос.'
    Write-Host '  • Все параметры перед запуском показываются в сводке.'
    Write-Host '  • Новые PowerShell-скрипты с верхнеуровневым param() обнаруживаются автоматически.'
    Write-Host '  • Общие PowerShell helpers находятся в core\; runtime-данные — в data\.'
    Write-Host '  • Во время matrix/optimizer блокируются конкурирующие операции.'
    Write-Host '  • В Dev1 Lab live-run требует отдельного ввода EXECUTE; по умолчанию DRY RUN.'
    Write-Host '  • OpenCode использует рабочий Python-коннектор qwen4-abl: sync/check/verify.'
    Write-Host '  • Передача проекта: capture-diff создаёт diff.zip, package-source — source_дата-время.zip; оба в корне.'
    Write-Host ''
    [void](Read-MenuLine -Prompt 'Нажмите Enter для возврата')
}

try {
    Set-Location -LiteralPath $script:Root
    $entries = @(Get-EntryCatalog | Where-Object { -not $_.Hidden })
    if ($entries.Count -eq 0) { throw 'Не найдено ни одной поддерживаемой точки входа.' }

    if ($ListOnly) {
        Write-Host ('Найдено точек входа: ' + $entries.Count) -ForegroundColor Cyan
        foreach ($entry in $entries) { Write-Host ('{0,-18} {1} [{2,2}]' -f $entry.Id,$entry.File,$entry.ActionNumber) }
        return
    }

    if ($SelfTest) {
        $failures = @()
        foreach ($entryId in @('start','backend')) {
            $entry = $entries | Where-Object { $_.Id -eq $entryId } | Select-Object -First 1
            if ($entry -and -not (Convert-ToBooleanDefault (Get-PromptMeta $entry 'EnableMtp').Default)) {
                $failures += "EnableMtp must default to Yes in $entryId"
            }
        }
        if ($failures.Count -eq 0) { Write-Host '[PASS] Menu EnableMtp defaults to Yes for startup and preflight.' }
        $defaultCases = @(
            @{ Id='diagnose'; Risk='ReadOnly'; Parameters=@{}; Expected=$true },
            @{ Id='backend'; Risk='Preflight'; Parameters=@{}; Expected=$true },
            @{ Id='benchmark'; Risk='LongRunning'; Parameters=@{Mode='CaptureLatest'}; Expected=$true },
            @{ Id='benchmark'; Risk='LongRunning'; Parameters=@{Mode='CaptureCurrent'}; Expected=$true },
            @{ Id='benchmark'; Risk='LongRunning'; Parameters=@{Mode='Matrix'}; Expected=$false },
            @{ Id='start'; Risk='ServerMutation'; Parameters=@{}; Expected=$true },
            @{ Id='stop'; Risk='ServerMutation'; Parameters=@{}; Expected=$false },
            @{ Id='switch-backend'; Risk='ServerMutation'; Parameters=@{}; Expected=$false },
            @{ Id='rotate-key'; Risk='ServerMutation'; Parameters=@{}; Expected=$false },
            @{ Id='api'; Risk='Inference'; Parameters=@{}; Expected=$false },
            @{ Id='install-upstream'; Risk='BackendInstall'; Parameters=@{}; Expected=$false },
            @{ Id='extra'; Risk='Unknown'; Parameters=@{}; Expected=$false }
        )
        foreach ($case in $defaultCases) {
            if ((Test-QwenEntryDefaultYes ([pscustomobject]$case) $case.Parameters) -ne $case.Expected) {
                $failures += "Default confirmation for $($case.Id) $($case.Parameters.Mode)"
            }
        }
        if ($failures.Count -eq 0) { Write-Host '[PASS] Menu confirmation defaults distinguish routine actions and protected state.' }
        $savedTerm = $env:TERM
        try {
            $env:TERM = 'dumb'
            if (-not (Test-QwenTestGateConsoleColor -OutputRedirected $false -NoColor $false) -or
                (Test-QwenTestGateConsoleColor -OutputRedirected $true -NoColor $false) -or
                (Test-QwenTestGateConsoleColor -OutputRedirected $false -NoColor $true)) {
                $failures += 'TestGate Windows console palette policy'
                Write-Host '[FAIL] TestGate Windows console palette policy' -ForegroundColor Red
            } else {
                Write-Host '[PASS] TestGate color uses the Windows console and respects NO_COLOR'
            }
        } finally {
            if ($null -eq $savedTerm) { Remove-Item Env:TERM -ErrorAction SilentlyContinue }
            else { $env:TERM = $savedTerm }
        }
        try {
            # Status JSON omits optional fields before install and on success.
            $hfFixture = ConvertFrom-Json '{"embedded_runtime":{"valid":true,"path":"embedded-fixture","version":"3.13.3"},"project_venv":{"state":"ready","path":"venv-fixture","python_version":"3.13.3","package_version":"2.7.0","cli":{"path":"cli-fixture"}},"model":{"state":"installed","target":"target-fixture","files":[{"name":"shard.gguf","valid":true,"actual_bytes":100,"expected_bytes":100,"verification":"size"},{"name":"lora.gguf","valid":true,"actual_bytes":50,"expected_bytes":50,"verification":"sha256"}]}}'
            $hfCommands = @(Get-HFManagerCommands)
            if (($hfCommands.Id -join ',') -cne 'status,install,reinstall,uninstall,download-current,download-custom,verify-files') {
                throw 'Hugging Face menu changed the action numbering or command names.'
            }
            $menuText = (Show-HFManagerMenu -State $hfFixture -Commands $hfCommands 6>&1 | Out-String)
            if ($menuText -match 'target-fixture|cli-fixture|shard\.gguf|SHA-256 совпал' -or
                $menuText -notmatch '2/2 файлов' -or $menuText -notmatch 'только по размеру' -or
                $menuText -notmatch '\[7\][^\r\n]+verify-files') {
                throw 'Hugging Face landing screen lost the status or exposed diagnostic detail.'
            }
            $details = (Show-HFManagerStatus -State $hfFixture -Details -LogPath 'log-fixture' 6>&1 | Out-String)
            foreach ($literal in @('embedded-fixture','target-fixture','cli-fixture','venv-fixture','log-fixture',
                '[SIZE OK] shard.gguf','[SHA256 OK] lora.gguf')) {
                if (-not $details.Contains($literal)) { throw ('Missing Hugging Face diagnostic detail: ' + $literal) }
            }
            $hfFixture.model.files[0].verification = 'sha256'
            $fullyVerified = (Show-HFManagerStatus -State $hfFixture 6>&1 | Out-String)
            if ($fullyVerified -notmatch 'SHA-256 совпал для всех' -or $fullyVerified -match 'только по размеру') {
                throw 'Summary does not distinguish full SHA-256 from size checks.'
            }
            $hfFixture.model.state = 'partial_or_invalid'
            $hfFixture.model.files[0].valid = $false
            $hfFixture.model.files[1].valid = $false
            $hfFixture.model.files[1].actual_bytes = $null
            $details = (Show-HFManagerStatus -State $hfFixture -Details 6>&1 | Out-String)
            if ($details -notmatch '0/2 файлов' -or $details -notmatch 'Не совпал SHA-256' -or
                $details -notmatch '\[НЕТ ФАЙЛА\] lora\.gguf' -or $details -match 'SHA-256 совпал для всех') {
                throw 'Hugging Face diagnostics do not distinguish missing files from hash mismatches.'
            }
            $hfFixture.embedded_runtime = ConvertFrom-Json '{"valid":false,"path":"fixture","version":"3.13.3","missing":["fixture.dll"],"invalid":[],"isolated_pth":false}'
            $hfFixture.project_venv = ConvertFrom-Json '{"state":"absent","path":"fixture","package_version":null,"cli":null}'
            $hfFixture.model = ConvertFrom-Json '{"state":"config_error","target":null,"files":[],"error":"config-fixture"}'
            $details = (Show-HFManagerStatus -State $hfFixture -Details 6>&1 | Out-String)
            if ($details -notmatch 'не установлено' -or $details -notmatch 'fixture\.dll' -or
                $details -notmatch 'Не подтверждена изоляция' -or $details -notmatch 'config-fixture') {
                throw 'Hugging Face diagnostics lost the missing-environment or configuration errors.'
            }
            Write-Host '[PASS] Hugging Face menu numbering, summary, diagnostics and verification states'
        } catch {
            $failures += 'Hugging Face status rendering'
            Write-Host ('[FAIL] Hugging Face status rendering: ' + $_.Exception.Message) -ForegroundColor Red
        }
        $psEntries = @($entries | Where-Object { $_.Kind -eq 'PowerShell' })
        foreach ($entry in $psEntries) {
            $path = Join-Path $script:Root $entry.File
            try {
                $null = Get-TopLevelParameterSchema -Path $path
                Write-Host ('[PASS] ' + $entry.File) -ForegroundColor Green
            } catch {
                $failures += ($entry.File + ': ' + $_.Exception.Message)
                Write-Host ('[FAIL] ' + $entry.File + ': ' + $_.Exception.Message) -ForegroundColor Red
            }
        }
        $duplicates = @($entries | Group-Object Id | Where-Object { $_.Count -gt 1 })
        foreach ($duplicate in $duplicates) { $failures += ('Duplicate entry id: ' + $duplicate.Name) }

        $switchProcess = [pscustomobject]@{ Name='pwsh.exe'; CommandLine='pwsh -File management/server/switch-qwen-backend.ps1 -BackendId upstream' }
        $installProcess = [pscustomobject]@{ Name='pwsh.exe'; CommandLine='pwsh -File management/server/install-upstream.ps1' }
        $switchSnapshot = New-QwenProcessSnapshot -ProcessRecords @($switchProcess) -ProcessScanAvailable $true
        $installSnapshot = New-QwenProcessSnapshot -ProcessRecords @($installProcess) -ProcessScanAvailable $true
        $emptySnapshot = New-QwenProcessSnapshot -ProcessRecords @() -ProcessScanAvailable $true
        $unavailableSnapshot = New-QwenProcessSnapshot -ProcessRecords @() -ProcessScanAvailable $false
        $mutationEntry = [pscustomobject]@{ Risk='ServerMutation' }
        $installEntry = [pscustomobject]@{ Risk='BackendInstall' }
        $readOnlyEntry = [pscustomobject]@{ Risk='ReadOnly' }
        $gateCases = @(
            @{ Name='backend switch blocks server start'; Snapshot=$switchSnapshot; Entry=$mutationEntry; Blocked=$true },
            @{ Name='backend switch blocks another switch'; Snapshot=$switchSnapshot; Entry=$mutationEntry; Blocked=$true },
            @{ Name='upstream install blocks switching'; Snapshot=$installSnapshot; Entry=$mutationEntry; Blocked=$true },
            @{ Name='upstream install blocks another install'; Snapshot=$installSnapshot; Entry=$installEntry; Blocked=$true },
            @{ Name='switch process is detected'; Snapshot=$switchSnapshot; Entry=$installEntry; Blocked=$true },
            @{ Name='install process is detected'; Snapshot=$installSnapshot; Entry=$installEntry; Blocked=$true },
            @{ Name='safe information action remains available'; Snapshot=$switchSnapshot; Entry=$readOnlyEntry; Blocked=$false },
            @{ Name='no conflicts preserve prior allow behavior'; Snapshot=$emptySnapshot; Entry=$mutationEntry; Blocked=$false },
            @{ Name='unavailable process scan fails closed'; Snapshot=$unavailableSnapshot; Entry=$mutationEntry; Blocked=$true }
        )
        foreach ($case in $gateCases) {
            $blocked = -not [string]::IsNullOrEmpty([string](Test-EntryBlocked -Entry $case.Entry -Snapshot $case.Snapshot))
            if ($blocked -ne $case.Blocked) {
                $failures += ('Menu process gate: ' + $case.Name)
                Write-Host ('[FAIL] Menu process gate: ' + $case.Name) -ForegroundColor Red
            } else {
                Write-Host ('[PASS] Menu process gate: ' + $case.Name) -ForegroundColor Green
            }
        }

        $raceRoot = Join-Path $env:TEMP ('qwen-menu-race-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Force -Path (Join-Path $raceRoot 'management\server') | Out-Null
        Set-Content -LiteralPath (Join-Path $raceRoot 'management\server\install-upstream.ps1') -Value ''
        Set-Content -LiteralPath (Join-Path $raceRoot 'management\server\switch-qwen-backend.ps1') -Value ''
        Set-Content -LiteralPath (Join-Path $raceRoot 'management\server\status-qwen4-abliterated.ps1') -Value ''
        $savedRoot = $script:Root
        $mockNames = @('Get-ProcessSnapshot','Get-QwenMenuStartPlan','Get-EntryParameters','Show-EntrySummary','Read-YesNo','Read-MenuLine','Invoke-LoggedNativeCommand')
        $savedFunctions = @{}
        foreach ($name in $mockNames) { $savedFunctions[$name] = (Get-Item ("Function:\" + $name)).ScriptBlock }
        try {
            $script:Root = $raceRoot
            Set-Item Function:\Get-ProcessSnapshot -Value {
                if ($script:MenuRaceSnapshotIndex -gt 0 -and -not $script:MenuRaceConfirmed) { throw 'Conflict recheck ran before confirmation.' }
                $index = $script:MenuRaceSnapshotIndex
                $script:MenuRaceSnapshotIndex++
                return $script:MenuRaceSnapshots[[Math]::Min($index, $script:MenuRaceSnapshots.Count - 1)]
            }
            Set-Item Function:\Get-QwenMenuStartPlan -Value {
                param($Parameters,[switch]$ForBackendSwitch)
                if (-not $ForBackendSwitch) { throw 'Expected a backend switch plan.' }
                return [pscustomobject]@{Identity='stopped'; Restart=$false; ProcessId=0; Port=18082}
            }
            Set-Item Function:\Get-EntryParameters -Value { return @{} }
            Set-Item Function:\Show-EntrySummary -Value { param($Entry,$Parameters) }
            Set-Item Function:\Read-YesNo -Value { param($Prompt,[bool]$Default) $script:MenuRaceConfirmed = $true; return $true }
            Set-Item Function:\Read-MenuLine -Value { param($Prompt,$Candidates,$Default) return '' }
            Set-Item Function:\Invoke-LoggedNativeCommand -Value {
                param($Executable,$Arguments,$LogPath,$CommandLabel)
                if ($Arguments -match 'switch-qwen-backend\.ps1$') {
                    $index = [array]::IndexOf($Arguments,'-MenuSwitchTicket')
                    if ($index -lt 0 -or $Arguments[$index+1] -cne 'stopped' -or $Arguments -contains '-Restart') {
                        throw 'Expected a switch ticket without a start-only option.'
                    }
                }
                $script:MenuRaceChildStarted = $true; return 0
            }
            $missingInfo = New-QwenProcessSnapshot -ServerProcesses @([pscustomobject]@{Id=98765}) -ProcessScanAvailable $false
            $script:MenuRaceSnapshots = @($missingInfo)
            $script:MenuRaceSnapshotIndex = 0
            $script:MenuRaceConfirmed = $false
            $diagnose = $entries | Where-Object Id -eq 'diagnose'
            $rendered = (Show-Menu -Entries @($diagnose) -Category $diagnose.Group 6>&1 | Out-String)
            if ($rendered -notmatch '(?s)PID 98765.*недоступны' -or $rendered -notmatch 'Справка' -or
                $rendered -notmatch [regex]::Escape($diagnose.Title) -or
                (Test-EntryBlocked -Entry $diagnose -Snapshot $missingInfo) -or
                -not (Test-EntryBlocked -Entry ([pscustomobject]@{Risk='ServerMutation'}) -Snapshot $missingInfo)) {
                throw 'Missing CIM record broke menu rendering or safety gates.'
            }
            Write-Host '[PASS] Menu remains usable without server CIM data.'
            $raceCases = @(
                @{ Id='install-upstream'; Snapshots=@($emptySnapshot,$switchSnapshot); Calls=2; Launch=$false; Name='install blocked when backend switch starts after confirmation' },
                @{ Id='switch-backend'; Snapshots=@($emptySnapshot,$installSnapshot); Calls=2; Launch=$false; Name='switch blocked when upstream install starts after confirmation' },
                @{ Id='switch-backend'; Snapshots=@($emptySnapshot,$emptySnapshot); Calls=2; Launch=$true; Name='switch passes the confirmed ticket' },
                @{ Id='install-upstream'; Snapshots=@($emptySnapshot,$emptySnapshot); Calls=2; Launch=$true; Name='install proceeds when no conflict appears' },
                @{ Id='status'; Snapshots=@($installSnapshot); Calls=1; Launch=$true; Name='information action remains available during another operation' }
            )
            foreach ($case in $raceCases) {
                $script:MenuRaceSnapshots = $case.Snapshots
                $script:MenuRaceSnapshotIndex = 0
                $script:MenuRaceConfirmed = $false
                $script:MenuRaceChildStarted = $false
                Invoke-Entry -Entry ($entries | Where-Object { $_.Id -eq $case.Id } | Select-Object -First 1)
                $passed = $script:MenuRaceSnapshotIndex -eq $case.Calls -and $script:MenuRaceConfirmed -and $script:MenuRaceChildStarted -eq $case.Launch
                if (-not $passed) {
                    $failures += ('Menu post-confirmation conflict recheck: ' + $case.Name)
                    Write-Host ('[FAIL] Menu post-confirmation conflict recheck: ' + $case.Name) -ForegroundColor Red
                } else {
                    Write-Host ('[PASS] Menu post-confirmation conflict recheck: ' + $case.Name) -ForegroundColor Green
                }
            }
        } finally {
            $script:Root = $savedRoot
            foreach ($name in $mockNames) { Set-Item ("Function:\" + $name) -Value $savedFunctions[$name] }
            Remove-Item -LiteralPath $raceRoot -Recurse -Force -ErrorAction SilentlyContinue
            Remove-Variable MenuRaceSnapshots,MenuRaceSnapshotIndex,MenuRaceConfirmed,MenuRaceChildStarted -Scope Script -ErrorAction SilentlyContinue
        }
        $snapshot = Get-ProcessSnapshot
        if (-not $snapshot.ProcessScanAvailable) { Write-Host '[WARN] Win32_Process scan unavailable; runtime safety gates will fail closed.' -ForegroundColor Yellow }
        Write-Host ('Entries: {0}; PowerShell AST checks: {1}; failures: {2}' -f $entries.Count,$psEntries.Count,$failures.Count)
        # -SelfTest is a command-line gate. Exit explicitly so powershell.exe -File
        # propagates the actual result to testgate.bat instead of always returning 0.
        if ($failures.Count -gt 0) { exit 1 } else { exit 0 }
    }

    $script:InstallationReport = Get-QwenInstallationReport
    $category = ''
    $categories = @(Get-QwenMenuCategories $entries)
    $menuNotice = $null
    while ($true) {
        $null = Show-Menu -Entries $entries -Category $category
        if ($menuNotice) {
            foreach ($line in $menuNotice.Text) { Write-Host $line -ForegroundColor $menuNotice.Color }
            $menuNotice = $null
        }
        $visible = if ($category) { $entries | Where-Object { $_.Group -eq $category } } else { $entries }
        $choices = @('S','A','H','Q','R') + @($visible | ForEach-Object { $_.Id }) + @($visible | ForEach-Object { $_.Aliases })
        if (-not $category) { $choices += $categories }
        $prompt = if ($category) { '  Номер или имя действия:' } else { '  Категория или имя действия:' }
        $default = if ($category) { '' } else { $Filter }
        try {
            $selection = Read-MenuLine -Prompt $prompt -Candidates $choices -Default $default
            if ($null -eq $selection -and [Console]::IsInputRedirected) { break }
            if ([string]::IsNullOrWhiteSpace($selection)) {
                if ($category) { $category = '' }
                continue
            }
            $selection = $selection.Trim()
            if ($selection -match '^(?i:q|quit|exit|выход)$') { break }
            if ($category -and $selection -match '^(?i:0|назад|back)$') { $category = ''; continue }
            if ($selection -match '^(?i:h|help|справка)$') { Show-Help; continue }
            if ($selection -match '^(?i:r|repair)$') { Invoke-QwenInstallationRepair -Entries $entries; continue }
            if ($selection -match '^(?i:a|all|все)$') { Show-DiscoveredEntries -Entries $entries; continue }
            if ($selection -match '^(?i:s|search|поиск)$') {
                $query = Read-MenuLine -Prompt 'Поиск по имени/описанию (Tab — варианты)' -Candidates @($entries | ForEach-Object { $_.Id })
                if ($query) {
                    $literal = [WildcardPattern]::Escape($query)
                    $found = @($entries | Where-Object { $_.Id -like "*$literal*" -or $_.Title -like "*$literal*" -or $_.Description -like "*$literal*" -or $_.File -like "*$literal*" })
                    if ($found.Count -eq 1) { Invoke-Entry -Entry $found[0] }
                    elseif ($found.Count -gt 1) { Show-DiscoveredEntries -Entries $found }
                    else { Write-Host 'Ничего не найдено.' -ForegroundColor Yellow; Start-Sleep -Milliseconds 800 }
                }
                continue
            }
            if (-not $category) {
                $section = Resolve-QwenMenuCategory -InputText $selection -Categories $categories
                if ($section) { $category = $section; continue }
            }
            $entry = Resolve-MenuEntry -InputText $selection -Entries $entries -Category $category
            if ($entry) { Invoke-Entry -Entry $entry }
            else {
                if ($category) { Write-Host 'Нет такого действия в этом разделе. 0 или Esc — назад.' -ForegroundColor Yellow }
                else { Write-Host 'Выберите номер категории или введите имя действия.' -ForegroundColor Yellow }
                Start-Sleep -Milliseconds 900
            }
        } catch [System.OperationCanceledException] {
            $menuNotice = @{Text='Действие отменено. Возврат в меню.'; Color='Yellow'}
        } catch {
            $menuNotice = @{Text=@(('Действие не выполнено: ' + $_.Exception.Message), 'Исправьте ввод и выберите пункт ещё раз.'); Color='Red'}
        }
    }
} catch [System.OperationCanceledException] {
    Write-Host 'Операция отменена.' -ForegroundColor Yellow
} catch {
    Write-Host ''
    Write-Host ('ОШИБКА: ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
