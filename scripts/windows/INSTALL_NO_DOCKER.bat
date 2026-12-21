@echo off
chcp 65001 >nul
title «На колёсах | Иркутская область» — Установка всех зависимостей (Без Docker)
echo ==============================================================
echo   🚗 АВТОМАТИЧЕСКАЯ УСТАНОВКА БОТА «НА КОЛЁСАХ» (БЕЗ DOCKER)
echo ==============================================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_no_docker.ps1"
echo.
pause
