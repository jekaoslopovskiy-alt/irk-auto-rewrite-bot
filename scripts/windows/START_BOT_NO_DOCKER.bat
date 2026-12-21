@echo off
chcp 65001 >nul
title «На колёсах | Иркутская область» — Запуск (Без Docker)
echo ==============================================================
echo   🚗 ЗАПУСК БОТА «НА КОЛЁСАХ» (БЕЗ DOCKER)
echo ==============================================================

set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

:: Добавляем пути к портативным утилитам (FFmpeg и PostgreSQL) в PATH текущей сессии
if exist "%PROJECT_DIR%tools\ffmpeg\bin" set "PATH=%PROJECT_DIR%tools\ffmpeg\bin;%PATH%"
if exist "%PROJECT_DIR%tools\pgsql\bin" set "PATH=%PROJECT_DIR%tools\pgsql\bin;%PATH%"

:: 1. Проверяем и запускаем локальную базу данных
if exist "%PROJECT_DIR%tools\pgsql\bin\pg_ctl.exe" (
    echo [1/2] Проверка базы данных PostgreSQL...
    "%PROJECT_DIR%tools\pgsql\bin\pg_ctl.exe" -D "%PROJECT_DIR%data" status >nul 2>nul
    if %ERRORLEVEL% neq 0 (
        echo Запуск портативного PostgreSQL на порту 5432...
        "%PROJECT_DIR%tools\pgsql\bin\pg_ctl.exe" -D "%PROJECT_DIR%data" -o "-p 5432" -l "%PROJECT_DIR%data\logfile.log" start
        timeout /t 2 >nul
    ) else (
        echo База данных PostgreSQL уже запущена.
    )
)

:: 2. Проверяем виртуальное окружение
if not exist "%PROJECT_DIR%.venv\Scripts\python.exe" (
    echo [ОШИБКА] Виртуальное окружение не найдено!
    echo Сначала запустите INSTALL_NO_DOCKER.bat
    pause
    exit /b 1
)

:: 3. Запуск бота
echo [2/2] Запуск бота...
echo ==============================================================
echo   ✅ БОТ РАБОТАЕТ! Нажмите Ctrl+C для остановки.
echo ==============================================================
echo.

"%PROJECT_DIR%.venv\Scripts\python.exe" -m src.main

:: При завершении работы бота корректно останавливаем PostgreSQL
if exist "%PROJECT_DIR%tools\pgsql\bin\pg_ctl.exe" (
    echo.
    echo Остановка локальной базы данных...
    "%PROJECT_DIR%tools\pgsql\bin\pg_ctl.exe" -D "%PROJECT_DIR%data" stop
)
