@echo off
setlocal EnableDelayedExpansion
chcp 65001 >nul 2>&1
title "System Diagnostics - Na Kolesakh"

cd /d "%~dp0"
cls

set "PATH=%~dp0tools\python;%~dp0tools\python\Scripts;%~dp0tools\pgsql\bin;%~dp0tools\ffmpeg\bin;%~dp0tools\redis;%PATH%"

echo ==============================================================
echo   🔍 ПОЛНАЯ ДИАГНОСТИКА БОТА «НА КОЛЁСАХ»
echo ==============================================================
echo.

if not exist "%~dp0tools\python\python.exe" (
    echo [ОШИБКА] tools\python\python.exe не найден!
    pause
    exit /b 1
)

rem Запускаем подробный тест всех модулей и внешних API
"%~dp0tools\python\python.exe" "%~dp0tools\diagnose.py"

echo.
pause
