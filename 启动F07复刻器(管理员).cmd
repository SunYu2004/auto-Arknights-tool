@echo off
setlocal
powershell -NoProfile -Command "Start-Process -FilePath '%~dp0F07\repl-app.exe' -WorkingDirectory '%~dp0F07' -Verb RunAs"
endlocal
