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

`.env` (токен бота), `data/` (SQLite + бэкапы + картинки), `.tmp/`, `*.db` —
это игнорирует корневой `.gitignore` vibelab; в GitHub-репозитории свои
`.gitignore`/`.dockerignore` правила те же.

## Прочее

- Инструкция по переносу на другой ПК и запуску через Docker — `DEPLOY.md`.
- Установка/команды/устройство бота — `tgkanban/README.md`.
- Бот: `@kanban_grinders_bot`. Один токен = один поллер (иначе `409 Conflict`).