$ErrorActionPreference = "Stop"

$botDir = (Get-Item (Split-Path -Parent $PSScriptRoot)).FullName
$parentDir = Split-Path -Parent $botDir
$zipPath = Join-Path $parentDir "irk_auto_bot_READY_FOR_TRANSFER.zip"

Write-Host "Создание архива для переноса бота..." -ForegroundColor Cyan
Write-Host "Исходная папка: $botDir"
Write-Host "Файл назначения: $zipPath"

if (Test-Path $zipPath) {
    Remove-Item $zipPath -Force
}

$tempDir = Join-Path $env:TEMP ("irk_pack_" + (Get-Random))
New-Item -ItemType Directory -Path $tempDir -Force | Out-Null

$exclude = @('.venv', '.git', '__pycache__')
Get-ChildItem -Path $botDir -Force | Where-Object { $_.Name -notin $exclude } | ForEach-Object {
    Copy-Item -Path $_.FullName -Destination $tempDir -Recurse -Force
}

Compress-Archive -Path "$tempDir\*" -DestinationPath $zipPath -Force
Remove-Item -Path $tempDir -Recurse -Force

$zipSizeMb = [math]::Round((Get-Item $zipPath).Length / 1MB, 2)
Write-Host "`nУспешно! Архив создан: $zipPath (Размер: $zipSizeMb MB)" -ForegroundColor Green
