# ==============================================================================
# Automated installer for «На колёсах | Иркутская область» (No-Docker Portable)
# ==============================================================================
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$rootDir = (Get-Item (Split-Path -Parent $PSScriptRoot)).FullName
Set-Location -Path $rootDir

Write-Host "==============================================================" -ForegroundColor Cyan
Write-Host "   🚗 АВТОМАТИЧЕСКАЯ УСТАНОВКА БОТА «НА КОЛЁСАХ» (БЕЗ DOCKER)" -ForegroundColor Cyan
Write-Host "==============================================================" -ForegroundColor Cyan
Write-Host "Корневая директория: $rootDir`n" -ForegroundColor DarkGray

# ------------------------------------------------------------------------------
# 1. Проверка / установка Python
# ------------------------------------------------------------------------------
Write-Host "[1/5] Проверка Python..." -ForegroundColor Yellow
$pythonExe = $null

try {
    $verCheck = & python -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
    if ($verCheck -eq "True") {
        $pythonExe = "python"
        Write-Host "  ✅ Python 3.10+ найден в системе." -ForegroundColor Green
    }
} catch {}

if (-not $pythonExe) {
    Write-Host "  ⚠️ Python 3.10+ не найден. Скачивание официального установщика Python 3.11.9..." -ForegroundColor Magenta
    $pyInstaller = Join-Path $env:TEMP "python-3.11.9-amd64.exe"
    Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" -OutFile $pyInstaller
    
    Write-Host "  📦 Установка Python 3.11 в тихом режиме..." -ForegroundColor Magenta
    $p = Start-Process -FilePath $pyInstaller -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0" -PassThru -Wait
    Remove-Item $pyInstaller -Force -ErrorAction SilentlyContinue

    # Обновляем PATH в текущей сессии
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$userPath;$env:Path"
    
    $pythonExe = "python"
    Write-Host "  ✅ Python 3.11 успешно установлен." -ForegroundColor Green
}

# ------------------------------------------------------------------------------
# 2. Создание виртуального окружения (.venv) и установка зависимостей
# ------------------------------------------------------------------------------
Write-Host "`n[2/5] Настройка виртуального окружения Python..." -ForegroundColor Yellow
$venvDir = Join-Path $rootDir ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
$venvPip = Join-Path $venvDir "Scripts\pip.exe"
$venvAlembic = Join-Path $venvDir "Scripts\alembic.exe"

if (-not (Test-Path $venvPython)) {
    Write-Host "  Создание .venv..." -ForegroundColor DarkGray
    & $pythonExe -m venv $venvDir
}

Write-Host "  Обновление pip и установка зависимостей (requirements.txt)..." -ForegroundColor DarkGray
& $venvPython -m pip install --upgrade pip --quiet
& $venvPython -m pip install -r (Join-Path $rootDir "requirements.txt") --quiet
Write-Host "  ✅ Зависимости Python успешно установлены." -ForegroundColor Green

# ------------------------------------------------------------------------------
# 3. Скачивание и настройка FFmpeg (для обработки видео и водяных знаков)
# ------------------------------------------------------------------------------
Write-Host "`n[3/5] Проверка утилиты FFmpeg (видео)..." -ForegroundColor Yellow
$ffmpegDir = Join-Path $rootDir "tools\ffmpeg\bin"
$ffmpegExe = Join-Path $ffmpegDir "ffmpeg.exe"

if (-not (Test-Path $ffmpegExe)) {
    Write-Host "  Скачивание портативного FFmpeg..." -ForegroundColor Magenta
    New-Item -ItemType Directory -Path (Join-Path $rootDir "tools\ffmpeg") -Force | Out-Null
    $ffmpegZip = Join-Path $env:TEMP "ffmpeg.zip"
    $ffmpegExtractTemp = Join-Path $env:TEMP "ffmpeg_extract"
    
    # Скачиваем официальную сборку
    Invoke-WebRequest -Uri "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip" -OutFile $ffmpegZip
    Expand-Archive -Path $ffmpegZip -DestinationPath $ffmpegExtractTemp -Force
    
    $extractedBin = Get-ChildItem -Path $ffmpegExtractTemp -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
    if ($extractedBin) {
        $extractedBinDir = $extractedBin.DirectoryName
        Copy-Item -Path "$extractedBinDir\*" -Destination $ffmpegDir -Recurse -Force
    }
    
    Remove-Item $ffmpegZip -Force -ErrorAction SilentlyContinue
    Remove-Item $ffmpegExtractTemp -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "  ✅ FFmpeg успешно скачан и установлен в tools\ffmpeg\bin." -ForegroundColor Green
} else {
    Write-Host "  ✅ FFmpeg уже установлен в tools\ffmpeg\bin." -ForegroundColor Green
}

# ------------------------------------------------------------------------------
# 4. Скачивание и настройка портативного PostgreSQL
# ------------------------------------------------------------------------------
Write-Host "`n[4/5] Настройка портативной базы данных PostgreSQL..." -ForegroundColor Yellow
$pgsqlDir = Join-Path $rootDir "tools\pgsql"
$initdbExe = Join-Path $pgsqlDir "bin\initdb.exe"
$pgctlExe = Join-Path $pgsqlDir "bin\pg_ctl.exe"
$createdbExe = Join-Path $pgsqlDir "bin\createdb.exe"
$psqlExe = Join-Path $pgsqlDir "bin\psql.exe"
$dataDir = Join-Path $rootDir "data"

if (-not (Test-Path $initdbExe)) {
    Write-Host "  Скачивание официальных бинарников PostgreSQL 16..." -ForegroundColor Magenta
    New-Item -ItemType Directory -Path (Join-Path $rootDir "tools") -Force | Out-Null
    $pgZip = Join-Path $env:TEMP "postgresql.zip"
    Invoke-WebRequest -Uri "https://get.enterprisedb.com/postgresql/postgresql-16.3-1-windows-x64-binaries.zip" -OutFile $pgZip
    Expand-Archive -Path $pgZip -DestinationPath (Join-Path $rootDir "tools") -Force
    Remove-Item $pgZip -Force -ErrorAction SilentlyContinue
    Write-Host "  ✅ PostgreSQL распакован в tools\pgsql." -ForegroundColor Green
} else {
    Write-Host "  ✅ Портативный PostgreSQL уже присутствует в tools\pgsql." -ForegroundColor Green
}

if (-not (Test-Path (Join-Path $dataDir "PG_VERSION"))) {
    Write-Host "  Инициализация кластера базы данных в папке data..." -ForegroundColor Magenta
    New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
    & $initdbExe -D $dataDir -U irk_admin -A trust --encoding=UTF8 --locale=C
    Write-Host "  ✅ Кластер базы данных инициализирован." -ForegroundColor Green
} else {
    Write-Host "  ✅ Кластер базы данных уже существует." -ForegroundColor Green
}

# ------------------------------------------------------------------------------
# 5. Запуск PostgreSQL, создание БД, импорт данных и миграции
# ------------------------------------------------------------------------------
Write-Host "`n[5/5] Применение базы данных и миграций..." -ForegroundColor Yellow
$logFile = Join-Path $dataDir "logfile.log"
& $pgctlExe -D $dataDir -o "-p 5432" -l $logFile start
Start-Sleep -Seconds 3

try {
    # Создаем базу данных irk_auto_db если не существует
    & $createdbExe -U irk_admin -p 5432 irk_auto_db 2>$null
    
    # Если есть файл дампа текущей БД — восстанавливаем его
    $dumpFile = Join-Path $rootDir "backup_current.sql"
    if (Test-Path $dumpFile) {
        Write-Host "  Восстановление данных из дампа backup_current.sql..." -ForegroundColor DarkGray
        & $psqlExe -U irk_admin -p 5432 -d irk_auto_db -f $dumpFile 2>$null
    }
    
    # Накатываем последние миграции Alembic
    Write-Host "  Проверка миграций Alembic..." -ForegroundColor DarkGray
    & $venvAlembic upgrade head
    Write-Host "  ✅ База данных готова к работе." -ForegroundColor Green
} finally {
    Write-Host "  Остановка PostgreSQL после установки..." -ForegroundColor DarkGray
    & $pgctlExe -D $dataDir stop 2>$null
}

Write-Host "`n==============================================================" -ForegroundColor Green
Write-Host "   🎉 ВСЁ ГОТОВО! БОТ УСПЕШНО УСТАНОВЛЕН И НАСТРОЕН." -ForegroundColor Green
Write-Host "==============================================================" -ForegroundColor Green
Write-Host "Для запуска бота используйте: START_BOT_NO_DOCKER.bat`n" -ForegroundColor White
