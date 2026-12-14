from __future__ import annotations

import shutil
import subprocess
import unittest
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


class PowerShellContractTests(unittest.TestCase):
    # Each script has its own process and temporary files. No shared patches.
    PARALLEL_TESTS = True
    TEST_CATEGORY = "integration"

    def test_windows_launcher_source_encodings(self):
        bom = b"\xef\xbb\xbf"
        self.assertTrue((ROOT / "qwen4-menu.bat").read_bytes().startswith(b"@echo off"))
        batch = {".bat", ".cmd"}
        windows = batch | {".ps1", ".psm1", ".psd1"}
        for folder, dirs, names in os.walk(ROOT):
            directory = Path(folder)
            if directory == ROOT:
                dirs[:] = [d for d in dirs if d in {
                    "config", "core", "integrations", "lab", "management", "optimization", "testing", "tools"
                }]
            if directory == ROOT / "core" and "python313" in dirs:
                dirs.remove("python313")
            for name in names:
                path = directory / name
                suffix = path.suffix.lower()
                if suffix not in windows:
                    continue
                with self.subTest(path=path.relative_to(ROOT)):
                    source = path.read_bytes()
                    if suffix in batch:
                        self.assertTrue(source.isascii(), "cmd.exe needs ASCII without BOM")
                    else:
                        self.assertTrue(source.startswith(bom), "Windows PowerShell 5.1 needs UTF-8 BOM")
                        self.assertFalse(source.decode("utf-8-sig").startswith("\ufeff"), "Duplicate BOM")
                    remaining = source.replace(b"\r\n", b"")
                    self.assertFalse(b"\r" in remaining, "Unexpected bare CR")
                    if os.name == "nt":
                        self.assertFalse(b"\n" in remaining, "Expected CRLF on Windows")

    @unittest.skipUnless(POWERSHELL, "PowerShell is required for these contract tests")
    def run_powershell(self, script: Path, *arguments: str) -> str:
        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *arguments],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        return result.stdout

    @unittest.skipUnless(os.name == "nt" and POWERSHELL, "requires Windows share-mode locks")
    def test_lifecycle_child_excludes_new_operations_after_parent_is_killed(self):
        driver = r"""
param($Root,$Fixture,$Mode)
$ErrorActionPreference = 'Stop'
. (Join-Path $Root 'core\lifecycle.ps1')
$token = if ($Mode -eq 'child') { [string]$env:QWEN_TEST_HANDOFF_TOKEN } else { '' }
try { $lease = Open-QwenLifecycleLease -ProjectRoot $Fixture -ParentToken $token }
catch {
    Write-Output $_.Exception.Message
    exit 42
}
try {
    if ($Mode -eq 'probe') { exit 0 }
    $ready = Join-Path $Fixture ($Mode + '.ready')
    $value = if ($Mode -eq 'parent') { $lease.Token } else { 'ready' }
    [IO.File]::WriteAllText($ready + '.tmp', $value)
    [IO.File]::Move($ready + '.tmp', $ready)
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($clock.Elapsed.TotalSeconds -lt 25 -and -not (Test-Path (Join-Path $Fixture ($Mode + '.done')))) {
        Start-Sleep -Milliseconds 40
    }
} finally { $lease.Handle.Dispose() }
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder)
            script = fixture / "lifecycle-handoff.ps1"
            script.write_text(driver, encoding="utf-8-sig")
            command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
                       str(ROOT), str(fixture)]
            running = []
            def start(mode, env=None):
                child = subprocess.Popen(command + [mode], env=env, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
                                         text=True, encoding="utf-8", errors="replace")
                running.append(child)
                return child
            def ready(process, mode):
                path = fixture / (mode + ".ready")
                until = time.monotonic() + 8
                while not path.is_file() and time.monotonic() < until:
                    if process.poll() is not None:
                        self.fail(process.communicate()[0])
                    time.sleep(0.03)
                return path.read_text(encoding="ascii")
            try:
                parent = start("parent")
                env = dict(os.environ, QWEN_TEST_HANDOFF_TOKEN=ready(parent, "parent"))
                child = start("child", env)
                self.assertEqual(ready(child, "child"), "ready")
                parent.kill()
                parent.communicate(timeout=5)
                self.assertIsNone(child.poll(), "fixture launcher died with its parent")
                probe = start("probe")
                output, _ = probe.communicate(timeout=5)
                self.assertEqual(probe.returncode, 42, output)
                self.assertIn("operation is in progress", output)
                (fixture / "child.done").touch()
                output, _ = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0, output)
                stale = start("child", env)
                output, _ = stale.communicate(timeout=5)
                self.assertEqual(stale.returncode, 42, output)
                self.assertIn("lost its active operation lease", output)
                probe = start("probe")
                output, _ = probe.communicate(timeout=5)
                self.assertEqual(probe.returncode, 0, output)
            finally:
                for process in reversed(running):
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=5)

    def test_lifecycle_and_menu_preserve_explicit_outcomes(self):
        driver = r"""
param($Root,$Fixture)
$ErrorActionPreference = 'Stop'
. (Join-Path $Root 'core\lifecycle.ps1')
$lease = Open-QwenLifecycleLease -ProjectRoot $Fixture
$token = $lease.Token
try {
    $blocked = $false
    try { $other = Open-QwenLifecycleLease -ProjectRoot $Fixture; $other.Handle.Dispose() }
    catch { $blocked = $_.Exception.Message -like '*operation is in progress*' }
    if (-not $blocked) { throw 'Concurrent server operation was not excluded.' }
    $delegated = Open-QwenLifecycleLease -ProjectRoot $Fixture -ParentToken $token
    try { if (-not $delegated.Handle) { throw 'Child did not retain the handoff guard.' } }
    finally { if ($delegated) { $delegated.Handle.Dispose() } }
} finally { $lease.Handle.Dispose() }
$stale = $false
try { $null = Open-QwenLifecycleLease -ProjectRoot $Fixture -ParentToken $token }
catch { $stale = $_.Exception.Message -like '*lost its active operation lease*' }
if (-not $stale) { throw 'Stale child ticket was accepted.' }
$pidFile = Join-Path $Fixture 'fixture.pid'
Set-Content $pidFile 17
Remove-QwenTrackedPid -Path $pidFile -ExpectedId 19
if (-not (Test-Path $pidFile)) { throw 'Unowned PID receipt was removed.' }
Remove-QwenTrackedPid -Path $pidFile -ExpectedId 17
if (Test-Path $pidFile) { throw 'Owned PID receipt was retained.' }

$rotate = Join-Path $Root 'management\server\rotate-api-key.ps1'
$t=$null; $e=$null
$r = [Management.Automation.Language.Parser]::ParseFile($rotate,[ref]$t,[ref]$e)
if ($e) { throw ($e -join '; ') }
$replace = $r.Find({param($n) $n -is [Management.Automation.Language.InvokeMemberExpressionAst] -and $n.Member.Value -eq 'Replace' -and $n.Expression.Extent.Text -eq '[IO.File]'}, $true)
$temp=Join-Path $Fixture 'incoming'
$paths=@{KeyFile=(Join-Path $Fixture 'current')}
[IO.File]::WriteAllText($temp,'new')
[IO.File]::WriteAllText($paths.KeyFile,'old')
& ([scriptblock]::Create($replace.Extent.Text))
if ([IO.File]::ReadAllText($paths.KeyFile) -ne 'new') { throw 'Existing key was not replaced.' }
$rotationText = Get-Content -LiteralPath $rotate -Raw
if ($rotationText.IndexOf('[IO.File]::WriteAllText') -ge $rotationText.IndexOf('Stop-QwenLifecycleTarget')) { throw 'Replacement is no longer prepared before stop.' }

$ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'management\qwen4-menu.ps1'),[ref]$t,[ref]$e)
if ($e) { throw ($e -join '; ') }
foreach ($name in @('Invoke-PythonScript','Read-RequiredText','Get-OpenCodeSyncEndpointArguments','Invoke-HFDownloadMenu',
                    'Read-QwenMenuPath','Read-QwenMenuChoice','Read-QwenMenuCommand','Read-QwenMenuInt','Read-QwenRunName','Read-QwenBenchmarkContexts')) {
    $def=$ast.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name},$true)
    . ([scriptblock]::Create($def.Extent.Text))
}
$script:Root = $Fixture
function Get-PythonCommand { @{Exe='fixture';Prefix=@()} }
function Test-QwenConsoleColor { $false }
function Format-NativeCommand { 'fixture' }
function Read-MenuLine { $null }
function Invoke-LoggedNativeCommand { 17 }
$global:LASTEXITCODE=0
$code = Invoke-PythonScript -Path 'fixture'
if ($code -ne 17 -or $LASTEXITCODE -ne 0) { throw 'The child exit code was not propagated explicitly.' }
$cancelled = $false
try { $null = Read-RequiredText -Prompt 'fixture' -Required }
catch [System.OperationCanceledException] { $cancelled=$true }
if (-not $cancelled) { throw 'Missing input did not cancel a mandatory prompt.' }
$script:inputQueue = [System.Collections.Generic.Queue[string]]::new()
function Read-MenuLine {
    param($Prompt,$Default,$Candidates,[switch]$PathCompletion)
    if (-not $script:inputQueue.Count) { return $null }
    $line = $script:inputQueue.Dequeue()
    if ([string]::IsNullOrWhiteSpace($line)) { return $Default }
    return $line
}
$unicodeContext = -join (0x0661,0x0663,0x0661,0x0660,0x0667,0x0662 | ForEach-Object { [char]$_ })
foreach ($line in @($unicodeContext,('4096'+[char]0),'4095','1048577','2147483648','131072,','4096, 131072 ,1048576')) {
    $script:inputQueue.Enqueue($line)
}
$contexts = Read-QwenBenchmarkContexts
if ($contexts -isnot [int[]] -or ($contexts -join ',') -ne '4096,131072,1048576' -or $script:inputQueue.Count) {
    throw 'Benchmark context validation must retry invalid input and preserve the valid list.'
}
$script:inputQueue.Enqueue('')
$contexts = Read-QwenBenchmarkContexts
if ($contexts -isnot [int[]] -or ($contexts -join ',') -ne '131072') { throw 'Enter must select only 128K.' }
$script:inputQueue.Enqueue($unicodeContext)
try {
    $null = Read-QwenBenchmarkContexts
    throw 'EOF after an invalid context must cancel.'
} catch [System.OperationCanceledException] {}
foreach ($line in @('nope','18082','65536','')) { $script:inputQueue.Enqueue($line) }
if ((Read-QwenMenuInt -Prompt 'Port' -Default 18084 -Min 1024 -Max 65535 -Excluded @(18082)) -ne 18084) {
    throw 'Number, range, reserved port or Enter validation failed.'
}
foreach ($line in @('maybe','Q4_0')) { $script:inputQueue.Enqueue($line) }
if ((Read-QwenMenuChoice -Prompt 'Cache' -Choices @('q8_0','q4_0') -Default 'q8_0') -cne 'q4_0') {
    throw 'Choice retry or canonical spelling failed.'
}
$commands = @([pscustomobject]@{Id='verify'},[pscustomobject]@{Id='verify-chat'})
foreach ($line in @('99999999999999999','ver','verify')) { $script:inputQueue.Enqueue($line) }
if ((Read-QwenMenuCommand -Prompt 'Command' -Commands $commands -AllowPrefix).Id -ne 'verify') {
    throw 'Command overflow, ambiguity, or exact-match priority failed.'
}
foreach ($line in @('CON.csv','bad.','../escape','normal-01')) { $script:inputQueue.Enqueue($line) }
if ((Read-QwenRunName -Prompt 'Run name' -Default 'default') -ne 'normal-01') { throw 'Invalid run names were accepted.' }
if ($env:OS -eq 'Windows_NT') {
    $fixtureFile = Join-Path $Fixture 'space [test].json'
    [IO.File]::WriteAllText($fixtureFile,'{}')
    foreach ($line in @('Env:Path',(Join-Path $Fixture 'does-not-exist'),$Fixture,$fixtureFile)) { $script:inputQueue.Enqueue($line) }
    if ((Read-QwenMenuPath -Prompt 'Input file' -Kind Leaf -Existing -Required) -ne $fixtureFile) {
        throw 'Path validation did not reject wrong provider, missing path or wrong kind.'
    }
}
function Get-QwenConfig { @{UseApiKey=$false} }
function Get-QwenPaths { @{ KeyFile='not-used' } }
function Get-QwenLiveLocalEndpoint { @{Host='localhost';Port=18111} }
if (((Get-OpenCodeSyncEndpointArguments) -join ' ') -ne '--host localhost --port 18111 --no-api-key') {
    throw 'OpenCode did not inherit endpoint and disabled authentication.'
}
$hf = Join-Path $Fixture 'hf_model.py'
[IO.File]::WriteAllText($hf,'fixture')
function Invoke-PythonCapture {
    @{ExitCode=0;Output='{"embedded_runtime":{"valid":true},"project_venv":{"state":"ready"}}';LogPath='fixture'}
}
function Get-HFManagerCommands { [pscustomobject]@{Id='download-custom'} }
function Clear-QwenMenuScreen {}
function Show-HFManagerMenu {}
function Test-QwenTestGateConsoleColor { $false }
function New-QwenStatusPart {}
function Write-QwenStatusRow { param($Parts,[bool]$UseColor) Write-Host ($Parts -join ' ') }
function Read-MenuLine {
    param($Prompt,$Candidates,$Default)
    if ($Prompt -eq 'Подтверждение') { throw 'Failed preview must not ask for DOWNLOAD.' }
    if ($Prompt -eq 'Номер или команда') { 'download-custom' }
}
function Read-RequiredText {
    param($Prompt,$Default,[switch]$PathCompletion,[switch]$Required,$Validate)
    if ($PathCompletion) { $Fixture } else { $Default }
}
function Invoke-LoggedNativeCommand {
    param($Executable,$Arguments,$LogPath,$CommandLabel,$DisplayLine)
    if ($Arguments -contains '--execute') { throw 'Failed preview must not execute a download.' }
    if ($Arguments -notcontains '--dry-run') { throw 'Expected HF dry run.' }
    17
}
$hfLog = (Invoke-HFDownloadMenu -Entry @{File='hf_model.py'} 6>&1 | Out-String)
if ($hfLog -notmatch 'Загрузка не началась' -or $hfLog -match 'Пробная проверка прошла') {
    throw 'HF menu did not stop on the failed preview.'
}
'Lifecycle and menu contract PASS.'
"""
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder)
            script = fixture / "lifecycle-menu.ps1"
            script.write_text(driver, encoding="utf-8-sig")
            self.assertIn("Lifecycle and menu contract PASS.", self.run_powershell(script, str(ROOT), str(fixture)))

    def test_menu_accepts_literal_and_current_profile_defaults_without_evaluating_expressions(self):
        driver = r"""
param($Root,$Fixture)
$ErrorActionPreference = 'Stop'
. (Join-Path $Root 'core\common.ps1')
$t=$null; $e=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'management\qwen4-menu.ps1'),[ref]$t,[ref]$e)
if ($e) { throw ($e -join '; ') }
foreach ($name in @('Get-AstLiteralValue','Get-TopLevelParameterSchema','Get-EntryParameterSchema',
                   'Get-PromptMeta','Get-ArgumentValue','Convert-ToBooleanDefault','Complete-QwenMenuLine',
                   'Get-QwenMenuStartDefaults','Format-QwenMenuDefault','Get-EntryParameters')) {
    $def=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name},$true)
    . ([scriptblock]::Create($def.Extent.Text))
}
function Get-QwenConfig {
    return @{ContextSize=98304;Port=20082;BatchSize=1024;UBatchSize=512;Threads=7;CacheTypeK='q8_0';CacheTypeV='q5_0';MtpDraftNMax=3}
}
function Read-YesNo {
    param($Prompt,$Default)
    if ($Prompt -like '*EnableMtp*') {
        $script:mtpPrompts += 'consent'
        return $script:mtpEnabled
    }
    return ($script:custom -and $Prompt -match 'KV, batch')
}
function Read-RequiredText {
    param($Prompt,$Default,$Candidates,[switch]$PathCompletion,[switch]$Required)
    if ($Prompt -like 'Глубина MTP*') {
        $script:mtpPrompts += 'depth'
        if (-not $Required -or $Prompt -notmatch '1–16') { throw 'Depth prompt must display its usable range.' }
        if ($Default -ne '3') { throw 'Depth prompt must use the current profile default.' }
        if ($script:cancelDepth) { throw [System.OperationCanceledException]::new('cancel') }
        if ($script:depthInputs.Count -gt 0) { return $script:depthInputs.Dequeue() }
    }
    if ($script:custom -and $Prompt -eq 'Batch override') { return '768' }
    if ($Prompt -like 'KV*' -and $script:kvInputs.Count -gt 0) { return $script:kvInputs.Dequeue() }
    return $Default
}
$kvChoices=@('q8_0','q5_0','q4_0')
$kvAliases=@{'8'='q8_0';'5'='q5_0';'4'='q4_0'}
$script:kvInputs=[System.Collections.Generic.Queue[string]]::new()
$start = [pscustomobject]@{
    Id='start'; Kind='PowerShell'; GenericWizard=$false; AskSwitches=@('EnableMtp')
    Prompts=@{ ContextSize=@{Label='Context'}; Port=@{Label='Port'};
               BatchSize=@{Label='Batch override';Advanced=$true}; UBatchSize=@{Advanced=$true};
               CacheTypeK=@{Label='KV K';Advanced=$true; Choices=$kvChoices; ChoiceAliases=$kvAliases};
               CacheTypeV=@{Label='KV V';Advanced=$true; Choices=$kvChoices; ChoiceAliases=$kvAliases}; Threads=@{Advanced=$true};
               FitTarget=@{Advanced=$true}; FlashAttention=@{Label='Flash';Advanced=$true} }
}
$script:custom=$false
$script:mtpEnabled=$false
$script:cancelDepth=$false
$script:mtpPrompts=@()
$script:depthInputs=[System.Collections.Generic.Queue[string]]::new()
$startPath=Join-Path $Root 'management\server\start-qwen4-abliterated.ps1'
$d=Get-EntryParameters $start $startPath
if ($d.ContextSize -ne 98304 -or $d.Port -ne 20082 -or $d.BatchSize -ne 1024 -or
    $d.UBatchSize -ne 512 -or $d.FitTarget -ne 1024 -or $d.Threads -ne 7 -or
    $d.CacheTypeV -ne 'q5_0' -or $d.FlashAttention -ne 'on' -or $d.ContainsKey('Restart')) {
    throw 'Menu did not preserve the current profile defaults.'
}
if ($d.ContainsKey('EnableMtp') -or $d.ContainsKey('MtpDraftNMax') -or ($script:mtpPrompts -join ',') -ne 'consent') {
    throw 'Declining MTP must not ask for or pass its depth.'
}
$script:mtpEnabled=$true
$script:mtpPrompts=@()
$d=Get-EntryParameters $start $startPath
if (-not $d.EnableMtp -or $d.MtpDraftNMax -ne 3 -or ($script:mtpPrompts -join ',') -ne 'consent,depth') {
    throw 'Accepting MTP and pressing Enter must pass the configured depth.'
}
$script:mtpPrompts=@()
foreach ($inputDepth in @('0','17','foo','2')) { $script:depthInputs.Enqueue($inputDepth) }
$d=Get-EntryParameters $start $startPath
if ($d.MtpDraftNMax -ne 2 -or ($script:mtpPrompts -join ',') -ne 'consent,depth,depth,depth,depth') {
    throw 'Invalid MTP depth must retry; valid depth must be passed explicitly.'
}
$script:cancelDepth=$true
try {
    $null=Get-EntryParameters $start $startPath
    throw 'Cancelling depth must abort the startup wizard.'
} catch [System.OperationCanceledException] {}
$script:cancelDepth=$false
$script:mtpEnabled=$false
$script:custom=$true
$d=Get-EntryParameters $start $startPath
if ($d.BatchSize -ne 768 -or $d.UBatchSize -ne 512 -or $d.FitTarget -ne 1024) { throw 'Explicit input must override only its field.' }
foreach ($inputKv in @('q3_0','8','5')) { $script:kvInputs.Enqueue($inputKv) }
$d=Get-EntryParameters $start $startPath
if ($d.CacheTypeK -cne 'q8_0' -or $d.CacheTypeV -cne 'q5_0' -or $script:kvInputs.Count -ne 0) {
    throw 'Invalid KV must retry its field and numeric shortcuts must become canonical launch arguments.'
}
$generic=[pscustomobject]@{Id='fixture';Kind='PowerShell';GenericWizard=$true;AskSwitches=@();
                          Prompts=@{ Count=@{Label='Count'} }}
$d=Get-EntryParameters $generic $Fixture
if ($d['Count'] -ne 1024 -or $d.Mode -ne 'only' -or $d.ContainsKey('Computed')) { throw 'Literal defaults or delegation failed.' }
if ((Complete-QwenMenuLine -Text '' -Default '1024') -ne '1024') { throw 'Enter did not choose the visible default.' }
if ((Complete-QwenMenuLine -Text '512' -Default '1024') -ne '512') { throw 'Explicit input did not win.' }
'Menu parameter defaults contract PASS.'
"""
        fixture_source = "param([int]$Count=1024,[ValidateSet('only')][string]$Mode,[string]$Computed=$(throw 'must not evaluate'))"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            ps, fixture = path / "defaults.ps1", path / "parameters.ps1"
            ps.write_text(driver, encoding="utf-8-sig")
            fixture.write_text(fixture_source, encoding="utf-8-sig")
            output = self.run_powershell(ps, str(ROOT), str(fixture))
        self.assertIn("Menu parameter defaults contract PASS.", output)

    def test_menu_restart_is_bound_to_the_confirmed_process(self):
        driver = r"""
param($Root)
$ErrorActionPreference = 'Stop'
. (Join-Path $Root 'core\common.ps1')
. (Join-Path $Root 'core\lifecycle.ps1')
$t=$null; $e=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'management\qwen4-menu.ps1'),[ref]$t,[ref]$e)
if ($e) { throw ($e -join '; ') }
$def=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-QwenMenuStartPlan'},$true)
. ([scriptblock]::Create($def.Extent.Text))
function Get-QwenConfig { return @{Port=18082} }
function Get-QwenPaths { param($Config) return @{} }
function Test-QwenPortListening { param([int]$Port) return $script:listener }
function Get-QwenLifecycleTarget { param($Paths,[int]$Port) return $script:target }
function Assert-Rejected([scriptblock]$Operation,[string]$Expected) {
    try { & $Operation } catch {
        if ($_.Exception.Message -like "*$Expected*") { return }
        throw
    }
    throw "Expected rejection: $Expected"
}
$script:listener=$false
$script:target=[pscustomobject]@{Process=$null;ProcessId=0;Port=18082}
$cold=Get-QwenMenuStartPlan @{}
if ($cold.Restart -or $cold.Identity -ne 'stopped') { throw 'Cold start must not set Restart.' }
Assert-QwenMenuStartTicket $script:target 18082 $cold.Identity $false
$script:listener=$true
Assert-Rejected { Get-QwenMenuStartPlan @{} } 'occupied'
$proc=[pscustomobject]@{HasExited=$false;StartTime=[datetime]::UtcNow;Disposed=$false}
$proc | Add-Member ScriptMethod Dispose { $this.Disposed=$true }
$script:target=[pscustomobject]@{Process=$proc;ProcessId=576;Port=18082}
$hot=Get-QwenMenuStartPlan @{}
if (-not $proc.Disposed -or -not $hot.Restart -or $hot.ProcessId -ne 576) { throw 'Owned process not selected for restart.' }
Assert-QwenMenuStartTicket $script:target 18082 $hot.Identity $true
Assert-Rejected { Get-QwenMenuStartPlan @{Port=18085} } 'not 18085'
Assert-Rejected { Assert-QwenMenuStartTicket $script:target 18082 $cold.Identity $false } 'state changed'
$proc.StartTime=$proc.StartTime.AddSeconds(5)
Assert-Rejected { Assert-QwenMenuStartTicket $script:target 18082 $hot.Identity $true } 'state changed'
$script:listener=$false; $proc.HasExited=$true
Assert-Rejected { Assert-QwenMenuStartTicket $script:target 18082 $hot.Identity $true } 'state changed'
'Menu restart identity PASS.'
"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "restart.ps1"
            path.write_text(driver, encoding="utf-8-sig")
            output = self.run_powershell(path, str(ROOT))
        self.assertIn("Menu restart identity PASS.", output)

    def test_menu_server_header_colors_values_and_never_renders_raw_command(self):
        driver = r"""
param($Root)
$ErrorActionPreference = 'Stop'
. (Join-Path $Root 'core\server_profile.ps1')
$t=$null; $e=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile((Join-Path $Root 'management\qwen4-menu.ps1'),[ref]$t,[ref]$e)
if ($e) { throw ($e -join '; ') }
foreach ($name in @('New-QwenStatusPart','Get-QwenServerStatusRows','Write-QwenStatusRow','Get-QwenHeaderStatusParts','Get-QwenServerPresenceParts','Get-QwenBackendStatusPart','Get-QwenConfiguredBackendStatusPart','Get-QwenMenuFooterParts')) {
    $def=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name},$true)
    . ([scriptblock]::Create($def.Extent.Text))
}
$p=Get-QwenLaunchProfile 'llama-server.exe --port 18082 --ctx-size 131072 --batch-size 1024 --ubatch-size 512 --cache-type-k q8_0 --cache-type-v q8_0 --threads 6 --fit on --fit-target 1024 --flash-attn on --parallel 1 --spec-type draft-mtp --spec-draft-n-max 1 --api-key fixture-token'
$rows=@(Get-QwenServerStatusRows -ProcessId 21876 -Backend 'Upstream llama.cpp' -Profile $p)
$parts=@($rows | ForEach-Object { $_.Parts } | Where-Object { $_ -isnot [string] })
foreach ($item in @('131072','512','q8_0')) {
    if (-not ($parts | Where-Object { $_.Text -eq $item -and $_.Color -eq 'Cyan' })) { throw "Missing key accent: $item" }
}
if (-not ($parts | Where-Object { $_.Text -eq 'Upstream llama.cpp' -and $_.Color -eq 'Green' })) {
    throw 'The verified running backend must be green.'
}
function Get-QwenConfig { return @{BackendName='Upstream llama.cpp'} }
if ((Get-QwenConfiguredBackendStatusPart).Color -ne 'DarkGray' -or
    (Get-QwenBackendStatusPart -Backend '' -Running $true).Color -ne 'Red') {
    throw 'Wrong backend color with stopped server or unreadable backend.'
}
function Get-QwenConfig { throw 'fixture read failure' }
if ((Get-QwenConfiguredBackendStatusPart).Color -ne 'Red') { throw 'Unreadable backend config must be red.' }
if (-not ($parts | Where-Object { $_.Text -eq 'draft-mtp' -and $_.Color -eq 'Magenta' })) { throw 'Active MTP is not accented.' }
if (-not ($parts | Where-Object { $_.Text -eq 'not set' -and $_.Color -eq 'DarkGray' })) { throw 'Unset flags are not subdued.' }
$plain=(& { foreach ($row in $rows) { Write-QwenStatusRow -Parts $row.Parts -UseColor $false } } 6>&1 | Out-String)
if ($plain -match 'fixture-token|not set MiB' -or $plain -notmatch 'PID 21876 \| Upstream llama.cpp \| Port 18082') {
    throw 'Plain header leaked raw data, fabricated units or lost layout.'
}
if ((New-QwenStatusPart 'unknown' 'Cyan').Color -ne 'Yellow') { throw 'Unknown value did not get warning color.' }
$stamp=[datetime]::new(2026,12,14,2,50,9)
$rootPath='C:\Users\iqubik\.lmstudio\qwen4-abl'
$wide=@(Get-QwenHeaderStatusParts $rootPath '1.2.6' $stamp 120 'C:\Users\iqubik')
$compact=@(Get-QwenHeaderStatusParts $rootPath '1.2.6' $stamp 79 'C:\Users\iqubik')
$wideText=($wide | ForEach-Object { if ($_ -is [string]) { $_ } else { $_.Text } }) -join ''
$compactText=($compact | ForEach-Object { if ($_ -is [string]) { $_ } else { $_.Text } }) -join ''
if (-not $wideText.Contains($rootPath) -or $compactText.Length -gt 79 -or
    $compactText -notmatch 'v1\.2\.6.*qwen4-abl.*2026-12-14 02:50:09' -or
    $compactText -match '[\r\n]') { throw 'Header metadata must fit in one line and retain its key fields.' }
$up=@(Get-QwenServerPresenceParts ([pscustomobject]@{ProcessScanAvailable=$true;AnyServer=$true;Llama=@(1)}))
$down=@(Get-QwenServerPresenceParts ([pscustomobject]@{ProcessScanAvailable=$true;AnyServer=$false}))
$unknown=@(Get-QwenServerPresenceParts ([pscustomobject]@{ProcessScanAvailable=$false;AnyServer=$true}))
if ($up[1].Color -ne 'Green' -or $up[3].Color -ne 'Yellow' -or
    $down[1].Color -ne 'DarkGray' -or $unknown[1].Color -ne 'Red') {
    throw 'Wrong display priority for process running/stopped/unreadable states.'
}
$footer=@(Get-QwenMenuFooterParts)
$keys=($footer | Where-Object { $_ -isnot [string] } | ForEach-Object { $_.Text }) -join ','
$text=(& { Write-QwenStatusRow -Parts $footer -UseColor $false } 6>&1 | Out-String).TrimEnd()
if ($keys -cne '[S],[A],[H],[Tab],[Q]' -or $text.Length -gt 75 -or $text -match '[\r\n]') {
    throw 'The compact footer must show all shortcuts on one line.'
}
'Server header palette contract PASS.'
"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "server-header.ps1"
            path.write_text(driver, encoding="utf-8-sig")
            output = self.run_powershell(path, str(ROOT))
        self.assertIn("Server header palette contract PASS.", output)

    def test_api_smoke_accepts_null_and_empty_tool_calls_but_rejects_calls(self):
        output = self.run_powershell(
            ROOT / "testing" / "smoke" / "test-qwen4-api.ps1", "-ContractSelfTest"
        )
        self.assertIn("Text API contract self-test PASS.", output)

    def test_benchmark_timing_pairs_by_slot_and_task_and_reads_appends(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "benchmark_timing_selftest.ps1")
        self.assertIn("Benchmark timing contract self-test PASS.", output)

    def test_legacy_matrix_fails_closed_on_missing_evidence_and_unknown_launch(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "legacy_matrix_selftest.ps1")
        self.assertIn("Legacy matrix self-test PASS.", output)

    def test_backend_preflight_captures_native_streams_and_contract(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_preflight_selftest.ps1")
        self.assertIn("Backend preflight contract self-test PASS (13 scenarios).", output)

    def test_backend_lifecycle_uses_both_installations_and_preserves_ownership_guards(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_lifecycle_selftest.ps1")
        self.assertIn("Backend lifecycle self-test PASS (40 scenarios).", output)

    def test_backend_switch_keeps_profile_and_isolates_dll_paths(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_switch_selftest.ps1")
        self.assertIn("Backend config and selection self-test PASS", output)

    def test_backend_switch_rolls_back_failures_and_does_not_wait_for_owned_child(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "backend_switch_recovery_selftest.ps1")
        self.assertIn("Backend switch recovery self-test PASS", output)

    def test_upstream_install_verifies_hashes_and_skips_valid_install(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "upstream_install_selftest.ps1")
        self.assertIn("Upstream installer self-test PASS", output)

    def test_server_launch_profile_reads_process_arguments_without_secrets(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "server_profile_selftest.ps1")
        self.assertIn("Server launch profile contract self-test PASS.", output)

    def test_menu_registers_benchmark_entry_but_not_its_helper(self):
        output = self.run_powershell(ROOT / "management" / "qwen4-menu.ps1", "-ListOnly")
        entries = [line.split() for line in output.splitlines() if line.strip()]
        files = {parts[1] for parts in entries if len(parts) >= 2 and "/" in parts[1]}
        self.assertIn("optimization/benchmark-qwen4.ps1", files)
        self.assertNotIn("optimization/benchmark-timing.ps1", files)
        self.assertIn("management/server/switch-qwen-backend.ps1", files)
        self.assertIn("management/server/install-upstream.ps1", files)

    @unittest.skipUnless(os.name == "nt", "menu stdin interaction is Windows-specific")
    def test_category_navigation_keeps_action_numbers_and_stays_in_scope(self):
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        env["PSModulePath"] = str(Path(os.environ["WINDIR"]) / "System32" / "WindowsPowerShell" / "v1.0" / "Modules")
        result = subprocess.run(
            [shutil.which("powershell.exe") or POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(ROOT / "management" / "qwen4-menu.ps1")],
            cwd=ROOT, input="9\n0\n2\n1\n0\nq\n",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
            env=env, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout[-3000:])
        screens = result.stdout.split("QWEN4 LOCAL LAB")[1:]
        self.assertEqual(len(screens), 6, result.stdout)
        for screen in (screens[0], screens[2], screens[5]):
            self.assertIn("  " + "-" * 34 + "\n  КАТЕГОРИИ", screen)
            self.assertIn("  [9] МОДЕЛИ / HUGGING FACE  (1)\n  " + "-" * 34, screen)
            self.assertIn("[1] УПРАВЛЕНИЕ СЕРВЕРОМ", screen)
            self.assertIn("[9] МОДЕЛИ / HUGGING FACE", screen)
            self.assertNotIn("Запустить / перезапустить сервер", screen)
            self.assertNotIn("[23] Hugging Face:", screen)
        self.assertIn("Раздел: МОДЕЛИ / HUGGING FACE", screens[1])
        self.assertIn("[23] Hugging Face: менеджер моделей", screens[1])
        self.assertIn("Раздел: ДИАГНОСТИКА", screens[3])
        self.assertIn("[ 7] Диагностика RAM / GPU / логов", screens[3])
        self.assertIn("Нет такого действия в этом разделе", screens[3])
        self.assertIn("Раздел: ДИАГНОСТИКА", screens[4])
        self.assertNotIn("Запустить / перезапустить сервер", screens[3])

    @unittest.skipUnless(__import__("os").name == "nt", "menu stdin interaction is Windows-specific")
    def test_invalid_menu_parameter_retries_and_can_cancel_before_launch(self):
        powershell_exe = shutil.which("powershell") or POWERSHELL
        env = os.environ.copy()
        if powershell_exe and Path(powershell_exe).name.casefold() == "powershell.exe":
            # A PS7 module directory can precede Windows PowerShell's built-ins
            # in inherited PSModulePath and shadow Import-PowerShellDataFile.
            env["PSModulePath"] = str(Path(os.environ["WINDIR"]) / "System32" / "WindowsPowerShell" / "v1.0" / "Modules")
        command = [
            powershell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ROOT / "management" / "qwen4-menu.ps1"), "-Filter", "diagnose",
        ]
        options = dict(
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW, env=env, text=True,
            encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        result = subprocess.run(command, input="\ny\n10\nn\ns\n[\nq\n", **options)
        self.assertEqual(result.returncode, 0, result.stdout[-3000:])
        self.assertIn("Параметр Tail должен быть целым числом", result.stdout)
        self.assertGreaterEqual(result.stdout.count("Сколько последних строк лога"), 2)
        self.assertIn("Отменено", result.stdout)
        self.assertIn("Ничего не найдено.", result.stdout)
        self.assertNotIn("stdout/stderr:", result.stdout)
        eof = subprocess.run(command, input="\ny\n", **options)
        self.assertEqual(eof.returncode, 0, eof.stdout[-3000:])
        self.assertIn("Действие отменено", eof.stdout)
        self.assertNotIn("stdout/stderr:", eof.stdout)
        self.assertGreaterEqual(result.stdout.count("QWEN4 LOCAL LAB"), 2)
        self.assertNotIn("ScriptStackTrace", result.stdout)

    @unittest.skipUnless(__import__("os").name == "nt", "menu child logging is Windows-specific")
    def test_logged_child_persists_stdout_stderr_and_exit_code(self):
        output = self.run_powershell(ROOT / "testing" / "tests" / "child_process_logging_selftest.ps1")
        self.assertIn("Child-process logging contract self-test PASS.", output)

    @unittest.skipUnless(POWERSHELL, "PowerShell is required for these contract tests")
    def test_logged_child_streams_output_before_exit(self):
        temp_root = ROOT / "tmp" / "tests"
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root) as temp_dir:
            temp = Path(temp_dir)
            child = temp / "child.ps1"
            runner = temp / "runner.ps1"
            child.write_text(
                "Write-Output 'LIVE-CHILD-OUTPUT'\n"
                "$ack = Join-Path $PSScriptRoot 'received'\n"
                "$timer = [Diagnostics.Stopwatch]::StartNew()\n"
                "while (-not [IO.File]::Exists($ack)) {\n"
                "    if ($timer.Elapsed.TotalSeconds -ge 5) { exit 9 }\n"
                "    Start-Sleep -Milliseconds 10\n"
                "}\n"
                "1..50 | ForEach-Object { Write-Output ('CHILD-LINE-' + $_) }\n"
                "Write-Output 'ACK-RECEIVED'\n",
                encoding="utf-8",
            )
            runner.write_text(
                ". (Join-Path $args[0] 'core\\child_process.ps1')\n"
                "$shell = (Get-Process -Id $PID).Path\n"
                "$child = Join-Path $PSScriptRoot 'child.ps1'\n"
                "Invoke-LoggedNativeCommand -Executable $shell -Arguments @('-NoProfile','-File',$child) "
                "-LogPath (Join-Path $PSScriptRoot 'child.log')\n",
                encoding="utf-8",
            )
            process = subprocess.Popen(
                [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(runner), str(ROOT)],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
            )
            try:
                started = time.perf_counter()
                first_line = process.stdout.readline()
                self.assertIn("LIVE-CHILD-OUTPUT", first_line)
                self.assertIsNone(process.poll(), "the child had already exited before its output appeared")
                (temp / "received").touch()
                output, _ = process.communicate(timeout=10)
                self.assertIn("ACK-RECEIVED", output)
                self.assertEqual([line for line in output.splitlines() if line.startswith("CHILD-LINE-")],
                                 [f"CHILD-LINE-{i}" for i in range(1, 51)])
                elapsed = time.perf_counter() - started
                self.assertEqual(process.returncode, 0, first_line + output)
                self.assertLess(elapsed, 4.0, f"streamed child output was drained too slowly ({elapsed:.2f}s)")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
