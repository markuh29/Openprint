@echo off
rem Called every 15 minutes by the Windows Task Scheduler.
cd /d "%~dp0"
"%~dp0venv\Scripts\python.exe" -m autoprint run
