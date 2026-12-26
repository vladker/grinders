# SPEC: жизненный цикл объектов tgkanban

Полная спецификация lifecycle по всем объектам бота. Описание текущего поведения
по `db.py`/`board.py`/`bot.py` + нормативные правила и список того, чего не
хватает для реализации (миграция v5).

## 0. Общие инварианты (для всех объектов)

1. **Точка рождения единственная**: объект создаётся только через команду или
   кнопку (implicit-рождение разрешено там, где оно задокументировано:
   users/area/labels/invite-по-username). Никакого другого пути создания нет.
2. **Состояние — только в БД**, никогда в памяти процесса (`flows`, `asked_at`,
   `status`, `closed_at`, `undone` — всё переживает рестарт).
3. **Каждый переход охраняется permission-проверкой** `require()`; матрица прав
   `PERMISSIONS` — единственный источник истины, роли наследуют права нижних.
4. **Любая деструктивная операция**: snapshot «до» в `undo`, всё внутри `tx()`.
   Либо все записи, либо ничего.
5. **Каскады фиксированы CHECK/REFERENCES и менять их без миграции нельзя**:
   при удалении области/доски/задачи/темы-родителя children гибнут каскадом;
   `tasks.theme_id` — единственный мягкий каскад (SET NULL).
6. **После каждого перехода**: запись в `events` (для задачи) и перерисовка
   presentation-слоя (card/feeds). Event — не undo-механизм, а audit; undo —
   отдельный слой.
7. **Идемпотентность reminder/pipeline**: дубликаты подавляются таблицами
   `reminders` (task, kind) и UNIQUE-ключами.
8. **Потоп** — отдельный lifecycle-переход «всё → ничего», всегда с копией
   перед удалением; users переживают потоп по определению.

## 1. Область (area)

**Рождение**
- Implicit: первый `/start` в чате → area + одноимённая default-доска,
  создатель = `owner`, авто-участник через `autojoin`.
- Explicit: `/area create Имя` (admin+); slug — транслитерация, UNIQUE,
  суффикс `-2` при коллизии.

**Состояния**
```
active ──archive (admin+)──▶ archived ──unarchive (admin+)──▶ active
   │
   └──delete (owner, подтверждение + backup)──▶ удалена (каскад всего)
```
- В архиве: чтение разрешено, mutation (`create_task`, `move_task`, `require`)
  запрещены → новый error-тип `Archived(BoardError)`.
- Удаление: hard, только owner, только после `/backup`; подтверждение по
  аналогии с потопом.

**Инварианты**
- Ровно один `owner`; роль owner не меняется `/role` — только передача
  (`/role transfer owner @bob`, owner-only) с переходом в админ.
- Архивная area не участвует в `list_areas(who)` по умолчанию (флаг `?all`).

**Чего нет сейчас**: unarchive, delete, rename area, передача owner. Дописать
в `cmd_area` три action: `unarchive`, `delete`, `transfer`.

## 2. Команда (team)

**Рождение**
- `/team create имя [все]` (manager+); `[все]` = snapshot состава чата в их
  текущих ролях области (`add_all_members`).
- Team — только grouping людей и подписи в `/people`; задачам не ограничивает.

**Состояния**
```
active ──rename──▶ active (имя меняется, slug нет)
   │
   └──delete (manager+, подтверждение)──▶ удалена
```
- Удаление team: `team_members` каскадно; `invites.team_id` → NULL;
  люди остаются участниками области.
- Выход участника из team (`/team leave`, team-member self или manager+) —
  убирает только строку team_members, роль области не трогает.

**Инварианты**
- Роль в team — подмножество ladder без owner
  (`CHECK IN admin/manager/member/viewer`); правило «не выше себя» действует
  и внутри team.
- Team-роль не может быть выше роли области этого же человека.

**Чего нет сейчас**: rename, delete, leave. В `cmd_team` добавить ветки.

## 3. Доска (board) и привязка чата

**Рождение**
- Implicit: default-доска при создании области.
- Explicit: `/board create Имя` (admin+), UNIQUE в области.

**Состояния**
```
active ──archive (admin+)──▶ archived (только чтение)
   │
   └──delete (admin+, подтверждение + backup)──▶ удалена (каскад columns/tasks/feeds/settings)
```

**Привязка чата (chat_board)**
- Первая работа чата с областью → авто-привязка к default-доске
  (`ensure_board_for_chat`).
- `/board use Имя` — rebind: снимаются feeds этого чата на старой доске,
  физический пин Telegram снимается через `unpinMessage` перед rebind
  (закреплённое сообщение остаётся в чате — это поведение Telegram).
- Ре-привязка — единственный способ сменить доску у чата; unbind без новой
  доски не разрешён (chat всегда ведёт ровно одну доску области).

**Инварианты**
- 1 чат = 1 доска; доска без привязанного чата существует, но пассивна
  (только `/show`, `/pic` через ссылку); удаление последней привязки не
  удаляет доску.

**Чего нет сейчас**: unpinMessage при rebind, archive/delete/rename board,
unbind.

## 4. Колонки

- kind — закрытый enum `backlog/queue/doing/blocked/review/done`; новые kinds
  не вводятся (это часть протокола, а не пользовательских данных).
- Создаются только при рождении доски, позиция фиксирована порядком
  DEFAULT_COLUMNS.
- Изменяемые свойства: `wip_limit` (`/limit`, manager+); rename колонки —
  разрешить (admin+).
- Пустая колонка живёт всегда; «смерть» колонки не существует (иначе ломается
  каскад `tasks.column_id`) — удаление непустых колонок запрещено.

## 5. Задача (task) — центральный lifecycle

**Рождение**
1. `/add` (явный текст или из цитаты) → `queue`;
2. шаблон «по шаблону» (draft — временный, живёт до preview/создания);
3. proposal из чужого сообщения/пересылки: состояние `proposed`
   (в памяти процесса, не БД) → «✅ создать» → task, «✖️ не сейчас» → discarded.
- Парс: @mention → assignee, #tag → label, приоритет, срок.
- `position` REAL в рамках колонки, сортировка по приоритету; при create WIP
  проверяется всегда (сейчас без assignee это пропускается — дыра).

**Состояния**
```
born(queue) ─▶ backlog/queue ─▶ doing ─▶ review ─▶ done(closed_at=now)
                    │              │         │
                    ▼              ▼         ▼
                  blocked ◀────────────────────── (любая колонка + причина)
                    │
                    ▼
              unblock → задача остаётся в blocked до следующего move
              (специфицируем текущее поведение: причина снимается, колонка
              сама по себе не меняется)

closed ──(move из done)──▶ reopened (closed_at=NULL) — легальный переход
open/closed ──delete──▶ deleted (hard)
```

**Переходы и правила**
- `move`: права по assignee (`self`/`free`/`any`); blocked требует причину;
  WIP запрещает вход при limit; переход в `is_done` column ставит `closed_at`;
  выход из done снимает `closed_at`.
- Закрытие задачи: `_release_dependents` — у зависимых без оставшихся открытых
  блокеров снимается блок и они перемещаются в очередь.
- `depend`: добавить проверку цикла (A ждёт B ждёт A запрещена; DFS по links);
  self-зависимость уже запрещена.
- `unlink` — обязателен: удаление связи `/depends 12 -`; если у задачи оставался
  только этот блокер и она в blocked — она остаётся в blocked, но auto-причина
  («ждёт N: …») превращается в пользовательскую и требует редактирования.

**Смерть**
- `delete_task` hard. Snapshot в undo сейчас — только поля задачи; comments,
  checks, links, helpers, labels теряются безвозвратно. Spec v5: snapshot —
  полный JSON задачи с children; restore восстанавливает всё. Soft-delete не
  вводится: полный snapshot покрывает случай без новых состояний.

**Reminders (спутник задачи)**
- `due24` — once per task; `late` — не чаще раза в сутки; только open+due.
- Spec: `due` change/clear удаляет строки reminders для задачи (пересчёт
  цикла); закрытие задачи прекращает напоминания (условие `closed_at IS NULL`).

## 6. Ярлыки (labels)

**Рождение**: implicit — при первом использовании (`#tag`, `/label`),
normalized lower без `#`, UNIQUE в области. Явного create нет.

**Состояния**
```
newborn(первое usage) ─▶ in-use (≥1 task) ─▶ orphan (0 tasks)
orphan ───auto-prune (implicit-ярлыки удаляются, если пуст)──▶ dead
orphan ───explicit-созданные (/label create) не прунятся──▶ остаются как словарь
```
- Spec v5: `labels` — управляемый словарь области:
  `/labels` (список с usage-счётом), `/label rename`, `/label delete`
  (admin+; delete = удаление строк task_labels, задачи остаются).
- Color: поле есть, сейчас не управляется. Spec: `/label color hotfix 🔴` —
  фиксированный enum из 8 emoji.

**Инварианты**: имя нормализовано; `remove_label` должен проверять право
(task.update.*) — сейчас проверки нет.

## 7. Темы (themes)

**Рождение**: `/theme название` (member+ через право `task.create`) или шаг
шаблона.

**Состояния**
```
created ─▶ open ─▶ finished-но-open (все задачи закрыты)
              │            │
              │            ├─ вопрос: закрыть / добавить задачу / «спросить позже»
              │            │   (asked_at + cooldown 7 дней; «добавить задачу» →
              │            │    task с theme_id → снова open)
              │            ▼
              │         closed (close_theme, право wip.set = manager+)
              ▼
            closed ◀──reopen (тот же ранг)──▶ open
```
- Тема без задач не попадает в `themes_finished` — правильно: пустая тема живёт
  молча как словарь и автоматически не удаляется.
- Closed-тема: readonly; задачи из неё можно снять (`theme -`) или
  пере-привязать; closed themes скрыты в `/themes` по умолчанию,
  `/themes all` показывает с 🔒.
- Death: hard-delete разрешён только для темы без задач
  (`/theme delete`, creator или admin+); с задачами — только состояние closed.

**Инварианты**: title UNIQUE в области; цвет для `/pic` детерминирован по id
(не меняется никогда); `asked_at` сбрасывается на close/reopen.

## 8. Участник (users / members)

**Рождение (users)**
- `ensure_user` при любом входящем сообщении (первое = `first_seen`);
- через @username до первого контакта — строка users появляется только после
  первого сообщения; invite хранит `invitee_username` (proxy-рождение).

**Состояния**
```
guest (есть в users, нет в area_members)
  │  autojoin (первое сообщение в чате области) ─▶ member
  │  accept_invite ─▶ member с ролью приглашения
  ▼
member ──set_role──▶ viewer/member/manager/admin (не owner)
   │
   └─leave (self, participant+) или remove (manager+)──▶ guest (area_members удалён)
```
- Spec v5: `/people leave`, `/people remove @bob`, `/people kick`
  (manager+, не ниже себя). Удаление пользователя из `users` не разрешено:
  `users` — неизвлекаемый реестр (внешние ключи везде).
- Username может смениться — invite по username совпадает при следующем
  sight (`_invite_is_for`); если человек уже member — новый invite отклоняется
  (правило UNIQUE area+invitee).

**Инварианты**
- Invite live до ответа; TTL invites нет: pending исполняется при первом
  sight — это принятое поведение.
- После accepted/declined новый invite создаётся как новая строка (сейчас
  `INSERT OR REPLACE` перезаписывает старый answered-invite — fix в v5).

## 9. Роли (roles)

**Ladder**: `viewer → member → manager → admin → owner`; `guest` — не роль,
а отсутствие членства (право только `board.read`).

**Рождение роли**: invite/accept, autojoin (member), `set_role`.
**Смерть роли**: leave/remove или удаление области.

**Правила переходов**
- Роль ≥ своей нельзя (кроме owner): `ROLE_RANK[current] >= ROLE_RANK[mine]`.
- Owner: не назначаем/не снимаем; только transfer (owner-only), уходящий
  становится admin.
- Team-роли: subset ladder без owner; team-роль не может быть выше area-роли.
- Права декларируются только матрицей `PERMISSIONS` (inheritance вверх) — это
  нормативный механизм, per-object прав не существует.

## 10. Команда бота (pipeline обработки)

**Фазы (нормативные, неизменяемые)**
```
incoming (message/command/callback)
  → scope (resolve area/board, autojoin)      # только read + autojoin
  → parse/validate args                        → BadInput
  → permission check                           → Forbidden
  → business check (WIP, blocked-reason...)    → WipLimit/BadMove/NotFound
  → tx(mutation + undo snapshot + event)
  → presentation update (edit card/feeds)      # вне tx, best-effort
  → reply
```
- Ошибки — единственный язык: иерархия `BoardError`; handler обязан ловить и
  превращать в текстовый ответ; presentation-update не может уронить обработку
  (try/except + log).

**Flows (шаг меню)**
- 1 чат = 1 active flow; `flow_set` заменяет предыдущий; ответ → run + clear;
  «отмена» → step-back. Spec v5: TTL flow 30 мин — просроченный flow
  игнорируется и вычищается при следующем sight.

**Proposals**
- Не-БД state: pending proposal на сообщение; «✖️» — discard; лимит 500 в
  памяти процесса; proposals не переживают рестарт — это принято сознательно.

**Undo**
- latest-per-user; kind `create` → delete task; `delete` → restore task;
  move/prio/due/etc — restore fields. Spec v5: restore полный children-снимок
  (см. §5); multi-step undo не вводится — одна операция, одна отмена.

## 11. Presentation-слой: cards и feeds

**Card**
- Рождается при первом показе задачи в чате (create/`/link`/`/share`);
  обновляется при любой mutation; в нескольких чатах — несколько строк cards.
- Смерть: при delete_task строки cards каскадом; физическое сообщение
  специфицируется: перед удалением card редактируется в «🗑 задача удалена» и
  кнопки снимаются (иначе в чате остаётся карточка с битными кнопками).

**Feed (закреплённая лента)**
- Рождение: `/pin`; обновление — при mutation задач целевого источника
  (column / mode mine).
- Смерть: unpin (`/pin off` — v5), rebind чата (§3), удаление доски.
- Invariant: UNIQUE (chat, message) — одна физическая лента.

## 12. Спутники задачи

- **comments**: append-only; delete/edit — v5 (`/note del <id>`, own для
  member+, any для manager+). Иначе lifecycle неполный.
- **attachments**: append-only, file_id живёт только в Telegram; удаление
  строки допустимо — теряется только ссылка.
- **checks**: add/toggle; v5 — `/check del <n>` (task-update права).
- **links**: создание — с проверкой цикла (v5); удаление — `/depends <id> -`.
- **task_labels**: связка живёт, пока живой ярлык; смерть = удаление строки;
  сам label живёт по §6.
- **task_helpers**: add/remove есть; spec фиксирует: helper получает право
  обновлять задачу как assignee-подобный actor (`task.update.self`) — сейчас
  такого нет, helper может только добавлять/снимать себя.

## 13. Checklist для реализации (миграция v5)

По приоритету:

1. **Task**: полный undo-snapshot (children); WIP при create без assignee;
   cycle-guard в `depend`; `/depends -` (unlink); сброс reminders при смене/
   снятии `due`.
2. **Presentation**: unpinMessage при rebind; редактирование card при
   delete_task; `/pin off`.
3. **Themes**: `/themes all` (закрытые с 🔒) и `/theme delete` для пустых.
4. **Labels**: managed dictionary (`/labels`, rename/delete, color enum);
   permission-check в `remove_label`; auto-prune implicit-пустых.
5. **People**: `/people leave|remove|kick`; правила team-ролей.
6. **Areas**: unarchive, delete+confirm, owner-transfer, запрет mutation
   в архиве (error-тип `Archived`).
7. **Teams**: rename/delete/leave.
8. **Boards**: archive/delete+confirm+backup, rename.
9. **Flows**: TTL 30 мин.
10. **Comments/checks**: delete own (member+), any (manager+).

Принятые решения «не трогать» (часть протокола): kinds колонок, отсутствие
multi-step undo, отсутствие TTL у invites, неизвлекаемость `users`, отсутствие
привязки чата без доски, proposals вне БД.

## 14. Продление жизненных циклов (миграции v6–v8)

Что добавилось сверх §§1–13, с сохранением прежних инвариантов:

1. **Повторы (v6)**: `tasks.recurrence` — язык «каждый пн/12.01/месяц».
   Следующий экземпляр рождается при закрытии (`_spawn_recurrence` в
   `move_task`), страховка `recurrence_catchup` в тике догоняет пропущенное.
   Карточка помечается 🔁, снимается `/repeat -`.
2. **Темы**: у темы появился срок `themes.due_at` (`/theme due`), закрытая
   тема по-прежнему 🔒 и не принимает задач.
3. **Приёмка (v7)**: `tasks.accept_by_id` — закрытие done-колонки только
   этим человеком; менеджеры и владелец области обходят gate; правило
   переживает reopen. Снимается `/review 12 -`.
4. **Участник**: `area_members.vacation` (unix-ts до) — личные напоминания,
   уведомления и стендапы копятся в очереди и догоняются после отпуска;
   передача дел `/give` (`transfer_tasks`) трогает только открытые задачи.
5. **Учёт времени**: `planned_min`/`spent_min` на задаче (`/est`, `/spent`);
   оценки не влияют на переходы, только на карточку и `/load`.
6. **Типы и шаблоны (v8)**: `task_types` (справочник области, тип на задаче —
   `tasks.type_id`), `templates` (снимок полей задачи, `/tpl save`/`/tpl`).
   Тип и метка шаблона видны на карточке; шаблоны живут правами борда.
7. **Правила переходов**: `flow_transitions` — если для пары колонок есть
   правила, двигать могут только перечисленные роли задачи (автор /
   исполнитель / помощник / наблюдатель=все); менеджер+ обходит. Проверка
   `_check_flow` стоит до WIP-гейта в `move_task`, то есть и перед reopen.
8. **Гостевая ссылка**: `boards.guest_token`, `/board link` даёт
   `t.me/<bot>?start=g<token>`; вход добавляет в область наблюдателем
   (`viewer`) — права только читать.
9. **Внешний мир**: `webhooks`+`webhook_deliveries` — доменное событие
   (`_event` → `EVENT_HOOK`) ложится в очередь, тик отправляет пачками,
   повторы с растущей паузой, после 5 попыток `dead_letter`; HTTP-API
   (`api.py`, порт `TGKANBAN_API_PORT`) — только чтение борда по Bearer-ключу
   `api_keys` (в БД хэш SHA-256, наружу один раз, отзыв `/apikey del`).
10. **Наблюдаемость**: `/load`, `/focus` (застои и блокировки), `/calendar N`,
    `/pic heat` (heatmap закрытых за 12 недель); стендапы и личные
    уведомления идут через очередь `notifications` (`enqueue`/`pending`/
    `mark_sent`) и не дублируются после отпуска.
