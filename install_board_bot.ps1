param([string]$BoardPath = $PSScriptRoot, [string]$Python = "python.exe")
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "board_paths.ps1")
$paths = Get-BoardPaths -BoardPath $BoardPath -Python $Python
$service = Join-Path $paths.Root "board_service.py"
$target = $paths.Root
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$listen = New-ScheduledTaskAction -Execute $paths.BackgroundPython -Argument "`"$service`" `"$target`" board_bot.py listen" -WorkingDirectory $paths.Root
Register-ScheduledTask -TaskName ($paths.Prefix + "_listen") -Action $listen -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME) -Settings $settings -Force | Out-Null
$daily = New-ScheduledTaskAction -Execute $paths.BackgroundPython -Argument "`"$service`" `"$target`" board_bot.py all" -WorkingDirectory $paths.Root
$dailySettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 1) -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName ($paths.Prefix + "_daily") -Action $daily -Trigger (New-ScheduledTaskTrigger -Daily -At "10:55") -Settings $dailySettings -Force | Out-Null
Start-ScheduledTask -TaskName ($paths.Prefix + "_listen")
Write-Host "Installed $($paths.Prefix)_listen and $($paths.Prefix)_daily. Log: $($paths.State)\bot.log"
