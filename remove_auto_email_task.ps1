\
    $ErrorActionPreference = 'Stop'
    Unregister-ScheduledTask -TaskName 'CompuLab Automatic Gmail Queue' -Confirm:$false
    Write-Host 'CompuLab automatic email Scheduled Task removed.'
