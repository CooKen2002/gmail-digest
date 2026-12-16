# Registers (or updates) the daily 08:00 gmail-digest task for the current user.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$bat = Join-Path $root "run_daily.bat"
if (-not (Test-Path $bat)) { throw "Missing $bat" }

$action  = New-ScheduledTaskAction -Execute $bat -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At 8:00AM
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RunOnlyIfNetworkAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName "GmailDigestDaily" -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description "gmail-digest daily run (see run_daily.bat)" | Out-Null
Get-ScheduledTask GmailDigestDaily | Get-ScheduledTaskInfo | Select-Object NextRunTime, LastTaskResult
