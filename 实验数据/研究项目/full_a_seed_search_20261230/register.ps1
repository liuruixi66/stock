param([Parameter(Mandatory=$true)][ValidateSet('0','1','publish','repair')] [string]$Job)
$ErrorActionPreference = 'Stop'
$python = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..\.venv312\pythonw.exe')).Path
$name = "Quant Full A 20261230 $Job"
$now = Get-Date
$end = [datetime]::new(2026,12,31,9,15,0)
if ($Job -in '0','1') { $end = $end.AddMinutes(-75) }
if ($now -ge $end) { throw 'Research window ended' }
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $PSScriptRoot -Argument "-B -X utf8 job.py $Job"
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$minutes = if ($Job -eq 'repair') { 20 } else { 3 }
$trigger = New-ScheduledTaskTrigger -Once -At $now.AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes $minutes) -RepetitionDuration ($end-$now)
$trigger.EndBoundary = $end.ToString('s')
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 15) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if ($Job -eq 'publish') { $settings.Priority = 4 }
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Local full A paper study, no broker, time limited, resume completed members' | Out-Null
Start-ScheduledTask -TaskName $name
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
