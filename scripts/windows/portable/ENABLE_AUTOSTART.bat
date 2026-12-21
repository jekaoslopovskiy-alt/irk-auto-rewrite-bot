@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

echo ==============================================================
echo   ДОБАВЛЕНИЕ БОТА В АВТОЗАПУСК WINDOWS
echo ==============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\manage_autostart.ps1" -Action enable -RootDir "%~dp0."
if errorlevel 1 (
    echo.
    echo [ОШИБКА] Не удалось создать задачу автозапуска!
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo.
echo Бот будет автоматически запускаться в фоне через 15 секунд
echo после входа в Windows (PostgreSQL + Redis + Python).
echo Для отключения автозапуска запустите DISABLE_AUTOSTART.bat.
echo.
if "%NO_PAUSE%"=="0" pause
