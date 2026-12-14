@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul

set "QWEN_PY=%~dp0core\python313\python.exe"
set "QWEN_BOOT_TEMP=%~dp0tmp\testgate\bootstrap"
if not exist "%QWEN_PY%" (
    echo [FAIL] Embedded Python not found: "%QWEN_PY%"
    echo Check core\python313 runtime files.
    if not defined QWEN_MENU_NONINTERACTIVE pause
    exit /b 2
)
if not exist "%QWEN_BOOT_TEMP%" mkdir "%QWEN_BOOT_TEMP%" >nul 2>&1
if not exist "%QWEN_BOOT_TEMP%" (
    echo [FAIL] Cannot create project temp directory: "%QWEN_BOOT_TEMP%"
    if not defined QWEN_MENU_NONINTERACTIVE pause
    exit /b 3
)
set "QWEN_PROJECT_TEMP=%QWEN_BOOT_TEMP%"
set "TEMP=%QWEN_BOOT_TEMP%"
set "TMP=%QWEN_BOOT_TEMP%"
set "TMPDIR=%QWEN_BOOT_TEMP%"

"%QWEN_PY%" -B testing\testgate.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [FAIL] TEST GATE exited with code %RC%.
)
echo.
if not defined QWEN_MENU_NONINTERACTIVE pause
exit /b %RC%
