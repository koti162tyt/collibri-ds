# collibri-ds — Discord-транспорт для Collibri

Модуль-транспорт: держит одного Discord-бота, пересылает события в шину и
выполняет действия Discord по запросам соседних модулей. Логики моста,
привязок и кармы здесь нет.

Устроен по скелету `example-module`: `bot.py` — точка входа (сигналы, коды
выхода, `--once`), `worker.py` — клиент discord.py и операции, `web.py` —
HTTP-API. Курсор событий шины хранится в `data/state.json` и переживает
перезапуск.

## Файлы

| Файл | Что внутри |
|---|---|
| `worker.py` | DiscordTransport: события, отправка, справочник, команды, интеракции |
| `web.py` | HTTP-API на `PANEL_MODULE_PORT` |
| `components.py` | сборка View / LayoutView (Components V2) / Modal / embed / файлов из JSON |
| `commands.py` | сборка и синхронизация слэш-команд из JSON-описаний |
| `interactions.py` | хранилище интеракций (TTL в памяти) и ответы на них |
| `normalize.py` | преобразование объектов discord.py в JSON для шины |
| `transport_client.py` | клиент для соседних модулей |

## События → шина (`discord.update`)

| `kind` | Когда |
|---|---|
| `message` | новое сообщение |
| `message_edit` | правка сообщения |
| `message_delete` | удаление сообщения |
| `member_join` | вход участника на сервер |
| `member_update` | изменение ролей/ника участника |
| `voice_state_update` | вход/выход/перемещение по голосовым каналам |
| `guild_channel_create` | создан канал |
| `guild_channel_update` | изменён канал |
| `guild_channel_delete` | удалён канал |
| `reaction_add`, `reaction_remove` | реакция на сообщение |

Поля общие: `kind`, `guild_id`, `channel`, `message_id`, `author`, `content`,
`attachments`, `embeds`, `reference`, `mentions`. Для участника — `roles`
(список ID), `display_name`, `avatar_url`; для войса — `channel_id`,
`before`/`after`.

## Интеракции

Транспорт регистрирует слэш-команды, присланные соседним модулем, и
синхронизирует их с Discord. Сами команды не исполняет: приход интеракции
публикует событие `discord.interaction`. Модуль отвечает HTTP-методом.

### Событие `discord.interaction`

```json
{
  "kind": "interaction",
  "id": 12345,
  "type": "slash",
  "guild_id": 1,
  "channel_id": 2,
  "message_id": null,
  "user": {"id": 3, "name": "u", "display_name": "U", "roles": [10],
           "permissions": 8, "administrator": true},
  "locale": "ru",
  "command_name": "cmd",
  "options": [],
  "option_values": {},
  "subcommand": null,
  "data": {"name": "cmd", "custom_id": null, "component_type": null, "values": null, "options": []}
}
```

`type`:

- `slash` — слэш-команда (`command_name`, `options`, `option_values`, `subcommand`);
- `button` — нажатие кнопки (`custom_id`, `message_id`);
- `select` — выбор в селекте (`custom_id`, `values`, `component_kind`);
- `modal_submit` — отправка модалки (`fields`, `values`, `modal`);
- `autocomplete` — автозаполнение (`focused`, `options`).

Модалки и автозаполнение дублируются в топики `discord.modal_submit` и
`discord.autocomplete` — для удобства подписки.

### Ответы на интеракцию

```http
POST /interaction/<id>/respond          {"content": "...", "ephemeral": true}
POST /interaction/<id>/defer            {"ephemeral": false, "thinking": true}
POST /interaction/<id>/edit-response    {"content": "..."}
POST /interaction/<id>/followup         {"content": "..."}
POST /interaction/<id>/edit-original    {"content": "..."}
POST /interaction/<id>/delete-original
POST /interaction/<id>/modal            {"modal": {"title": "...", "components": [...]}}
POST /interaction/<id>/autocomplete     {"choices": [{"name": "...", "value": "..."}]}
GET  /interaction/<id>/original
```

Объект интеракции хранится в памяти до 15 минут (TTL); перезапуск
транспорта открытые интеракции теряет.

### Компоненты (JSON)

В `respond`, `followup`, `edit-*`, `/send`, `/send_webhook`, `/edit` можно
передавать `components`, `embeds`, `files`. Компоненты собираются в
`discord.ui`:

```json
[
  {"type": "button", "style": "success", "label": "Да", "custom_id": "yes"},
  {"type": "select", "custom_id": "pick", "options": [{"label": "A", "value": "a"}]},
  {"type": "container", "components": [
    {"type": "text_display", "content": "Текст"},
    {"type": "action_row", "components": [
      {"type": "button", "label": "Кнопка", "custom_id": "b"}
    ]}
  ]}
]
```

Поддерживаются: `button`, `select`, `channel_select`, `role_select`,
`user_select`, `mentionable_select`, `text_display`, `action_row`, `section`,
`separator`, `thumbnail`, `media_gallery`, `container` (V2-раскладка).
Файлы: локальный путь, `{"path": "..."}`, `{"url": "..."}` или
`{"content_base64": "...", "filename": "..."}`.

### Регистрация команд

HTTP:

```http
POST   /commands         {"commands": [...], "guild_id": 123, "replace": true, "sync": true}
POST   /commands/sync    {"guild_id": 123}
GET    /commands?guild_id=123
DELETE /commands/<name>?guild_id=123
DELETE /commands?guild_id=123
```

Через шину: события `discord.command.register`, `discord.command.remove`,
`discord.command.sync`.

Описание команды:

```json
{
  "name": "cmd",
  "description": "Что делает",
  "guild_only": true,
  "default_permissions": ["manage_channels"],
  "options": [
    {"name": "word", "description": "Слово", "type": "string", "required": true},
    {"name": "num", "description": "Число", "type": "integer", "min_value": 0, "max_value": 10},
    {"name": "ch", "description": "Канал", "type": "channel", "channel_types": ["text", "voice"]}
  ]
}
```

Группа с подкомандами: `{"name": "grp", "description": "...", "subcommands": [...]}`.

## Справочник и действия Discord

```http
GET  /guilds
GET  /channels/<guild_id>
GET  /guild/<guild_id>                          # роли, каналы, me
GET  /guild/<guild_id>/roles
GET  /guild/<guild_id>/member/<user_id>
GET  /guild/<guild_id>/members?role=<id>&limit=<n>
GET  /guild/<guild_id>/voice_channels
GET  /user/<user_id>
GET  /channel/<channel_id>                      # канал + overwrites
GET  /channel/<channel_id>/webhooks
GET  /channel/<channel_id>/message/<message_id>
GET  /attachment/<attachment_id>                # скачать в data/attachments
POST /guild/<guild_id>/member/<user_id>/roles   {"add": [id], "remove": [id], "reason": "..."}
POST /channel                                   {"guild_id", "name", "type", ...}
PATCH /channel/<channel_id>                     {"name", "topic", "overwrites", ...}
POST /webhook/<webhook_id>                      {"content", "username", ...}
```

## Сообщения

```http
POST /send          {"channel_id": 456, "content": "Привет", "reply_to": 789}
POST /send_webhook  {"channel_id": 456, "content": "Привет", "username": "Имя", "avatar_url": "..."}
POST /edit          {"channel_id": 456, "message_id": 900, "content": "новый текст"}
POST /delete        {"channel_id": 456, "message_id": 900}
```

Те же действия — событием `discord.send` из шины.

### Правка и удаление сообщений вебхука

`/edit` и `/delete` работают и для сообщений бота, и для сообщений вебхука
(вебхук с именем `DISCORD_WEBHOOK_NAME`). Автоопределение:

1. если `webhook: true` — сразу вебхук;
2. иначе ищется сообщение бота; если его нет (`fetch_message` → 404), оно
   правится/удаляется как сообщение вебхука;
3. если сообщение найдено, но `message.webhook_id` не пуст — тоже через вебхук;
4. если бот не владелец сообщения (`Forbidden`) — тоже через вебхук.

Необязательные поля: `webhook: true` (форсировать вебхук) и `webhook_id`
(конкретный вебхук канала; по умолчанию — по имени `DISCORD_WEBHOOK_NAME`).
Ответы: `/edit` → `{"ok": true, "message_id": ...}`; `/delete` → `{"ok": true}`.
Ошибки: 404 — сообщение/вебхук не найдены; 403 — нет прав.

Что поддерживает discord.py для `webhook.edit_message`:

- `content` — новый текст;
- `embeds` / `embed` — вложения;
- `files` / `attachments` — новые файлы (в JSON — `files`, путь/base64/URL) и
  список оставляемых вложений; `attachments: []` убирает все вложения;
- `components` / `view` — интерактивные компоненты (только для вебхуков,
  управляемых ботом: view должен быть привязан к вебхуку);
- `username`, `avatar_url` — при `edit_message` недоступны (меняются только
  при отправке).

Для `webhook.delete_message(message_id)` — только `message_id` (и `thread`
при удалении сообщения в ветке).

## Переменные окружения

| Переменная | Обязательна | Назначение |
|---|---|---|
| `DISCORD_TOKEN_MAIN` | да | токен бота |
| `DISCORD_WEBHOOK_NAME` | нет | имя вебхука (`collibri-bridge`) |
| `DISCORD_INCLUDE_BOTS` | нет | пересылать события других ботов |
| `DISCORD_INCLUDE_WEBHOOKS` | нет | пересылать события вебхуков |
| `DISCORD_MEMBERS_INTENT` | нет | включить привилегированный intent участников (по умолчанию `true`) |

## Запуск

```yaml
modules:
  - repo: https://github.com/koti162tyt/collibri-ds
    key: collibri-ds
```

Ядро клонирует репозиторий, поставит `discord.py` изолированно и запустит
`bot.py`. Токен берётся из окружения панели.

Автономно (для отладки):

```bash
set DISCORD_TOKEN_MAIN=...
python bot.py
python bot.py --once     # одна итерация и штатный выход с кодом 0
```

Без `DISCORD_TOKEN_MAIN` модуль завершается с кодом 1 и сообщает, какой
переменной нет.

## Хелпер для соседних модулей

В репозитории лежит `transport_client.py` (только стандартная библиотека).
Скопируй его рядом с `link.py`:

```python
from link import Link
from transport_client import DiscordClient

ds = DiscordClient(Link())
ds.send(456, "Привет")
ds.send_webhook(456, "Привет", username="Имя", avatar_url="...")
ds.edit(456, 900, "новый текст")                 # бот или вебхук — автоопределение
ds.edit(456, 900, "новый текст", webhook=True)   # сразу через вебхук
ds.delete(456, 900, webhook=True)
ds.interaction_respond(interaction_id, content="Ответ", ephemeral=True)
ds.interaction_defer(interaction_id, ephemeral=True)
ds.register_commands([{"name": "test", "description": "d"}], guild_id=123)
updates = ds.watch_updates(since=cursor)
interactions = ds.watch_interactions(since=cursor)
```

## История

Краткие записи о выполненных заданиях (файлы, коммиты, как проверить, ограничения).

- **2026-12-15 — транспорт Discord.** Один бот, вебхуки, события сообщений, HTTP-API. Файлы: `bot.py`, `worker.py`, `web.py`, `link.py`. Коммит `445646e`. Проверка: `python ci_check.py`.
- **2026-12-18 — скелет example-module и CI.** `bot.py`/`worker.py`/`web.py`, курсор шины в `data/state.json`, `--once`, хелпер `transport_client.py`, workflow. Коммит `deaba83`. Проверка: `python -m py_compile ...` + `python ci_check.py`.
- **2026-12-19 — интеракции, команды, компоненты, события.** События участников/войса/каналов/реакций; `discord.interaction` + TTL-хранилище; ответы на интеракции; компоненты (View, Components V2, Modal); регистрация слэш-команд; справочник и действия Discord. Файлы: `worker.py`, `web.py`, `components.py`, `commands.py`, `interactions.py`, `normalize.py`, `transport_client.py`. Коммит `515d9eb`.
- **2026-12-27 — CI ядра.** В `module.yaml` добавлены `checks` (compile, transport). Коммит `6c4d73b`.
- **2026-12-30 — синхронизация хелпера.** `transport_client.py` приведён к общей версии с `collibri-tg` (`watch_updates(..., bot=...)`). Коммит `af74ca0`.
- **2026-12-30 — правка и удаление сообщений вебхука.** `POST /edit` и `POST /delete` работают для сообщений бота и вебхука (автоопределение или `webhook: true`, `webhook_id`); HTTP-коды 404/403. Файлы: `worker.py`, `web.py`, `transport_client.py`, `ci_check.py`, `README.md`. Коммит `5e7db54`. Проверка: `python ci_check.py`. Ограничение: сообщения чужого вебхука правятся только этим вебхуком; `webhook.edit_message` не меняет `username`/`avatar_url`.
- **2027-01-02 — раздел «История».** Добавлены записи о заданиях и правило: значения токенов и секретов в README не записываются, только имена переменных. Проверка: сверить даты и коммиты с `git log`.
