# AGENTS.md — grinders

Проект `tgkanban` (бот «Перемалыватель Задач»). Локально — поддиректория
`grinders/` в репозитории vibelab; на GitHub — корень отдельного репозитория.

## Репозитории и пуш

- Локально: `grinders/` в vibelab (ветка `master`, remote нет). Коммиты по
  соглашению vibelab: префикс-тип на английском + описание по-русски
  (`docs: …`, `feat: …`). Виблейб-репозиторий часто грязный — `git add` только
  конкретные файлы, не `-A`.
- GitHub: `vladker/grinders`, ветка `main`, **grinders лежит в корне репозитория**
  (не в поддиректории `grinders/`), плюс там есть `LICENSE`, которого нет локально.
- Пуш: клонируй GitHub-репозиторий во временную папку, скопируй изменённые файлы
  в его корень (срезав префикс `grinders/`), закоммить как
  `vldkr <vldkr@localhost>` и запушь по **SSH**:
  `git@github.com:vladker/grinders.git` — ключ `~/.ssh/id_ed25519` работает.
- PAT из `vibelab/config.yaml` (`github: token`) — **только чтение**: API GET
  проходит, а push и Contents API отдают 403. Для записи — только SSH.

## Не коммитить

`.env` и `.env.test` (токены ботов), `data/` (SQLite + бэкапы + картинки),
`.tmp/`, `*.db`, `preview_links.txt` (подписанные ссылки — временный ключ
доступа). Игнорирует `grinders/.gitignore`; в GitHub-репозитории правила те же
плюс `.dockerignore`.

## Рабочий цикл: ZenBook → GitHub → MSI

- Разработка ведётся на ZenBook (`DESKTOP-68M7BSJ`, tailnet `zen`, `100.76.145.114`).
- Перед коммитом — приёмка на **тестовом боте**: `.\preprod.ps1` (ruff+pytest,
  `tgkanban check` и smoke `run --once` на чистой БД с тестовым токеном).
  Токен — в `grinders/.env.test` (в git не класть!), источник — заметка Joplin
  «Grinders test». Тестовый токен ≠ боевой, поэтому smoke безопасен, пока
  боевой бот поллит на MSI. Если путь до Telegram с ZenBook лежит — gate
  краснеет, это ок: пуш возможен, но смоук докатить, когда сеть вернётся.
- После коммита — пуш в GitHub (см. «Репозитории и пуш» выше), затем на MSI
  (`DESKTOP-BBKSO9S`, tailnet `100.106.109.120`, репозиторий
  `C:\Users\vldkr\Documents\vibelab\grinders`, ветка `main`):
  `git pull --ff-only` + `.\deploy.ps1` (сначала `-DryRun` для проверки плана).
  По SSH: `ssh vldkr@100.106.109.120`. Команды — в `DEPLOY.md`, раздел
  «Обновление уже развёрнутого ПК (нативный uv)».
- `deploy.ps1` сам делает `uv sync`, `tgkanban check`, остановку старой цепочки
  и перезапуск через `data\start-hidden.vbs`. Автозапуск на MSI — задачи
  планировщика под SYSTEM: `tgkanban-autostart` (boot + watchdog раз в 5 мин,
  `data\autostart-guard.ps1`) и `incy-gui` (INCY GUI при загрузке; профиль
  INCY скопирован в systemprofile — на MSI никто не входит в систему,
  автологин MS-учётки с PIN не работает).
- На MSI `uv` не в PATH по SSH — `deploy.ps1` сам ищет
  `%USERPROFILE%\.local\bin\uv.exe` (и `.cargo\bin`, WinGet Links). По SSH
  `deploy.ps1` запускать только после `-DryRun`.

## Команды (проверено)

- Линт: `C:/Python314/python.exe -m ruff check tgkanban tests`
  (line-length 110, target py312; кириллица в комментариях/докстрингах намеренная).
- Тесты **только** через `.venv` — системный `C:/Python314/python.exe` без
  `aiohttp`: `.\.venv\Scripts\python.exe -m pytest tests -q -p no:warnings`.
  Выход читать по `$LASTEXITCODE` и из файла, кириллица в stdout — mojibake.
- `.\preprod.ps1` — приёмка перед пушем: ruff + pytest → `tgkanban check` →
  smoke `run --once` на чистой `.tmp/preprod.db` с тестовым токеном из
  `.env.test`. `check` не поллит; smoke — только `run --once` (один цикл).
- Telegram с MSI — только через Incy SOCKS `socks5://127.0.0.1:10808`
  (`TGKANBAN_PROXY` в `.env`). Публичный борд
  `https://tgkanban-board.tgkanban.workers.dev` → Tailscale Funnel MSI →
  `localhost:8787`; Cloudflare отдаёт `1010` без браузерного UA — проверять
  через `curl.exe` на MSI или `agent-browser`, не Python-запросом.
  `preview_link.py` пишет подписанные ссылки в `preview_links.txt`.

Ограничения:

- Один токен = один поллер: пока бот работает на MSI, не запускать
  `python -m tgkanban run` на ZenBook с тем же токеном (409 Conflict).
  `tgkanban check` безопасен (не поллит).
- Токен бота лежит только в `.env` на каждой машине; в git и в Joplin по
  умолчанию не класть.

## Joplin — хранение информации и ключей

- Заметка «tgkanban — перенос на MSI (отчёт, 21.12.2026)»,
  id `01ffc47a3f2e430092c4a0c1370d73d2` — хранилище общей информации и ключей
  проекта (SSH-ключи, хосты/tailnet, хеши коммитов, факты переноса, команды).
- Безопасность: Joplin синхронизируется с **Dropbox** (каждые ~5 минут),
  **E2EE выключен** → тела заметок лежат на серверах Dropbox в открытом виде;
  локальная БД `~/.config/joplin-desktop/database.sqlite` — открытый SQLite.
  Это приемлемо, пока доступ только у владельца; для zero-knowledge включить E2EE.
- Правки заметки — напрямую в SQLite (Data API выключен) + строка в
  `item_changes` (`item_type=1, type=2, source=1`, `before_change_item` =
  полный JSON строки notes до правки, с ключом `"type_":1`). Кириллица —
  через UTF-8 файл, не here-string. В UI заметку закрыть/открыть, чтобы
  отобразилась новая версия.

## Прочее

- Инструкция по переносу: `DEPLOY.md` — native-uv вариант (актуальный для MSI)
  и вариант через Docker; раздел «Обновление уже развёрнутого ПК» — для
  последующих деплоев.
- Установка/команды/устройство бота — `tgkanban/README.md`.
- Бот: `@kanban_grinders_bot`. Один токен = один поллер (иначе `409 Conflict`).
- UI-работы над веб-бордом (`tgkanban/web/`): консультироваться с библиотекой
  референсов `Documents/vibelab/open-ui` — рабочий цикл в её `AI.md`, поиск по
  `browse/tag-*.md` (например `drag`, `bottom-sheet`, `card`, `modal`) и
  `guides/index.json`; в отчёте о коммите указывать использованные section IDs.