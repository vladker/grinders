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

## Заметка для агента (OpenCode)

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