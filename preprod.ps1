# preprod.ps1 — приёмка перед продом на тестовом боте.
# Шаги: ruff + pytest → tgkanban check с тестовым токеном → smoke run --once
# на чистой базе. Токен — в .env.test (источник: заметка Joplin «Grinders test»).
# Боевой токен (.env на MSI) при этом не участвует: один токен = один поллер.
param([string]$EnvFile = ".env.test")
$ErrorActionPreference = "Stop"
if (-not (Test-Path $EnvFile)) {
    Write-Error "нет $EnvFile — возьми тестовый токен из заметки Joplin «Grinders test»"
}
foreach ($line in Get-Content $EnvFile -Encoding UTF8) {
    if ($line -match '^TG_BOT_TOKEN=(.+)$') { $env:TG_BOT_TOKEN = $Matches[1].Trim() }
}
if (-not $env:TG_BOT_TOKEN) { Write-Error "в $EnvFile нет строки TG_BOT_TOKEN=" }

Write-Output "— статика: ruff + pytest"
# cmd /c — чтобы stderr нативных команд не становился NativeCommandError при Stop;
# код возврата всё равно приходит через $LASTEXITCODE
& cmd /c "C:/Python314/python.exe -m ruff check tgkanban tests 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Error "ruff не доволен" }
& cmd /c ".\.venv\Scripts\python.exe -m pytest tests -q -p no:warnings 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Error "pytest упал" }

New-Item -ItemType Directory -Force .tmp | Out-Null
$tmp = ".tmp/preprod.db"

Write-Output "— check: путь до Telegram и живость тестового токена"
Remove-Item $tmp -ErrorAction SilentlyContinue
& cmd /c ".\.venv\Scripts\python.exe -m tgkanban --database $tmp check 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Error "check: тестовый токен/путь до Telegram не прошли" }

Write-Output "— smoke: tgkanban run --once на чистой базе (тестовый бот)"
Remove-Item $tmp -ErrorAction SilentlyContinue
& cmd /c ".\.venv\Scripts\python.exe -m tgkanban --database $tmp run --once 2>&1"
if ($LASTEXITCODE -ne 0) { Write-Error "smoke run --once завершился с кодом $LASTEXITCODE" }
Remove-Item $tmp -ErrorAction SilentlyContinue

Write-Output "готово: тестовый бот принят — можно пушить и катить на прод"
