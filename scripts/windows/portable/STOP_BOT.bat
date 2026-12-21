@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"
set "NO_PAUSE=0"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"
title Stop - Telegram Bot

echo ==============================================================
echo   ОСТАНОВКА БОТА И ВСЕХ СЛУЖБ
echo ==============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\stop_services.ps1" -RootDir "%~dp0."
if errorlevel 1 (
    echo.
    echo [ОШИБКА] Не удалось корректно остановить службы!
    if "%NO_PAUSE%"=="0" pause
    exit /b 1
)

echo.
echo ==============================================================
echo   Все службы этого бота успешно остановлены!
echo ==============================================================
echo.
if "%NO_PAUSE%"=="0" pause
