$ErrorActionPreference = 'Stop'
$name = 'Quant Full A Dynamic Shadow'
$python = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..\.venv312\pythonw.exe')).Path
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $PSScriptRoot -Argument '-B -X utf8 job.py shadow'
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.Priority = 4
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($logon,$trigger) -Principal $principal -Settings $settings -Description 'Forward simulation only. Read-only control funding. No broker or v2 writes.' | Out-Null
Start-ScheduledTask -TaskName $name
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
