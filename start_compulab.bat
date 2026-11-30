@echo off
REM CompuLab lab server (edge) launcher.
REM Put this file in the SAME folder as manage.py. Double-click it, or run it at startup (Task Scheduler).
cd /d "%~dp0"

REM Uses the Python 3.12 environment (.venv312) when present: Django 5.0
REM does not support Python 3.14. Falls back to "python" on PATH otherwise.
set "PYTHON=python"
if exist ".venv312\Scripts\python.exe" set "PYTHON=.venv312\Scripts\python.exe"

:loop
echo [%date% %time%] Starting CompuLab on 0.0.0.0:8000 ...
REM --noreload = one stable process (the sync worker needs this); --insecure serves CSS/JS when DEBUG=False
"%PYTHON%" manage.py runserver 0.0.0.0:8000 --noreload --insecure
echo [%date% %time%] Server stopped. Restarting in 5 seconds (close this window to stop) ...
timeout /t 5 /nobreak >nul
goto loop
