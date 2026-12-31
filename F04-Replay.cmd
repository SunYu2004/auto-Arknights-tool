@echo off
setlocal
cd /d "%~dp0"
set "F04PY=%LocalAppData%\Programs\Python\Python310\python.exe"
if not exist "%F04PY%" set "F04PY=python"
"%F04PY%" -B f04_replay.py
pause
endlocal
