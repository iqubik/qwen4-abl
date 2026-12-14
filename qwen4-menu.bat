@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
cd /d "%~dp0" || exit /b 1

rem Calls with options are automation; only a plain interactive launch pauses on failure.
set "PAUSE_ON_ERROR="
if "%~1"=="" if not defined QWEN_MENU_NONINTERACTIVE set "PAUSE_ON_ERROR=1"

set "PS_EXE="
where pwsh.exe >nul 2>nul && set "PS_EXE=pwsh.exe"
if not defined PS_EXE where powershell.exe >nul 2>nul && set "PS_EXE=powershell.exe"

if not defined PS_EXE (
    echo [ERROR] PowerShell was not found. Install Windows PowerShell 5.1 or PowerShell 7.
    echo.
    if defined PAUSE_ON_ERROR pause
    exit /b 9009
)

"%PS_EXE%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0management\qwen4-menu.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo Launcher exited with code %RC%.
    if defined PAUSE_ON_ERROR pause
)
exit /b %RC%
