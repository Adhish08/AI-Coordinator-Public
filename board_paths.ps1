function Get-BoardPaths {
    param([string]$BoardPath, [string]$Python = "python.exe")
    $root = (Resolve-Path -LiteralPath $BoardPath).Path
    $pythonPath = (Get-Command $Python -ErrorAction Stop).Source
    $state = & $pythonPath -c "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); import board_config; print(board_config.state_dir(Path(sys.argv[1])))" $root
    if ($LASTEXITCODE -ne 0) { throw "Could not resolve the board's local state directory." }
    $state = $state.Trim()
    New-Item -ItemType Directory -Path $state -Force | Out-Null
    # A stable digest also protects custom state directory names from task-name collisions.
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes($root.ToLowerInvariant())
        $digest = [BitConverter]::ToString($hash.ComputeHash($bytes)).Replace("-", "").Substring(0, 16).ToLowerInvariant()
    } finally { $hash.Dispose() }
    $windowless = Join-Path (Split-Path -Parent $pythonPath) "pythonw.exe"
    if (-not (Test-Path -LiteralPath $windowless)) { throw "pythonw.exe must be installed beside $pythonPath for background tasks." }
    [pscustomobject]@{ Root=$root; State=$state; Python=$pythonPath; BackgroundPython=$windowless; Prefix="team_board_$digest" }
}
