#!/bin/bash
set -e

echo "=========================================="
echo "  Установка и запуск Irkutsk Auto Bot VPS"
echo "=========================================="

# 1. Установка Docker и Compose, если не установлены
if ! command -v docker &> /dev/null; then
    echo "[1/4] Установка Docker..."
    curl -fsSL https://get.docker.com -o get-docker.sh
    sh get-docker.sh
    rm get-docker.sh
    systemctl enable docker
    systemctl start docker
else
    echo "[1/4] Docker уже установлен."
fi

# 2. Проверка Docker Compose
if ! docker compose version &> /dev/null; then
    echo "[2/4] Установка Docker Compose..."
    apt-get update && apt-get install -y docker-compose-plugin
else
    echo "[2/4] Docker Compose готов к работе."
fi

# 3. Создание нужных папок и настройка времени
TZ_SETTING=$(grep -E '^TIMEZONE=' .env 2>/dev/null | cut -d '=' -f2 | tr -d ' "\r' || true)
TZ_SETTING=${TZ_SETTING:-Europe/Moscow}
echo "[3/4] Проверка директорий и часового пояса ($TZ_SETTING)..."
timedatectl set-timezone "$TZ_SETTING" 2>/dev/null || true
mkdir -p media backups

# 4. Сборка и запуск контейнеров в фоне
echo "[4/4] Сборка и запуск сервисов в Docker..."
docker compose down 2>/dev/null || true
docker compose up -d --build

echo ""
echo "=========================================="
echo "  ✅ БОТ УСПЕШНО ЗАПУЩЕН НА СЕРВЕРЕ 24/7!"
echo "=========================================="
docker compose ps
echo ""
echo "Посмотреть логи работы: docker compose logs -f bot"
