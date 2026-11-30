# One-time setup, run under the same Windows user as the Django project.
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $MyInvocation.MyCommand.Path
$runner = Join-Path $project 'email_queue_once.py'
# Python 3.12 environment first (Django 5.0 does not support Python 3.14).
$python = Join-Path $project '.venv312\Scripts\pythonw.exe'
if (-not (Test-Path $python)) { $python = Join-Path $project '.venv\Scripts\pythonw.exe' }
if (-not (Test-Path $python)) { $python = Join-Path $project 'venv\Scripts\pythonw.exe' }
if (-not (Test-Path $python)) { $python = Join-Path $project '.venv\Scripts\python.exe' }
if (-not (Test-Path $python)) { throw 'Virtual environment Python not found. Create .venv first.' }
if (-not (Test-Path (Join-Path $project 'manage.py'))) { throw 'manage.py not found in this folder.' }
if (-not (Test-Path $runner)) { throw 'email_queue_once.py missing.' }

$taskName = 'CompuLab Automatic Gmail Queue'
$action = New-ScheduledTaskAction -Execute $python -Argument ('"' + $runner + '"') -WorkingDirectory $project
# One repeating trigger runs every minute for the next ten years.
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 1) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host 'Installed and started:' $taskName -ForegroundColor Green
Write-Host 'Runs once per minute while this Windows user is signed in.'
Write-Host 'Log:' (Join-Path $project 'logs\compulab_email_worker.log')
Write-Host 'Check: Get-ScheduledTask -TaskName "CompuLab Automatic Gmail Queue"'
