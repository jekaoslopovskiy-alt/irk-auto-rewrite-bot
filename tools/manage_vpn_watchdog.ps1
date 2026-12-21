param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("enable", "disable", "status", "start", "stop")]
    [string]$Action,

    [string]$RootDir
)

$ErrorActionPreference = "Stop"

if (-not $RootDir) {
    $RootDir = Split-Path -Parent $PSScriptRoot
}
$RootDir = [System.IO.Path]::GetFullPath($RootDir).TrimEnd('\')

$TaskName = "IrkAutoBot_VpnWatchdog"
$ScriptPath = Join-Path $RootDir "tools\vpn_watchdog.ps1"
$UserId = "$env:USERDOMAIN\$env:USERNAME"

function Stop-WatchdogProcesses {
    $allProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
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

    $scriptLower = $ScriptPath.ToLowerInvariant()
    foreach ($p in $allProcs) {
        $procId = [int]$p.ProcessId
        if ($protectedPids.Contains($procId)) { continue }
        $name = ($p.Name | Out-String).Trim().ToLowerInvariant()
        if ($name -ne "powershell.exe" -and $name -ne "pwsh.exe") { continue }
        $cl = if ($p.CommandLine) { $p.CommandLine.ToLowerInvariant() } else { "" }
        if ($cl.Contains($scriptLower) -or ($cl -match '(^|["\s\\])vpn_watchdog\.ps1(["\s]|$)')) {
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        }
    }
}

switch ($Action) {
    "enable" {
        if (-not (Test-Path -LiteralPath $ScriptPath)) {
            throw "Watchdog script not found: $ScriptPath"
        }

        $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator
        )
        if (-not $isAdmin) {
            throw "Administrator privileges are required to register VPN Watchdog with Highest RunLevel (needed to restart SvoiVPN)."
        }

        $taskAction = New-ScheduledTaskAction `
            -Execute "powershell.exe" `
            -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ScriptPath`" -RootDir `"$RootDir`"" `
            -WorkingDirectory $RootDir

        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
        $trigger.Delay = "PT30S"

        $principal = New-ScheduledTaskPrincipal `
            -UserId $UserId `
            -LogonType Interactive `
            -RunLevel Highest

        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
            -MultipleInstances IgnoreNew `
            -RestartCount 5 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -StartWhenAvailable

        $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -ne $existing) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        }
        Stop-WatchdogProcesses
        Start-Sleep -Milliseconds 500

        Register-ScheduledTask `
            -TaskName $TaskName `
            -Action $taskAction `
            -Trigger $trigger `
            -Principal $principal `
            -Settings $settings `
            -Description "Monitors api.telegram.org connectivity and automatically restarts SvoiVPN when tunnel drops" `
            -Force | Out-Null

        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 2
        $liveTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        $stateText = if ($liveTask) { $liveTask.State } else { "Unknown" }

        Write-Host "[OK] VPN Watchdog registered and started: $TaskName (State=$stateText)"
        Write-Host "     User:      $UserId (RunLevel=Highest)"
        Write-Host "     Trigger:   At Windows logon (30s delay) + started now"
        Write-Host "     Script:    $ScriptPath"
        Write-Host "     Log file:  $(Join-Path $RootDir 'logs\vpn_watchdog.log')"
    }
    "disable" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -ne $task) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "[OK] Scheduled task removed: $TaskName"
        } else {
            Write-Host "[INFO] Scheduled task '$TaskName' not found."
        }
        Stop-WatchdogProcesses
        Write-Host "[OK] VPN Watchdog stopped."
    }
    "start" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -eq $task) {
            throw "Task '$TaskName' is not installed. Run with -Action enable first."
        }
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "[OK] VPN Watchdog started: $TaskName"
    }
    "stop" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -ne $task) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        }
        Stop-WatchdogProcesses
        Write-Host "[OK] VPN Watchdog stopped."
    }
    "status" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -eq $task) {
            Write-Host "[INFO] VPN Watchdog is not configured."
        } else {
            Write-Host "[OK] Task '$TaskName' is configured (State=$($task.State), RunLevel=$($task.Principal.RunLevel))."
        }
    }
}
