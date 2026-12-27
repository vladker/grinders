# Перенос на другой компьютер и запуск через Docker

Инструкция для человека или агента (OpenCode и другие): как собрать и запустить
бота на второй машине. Быстрый вариант без Docker и для Linux — в
[tgkanban/README.md](tgkanban/README.md), разделы «Перенос на другой компьютер»
и «Docker, если так удобнее».

## Что нужно знать

- Боту нужны только Docker и один файл `.env` с токеном. Код — из этого репозитория.
- Хранение и копии живут в томе `./data` (внутри контейнера `/data`):
  `tgkanban.db`, `backups/`, `pic/`. Входящих портов нет — бот только выходит
  к `api.telegram.org`.
- **Один токен — один поллер.** Прежде чем запускать бота на второй машине,
  сними его с первой, иначе оба начнут спорить за long-polling (`409 Conflict`).
- Данные сами не переезжают. Для чистого старта ничего не переносим: первая
  команда `/start` в Telegram создаст новую область и доску. Для переноса —
  скопируй `data/tgkanban.db` (или на старом ПК `/backup`, перенеси копию и
  `restore`, см. tgkanban/README.md).

## Запуск через Docker (Windows / Linux / macOS)

1. Проверь окружение:

   ```bash
   docker info        # движок должен работать; на Windows — Docker Desktop запущен
   git --version      # если нет git — скачай ZIP с главной страницы репозитория
   ```

2. Получи код и создай `.env` с токеном от @BotFather:

   ```bash
   git clone https://github.com/vladker/grinders && cd grinders
   # Windows PowerShell: Copy-Item .env.example .env
   cp .env.example .env
   ```

   В `.env` достаточно двух строк:

   ```
   TG_BOT_TOKEN=<токен>
   TGKANBAN_TZ=Europe/Moscow
   ```

   Пути до базы, копий и картинок `compose.yaml` задаёт сам (`/data/...`).
   `.env` и `data/` в `.gitignore` — не коммитить.

3. Собери и запусти:

   ```bash
   docker compose up -d --build
   docker compose ps                 # tgkanban: Up / healthy
   ```

4. Проверь:

   ```bash
   docker compose exec tgkanban python -m tgkanban check
   ```

   Ожидаемо: версия схемы, счётчики базы, найденный шрифт (DejaVu уже в образе —
   кириллица для `/pic` работает из коробки) и `путь до telegram: есть - @<имя>`.

5. Автозапуск: в `compose.yaml` стоит `restart: unless-stopped` — контейнер
   вернётся после перезапуска Docker. На Windows дополнительно включи в Docker
   Desktop: Settings → General → *Start Docker Desktop when you sign in*, иначе
   после перезагрузки ноутбука бот не поднимется. На Linux демон Docker сам
   стартует при загрузке системы.

## Если Telegram не отвечает

`check` покажет проблему. Варианты (подробнее — tgkanban/README.md, раздел
«Если до Telegram идёт через VPN»):

| случай | что делать |
|---|---|
| на машине есть локальный прокси | в `.env`: `TGKANBAN_PROXY=http://127.0.0.1:<порт>`, затем `docker compose up -d` |
| крутится VPN-контейнер | посади `tgkanban` в его сетевое пространство (пример в README) и поставь `TGKANBAN_NO_PIN=1` |
| провайдер травит ДНС | ничего не ставь: бот сам перебирает закреплённые IP (`tgkanban/tgnet.py`) |

## Обслуживание

```bash
docker compose logs -f tgkanban     # логи
docker compose down                 # остановить
docker compose up -d                # запустить
docker compose exec tgkanban python -m tgkanban check
docker compose exec tgkanban python -m tgkanban backup
```

## Без Docker (запасной вариант)

Нужны Python 3.12+ и `uv`:

```bash
uv sync
uv run python -m tgkanban check
uv run python -m tgkanban run
```

Автозапуск на Windows — Планировщик заданий (триггер «при входе в систему»,
скрытое окно с перенаправлением логов в файл); на Linux — systemd, пример в
tgkanban/README.md.

## Приёмка перед продом (тестовый бот)

Перед пушем и деплоем на dev-машине (ZenBook) прогоняется `preprod.ps1`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File preprod.ps1
```

Она делает: `ruff` + `pytest` → `tgkanban check` (проверка пути до Telegram
живым токеном) → smoke `tgkanban run --once` на чистой базе `.tmp/preprod.db`.
Токен берётся из `grinders/.env.test` (в git не лежит); это **тестовый** бот
(заметка Joplin «Grinders test»), поэтому smoke безопасен, даже пока боевой
бот поллит на MSI. Gate красный = в прод не катим; единственное оправдание
пуша при красном gate — лежит сеть до Telegram с dev-машины (смоук докатить
позже).

## Обновление уже развёрнутого ПК (нативный uv)

Если бот уже установлен нативно — Python 3.12+ и `uv`, без Docker (так стоит,
например, на втором ноутбуке) — обновление это `git pull` плюс перезапуск
бота. Для этого в корне репозитория лежит `deploy.ps1` (Windows PowerShell
5.1+, запускать из корня репозитория):

```powershell
# посмотреть план, ничего не меняя:
powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1 -DryRun

# применить (pull → uv sync → check → перезапуск бота):
powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1
```

Что делает скрипт по шагам:

1. проверяет корень репозитория и наличие `.env`;
2. обновляет PATH из реестра и ищет `uv` — ssh-сессии часто наследуют старый
   PATH, без этого шага `uv` может «не находиться»;
3. `git pull --ff-only` — падает, если рабочее дерево грязное (сначала
   закоммить или откатить правки);
4. `uv sync` — зависимости по `uv.lock`;
5. `uv run python -m tgkanban check` — не прошёл → скрипт прерывается,
   старая версия бота не тронута и продолжает работать;
6. останавливает процессы бота (cmd/python со строками `tgkanban` или
   `start-hidden` в командной строке) и запускает через
   `data\start-hidden.vbs` — если его нет, создаёт (тот же скрытый запуск
   с логом в `data\run.log`);
7. проверяет, что процесс бота появился, и печатает хвост `data\run.log`.

Обновление по SSH (с другой машины, где уже настроен ключ):

```bash
ssh vldkr@<tailnet-IP> "cd <путь до grinders>; git pull --ff-only; powershell -NoProfile -ExecutionPolicy Bypass -File deploy.ps1"
```

Автозапуск после перезагрузки — планировщик задач: задача `tgkanban-autostart`
(SYSTEM, старт при загрузке + watchdog раз в 5 минут, скрипт
`data\autostart-guard.ps1`) — работает, даже если на ПК никто не входит в
систему; прежний ярлык `Startup\tgkanban.lnk` удалён. Для INCY на MSI есть
задача `incy-gui` (SYSTEM): GUI поднимается при загрузке и раз в 5 минут,
подписка скопирована в профиль SYSTEM
(`C:\Windows\System32\config\systemprofile\AppData\{Roaming,Local}\incy`).
`deploy.ps1` эти задачи не трогает, он только перезапускает процесс бота.

## Веб-борд (Telegram Mini App)

Бот поднимает HTTP-сервер в своём процессе, если в `.env` задан
`TGKANBAN_API_PORT` (на MSI — 8787, слушает `127.0.0.1`). Там же:

- `/` — веб-борд (тёмная доска, карточки, bottom-sheet деталей);
- `/api/web/data`, `/api/web/task` — данные борда для Mini App, доступ по
  подписи `initData` (проверяется токеном бота, пустой `tma` → 401);
- `/api/areas`, `/api/board` — read-only JSON для внешних систем по
  Bearer-ключу (`/apikey`).

По умолчанию сервер слушает только `127.0.0.1`. Чтобы борд был виден по
tailnet/LAN (телефон с Tailscale), задай в `.env` `TGKANBAN_API_HOST=0.0.0.0`
и открой порт в брандмауэре; данные при этом всё равно за подписью `initData`
или Bearer-ключом — наружу торчит только пустой HTML.

Telegram открывает Mini App только по **публичному HTTPS**, поэтому нужен
туннель до этого же порта. Бот сам находит адрес туннеля (смотрит
`http://127.0.0.1:20241…20245/quick-tunnel` — их отдаёт cloudflared) и вешает
кнопку «🖥 борд» в меню бота; `/web` даёт ту же ссылку кнопкой. Постоянный
адрес можно зафиксировать в `.env` переменной `TGKANBAN_WEB_URL` — тогда бот
не ходит в туннель. BotFather не нужен.

### Вариант 1 — Tailscale Funnel (свой адрес без домена)

```powershell
# один раз в аккаунте Tailscale включить Funnel для узла:
# https://login.tailscale.com/f/funnel?node=<id узла> (ссылку печатает tailscale funnel)
tailscale funnel --bg 8787
tailscale funnel status
```

Плюс: адрес постоянный (`https://<узел>.<tailnet>.ts.net`), шифрование и
сертификат — на Tailscale, доп. софт не нужен. Минус: Funnel надо включить в
настройках tailnet (одна кнопка в браузере).

Рабочий вариант на MSI с 27.12.2026: Funnel включён для узла `msi`
(`tailscale status --json` → capabilities содержат `funnel`),
`tailscale funnel --bg 8787` поднят, конфиг serve переживает перезагрузку;
в `.env` стоит `TGKANBAN_WEB_URL=https://tgkanban-board.tgkanban.workers.dev`
(публичный вход через Worker, см. вариант 3; сам Funnel — его origin). Наружу
торчит только пустой HTML — данные за подписью initData. Если борд решат
сканировать (в логе уже видны leakix/ClaudeBot), это безопасно: `/api/web/data`
без подписи отдаёт 401.

### Вариант 2 — Cloudflare Tunnel (cloudflared)

```powershell
# скачанный бинарник лежит в data\cloudflared.exe
data\cloudflared.exe tunnel run --url http://localhost:8787   # быстрый туннель: случайный адрес *.trycloudflare.com
data\cloudflared.exe service install <TOKEN>                  # как сервис Windows (именованный туннель)
```

Что проверено на живом месте (27.12.2026, MSI):

- cloudflared 2026.12 сильно переписан: `tunnel <флаги> run <id>` — глобальные
  флаги (`--config`, `--no-prechecks`) должны стоять **до** `run`, иначе CLI
  печатает help; `service install` без токена ставит «agent service», который
  туннель из `config.yml` не поднимает. Рабочая команда коннектора:
  `cloudflared.exe tunnel --config C:\ProgramData\cloudflared\config.yml --no-prechecks run <tunnel-uuid>`
  (в задаче планировщика `tgkanban-cf-tunnel`). Под SYSTEM precheck падает, а с
  `--no-prechecks` коннектор поднимается (QUIC или HTTP/2 — на практике
  зарегистрировались 4 соединения, `proxy-url: socks5://127.0.0.1:10808` в
  `config.yml`).
- Удалённый ingress туннеля (без него Worker не может ходить в
  `<uuid>.<acct>.cfargotunnel.com` — DNS-ошибка 530) API-токеном **не
  настраивается**: `PUT /tunnels/<id>/configuration` → 10405 «Method not allowed
  for this authentication scheme»; в cloudflared 2026.12 команды
  `update configuration` больше нет. В дашборде ingress живёт в Zero Trust
  (`one.dash…/networks/tunnels`), а активация Zero Trust Free требует карту в
  аккаунте. Credentials-файл для локального режима восстанавливается из токена
  коннектора (base64 JSON полей a/t/s → `grinders.json` без BOM).
- Именованный туннель `grinders` (`891905ab-381e-423d-8a78-4fcb933ed9e6`) и
  задача `tgkanban-cf-tunnel` оставлены как заготовка: если в аккаунт добавят
  карту и настройат ingress, борд можно перевести на него.

### Вариант 3 — Cloudflare Worker + Funnel (боевой с 27.12.2026)

Публичный вход: `https://tgkanban-board.tgkanban.workers.dev` — Cloudflare
Worker (бесплатный лимит 100k запросов/день) проксирует всё в Funnel
`https://msi.tail8f857b.ts.net`. Смысл: у пользователей бота нет Tailscale, а
edge Cloudflare проходима из мобильных сетей лучше, чем ts.net. Скрипт —
`tgkanban/web/cf_worker.js`; путь проверен снаружи: `/` → 200 HTML,
`/api/web/data` → 401, `/__health` → ok.

Управление (нужен API-токен с Account/Workers Scripts/Edit, ключ в заметке
Joplin «tgkanban — перенос на MSI»):

```powershell
# redeploy Worker — multipart PUT (см. шапку cf_worker.js);
# ВАЖНО: маршрут workers.dev для скрипта включается ТОЛЬКО в дашборде
# (Workers & Pages → tgkanban-board → Domains → «Production Worker URL»),
# API-токен его не включает (10405).
```

Если Worker или его маршрут отвалятся, быстрый фолбэк — вернуть в `.env`
`TGKANBAN_WEB_URL=https://msi.tail8f857b.ts.net` (борд работает напрямую от
Funnel, но доступность из мобильных сетей хуже).

## Заметка для агента (OpenCode)

Если бот на этом ПК уже развёрнут нативно (`uv`, без Docker) — вместо
Docker-шагов используй `deploy.ps1` и раздел «Обновление уже развёрнутого
ПК»: он проверяет окружение, подтягивает код и перезапускает бота.

Если ты агент: выполни раздел «Запуск через Docker» по порядку; после каждого
шага проверяй результат по критериям из шагов 3–4 и отчитывайся пользователю.
При отказе иди в раздел «Если Telegram не отвечает» или в ветки ниже — не
изобретай обходные пути без спроса.

- `409 Conflict` в логах → бот уже запущен на другой машине: попроси
  пользователя остановить её, затем `docker compose restart tgkanban`.
- сборка падает → `docker compose build --no-cache`; при повторе — покажи
  пользователю текст ошибки.
- любая другая неудача → приложи `docker compose logs --tail 50 tgkanban`.
- в отчёт включи: вывод `check`, статус контейнера и напоминание — написать
  боту `/start` в Telegram (создастся новая доска), участников звать
  `/invite @username участник`.