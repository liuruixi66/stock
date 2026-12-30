$ErrorActionPreference = 'Stop'
$name = 'Quant TFRegime Full A v2'
$backend = Split-Path -Parent $PSScriptRoot
$python = (Resolve-Path -LiteralPath (Join-Path (Split-Path -Parent $backend) '.venv312\pythonw.exe')).Path
$ledger = Join-Path $PSScriptRoot 'local_paper_data\tfregime25a_full_a_v2.sqlite3'
if (-not (Test-Path -LiteralPath $ledger -PathType Leaf)) {
    throw 'Initialize and verify the v2 paper account first.'
}
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'Task already exists. Check its configuration before changing it.'
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $backend -Argument '-B -X utf8 -m paper_trading.run_tfregime25a_full_a_paper --run'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 12 -RestartInterval (New-TimeSpan -Minutes 2)
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Trigger $trigger -Settings $settings -Description 'Local daily paper simulation only. No broker orders.'
