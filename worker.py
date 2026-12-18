"""
Логика DISCORD-транспорта для Collibri, отделённая от запуска.

Модуль только перевозит данные:
  * получает события Discord (сообщения, правки, удаления) и публикует их
    в шину как discord.update;
  * принимает исходящие запросы: отправить сообщение ботом или вебхуком
    (от имени участника), отредактировать/удалить сообщение бота.

Никакой логики моста, привязок и кармы здесь нет — это дело модулей ядра.

Связка с HTTP-частью: остальной код (HTTP-сервер, шина) живёт в других
потоках, а discord.py — в своём event loop. Поэтому все вызовы Discord из
чужих потоков идут через `call()` → `asyncio.run_coroutine_threadsafe`.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import discord

# ============================================================
# КОНФИГУРАЦИЯ
# ============================================================

DEFAULT_WEBHOOK_NAME = "collibri-bridge"
DEFAULT_FILES_TTL = 300  # секунд

DATA_DIR = Path(__file__).resolve().parent / "data"
STATE_FILE = DATA_DIR / "state.json"


def log(message: str) -> None:
    print(f"[collibri-ds] {message}", flush=True)


class StateStore:
    """Состояние модуля в data/state.json (курсор событий шины).

    Файл переживает перезапуск модуля и пишется атомарно (через временный
    файл и replace), чтобы сбой записи не портил данные.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or STATE_FILE
        self._lock = threading.Lock()
        self._data: dict = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except OSError as e:
            log(f"не удалось сохранить состояние: {e}")

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def set(self, key: str, value, *, save: bool = True) -> None:
        with self._lock:
            self._data[key] = value
            if save:
                self._write()


class DiscordTransportError(RuntimeError):
    """Ошибка действия с Discord."""


# ============================================================
# НОРМАЛИЗАЦИЯ СОБЫТИЙ
# ============================================================

def user_info(user: discord.User | discord.Member | None) -> dict | None:
    if user is None:
        return None
    return {
        "id": user.id,
        "name": user.name,
        "display_name": getattr(user, "display_name", None) or user.name,
        "bot": bool(user.bot),
        "avatar_url": str(user.display_avatar.url) if user.display_avatar else None,
    }


def channel_info(channel) -> dict | None:
    if channel is None:
        return None
    return {
        "id": channel.id,
        "name": getattr(channel, "name", None),
        "type": str(getattr(channel, "type", "unknown")),
        "category": getattr(getattr(channel, "category", None), "name", None),
        "guild_id": getattr(channel, "guild", None) and channel.guild.id,
        "parent_id": getattr(channel, "parent_id", None),
    }


def attachment_info(attachment: discord.Attachment) -> dict:
    return {
        "id": attachment.id,
        "filename": attachment.filename,
        "size": attachment.size,
        "url": attachment.url,
        "proxy_url": getattr(attachment, "proxy_url", None),
        "content_type": attachment.content_type,
        "width": attachment.width,
        "height": attachment.height,
    }


def embed_info(embed: discord.Embed) -> dict:
    try:
        return embed.to_dict()
    except Exception:
        return {"title": embed.title, "description": embed.description, "url": embed.url}


def normalize_message(message: discord.Message, *, kind: str = "message",
                      before: discord.Message | None = None) -> dict:
    """Плоский снимок сообщения для шины."""
    channel = message.channel
    guild = message.guild

    reference = None
    if message.reference is not None:
        reference = {
            "message_id": message.reference.message_id,
            "channel_id": message.reference.channel_id,
            "guild_id": message.reference.guild_id,
        }

    return {
        "kind": kind,
        "guild_id": guild.id if guild else None,
        "guild_name": guild.name if guild else None,
        "channel": channel_info(channel),
        "message_id": message.id,
        "author": user_info(message.author),
        "webhook_id": message.webhook_id,
        "content": message.content,
        "clean_content": message.clean_content,
        "attachments": [attachment_info(a) for a in message.attachments],
        "embeds": [embed_info(e) for e in message.embeds],
        "stickers": [
            {
                "id": s.id,
                "name": s.name,
                "format": str(s.format),
                "url": str(s.url),
            }
            for s in message.stickers
        ],
        "reference": reference,
        "mentions": [user_info(u) for u in message.mentions],
        "pinned": message.pinned,
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
        "before_content": before.content if before is not None else None,
    }


# ============================================================
# ТРАНСПОРТ
# ============================================================

class DiscordTransport:
    """
    Один бот Discord и отправка через вебхуки.

    Публикация событий идёт по колбэку `publish(payload)` (его даёт шина).
    """

    def __init__(
        self,
        token: str,
        publish,
        *,
        webhook_name: str = DEFAULT_WEBHOOK_NAME,
        include_bots: bool = False,
        include_webhooks: bool = False,
    ) -> None:
        self.token = token
        self.publish = publish
        self.webhook_name = webhook_name
        self.include_bots = include_bots
        self.include_webhooks = include_webhooks

        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True

        self.client = discord.Client(intents=intents)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

        self.stats = {
            "messages": 0,
            "publishes": 0,
            "send_ok": 0,
            "send_errors": 0,
            "webhook_ok": 0,
            "webhook_errors": 0,
            "last_error": None,
        }
        self._lock = threading.Lock()

        self._setup_events()

    # ---------- статус ----------

    def snapshot(self) -> dict:
        with self._lock:
            stats = dict(self.stats)

        user = self.client.user if self.client.is_ready() else None
        stats.update({
            "ready": self.client.is_ready(),
            "user": str(user) if user else None,
            "user_id": user.id if user else None,
            "guilds": len(self.client.guilds) if user else 0,
            "webhook_name": self.webhook_name,
        })
        return stats

    def _bump(self, field: str, error: str | None = None) -> None:
        with self._lock:
            self.stats[field] = self.stats.get(field, 0) + 1
            if error is not None:
                self.stats["last_error"] = error

    # ---------- события discord.py ----------

    def _setup_events(self) -> None:
        client = self.client

        @client.event
        async def on_ready() -> None:
            log(f"подключён как {client.user} (id {getattr(client.user, 'id', '?')})")
            self._ready.set()

        @client.event
        async def on_message(message: discord.Message) -> None:
            if message.author == client.user:
                return
            if message.webhook_id and not self.include_webhooks:
                return
            if message.author.bot and not self.include_bots:
                return

            self._bump("messages")
            payload = normalize_message(message, kind="message")
            self._publish(payload)

        @client.event
        async def on_message_edit(before: discord.Message, after: discord.Message) -> None:
            if before.content == after.content:
                return
            if after.author == client.user:
                return
            if after.webhook_id and not self.include_webhooks:
                return
            if after.author.bot and not self.include_bots:
                return

            self._bump("messages")
            payload = normalize_message(after, kind="message_edit", before=before)
            self._publish(payload)

        @client.event
        async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
            self._publish({
                "kind": "message_delete",
                "channel_id": payload.channel_id,
                "message_id": payload.message_id,
                "guild_id": payload.guild_id,
            })

        @client.event
        async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent) -> None:
            # Редактирование кэшированного сообщения уже приходит в on_message_edit.
            # Здесь ловим правки встроек/содержимого, которых нет в кэше.
            if payload.cached_message is not None:
                return

            data = payload.data or {}
            content = data.get("content")
            if content is None:
                return

            author = data.get("author") or {}

            channel = client.get_channel(payload.channel_id)
            if channel is None:
                return

            guild = getattr(channel, "guild", None)
            self._publish({
                "kind": "message_edit",
                "guild_id": guild.id if guild else None,
                "guild_name": guild.name if guild else None,
                "channel": channel_info(channel),
                "message_id": payload.message_id,
                "author": {
                    "id": author.get("id"),
                    "name": author.get("username"),
                    "display_name": author.get("global_name") or author.get("username"),
                    "bot": bool(author.get("bot")),
                    "avatar_url": None,
                },
                "content": content,
                "clean_content": content,
                "attachments": [],
                "embeds": data.get("embeds") or [],
                "stickers": [],
                "reference": None,
                "mentions": [],
                "created_at": None,
                "edited_at": None,
                "before_content": None,
                "webhook_id": data.get("webhook_id"),
            })

    def _publish(self, payload: dict) -> None:
        try:
            self.publish(payload)
            self._bump("publishes")
        except Exception as e:  # noqa: BLE001
            self._bump("send_errors", f"publish: {e}")
            log(f"не удалось опубликовать событие: {e}")

    # ---------- жизненный цикл ----------

    def start(self) -> None:
        """Запускает discord.py в отдельном потоке со своим loop."""

        def runner() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            try:
                self._loop.run_until_complete(self.client.start(self.token))
            except Exception as e:  # noqa: BLE001
                log(f"Discord клиент остановился: {type(e).__name__}: {e}")
            finally:
                try:
                    if not self.client.is_closed():
                        self._loop.run_until_complete(self.client.close())
                except Exception:
                    pass

        self._thread = threading.Thread(target=runner, daemon=True, name="discord-client")
        self._thread.start()
        log("запуск Discord-клиента")

    def stop(self) -> None:
        if self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.client.close(), self._loop).result(timeout=10)
        except Exception:
            pass

    # ---------- вызов из других потоков ----------

    def call(self, coro, timeout: float = 60.0):
        """Выполняет корутину в loop discord.py из чужого потока."""
        if self._loop is None:
            raise DiscordTransportError("Discord-клиент ещё не запущен")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except Exception as e:
            raise DiscordTransportError(f"{type(e).__name__}: {e}") from e

    # ---------- действия ----------

    async def _channel(self, channel_id: int):
        channel = self.client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.client.fetch_channel(channel_id)
            except discord.NotFound as e:
                raise DiscordTransportError(f"канал {channel_id} не найден") from e
            except discord.Forbidden as e:
                raise DiscordTransportError(f"нет доступа к каналу {channel_id}") from e
        return channel

    async def _send_bot(self, channel_id: int, content: str | None,
                        reply_to: int | None = None):
        channel = await self._channel(channel_id)

        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if reply_to:
            try:
                target = await channel.fetch_message(reply_to)
                message = await target.reply(content=content, mention_author=True)
                return message
            except Exception:
                # Сообщение удалено или недоступно — шлём без привязки.
                pass

        return await channel.send(**kwargs)

    async def _send_webhook(self, channel_id: int, content: str | None,
                            username: str | None, avatar_url: str | None,
                            files: list[str] | None = None):
        channel = await self._channel(channel_id)

        webhook = None
        try:
            webhooks = await channel.webhooks()
            webhook = next((w for w in webhooks if w.name == self.webhook_name), None)
            if webhook is None:
                webhook = await channel.create_webhook(name=self.webhook_name)
        except discord.Forbidden as e:
            raise DiscordTransportError(f"нет права управлять вебхуками в канале {channel_id}: {e}") from e

        kwargs = {"content": content, "wait": True}
        if username:
            kwargs["username"] = username
        if avatar_url:
            kwargs["avatar_url"] = avatar_url
        if files:
            kwargs["files"] = [discord.File(f) for f in files if os.path.isfile(f)]

        return await webhook.send(**kwargs)

    async def _edit_bot(self, channel_id: int, message_id: int, content: str):
        channel = await self._channel(channel_id)
        message = await channel.fetch_message(message_id)
        return await message.edit(content=content)

    async def _delete_bot(self, channel_id: int, message_id: int):
        channel = await self._channel(channel_id)
        message = await channel.fetch_message(message_id)
        await message.delete()

    # ---------- публичные синхронные обёртки ----------

    def send(self, channel_id: int, content: str | None, *, reply_to: int | None = None) -> dict:
        try:
            message = self.call(self._send_bot(channel_id, content, reply_to))
            self._bump("send_ok")
            return {"ok": True, "message_id": message.id, "channel_id": channel_id}
        except DiscordTransportError as e:
            self._bump("send_errors", str(e))
            raise

    def send_webhook(self, channel_id: int, content: str | None, *,
                     username: str | None = None, avatar_url: str | None = None,
                     files: list[str] | None = None) -> dict:
        try:
            message = self.call(
                self._send_webhook(channel_id, content, username, avatar_url, files)
            )
            self._bump("webhook_ok")
            return {"ok": True, "message_id": message.id, "channel_id": channel_id}
        except DiscordTransportError as e:
            self._bump("webhook_errors", str(e))
            raise

    def edit(self, channel_id: int, message_id: int, content: str) -> dict:
        try:
            message = self.call(self._edit_bot(channel_id, message_id, content))
            self._bump("send_ok")
            return {"ok": True, "message_id": message.id}
        except DiscordTransportError as e:
            self._bump("send_errors", str(e))
            raise

    def delete(self, channel_id: int, message_id: int) -> dict:
        try:
            self.call(self._delete_bot(channel_id, message_id))
            self._bump("send_ok")
            return {"ok": True}
        except DiscordTransportError as e:
            self._bump("send_errors", str(e))
            raise

    # ---------- справочник ----------

    async def _guilds(self) -> list[dict]:
        return [
            {
                "id": guild.id,
                "name": guild.name,
                "member_count": guild.member_count,
            }
            for guild in self.client.guilds
        ]

    async def _channels(self, guild_id: int) -> list[dict]:
        guild = self.client.get_guild(guild_id)
        if guild is None:
            raise DiscordTransportError(f"гильдия {guild_id} не найдена")

        return [
            {
                "id": channel.id,
                "name": getattr(channel, "name", None),
                "type": str(channel.type),
                "category": channel.category.name if channel.category else None,
            }
            for channel in guild.channels
        ]

    def guilds(self) -> list[dict]:
        """Список серверов, где состоит бот."""
        return self.call(self._guilds())

    def channels(self, guild_id: int) -> list[dict]:
        """Список каналов сервера."""
        return self.call(self._channels(guild_id))


def load_transport(publish, environ: dict[str, str] | None = None) -> DiscordTransport:
    """Создаёт транспорт из окружения. Нет токена — понятная ошибка."""
    environ = os.environ if environ is None else environ

    token = (environ.get("DISCORD_TOKEN_MAIN") or environ.get("DISCORD_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("не задан DISCORD_TOKEN_MAIN")

    def flag(name: str, default: bool = False) -> bool:
        raw = (environ.get(name) or "").strip().lower()
        if not raw:
            return default
        return raw in ("1", "true", "yes", "on")

    return DiscordTransport(
        token,
        publish=publish,
        webhook_name=(environ.get("DISCORD_WEBHOOK_NAME") or DEFAULT_WEBHOOK_NAME).strip(),
        include_bots=flag("DISCORD_INCLUDE_BOTS"),
        include_webhooks=flag("DISCORD_INCLUDE_WEBHOOKS"),
    )
