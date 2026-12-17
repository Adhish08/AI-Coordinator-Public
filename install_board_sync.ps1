param([string]$BoardPath = $PSScriptRoot, [string]$Python = "python.exe")
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "board_paths.ps1")
$paths = Get-BoardPaths -BoardPath $BoardPath -Python $Python
& $paths.Python -c "import sys; sys.path.insert(0,sys.argv[1]); import board_sync; from pathlib import Path; root=Path(sys.argv[1]); c=board_sync.config(root); sys.exit(0 if c.get('remote') and c.get('branch') and board_sync.enabled(root) else 'Approve sync first using local github-setup or local sync-config before installing the scheduled job.')" $paths.Root
if ($LASTEXITCODE -ne 0) { throw "Sync configuration is incomplete." }
$service = Join-Path $paths.Root "board_service.py"
$target = $paths.Root
$log = Join-Path $paths.State "sync.log"
$action = New-ScheduledTaskAction -Execute $paths.BackgroundPython -Argument "`"$service`" `"$target`" board.py sync --log `"$log`"" -WorkingDirectory $paths.Root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName ($paths.Prefix + "_sync") -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName ($paths.Prefix + "_sync")
Write-Host "Installed $($paths.Prefix)_sync. Log: $log"
