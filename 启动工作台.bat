@echo off
setlocal
cd /d "%~dp0"
echo Keep this window open while using the workbench.
"%~dp0.venv\Scripts\python.exe" -m datalens.windows_launcher
set "launch_status=%ERRORLEVEL%"
pause
exit /b %launch_status%
