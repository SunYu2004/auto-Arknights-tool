@echo off
setlocal
cd /d "%~dp0"
set "F06PY=%LocalAppData%\Programs\Python\Python310\python.exe"
if not exist "%F06PY%" set "F06PY=python"
"%F06PY%" -B f06d2_trial.py
if errorlevel 1 pause
endlocal
