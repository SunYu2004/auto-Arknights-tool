@echo off
setlocal
cd /d "%~dp0"
set "AFO_PY=%LocalAppData%\Programs\Python\Python310\python.exe"
if not exist "%AFO_PY%" set "AFO_PY=python"
if not exist "F07\6-2_F07.json" (
    echo [F07] Missing F07\6-2_F07.json
    pause
    exit /b 1
)
start "F07 Proxy (2606 -> 2607)" "%AFO_PY%" -B "%~dp0f07.py"
echo [F07] Proxy started on ws://127.0.0.1:2607/ -> ws://127.0.0.1:2606/
echo [F07] Please run F07\repl-app.exe as Administrator.
endlocal
