@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"
set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

net session >nul 2>&1
if errorlevel 1 (
    echo Zapros prav administratora dlya ustanovki VPN Watchdog...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
    exit /b 0
)

echo ==============================================================
echo   ВКЛЮЧЕНИЕ VPN WATCHDOG (АВТОПЕРЕЗАПУСК SvoiVPN)
echo ==============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\manage_vpn_watchdog.ps1" -Action enable -RootDir "%~dp0."
if errorlevel 1 (
    echo.
    echo [ОШИБКА] Не удалось включить VPN Watchdog!
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo.
echo VPN Watchdog включён и уже работает в фоне.
echo Каждые 30 секунд он проверяет доступность api.telegram.org
echo и при обрыве (~90 сек) автоматически перезапускает SvoiVPN.
echo Лог работы: logs\vpn_watchdog.log
echo Для отключения запустите DISABLE_VPN_WATCHDOG.bat.
echo.
if "%NO_PAUSE%"=="0" pause
