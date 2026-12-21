#Requires -Version 5.1
<#
.SYNOPSIS
    Обновление уже развёрнутого ПК с ботом tgkanban (нативный uv, без Docker).

.DESCRIPTION
    Шаги:
      1. проверка корня репозитория (pyproject.toml и tgkanban/) и .env;
      2. обновление PATH из реестра и поиск uv (ssh-сессии часто наследуют
         старый PATH, поэтому одного Get-Command недостаточно);
      3. git pull --ff-only (если рабочее дерево грязное — выход с ошибкой);
      4. uv sync (зависимости по uv.lock);
      5. uv run python -m tgkanban check (не прошёл — выход: старая версия
         бота не тронута и продолжает работать);
      6. остановка процессов бота (cmd/python со строкой "tgkanban" или
         "start-hidden" в командной строке) и запуск через
         data\start-hidden.vbs (создаст его, если файла нет); запуск через
         WMI — процесс переживает разрыв SSH-сессии;
      7. проверка, что процесс бота появился, и хвост data\run.log.

    Ключ -DryRun: шаги 1-2 и осмотр (git status, fetch, список процессов)
    выполняются по-настоящему, шаги 3-7 только печатаются.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1 -DryRun

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1
#>
[CmdletBinding()]
param(
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch { }

$repo = $PSScriptRoot
if (-not $repo) { $repo = (Get-Location).Path }
$dataDir = Join-Path $repo "data"
$vbs = Join-Path $dataDir "start-hidden.vbs"
$runLog = Join-Path $dataDir "run.log"

$tag = if ($DryRun) { "DRY-RUN" } else { "ВЫПОЛНЕНИЕ" }
Write-Host "=== tgkanban deploy.ps1 [$tag] ==="
Write-Host "репозиторий: $repo"

function Fail([string]$message) {
    Write-Host "ОШИБКА: $message"
    exit 1
}

# Шаг 1. Корень репозитория
if (-not (Test-Path (Join-Path $repo "pyproject.toml")) -or
    -not (Test-Path (Join-Path $repo "tgkanban"))) {
    Fail "в $repo нет pyproject.toml или tgkanban/ — это не корень grinders"
}
if (-not (Test-Path (Join-Path $repo ".env"))) {
    Write-Host "предупреждение: нет .env — без TG_BOT_TOKEN команда check не пройдёт"
}
Set-Location $repo

# Шаг 2. PATH из реестра и поиск uv
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
            [Environment]::GetEnvironmentVariable("Path", "User")
$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    foreach ($cand in @(
        (Join-Path $env:USERPROFILE ".local\bin\uv.exe"),
        (Join-Path $env:USERPROFILE ".cargo\bin\uv.exe"),
        (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links\uv.exe")
    )) {
        if (Test-Path $cand) { $uv = $cand; break }
    }
}
if (-not $uv) { Fail "uv не найден (ни в PATH, ни в типовых местах) — установи: winget install astral-sh.uv" }
Write-Host "шаг 2: uv найден: $uv"

# Шаг 3. git pull --ff-only
$branch = git rev-parse --abbrev-ref HEAD
$dirty = git status --porcelain
if ($dirty) {
    Fail "рабочее дерево грязное — закоммить или откати правки и повтори:`n$dirty"
}
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
git fetch origin 2>$null
$ErrorActionPreference = $prevEap
$behind = git rev-list --count "HEAD..origin/$branch"
if (-not $behind) { $behind = "0" }
Write-Host "шаг 3: ветка $branch, позади origin/$branch на $behind комм."
if ($DryRun) {
    Write-Host "  [dry-run] git pull --ff-only"
} elseif ($behind -ne "0") {
    git pull --ff-only
    if ($LASTEXITCODE -ne 0) { Fail "git pull --ff-only вернул $LASTEXITCODE" }
} else {
    Write-Host "  уже актуально, pull не нужен"
}

# Шаг 4. uv sync
Write-Host "шаг 4: uv sync"
if (-not $DryRun) {
    & $uv sync
    if ($LASTEXITCODE -ne 0) { Fail "uv sync вернул $LASTEXITCODE" }
}

# Шаг 5. проверка бота
Write-Host "шаг 5: uv run python -m tgkanban check"
if (-not $DryRun) {
    & $uv run python -m tgkanban check
    if ($LASTEXITCODE -ne 0) {
        Fail "check не прошёл (код $LASTEXITCODE) — бот не перезапущен, старая версия работает дальше"
    }
}

# Шаг 6. остановка бота
$procs = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "tgkanban|start-hidden" })
if ($procs.Count -gt 0) {
    $ids = ($procs | ForEach-Object { "$($_.ProcessId) [$($_.Name)]" }) -join ", "
    Write-Host "шаг 6: остановлю процессы бота: $ids"
    if (-not $DryRun) {
        $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        $deadline = (Get-Date).AddSeconds(10)
        while ((Get-Date) -lt $deadline) {
            $left = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "tgkanban|start-hidden" })
            if ($left.Count -eq 0) { break }
            Start-Sleep -Milliseconds 500
        }
        $left = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "tgkanban|start-hidden" })
        if ($left.Count -gt 0) {
            Write-Host "  предупреждение: не все процессы остановились: $(($left | ForEach-Object { $_.ProcessId }) -join ', ')"
        }
    }
} else {
    Write-Host "шаг 6: процессов бота нет"
}

# Шаг 7. запуск через start-hidden.vbs
if (-not (Test-Path $vbs)) {
    Write-Host "шаг 7: создам $vbs"
    if (-not $DryRun) {
        if (-not (Test-Path $dataDir)) { New-Item -ItemType Directory -Path $dataDir | Out-Null }
        $py = Join-Path $repo ".venv\Scripts\python.exe"
        $vbsContent = @"
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "$repo"
sh.Run "cmd /c """"$py"" -m tgkanban run >> ""$runLog"" 2>&1""", 0, False
"@
        Set-Content -Path $vbs -Value $vbsContent
    }
} else {
    Write-Host "шаг 7: использую существующий $vbs"
}
Write-Host "  запущу: wscript.exe `"$vbs`" (скрытое окно, лог в $runLog)"
if (-not $DryRun) {
    # запуск через WMI, а не Start-Process: процесс станет дочерним службы WMI,
    # а не SSH-сессии, и переживёт разрыв соединения (OpenSSH убивает всё
    # дерево процессов сессии при отключении)
    $null = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = "wscript.exe `"$vbs`""
        CurrentDirectory = $repo
    }
    Start-Sleep -Seconds 3
    $new = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "tgkanban" })
    if ($new.Count -eq 0) { Fail "после запуска процесс бота не появился — смотри $runLog" }
    Write-Host ("  бот перезапущен, PID: " + (($new | ForEach-Object { $_.ProcessId }) -join ", "))
    if (Test-Path $runLog) {
        Write-Host "  хвост ${runLog} :"
        Get-Content $runLog -Tail 3 -Encoding UTF8
    }
}

Write-Host "=== готово [$tag] ==="
