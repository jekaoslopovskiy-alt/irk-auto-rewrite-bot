@echo off
chcp 65001 >nul
title Сборка архива без Docker
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\create_portable_archive.ps1"
pause
