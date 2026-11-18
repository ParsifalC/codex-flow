@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0codex-flow-mcp.ps1" %*
exit /b %errorlevel%
