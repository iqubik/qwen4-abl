@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
py -3 -B "%~dp0package_source_zip.py" %*
set "RC=%ERRORLEVEL%"
exit /b %RC%
