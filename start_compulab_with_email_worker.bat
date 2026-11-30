@echo off
setlocal
cd /d "%~dp0"
REM Launch the durable email sender separately from Waitress.
REM Keep BOTH windows running. Emails wait in MariaDB when WAN is offline.
start "CompuLab Email Worker" /min cmd /k ""%~dp0start_email_worker.bat""
call "%~dp0start_compulab_fast.bat"
