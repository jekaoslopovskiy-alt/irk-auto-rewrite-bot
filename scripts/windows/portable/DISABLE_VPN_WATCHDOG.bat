@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"
set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

net session >nul 2>&1
if errorlevel 1 (
    echo Zapros prav administratora dlya otklyucheniya VPN Watchdog...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    exit /b 0
)

echo ==============================================================
echo   ОТКЛЮЧЕНИЕ VPN WATCHDOG
echo ==============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\manage_vpn_watchdog.ps1" -Action disable -RootDir "%~dp0."
if errorlevel 1 (
    echo.
    echo [ОШИБКА] Не удалось отключить VPN Watchdog!
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo.
if "%NO_PAUSE%"=="0" pause
