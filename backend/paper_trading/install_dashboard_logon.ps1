# Register the read-only UI independently of the trading processes.
$ErrorActionPreference = 'Stop'
$name = 'Quant Dashboard'
$backend = Split-Path -Parent $PSScriptRoot
$python = (Resolve-Path -LiteralPath (Join-Path (Split-Path -Parent $backend) '.venv312\pythonw.exe')).Path
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $backend -Argument '-B -X utf8 -m paper_trading.dashboard.supervisor'
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
# Recover even if E: was not ready at logon, or the supervisor was terminated.
$retry = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes 2)
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 12 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Trigger @($logon, $retry) -Settings $settings -Description 'Keep the local read-only paper dashboard online after sign-in.' -Force
Start-ScheduledTask -TaskName $name
