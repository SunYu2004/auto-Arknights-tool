@echo off
setlocal
cd /d "%~dp0"
set "AFO_PY=%LocalAppData%\Programs\Python\Python310\python.exe"
if not exist "%AFO_PY%" set "AFO_PY=python"
"%AFO_PY%" -B "%~dp0observer.py" %*
if errorlevel 1 pause
endlocal
