@echo off
rem Opens the G-key editor without a console window.
setlocal
set "ROOT=%~dp0.."
set "PYW=%ROOT%\daemon\.venv\Scripts\pythonw.exe"
if not exist "%PYW%" (
  echo The Python environment for the G-key tools was not found:
  echo   %PYW%
  echo Run scripts\run-daemon.cmd first; it sets it up.
  echo.
  pause
  exit /b 1
)
start "" "%PYW%" "%ROOT%\daemon\gui.py" %*
