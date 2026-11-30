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
rem requirements.txt changed since the last install (for example after an update)?
set "REQS=%ROOT%\daemon\requirements.txt"
set "STAMP=%ROOT%\daemon\.venv\requirements.installed.txt"
fc /b "%REQS%" "%STAMP%" >nul 2>&1
if errorlevel 1 (
  echo Installing Python requirements...
  "%ROOT%\daemon\.venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r "%REQS%"
  if errorlevel 1 (
    echo pip install failed.
    pause
    exit /b 1
  )
  copy /y "%REQS%" "%STAMP%" >nul
)
start "" "%PYW%" "%ROOT%\daemon\gui.py" %*
