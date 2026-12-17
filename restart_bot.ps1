param([string]$BoardPath = $PSScriptRoot, [string]$Python = "python.exe")
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "board_paths.ps1")
$paths = Get-BoardPaths -BoardPath $BoardPath -Python $Python
$name = $paths.Prefix + "_listen"
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $name
    Start-ScheduledTask -TaskName $name
} else {
    & (Join-Path $PSScriptRoot "install_board_bot.ps1") -BoardPath $paths.Root -Python $paths.Python
}
Get-ScheduledTask -TaskName $name | Get-ScheduledTaskInfo | Format-List LastRunTime, LastTaskResult
Get-Content -LiteralPath (Join-Path $paths.State "bot.log") -Tail 25 -ErrorAction SilentlyContinue
