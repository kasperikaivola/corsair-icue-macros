@echo off
setlocal
rem Started from PowerShell 7, its module path would break Windows PowerShell.
set "PSModulePath="
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-installer.ps1" %*
exit /b %errorlevel%
