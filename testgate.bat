@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul

echo.
echo ========================================
echo  QWEN4 LOCAL LAB - TEST GATE
echo ========================================
echo.
echo [1/2] Python offline/unit/integration tests...
py -3 -B testing/run_tests.py
set "PY_RC=%ERRORLEVEL%"
if not "%PY_RC%"=="0" (
    echo [FAIL] Python tests exited with code %PY_RC%.
	pause
    exit /b %PY_RC%
)

echo.
echo [2/2] PowerShell menu self-test...
powershell -NoProfile -ExecutionPolicy Bypass -File .\management\qwen4-menu.ps1 -SelfTest
set "PS_RC=%ERRORLEVEL%"
if not "%PS_RC%"=="0" (
    echo [FAIL] PowerShell self-test exited with code %PS_RC%.
	pause
    exit /b %PS_RC%
)

echo.
echo [PASS] TEST GATE: all checks passed.
pause
exit /b 0
