# collibri-ds — Discord-транспорт для Collibri

Модуль-транспорт: держит одного Discord-бота и умеет слать сообщения
вебхуком от имени участника. Логики моста, привязок и кармы здесь нет.

Устроен по скелету `example-module`: `bot.py` — точка входа (сигналы, коды
выхода, `--once`), `worker.py` — клиент discord.py и операции, `web.py` —
HTTP-API. Курсор событий шины хранится в `data/state.json` и переживает
перезапуск.

## Что умеет

- **Приём:** события Discord → шина, топик `discord.update`
  (`message`, `message_edit`, `message_delete`).
- **Отправка:**
  - ботом — `POST /send` (`channel_id`, `content`, `reply_to`);
  - вебхуком — `POST /send_webhook` (`username`, `avatar_url`, `files`);
  - правка/удаление сообщения бота — `POST /edit`, `POST /delete`;
  - те же действия событием `discord.send` из шины.
- **Справочник:** `GET /guilds`, `GET /channels/<guild_id>`, `GET /stats`.

## Переменные окружения

| Переменная | Обязательна | Назначение |
|---|---|---|
| `DISCORD_TOKEN_MAIN` | да | токен бота |
| `DISCORD_WEBHOOK_NAME` | нет | имя вебхука (`collibri-bridge`) |
| `DISCORD_INCLUDE_BOTS` | нет | пересылать события других ботов |
| `DISCORD_INCLUDE_WEBHOOKS` | нет | пересылать события вебхуков |

## Событие `discord.update`

```json
{
  "kind": "message",
  "guild_id": 123,
  "guild_name": "Сервер",
  "channel": {"id": 456, "name": "general", "type": "text", "category": "Общее"},
  "message_id": 789,
  "author": {"id": 1, "name": "user", "display_name": "Имя", "bot": false},
  "webhook_id": null,
  "content": "привет",
  "clean_content": "привет",
  "attachments": [{"id": 1, "filename": "a.png", "size": 100, "url": "..."}],
  "embeds": [],
  "reference": {"message_id": 700, "channel_id": 456, "guild_id": 123},
  "before_content": null
}
```

`kind`: `message` | `message_edit` | `message_delete`.

## HTTP-методы

```http
POST /send          {"channel_id": 456, "content": "Привет", "reply_to": 789}
POST /send_webhook  {"channel_id": 456, "content": "Привет", "username": "Имя", "avatar_url": "..."}
POST /edit          {"channel_id": 456, "message_id": 900, "content": "новый текст"}
POST /delete        {"channel_id": 456, "message_id": 900}
```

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
updates = ds.watch_updates(since=cursor)
```
