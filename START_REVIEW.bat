@echo off
rem Starts the local screening review app and opens it in Chrome. Close this window to stop it.
set PYTHONUTF8=1
"%~dp0.venv\Scripts\python.exe" -X utf8 -I "%~dp0app\server.py"
if errorlevel 1 pause
