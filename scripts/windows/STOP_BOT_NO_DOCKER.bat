@echo off
chcp 65001 >nul
title «На колёсах | Иркутская область» — Остановка процессов
echo ==============================================================
echo   🛑 ОСТАНОВКА БОТА И ЛОКАЛЬНОЙ БАЗЫ ДАННЫХ
echo ==============================================================

taskkill /f /im python.exe 2>nul
if exist "%~dp0tools\pgsql\bin\pg_ctl.exe" (
    "%~dp0tools\pgsql\bin\pg_ctl.exe" -D "%~dp0data" stop 2>nul
)

echo.
echo Все процессы успешно остановлены.
timeout /t 2 >nul
