@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "AUTOSTART_MODE=0"
if /i "%~1"=="--autostart" set "AUTOSTART_MODE=1"
title Na Kolesakh - Telegram Bot (24/7)

echo ==============================================================
echo   AUTO BOT ?NA KOLESAKH? (ALL-IN-ONE PORTABLE)
echo ==============================================================
echo.

if not exist "%~dp0logs" mkdir "%~dp0logs" >nul 2>&1

powershell -NoProfile -Command "$root = (Resolve-Path '.').Path.TrimEnd('\').ToLowerInvariant(); $p = Get-CimInstance Win32_Process -Filter 'Name=''python.exe''' | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLowerInvariant().StartsWith($root) -and $_.CommandLine -like '*src.main*' }; if ($p) { exit 0 } else { exit 1 }" >nul 2>&1
if not errorlevel 1 (
    echo   [INFO] Bot uzhe zapushen i rabotaet v fone.
    echo   [INFO] Logi: logs\bot.log. Dlya perezapuska snachala zapustite STOP_BOT.bat.
    if "%AUTOSTART_MODE%"=="0" pause
    exit /b 0
)

set "PATH=%~dp0tools\python;%~dp0tools\python\Scripts;%~dp0tools\pgsql\bin;%~dp0tools\ffmpeg\bin;%~dp0tools\redis;%PATH%"

echo [1/3] Proverka PostgreSQL (port 5432)...
"%~dp0tools\pgsql\bin\pg_isready.exe" -h 127.0.0.1 -p 5432 >nul 2>&1
if "%ERRORLEVEL%"=="0" (
    echo   -> PostgreSQL uzhe zapushen.
) else (
    echo   -> Zapusk PostgreSQL...
    "%~dp0tools\pgsql\bin\pg_ctl.exe" -D "%~dp0data" -o "-p 5432" -l "%~dp0logs\postgres.log" start >nul 2>&1
    ping 127.0.0.1 -n 3 >nul
    "%~dp0tools\pgsql\bin\pg_isready.exe" -h 127.0.0.1 -p 5432 >nul 2>&1
    if errorlevel 1 (
        echo   -> [OSHIBKA] PostgreSQL ne smog zapustitsya!
        echo      Smotrite logs\postgres.log
        if "%AUTOSTART_MODE%"=="0" pause
        exit /b 1
    )
    echo   -> PostgreSQL uspeshno zapushen!
)

echo.
echo [2/3] Proverka Redis (port 6379)...
"%~dp0tools\redis\redis-cli.exe" -p 6379 -a %REDIS_PASSWORD% ping >nul 2>&1
if "%ERRORLEVEL%"=="0" (
    echo   -> Redis uzhe zapushen.
) else (
    echo   -> Zapusk Redis...
    start "" /min "%~dp0tools\redis\redis-server.exe" --port 6379 --requirepass %REDIS_PASSWORD% --maxmemory 128mb
    ping 127.0.0.1 -n 2 >nul
    echo   -> Redis uspeshno zapushen!
)

echo.
echo [3/3] Zapusk bota (24/7)...
echo ==============================================================
echo   BOT RABOTAET! Logi zapisyvayutsya v logs\bot.log
echo   Dlya ostanovki zakroyte eto okno ili zapustite STOP_BOT.bat.
echo ==============================================================
echo.

:run_loop
"%~dp0tools\python\python.exe" -m src.main
set "BOT_CODE=%ERRORLEVEL%"

if "%BOT_CODE%"=="0" (
    echo.
    echo Bot ostanovlen shtatno.
    goto :cleanup
)

echo.
echo [VNIMANIE] Bot zavershil rabotu s kodom %BOT_CODE%!
echo Perezapusk cherez 5 sekund... Nazhmite Ctrl+C dlya otmeny.
ping 127.0.0.1 -n 6 >nul
goto :run_loop

:cleanup
echo Uspeshnoe zavershenie.
if "%AUTOSTART_MODE%"=="0" pause
