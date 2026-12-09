@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
py -3 -B "%~dp0capture_worktree_diff.py" %*
set "RC=%ERRORLEVEL%"
exit /b %RC%
