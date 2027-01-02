@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

echo ==============================================================
echo   УДАЛЕНИЕ БОТА ИЗ АВТОЗАПУСКА WINDOWS
echo ==============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\manage_autostart.ps1" -Action disable -RootDir "%~dp0."
if errorlevel 1 (
    echo.
    echo [ОШИБКА] Не удалось удалить задачу автозапуска!
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo.
if "%NO_PAUSE%"=="0" pause
