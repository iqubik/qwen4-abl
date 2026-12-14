@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
chcp 65001 >nul
set "QWEN_PY=%~dp0..\..\core\python313\python.exe"
set "QWEN_PROJECT_TEMP=%~dp0..\..\tmp\runtime"
if not exist "%QWEN_PROJECT_TEMP%" mkdir "%QWEN_PROJECT_TEMP%" >nul 2>&1
set "TEMP=%QWEN_PROJECT_TEMP%"
set "TMP=%QWEN_PROJECT_TEMP%"
set "TMPDIR=%QWEN_PROJECT_TEMP%"
if not exist "%QWEN_PY%" (
    echo [ERROR] Embedded Python not found: "%QWEN_PY%"
    exit /b 2
)
"%QWEN_PY%" -B "%~dp0capture_worktree_diff.py" %*
set "RC=%ERRORLEVEL%"
exit /b %RC%
