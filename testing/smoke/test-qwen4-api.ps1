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
    $toolCallsProperty = $Message.PSObject.Properties['tool_calls']
    $hasToolCalls = $false
    if ($null -ne $toolCallsProperty) {
        $toolCallsValue = $toolCallsProperty.Value
        if ($null -ne $toolCallsValue) {
            $hasToolCalls = @($toolCallsValue).Count -gt 0
        }
    }
    return ([string]$Message.content -ceq 'QWEN4-ABLITERATED-OK' -and -not $hasToolCalls)
}

if ($ContractSelfTest) {
    $cases = @(
        @{ Name = 'missing'; Message = [pscustomobject]@{ content = 'QWEN4-ABLITERATED-OK' }; Expected = $true },
        @{ Name = 'empty-array'; Message = [pscustomobject]@{ content = 'QWEN4-ABLITERATED-OK'; tool_calls = @() }; Expected = $true },
        @{ Name = 'null'; Message = [pscustomobject]@{ content = 'QWEN4-ABLITERATED-OK'; tool_calls = $null }; Expected = $true },
        @{ Name = 'one-call'; Message = [pscustomobject]@{ content = 'QWEN4-ABLITERATED-OK'; tool_calls = @([pscustomobject]@{ id = '1' }) }; Expected = $false },
        @{ Name = 'multiple-calls'; Message = [pscustomobject]@{ content = 'QWEN4-ABLITERATED-OK'; tool_calls = @([pscustomobject]@{ id = '1' }, [pscustomobject]@{ id = '2' }) }; Expected = $false }
    )
    foreach ($case in $cases) {
        $actual = Test-QwenTextSmokeMessage -Message $case.Message
        if ($actual -ne $case.Expected) { throw "Text API contract failed for $($case.Name): expected $($case.Expected), got $actual." }
    }
    Write-QwenConsoleLine 'Text API contract self-test PASS.'
    exit 0
}

$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config
$apiKey = Get-QwenApiKey -Config $config -Paths $paths
$endpoint = Get-QwenLiveLocalEndpoint -Config $config -Paths $paths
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
    if ($result.model -cne $alias -or @($result.choices).Count -ne 1 -or $result.choices[0].finish_reason -ne 'stop') { throw 'Invalid text completion model/choices/finish reason.' }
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
if ($result.model -cne $alias -or @($result.choices).Count -ne 1 -or $result.choices[0].finish_reason -ne 'tool_calls') { throw 'Invalid tool completion model/choices/finish reason.' }
$message = $result.choices[0].message
$calls = @($message.tool_calls)
if ($calls.Count -ne 1 -or $calls[0].type -ne 'function' -or $calls[0].function.name -cne 'qwen4_ping') { throw 'Tool smoke: required function not returned exactly once.' }
$arguments = ConvertFrom-Json -InputObject ([string]$calls[0].function.arguments) -ErrorAction Stop
if (@($arguments.PSObject.Properties).Count -ne 1 -or $arguments.value -cne 'ping') { throw 'Tool smoke: incorrect arguments.' }
Write-QwenConsoleLine 'Tool API smoke test PASS.'
