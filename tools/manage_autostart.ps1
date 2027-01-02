param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("enable", "disable", "status")]
    [string]$Action,

    [string]$RootDir
)

$ErrorActionPreference = "Stop"

if (-not $RootDir) {
    $RootDir = Split-Path -Parent $PSScriptRoot
}
$RootDir = [System.IO.Path]::GetFullPath($RootDir).TrimEnd('\')

$TaskName = "IrkAutoBot_Autostart"
$VbsPath = Join-Path $RootDir "tools\autostart_hidden.vbs"
$UserId = "$env:USERDOMAIN\$env:USERNAME"

switch ($Action) {
    "enable" {
        if (-not (Test-Path -LiteralPath $VbsPath)) {
            throw "Launcher not found: $VbsPath"
        }

        $taskAction = New-ScheduledTaskAction `
            -Execute "wscript.exe" `
            -Argument "`"$VbsPath`"" `
            -WorkingDirectory $RootDir

        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $UserId
        $trigger.Delay = "PT15S"

        $principal = New-ScheduledTaskPrincipal `
            -UserId $UserId `
            -LogonType Interactive `
            -RunLevel Limited

        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
            -MultipleInstances IgnoreNew `
            -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -StartWhenAvailable

        Register-ScheduledTask `
            -TaskName $TaskName `
            -Action $taskAction `
            -Trigger $trigger `
            -Principal $principal `
            -Settings $settings `
            -Description "Autostart Telegram Bot Na Kolesakh (PostgreSQL + Redis + Python)" `
            -Force | Out-Null

        Write-Host "[OK] Autostart task registered: $TaskName"
        Write-Host "     User:    $UserId"
        Write-Host "     Trigger: At Windows logon (15s delay)"
        Write-Host "     Script:  $VbsPath"
    }
    "disable" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -eq $task) {
            Write-Host "[INFO] Autostart task '$TaskName' not found."
        } else {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
            Write-Host "[OK] Autostart disabled and task removed: $TaskName"
        }
    }
    "status" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($null -eq $task) {
            Write-Host "[INFO] Autostart is not configured."
        } else {
            Write-Host "[OK] Task '$TaskName' is configured (State=$($task.State))."
        }
    }
}
