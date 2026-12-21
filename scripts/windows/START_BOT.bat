@echo off
chcp 65001 >nul
title «На колёсах | Иркутская область» — Запуск бота
echo ==============================================================
echo   🚗 ЗАПУСК БОТА «НА КОЛЁСАХ | ИРКУТСКАЯ ОБЛАСТЬ»
echo ==============================================================
echo.

if not exist .env (
    echo [ОШИБКА] Файл .env не найден! Скопируйте проект полностью.
    pause
    exit /b 1
)

where docker >nul 2>nul
if %ERRORLEVEL% neq 0 (
    echo [ОШИБКА] Docker не установлен на этом компьютере!
    echo Установите Docker Desktop: https://www.docker.com/products/docker-desktop/
    pause
    exit /b 1
)

echo [1/2] Запуск всех служб через Docker Compose...
docker compose up -d

if %ERRORLEVEL% neq 0 (
    echo [ОШИБКА] Не удалось запустить контейнеры.
    pause
    exit /b 1
)

echo.
echo [2/2] Проверка состояния...
timeout /t 2 >nul
docker compose ps

echo.
echo ==============================================================
echo   ✅ БОТ УСПЕШНО ЗАПУЩЕН И РАБОТАЕТ В ФОНЕ!
echo ==============================================================
echo.
echo Для просмотра живых логов нажмите любую клавишу (Ctrl+C для выхода).
pause >nul
docker compose logs -f --tail=100 bot

