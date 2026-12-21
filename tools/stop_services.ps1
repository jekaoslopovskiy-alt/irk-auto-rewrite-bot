param(
    [string]$RootDir
)

$ErrorActionPreference = "SilentlyContinue"

if (-not $RootDir) {
    $RootDir = Split-Path -Parent $PSScriptRoot
}
$RootDir = [System.IO.Path]::GetFullPath($RootDir).TrimEnd('\')
$rootLower = $RootDir.ToLowerInvariant()

# Collect current process and all ancestor PIDs so STOP_BOT never kills itself.
$allProcs = Get-CimInstance Win32_Process
$procById = @{}
foreach ($p in $allProcs) {
    $procById[[int]$p.ProcessId] = $p
}
$protectedPids = New-Object 'System.Collections.Generic.HashSet[int]'
$curPid = [int]$PID
while ($curPid -gt 0 -and $protectedPids.Add($curPid)) {
    if ($procById.ContainsKey($curPid)) {
        $curPid = [int]$procById[$curPid].ParentProcessId
    } else {
        break
    }
}

Write-Host "[1/3] Stopping background and manual Telegram bot processes..."
schtasks /End /TN "IrkAutoBot_Autostart" 2>$null | Out-Null

# Kill autostart / batch wrappers for THIS directory first so :run_loop cannot respawn Python.
foreach ($p in $allProcs) {
    $procId = [int]$p.ProcessId
    if ($protectedPids.Contains($procId)) { continue }
    $name = ($p.Name | Out-String).Trim().ToLowerInvariant()
    $cl = if ($p.CommandLine) { $p.CommandLine.ToLowerInvariant() } else { "" }
    if ($name -eq "wscript.exe" -and $cl.Contains($rootLower) -and $cl.Contains("autostart_hidden.vbs")) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    } elseif ($name -eq "cmd.exe" -and $cl.Contains($rootLower) -and $cl.Contains("start_bot.bat")) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    }
}

# Kill ONLY python.exe inside this portable folder (never touch external bots like ikr_auto_chat_MAX).
$pythonPrefix = ($rootLower + "\tools\python\").ToLowerInvariant()
foreach ($p in $allProcs) {
    $procId = [int]$p.ProcessId
    if ($protectedPids.Contains($procId)) { continue }
    $name = ($p.Name | Out-String).Trim().ToLowerInvariant()
    $exe = if ($p.ExecutablePath) { $p.ExecutablePath.ToLowerInvariant() } else { "" }
    $cl = if ($p.CommandLine) { $p.CommandLine.ToLowerInvariant() } else { "" }
    if ($name -eq "python.exe" -and ($exe.StartsWith($pythonPrefix) -or ($cl.Contains($rootLower) -and $cl.Contains("src.main")))) {
        Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "[2/3] Stopping PostgreSQL database..."
$pgCtl = Join-Path $RootDir "tools\pgsql\bin\pg_ctl.exe"
$dataDir = Join-Path $RootDir "data"
if (Test-Path -LiteralPath $pgCtl) {
    & $pgCtl -D $dataDir stop -m fast 2>$null | Out-Null
}

Write-Host "[3/3] Stopping Redis cache..."
$redisPrefix = ($rootLower + "\tools\redis\").ToLowerInvariant()
foreach ($p in (Get-CimInstance Win32_Process -Filter "Name='redis-server.exe'")) {
    $exe = if ($p.ExecutablePath) { $p.ExecutablePath.ToLowerInvariant() } else { "" }
    if ($exe.StartsWith($redisPrefix)) {
        Stop-Process -Id ([int]$p.ProcessId) -Force -ErrorAction SilentlyContinue
    }
}
