@echo off
setlocal
REM Production-style LAN launcher with fast static files (WhiteNoise).
REM Requires: pip install -r requirements.txt and python manage.py collectstatic --noinput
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
set "DJANGO_DEBUG=false"
echo Opening local CompuLab on 0.0.0.0:8000...
"%PYTHON%" -m waitress --listen=0.0.0.0:8000 --threads=8 compulab.wsgi:application
pause
