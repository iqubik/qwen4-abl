$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '..\..\core\server_profile.ps1')
function Assert-Equal($Actual, $Expected, [string]$Label) {
    if ($Actual -cne $Expected) { throw "$Label expected '$Expected', got '$Actual'." }
}
$cmd = '"C:\Program Files\llama-server.exe" --model "C:\models\fake --batch-size 999\model.gguf" --alias qwen4-abliterated-ud-iq4-xs --host 127.0.0.1 --port 18082 --ctx-size 131072 --cache-type-k q8_0 --cache-type-v q8_0 --fit on --fit-target 1024 --flash-attn on --load-mode mmap --lazy-mode on --batch-size 2048 --ubatch-size 1024 --threads 6 --parallel 1 --api-key "secret --batch-size 777" --api-key-file "C:\private\secret.txt"'
$p = Get-QwenLaunchProfile -CommandLine $cmd
Assert-Equal $p.LoraEnabled $false 'no adapter'
$adapterProfile = Get-QwenLaunchProfile -CommandLine ($cmd + ' --lora "C:\private\test adapter.gguf"')
Assert-Equal $adapterProfile.LoraEnabled $true 'LoRA enabled'
if (($adapterProfile | ConvertTo-Json) -match 'private') { throw 'Adapter path leaked.' }
Assert-Equal $p.CommandLineAvailable $true 'available'
Assert-Equal $p.Context '131072' 'context'
Assert-Equal $p.Batch '2048' 'batch'
Assert-Equal $p.UBatch '1024' 'ubatch'
Assert-Equal $p.CacheK 'q8_0' 'KV K'
Assert-Equal $p.CacheV 'q8_0' 'KV V'
Assert-Equal $p.Threads '6' 'threads'
Assert-Equal $p.ThreadsBatch 'not set' 'automatic batch threads not inferred'
Assert-Equal $p.FitTarget '1024' 'fit target'
Assert-Equal $p.SpecType 'not set' 'MTP not supplied'
Assert-Equal $p.MoeCache 'not set' 'MoE not supplied'
Assert-Equal $p.Port '18082' 'port'
if (($p | ConvertTo-Json -Compress) -match 'secret|777|999') { throw 'Sensitive or quoted path content leaked.' }
$p = Get-QwenLaunchProfile -CommandLine 'llama-server.exe -c 8192 -b 512 -ub 256 --batch-size=2048 --threads-batch 12 --spec-type draft-mtp --spec-draft-n-max 3 --moe-cache-mib 256'
Assert-Equal $p.Context '8192' 'short alias'
Assert-Equal $p.Batch '2048' 'last explicit batch wins'
Assert-Equal $p.UBatch '256' 'short ubatch'
Assert-Equal $p.ThreadsBatch '12' 'batch threads'
Assert-Equal $p.SpecType 'draft-mtp' 'spec type'
Assert-Equal $p.MtpDraftMax '3' 'draft max'
Assert-Equal $p.MoeCache '256' 'MoE cache'
$p = Get-QwenLaunchProfile -CommandLine ''
Assert-Equal $p.CommandLineAvailable $false 'unavailable'
Assert-Equal $p.Batch 'unknown' 'no config fallback'
$p = Get-QwenLaunchProfile -CommandLine 'llama-server.exe --batch-size --ubatch-size 256'
Assert-Equal $p.Batch 'unknown' 'malformed option'
Assert-Equal $p.UBatch '256' 'next flag not consumed'
Write-Host 'Server launch profile contract self-test PASS.'
