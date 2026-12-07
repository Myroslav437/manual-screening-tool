@echo off
rem Starts the screening app for a papers file and opens it in the browser.
rem Drag a papers file (.json, .csv, .tsv or .xlsx) onto this file, or run:
rem   START_REVIEW.bat path\to\papers.xlsx --reviewer YourName
rem Close this window to stop the app.
set PYTHONUTF8=1
if "%~1"=="" (
  echo Drag a papers file ^(.json, .csv, .tsv or .xlsx^) onto START_REVIEW.bat,
  echo or run:  START_REVIEW.bat path\to\papers.xlsx --reviewer YourName
  pause
  exit /b 1
)
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -X utf8 -I "%~dp0app\server.py" %*
if errorlevel 1 pause
