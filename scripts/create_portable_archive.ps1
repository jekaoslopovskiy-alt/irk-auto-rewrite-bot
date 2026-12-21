# ==============================================================================
# Script to create a clean, portable No-Docker distribution archive
# ==============================================================================
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$botDir = (Get-Item (Split-Path -Parent $PSScriptRoot)).FullName
$parentDir = Split-Path -Parent $botDir
$zipPath = Join-Path $parentDir "irk_auto_bot_PORTABLE_NO_DOCKER.zip"

Write-Host "==============================================================" -ForegroundColor Cyan
Write-Host "   📦 СБОРКА АВТОНОМНОГО АРХИВА (БЕЗ DOCKER)" -ForegroundColor Cyan
Write-Host "==============================================================" -ForegroundColor Cyan
Write-Host "Исходная папка: $botDir"
Write-Host "Файл архива:    $zipPath`n"

# Создаем свежий дамп текущей базы данных из Docker если контейнер доступен
$dumpFile = Join-Path $botDir "backup_current.sql"
try {
    $dbRunning = docker ps --filter "name=irk_auto_db" --filter "status=running" -q 2>$null
    if ($dbRunning) {
        Write-Host "Создание свежего дампа текущей базы данных из Docker..." -ForegroundColor DarkGray
        docker exec irk_auto_db pg_dump -U irk_admin -d irk_auto_db > $dumpFile
        Write-Host "Дамп базы данных успешно сохранен: backup_current.sql" -ForegroundColor Green
    }
} catch {
    Write-Host "Docker не запущен или недоступен. Используется существующий дамп (если есть)." -ForegroundColor DarkGray
}

if (Test-Path $zipPath) {
    Remove-Item $zipPath -Force
}

$tempDir = Join-Path $env:TEMP ("irk_portable_pack_" + (Get-Random))
New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

# Список обязательных файлов и папок
$includeItems = @(
    "src",
    "alembic",
    "alembic.ini",
    "requirements.txt",
    "pyproject.toml",
    "INSTALL_NO_DOCKER.bat",
    "START_BOT_NO_DOCKER.bat",
    "STOP_BOT_NO_DOCKER.bat",
    "README_NO_DOCKER.txt",
    "backup_current.sql"
)

foreach ($item in $includeItems) {
    $srcPath = Join-Path $botDir $item
    if (Test-Path $srcPath) {
        Copy-Item -Path $srcPath -Destination $tempDir -Recurse -Force
    }
}

# Копируем скрипт установки в scripts\
$targetScriptsDir = Join-Path $tempDir "scripts"
New-Item -ItemType Directory -Path $targetScriptsDir -Force | Out-Null
Copy-Item -Path (Join-Path $botDir "scripts\install_no_docker.ps1") -Destination $targetScriptsDir -Force

# Создаем пустую папку media
New-Item -ItemType Directory -Path (Join-Path $tempDir "media") -Force | Out-Null

# Подготавливаем .env для автономного запуска (localhost вместо db/docker)
$envPath = Join-Path $botDir ".env"
if (Test-Path $envPath) {
    $envContent = Get-Content $envPath -Raw -Encoding UTF8
    
    # Заменяем Docker-специфичные адреса на локальные для Windows
    $envContent = $envContent -replace 'POSTGRES_HOST=db', 'POSTGRES_HOST=127.0.0.1'
    $envContent = $envContent -replace 'postgresql\+asyncpg://irk_admin:[^@]+@db:5432/irk_auto_db', 'postgresql+asyncpg://irk_admin:@127.0.0.1:5432/irk_auto_db'
    $envContent = $envContent -replace 'POSTGRES_PASSWORD=change_me_postgres_password', 'POSTGRES_PASSWORD='
    $envContent = $envContent -replace 'redis://:change_me_redis_password@redis:6379/0', 'redis://127.0.0.1:6379/0'
    $envContent = $envContent -replace 'host\.docker\.internal', '127.0.0.1'
    
    Set-Content -Path (Join-Path $tempDir ".env") -Value $envContent -Encoding UTF8
    Write-Host "Файл .env адаптирован для прямого локального запуска." -ForegroundColor DarkGray
}

Write-Host "Архивация в ZIP..." -ForegroundColor Yellow
Compress-Archive -Path "$tempDir\*" -DestinationPath $zipPath -Force
Remove-Item -Path $tempDir -Recurse -Force

$zipSizeMb = [math]::Round((Get-Item $zipPath).Length / 1MB, 2)
Write-Host "`n==============================================================" -ForegroundColor Green
Write-Host "   ✅ АРХИВ УСПЕШНО СОЗДАН!" -ForegroundColor Green
Write-Host "   Путь:   $zipPath" -ForegroundColor White
Write-Host "   Размер: $zipSizeMb MB" -ForegroundColor White
Write-Host "==============================================================" -ForegroundColor Green
