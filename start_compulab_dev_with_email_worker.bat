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
start "CompuLab Email Worker" /min cmd /k ""%~dp0start_email_worker.bat""
echo Compulab LAN DEV server: http://127.0.0.1:8000/
"%PYTHON%" manage.py runserver 0.0.0.0:8000 --noreload
pause
