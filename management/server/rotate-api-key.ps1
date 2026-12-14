[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "..\..\core\common.ps1")
. (Join-Path $PSScriptRoot "..\..\core\lifecycle.ps1")

$lifecycleLease = Open-QwenLifecycleLease
try {
$config = Get-QwenConfig
$paths = Get-QwenPaths -Config $config

if (-not $config.UseApiKey) { throw 'API key authentication is disabled; rotation not applicable.' }
New-Item -ItemType Directory -Force -Path $paths.StateDirectory, $paths.SecretDirectory | Out-Null
# Do not delete the previous key before the replacement is safely written.
$bytes = New-Object byte[] 32
$rng = [Security.Cryptography.RandomNumberGenerator]::Create()
try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
$key = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
$keyDirectory = [IO.Path]::GetDirectoryName($paths.KeyFile)
New-Item -ItemType Directory -Force -Path $keyDirectory | Out-Null
$temp = Join-Path $keyDirectory ('.rotate-' + [Guid]::NewGuid().ToString('N') + '.tmp')
try {
    [IO.File]::WriteAllText($temp, $key, [Text.Encoding]::ASCII)
    $target = Get-QwenLifecycleTarget -Paths $paths -Port ([int]$config.Port) -RecoverListener
    if ($target.Process -and -not $target.Process.HasExited) {
        try {
            Assert-QwenListenerOwner -Port $target.Port -ExpectedId $target.ProcessId
            $oldKey = Get-QwenApiKey -Config $config -Paths $paths
            $slots = @(Invoke-QwenApi -Uri "http://$($config.Host):$($target.Port)/slots" -ApiKey $oldKey -TimeoutSec 10)
            if ($slots.Count -lt 1 -or @($slots | Where-Object { $_.is_processing -isnot [bool] -or $_.is_processing }).Count -gt 0) {
                throw 'Cannot prove all slots idle; stop the server explicitly before rotating.'
            }
        } catch { $target.Process.Dispose(); throw }
    }
    Stop-QwenLifecycleTarget -Target $target -Paths $paths
    if (Test-Path -LiteralPath $paths.KeyFile) { [IO.File]::Replace($temp, $paths.KeyFile, [System.Management.Automation.Language.NullString]::Value) }
    else { [IO.File]::Move($temp, $paths.KeyFile) }
} finally { if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction Stop } }
[Environment]::SetEnvironmentVariable($config.ApiKeyEnvironmentVariable, $key, 'User')
[Environment]::SetEnvironmentVariable($config.ApiKeyEnvironmentVariable, $key, 'Process')

Write-QwenConsoleLine "A new API key was generated and stored locally."
Write-QwenConsoleLine "The previous key must no longer be used."
Write-Host "Next: open .\qwen4-menu.bat start the server and then choose OpenCode sync."
} finally { if ($lifecycleLease) { $lifecycleLease.Handle.Dispose() } }
