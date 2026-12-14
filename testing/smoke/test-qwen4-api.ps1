[CmdletBinding()]
param(
    [switch]$TestTools,
    [switch]$ContractSelfTest
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\lifecycle.ps1")

function Test-QwenTextSmokeMessage {
    param([Parameter(Mandatory)]$Message)
    if ($Message -is [array]) { return $false }
    $toolCalls = $Message.PSObject.Properties['tool_calls']
    return ($Message.role -is [string] -and $Message.role -ceq 'assistant' -and
        $Message.content -is [string] -and $Message.content -ceq 'QWEN4-ABLITERATED-OK' -and
        ($null -eq $toolCalls -or $null -eq $toolCalls.Value -or
            ($toolCalls.Value -is [array] -and $toolCalls.Value.Count -eq 0)))
}

function Test-QwenSmokeToolArguments {
    param($Raw)
    # PS 5.1 разворачивает JSON-массив, а свойства PSObject ищутся без учёта регистра.
    return ($Raw -is [string] -and
        $Raw -cmatch '\A[ \t\r\n]*\{[ \t\r\n]*"value"[ \t\r\n]*:[ \t\r\n]*"ping"[ \t\r\n]*\}[ \t\r\n]*\z')
}

function Assert-QwenSmokeCompletion {
    param($Result, [string]$Alias, [string]$Finish)
    if ($null -eq $Result -or $Result -is [array] -or $Result.model -isnot [string] -or $Result.model -cne $Alias -or
        $Result.choices -isnot [array] -or $Result.choices.Count -ne 1 -or $null -eq $Result.choices[0] -or $Result.choices[0] -is [array] -or
        $Result.choices[0].finish_reason -isnot [string] -or $Result.choices[0].finish_reason -cne $Finish) {
        throw 'Invalid completion model/choices/finish reason.'
    }
}
if ($ContractSelfTest) {
    $cases = @(
        @{ Name = 'missing'; Message = [pscustomobject]@{ role = 'assistant'; content = 'QWEN4-ABLITERATED-OK' }; Expected = $true },
        @{ Name = 'empty-array'; Message = [pscustomobject]@{ role = 'assistant'; content = 'QWEN4-ABLITERATED-OK'; tool_calls = @() }; Expected = $true },
        @{ Name = 'null'; Message = [pscustomobject]@{ role = 'assistant'; content = 'QWEN4-ABLITERATED-OK'; tool_calls = $null }; Expected = $true },
        @{ Name = 'one-call'; Message = [pscustomobject]@{ role = 'assistant'; content = 'QWEN4-ABLITERATED-OK'; tool_calls = @([pscustomobject]@{ id = '1' }) }; Expected = $false },
        @{ Name = 'multiple-calls'; Message = [pscustomobject]@{ role = 'assistant'; content = 'QWEN4-ABLITERATED-OK'; tool_calls = @([pscustomobject]@{ id = '1' }, [pscustomobject]@{ id = '2' }) }; Expected = $false }
    )
    foreach ($case in $cases) {
        $actual = Test-QwenTextSmokeMessage -Message $case.Message
        if ($actual -ne $case.Expected) { throw "Text API contract failed for $($case.Name): expected $($case.Expected), got $actual." }
    }
    if (-not (Test-QwenSmokeToolArguments -Raw '{"value":"ping"}')) { throw 'Valid tool arguments rejected.' }
    foreach ($bad in @('{"VALUE":"ping"}', '{"value":["ping"]}', '{"value":[]}', '[{"value":"ping"}]', '{"value":"no","value":"ping"}', '{value:"ping"}', '{"value":"ping","extra":0}')) {
        if (Test-QwenSmokeToolArguments -Raw $bad) { throw 'Invalid tool argument shape accepted.' }
    }
    $arrayText = [pscustomobject]@{ role = 'assistant'; content = @('QWEN4-ABLITERATED-OK') }
    if (Test-QwenTextSmokeMessage -Message $arrayText) { throw 'Array content accepted.' }
    Write-QwenConsoleLine 'Text API contract self-test PASS.'
    exit 0
}

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$endpoint = Get-QwenLiveLocalEndpoint -Config $config -Paths $paths
$apiKey = Get-QwenApiKey -Config $config -Paths $paths
$base = "http://$($endpoint.Host):$($endpoint.Port)"
$alias = [string]$config.ModelAlias

Write-QwenConsoleLine "Checking health..."
$health = Invoke-QwenApi -Uri "$base/health" -ApiKey $apiKey -TimeoutSec 10
if ($health.status -ne "ok") { throw "Server health is not OK." }

Write-QwenConsoleLine "Checking model inventory..."
$models = Invoke-QwenApi -Uri "$base/v1/models" -ApiKey $apiKey -TimeoutSec 10
$modelIds = @($models.data | ForEach-Object { [string]$_.id })
$modelIds | ForEach-Object { Write-QwenConsoleLine "  model: $_" }
if ($modelIds -notcontains $alias) {
    throw "Expected alias '$alias' was not returned."
}

if (-not $TestTools) {
    Write-QwenConsoleLine "Sending a short text-generation request..."
    $body = @{
        model = $alias
        messages = @(
            @{ role = "user"; content = "Reply with exactly this text and nothing else: QWEN4-ABLITERATED-OK" }
        )
        temperature = 0
        max_tokens = 48
        chat_template_kwargs = @{ enable_thinking = $false }
        stream = $false
    }
    $result = Invoke-QwenApi -Uri "$base/v1/chat/completions" -ApiKey $apiKey -Method POST -Body $body -TimeoutSec 600
    Assert-QwenSmokeCompletion -Result $result -Alias $alias -Finish 'stop'
    $message = $result.choices[0].message
    if (-not (Test-QwenTextSmokeMessage -Message $message)) { throw 'Text smoke: exact answer or protocol mismatch.' }
    Write-Host ""
    Write-Host "Assistant response:"
    if (($message.PSObject.Properties.Name -contains "reasoning_content") -and $message.reasoning_content) {
        Write-Host "[reasoning field present]" -ForegroundColor DarkGray
    }
    Write-Host ([string]$message.content)
    Write-Host ""
    Write-QwenConsoleLine "Text API smoke test completed."
    exit 0
}

Write-QwenConsoleLine "Sending a required tool-call request..."
$tool = @{
    type = "function"
    function = @{
        name = "qwen4_ping"
        description = "A test function. Call it with value='ping'."
        parameters = @{
            type = "object"
            properties = @{
                value = @{ type = "string" }
            }
            required = @("value")
        }
    }
}
$body = @{
    model = $alias
    messages = @(
        @{ role = "user"; content = "Call qwen4_ping with value set to ping. Do not answer in prose." }
    )
    tools = @($tool)
    tool_choice = "required"
    temperature = 0
    max_tokens = 128
    chat_template_kwargs = @{ enable_thinking = $false }
    stream = $false
}
$result = Invoke-QwenApi -Uri "$base/v1/chat/completions" -ApiKey $apiKey -Method POST -Body $body -TimeoutSec 600
Assert-QwenSmokeCompletion -Result $result -Alias $alias -Finish 'tool_calls'
$message = $result.choices[0].message
if ($null -eq $message -or $message -is [array] -or $message.role -isnot [string] -or $message.role -cne 'assistant') { throw 'Missing assistant message.' }
$calls = $message.tool_calls
if ($calls -isnot [array] -or $calls.Count -ne 1 -or $null -eq $calls[0] -or $calls[0] -is [array] -or
    $calls[0].type -isnot [string] -or $calls[0].type -cne 'function' -or
    $null -eq $calls[0].function -or $calls[0].function -is [array] -or $calls[0].function.name -isnot [string] -or
    $calls[0].function.name -cne 'qwen4_ping') { throw 'Tool smoke: required function not returned exactly once.' }
if (-not (Test-QwenSmokeToolArguments -Raw $calls[0].function.arguments)) { throw 'Tool smoke: incorrect arguments.' }
Write-QwenConsoleLine 'Tool API smoke test PASS.'
