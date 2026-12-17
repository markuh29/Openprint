@echo off
rem Opens the printer PC interface in the browser (close this window to stop it).
cd /d "%~dp0"
"%~dp0venv\Scripts\python.exe" -m autoprint ui %*
