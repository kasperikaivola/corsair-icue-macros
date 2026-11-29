@echo off
rem Starts the daemon without a console window. Put a shortcut to this file in
rem shell:startup to run it at login. Logs go to gkeys.log next to this file.
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0gkeys_daemon.py" --log-file "%~dp0gkeys.log"
