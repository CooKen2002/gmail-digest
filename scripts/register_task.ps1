# Registers (or updates) the daily 08:00 gmail-digest task for the current user.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$bat = Join-Path $root "run_daily.bat"
if (-not (Test-Path $bat)) { throw "Missing $bat" }

$action  = New-ScheduledTaskAction -Execute $bat -WorkingDirectory $root
# run time comes from config/config.toml [general] schedule_time ("HH:MM")
$py = Join-Path $root ".venv\Scripts\python.exe"
$time = (& $py -c "from gmail_digest.config import load_settings; print(load_settings().schedule_time)").Trim()
if ($time -notmatch "^([01]\d|2[0-3]):[0-5]\d$") { throw "Bad schedule_time from config: $time" }
$trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::ParseExact($time, "HH:mm", $null))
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
Write-Host "Scheduled daily at $time"
Get-ScheduledTask GmailDigestDaily | Get-ScheduledTaskInfo | Select-Object NextRunTime, LastTaskResult
