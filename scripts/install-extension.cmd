@echo off
setlocal
rem Started from PowerShell 7, its module path would break Windows PowerShell.
set "PSModulePath="
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-extension.ps1" %*
if errorlevel 1 (
  pause
  exit /b 1
)
