@echo off
cd /d "%~dp0"
echo SQL Analyst Agent: http://127.0.0.1:8010
echo Keep this window open while using the workbench.
"%~dp0.venv\Scripts\python.exe" -m uvicorn sql_agent.web:app --host 127.0.0.1 --port 8010
pause
