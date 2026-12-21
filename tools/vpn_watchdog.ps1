param(
    [string]$RootDir = "",
    [string]$VpnProcessName = "SvoiVPN",
    [string]$VpnExePath = "C:\Program Files\SvoiVPN\SvoiVPN.exe",
    [string]$VpnTaskName = "SvoiVPN",
    [string]$ProbeUrl = "https://api.telegram.org/bot0/getMe",
    [int]$CheckIntervalSec = 30,
    [int]$FailThreshold = 3,
    [int]$ProbeTimeoutSec = 8,
    [int]$InitialCooldownSec = 180,
    [int]$MaxCooldownSec = 600,
    [switch]$SingleRun
)

$ErrorActionPreference = "Continue"

if (-not $RootDir) {
    $RootDir = Split-Path -Parent $PSScriptRoot
}
$RootDir = [System.IO.Path]::GetFullPath($RootDir).TrimEnd('\')
$LogsDir = Join-Path $RootDir "logs"
$LogFile = Join-Path $LogsDir "vpn_watchdog.log"

if (-not (Test-Path -LiteralPath $LogsDir)) {
    New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
}

try {
    Add-Type -AssemblyName System.Net.Http -ErrorAction Stop
} catch {
    # Fallback handled in Test-TelegramReachable
}

[System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12

function Write-WatchdogLog {
    param(
        [string]$Level,
        [string]$Message
    )
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    $line = "$ts | $($Level.PadRight(7)) | $Message"
    try {
        if (Test-Path -LiteralPath $LogFile) {
            $item = Get-Item -LiteralPath $LogFile -ErrorAction SilentlyContinue
            if ($item -and $item.Length -gt 2MB) {
                $backup = "$LogFile.1"
                if (Test-Path -LiteralPath $backup) {
                    Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
                }
                Move-Item -LiteralPath $LogFile -Destination $backup -Force -ErrorAction SilentlyContinue
            }
        }
        Add-Content -LiteralPath $LogFile -Value $line -Encoding UTF8 -ErrorAction SilentlyContinue
    } catch {
        # Never crash loop because of logging I/O
    }
    if ($SingleRun) {
        Write-Host $line
    }
}

function Test-TelegramReachable {
    param(
        [string]$Url,
        [int]$TimeoutSec
    )
    $handler = $null
    $client = $null
    try {
        $handler = New-Object System.Net.Http.HttpClientHandler
        $handler.AllowAutoRedirect = $false
        $handler.UseProxy = $true

        $client = New-Object System.Net.Http.HttpClient($handler)
        $client.Timeout = [System.TimeSpan]::FromSeconds($TimeoutSec)
        $client.DefaultRequestHeaders.ConnectionClose = $true

        $response = $client.GetAsync($Url).GetAwaiter().GetResult()
        $statusCode = [int]$response.StatusCode
        $response.Dispose()

        # Any valid HTTP response from api.telegram.org (including 401/404 for bot0/getMe) confirms connectivity
        if ($statusCode -gt 0) {
            return @{ Ok = $true; Detail = "HTTP $statusCode" }
        }
        return @{ Ok = $false; Detail = "Empty HTTP status" }
    } catch {
        $errMsg = $_.Exception.Message
        if ($_.Exception.InnerException) {
            $errMsg = "$errMsg ($($_.Exception.InnerException.Message))"
        }
        return @{ Ok = $false; Detail = $errMsg }
    } finally {
        if ($client) { $client.Dispose() }
        if ($handler) { $handler.Dispose() }
    }
}

function Test-ProcessRunning {
    param([string]$ProcessName)
    $procs = Get-Process -Name $ProcessName -ErrorAction SilentlyContinue
    return ($null -ne $procs -and @($procs).Count -gt 0)
}

function Restart-VpnClient {
    param(
        [string]$ProcessName,
        [string]$ExePath,
        [string]$TaskName
    )

    if (-not (Test-Path -LiteralPath $ExePath)) {
        Write-WatchdogLog "ERROR" "VPN executable not found at '$ExePath'. Cannot restart."
        return $false
    }

    $running = @(Get-Process -Name $ProcessName -ErrorAction SilentlyContinue)
    if ($running.Count -gt 0) {
        $pids = ($running | ForEach-Object { $_.Id }) -join ", "
        Write-WatchdogLog "WARNING" "Stopping $ProcessName (PID: $pids)..."

        # 1. Try graceful close first so SvoiVPN can tear down TUN/DNS/WFP cleanly
        foreach ($p in $running) {
            try {
                if ($p.MainWindowHandle -ne [IntPtr]::Zero) {
                    $null = $p.CloseMainWindow()
                }
            } catch {}
        }
        try {
            & taskkill.exe /IM "$ProcessName.exe" 2>$null | Out-Null
        } catch {}

        $deadline = (Get-Date).AddSeconds(6)
        while ((Get-Date) -lt $deadline -and (Test-ProcessRunning -ProcessName $ProcessName)) {
            Start-Sleep -Milliseconds 500
        }

        # 2. Force-kill if still hanging
        $stillRunning = @(Get-Process -Name $ProcessName -ErrorAction SilentlyContinue)
        if ($stillRunning.Count -gt 0) {
            Write-WatchdogLog "WARNING" "$ProcessName did not exit gracefully within 6s; force-terminating..."
            foreach ($p in $stillRunning) {
                try {
                    Stop-Process -Id $p.Id -Force -ErrorAction Stop
                } catch {
                    Write-WatchdogLog "ERROR" "Failed to stop PID $($p.Id): $($_.Exception.Message)"
                }
            }
            Start-Sleep -Seconds 2
        }
    } else {
        Write-WatchdogLog "WARNING" "$ProcessName is not running. Starting it now..."
    }

    # Wait briefly for wintun/WFP state cleanup
    Start-Sleep -Seconds 2

    $started = $false
    if ($TaskName) {
        try {
            $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            if ($task -and $task.State -ne "Disabled") {
                Write-WatchdogLog "INFO" "Launching $ProcessName via Scheduled Task '$TaskName'..."
                Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
                $waitDeadline = (Get-Date).AddSeconds(6)
                while ((Get-Date) -lt $waitDeadline) {
                    if (Test-ProcessRunning -ProcessName $ProcessName) {
                        $started = $true
                        break
                    }
                    Start-Sleep -Milliseconds 500
                }
            }
        } catch {
            Write-WatchdogLog "WARNING" "Scheduled Task '$TaskName' start failed ($($_.Exception.Message)); falling back to Start-Process."
        }
    }

    if (-not $started) {
        try {
            $workDir = Split-Path -Parent $ExePath
            Write-WatchdogLog "INFO" "Launching $ExePath directly..."
            Start-Process -FilePath $ExePath -WorkingDirectory $workDir -ErrorAction Stop
            Start-Sleep -Seconds 3
            $started = Test-ProcessRunning -ProcessName $ProcessName
        } catch {
            Write-WatchdogLog "ERROR" "Failed to start '$ExePath': $($_.Exception.Message)"
            return $false
        }
    }

    if (-not $started) {
        Write-WatchdogLog "ERROR" "$ProcessName process did not appear after launch attempt."
        return $false
    }

    # Wait up to 25 seconds for tunnel auto-connect and verify Telegram connectivity
    $recoveryStart = Get-Date
    for ($i = 1; $i -le 5; $i++) {
        Start-Sleep -Seconds 5
        $probe = Test-TelegramReachable -Url $ProbeUrl -TimeoutSec $ProbeTimeoutSec
        if ($probe.Ok) {
            $elapsed = [math]::Round(((Get-Date) - $recoveryStart).TotalSeconds, 1)
            Write-WatchdogLog "INFO" "Telegram connectivity restored in ${elapsed}s after $ProcessName restart ($($probe.Detail))."
            return $true
        }
    }

    Write-WatchdogLog "WARNING" "$ProcessName restarted, but Telegram is still unreachable after 25s. Will keep monitoring."
    return $false
}

# Single-instance guard (skip only when -SingleRun is explicitly requested)
$mutex = $null
$ownsMutex = $false
if (-not $SingleRun) {
    $createdNew = $false
    try {
        $mutex = New-Object System.Threading.Mutex($true, "Global\IrkAutoBot_VpnWatchdog", [ref]$createdNew)
        $ownsMutex = $createdNew
    } catch {
        try {
            $mutex = New-Object System.Threading.Mutex($true, "Local\IrkAutoBot_VpnWatchdog", [ref]$createdNew)
            $ownsMutex = $createdNew
        } catch {
            $ownsMutex = $true
        }
    }

    if (-not $ownsMutex) {
        Write-WatchdogLog "INFO" "Another VPN Watchdog instance is already running. Exiting cleanly."
        if ($mutex) { $mutex.Dispose() }
        exit 0
    }
}

try {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )
    Write-WatchdogLog "INFO" (
        "VPN Watchdog started (PID=$PID, Admin=$isAdmin, VPN=$VpnProcessName, " +
        "Interval=${CheckIntervalSec}s, FailThreshold=$FailThreshold, Cooldown=${InitialCooldownSec}..${MaxCooldownSec}s)."
    )

    if ($SingleRun) {
        $probe = Test-TelegramReachable -Url $ProbeUrl -TimeoutSec $ProbeTimeoutSec
        $vpnUp = Test-ProcessRunning -ProcessName $VpnProcessName
        if ($probe.Ok) {
            Write-WatchdogLog "INFO" "SingleRun OK: Telegram reachable ($($probe.Detail)), $VpnProcessName running=$vpnUp."
            exit 0
        } else {
            Write-WatchdogLog "WARNING" "SingleRun FAIL: Telegram unreachable ($($probe.Detail)), $VpnProcessName running=$vpnUp."
            exit 1
        }
    }

    $consecutiveFails = 0
    $currentCooldownSec = $InitialCooldownSec
    $lastRestartAt = [DateTime]::MinValue
    $wasUnhealthy = $false

    while ($true) {
        $probe = Test-TelegramReachable -Url $ProbeUrl -TimeoutSec $ProbeTimeoutSec
        if ($probe.Ok) {
            if ($wasUnhealthy -or $consecutiveFails -gt 0) {
                Write-WatchdogLog "INFO" "Telegram connection healthy again ($($probe.Detail)) after $consecutiveFails failed check(s)."
            }
            $consecutiveFails = 0
            $currentCooldownSec = $InitialCooldownSec
            $wasUnhealthy = $false
        } else {
            $consecutiveFails++
            $wasUnhealthy = $true
            $vpnRunning = Test-ProcessRunning -ProcessName $VpnProcessName
            Write-WatchdogLog "WARNING" (
                "Telegram probe failed ($consecutiveFails/$FailThreshold): $($probe.Detail) | $VpnProcessName running=$vpnRunning"
            )

            $secondsSinceRestart = ((Get-Date) - $lastRestartAt).TotalSeconds
            $shouldRestart = ($consecutiveFails -ge $FailThreshold) -or (-not $vpnRunning -and $consecutiveFails -ge 2)

            if ($shouldRestart) {
                if ($secondsSinceRestart -ge $currentCooldownSec) {
                    $lastRestartAt = Get-Date
                    $recovered = Restart-VpnClient -ProcessName $VpnProcessName -ExePath $VpnExePath -TaskName $VpnTaskName
                    if ($recovered) {
                        $consecutiveFails = 0
                        $currentCooldownSec = $InitialCooldownSec
                        $wasUnhealthy = $false
                    } else {
                        # Exponential backoff while VPN/ISP stays down so we do not thrash SvoiVPN
                        $currentCooldownSec = [math]::Min([int]($currentCooldownSec * 1.7), $MaxCooldownSec)
                        Write-WatchdogLog "INFO" "Next VPN restart allowed in ${currentCooldownSec}s if Telegram stays unreachable."
                    }
                } else {
                    $remaining = [math]::Ceiling($currentCooldownSec - $secondsSinceRestart)
                    Write-WatchdogLog "INFO" "Restart cooldown active (${remaining}s remaining)."
                }
            }
        }

        Start-Sleep -Seconds $CheckIntervalSec
    }
} finally {
    if ($mutex -and $ownsMutex) {
        try { $mutex.ReleaseMutex() } catch {}
    }
    if ($mutex) {
        $mutex.Dispose()
    }
}
