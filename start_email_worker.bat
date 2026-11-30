@echo off
setlocal
cd /d "%~dp0"
REM Python 3.12 environment first: Django 5.0 does not support Python 3.14
REM (.venv). See compulab/checks.py.
if exist ".venv312\Scripts\python.exe" (
  set "PYTHON=.venv312\Scripts\python.exe"
) else if exist ".venv\Scripts\python.exe" (
  set "PYTHON=.venv\Scripts\python.exe"
) else if exist "venv\Scripts\python.exe" (
  set "PYTHON=venv\Scripts\python.exe"
) else (
  set "PYTHON=python"
)
echo CompuLab local background email delivery (Ctrl+C to stop)
"%PYTHON%" manage.py process_email_queue --interval 5
pause
