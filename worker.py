"""
Логика Discord-транспорта для Collibri, отделённая от запуска.

Модуль только перевозит данные:
  * получает события Discord (сообщения, участники, войс, каналы, реакции,
    интеракции) и публикует их в шину;
  * принимает исходящие запросы: отправить сообщение ботом или вебхуком,
    отредактировать/удалить сообщение, ответить на интеракцию;
  * отдаёт справочник и действия Discord: участники, роли, каналы, гильдия,
    вложения;
  * регистрирует слэш-команды, присланные соседним модулем, и синхронизирует
    их с Discord.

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
from typing import Any

import discord
from discord import app_commands
from discord.utils import MISSING

from commands import (
    CommandSpecError,
    RemoteCommandTree,
    build_command,
    command_summary,
)
from components import (
    ComponentError,
    build_modal,
    message_kwargs,
    parse_overwrites,
)
from interactions import InteractionError, InteractionResponder, InteractionStore
from normalize import (
    channel_info,
    embed_info,
    member_info,
    normalize_channel_event,
    normalize_interaction,
    normalize_member_join,
    normalize_member_update,
    normalize_message,
    normalize_raw_reaction,
    normalize_voice_state,
    role_info,
    user_info,
)

# ============================================================
# КОНФИГУРАЦИЯ
# ============================================================

DEFAULT_WEBHOOK_NAME = "collibri-bridge"
DEFAULT_FILES_TTL = 300  # секунд
DEFAULT_INTERACTION_TTL = 15 * 60.0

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


class _Server:
    """Сервер гильдии по id (реальный Guild или лёгкий Snowflake для sync)."""

    def __init__(self, guild_id: int) -> None:
        self.id = int(guild_id)


# ============================================================
# ТРАНСПОРТ
# ============================================================

class DiscordTransport:
    """
    Один бот Discord и отправка через вебхуки.

    Публикация событий идёт по колбэку `publish(payload)` (его даёт шина).
    Интеракции публикуются отдельным колбэком `interaction_publish(payload)`
    (если не задан — тем же publish).
    """

    def __init__(
        self,
        token: str,
        publish,
        *,
        webhook_name: str = DEFAULT_WEBHOOK_NAME,
        include_bots: bool = False,
        include_webhooks: bool = False,
        interaction_publish=None,
        members_intent: bool = True,
        interaction_ttl: float = DEFAULT_INTERACTION_TTL,
    ) -> None:
        self.token = token
        self.publish = publish
        self.interaction_publish = interaction_publish or publish
        self.webhook_name = webhook_name
        self.include_bots = include_bots
        self.include_webhooks = include_webhooks

        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = bool(members_intent)

        self.client = discord.Client(intents=intents)
        # Своё дерево: команды синхронизируются с Discord, но локально не
        # исполняются — интеракция уходит в шину.
        self.tree = RemoteCommandTree(self.client)
        self.interactions = InteractionStore(interaction_ttl)
        self.responder = InteractionResponder(self.interactions)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._attachments: dict[int, dict] = {}
        self._attachments_lock = threading.Lock()

        self.stats = {
            "messages": 0,
            "publishes": 0,
            "send_ok": 0,
            "send_errors": 0,
            "webhook_ok": 0,
            "webhook_errors": 0,
            "interactions": 0,
            "events": 0,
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
            "interactions": self.interactions.snapshot(),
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
            for attachment in message.attachments:
                self._remember_attachment(attachment)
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
            for attachment in after.attachments:
                self._remember_attachment(attachment)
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

        @client.event
        async def on_member_join(member: discord.Member) -> None:
            self._publish_member_event(normalize_member_join(member))

        @client.event
        async def on_member_update(before: discord.Member, after: discord.Member) -> None:
            before_roles = {role.id for role in before.roles}
            after_roles = {role.id for role in after.roles}
            if before_roles == after_roles and before.nick == after.nick:
                return
            self._publish_member_event(normalize_member_update(before, after))

        @client.event
        async def on_voice_state_update(member: discord.Member,
                                        before: discord.VoiceState,
                                        after: discord.VoiceState) -> None:
            payload = normalize_voice_state(member, before, after)
            self._bump("events")
            self._publish(payload)

        @client.event
        async def on_guild_channel_create(channel) -> None:
            self._bump("events")
            self._publish(normalize_channel_event("guild_channel_create", channel))

        @client.event
        async def on_guild_channel_update(before, after) -> None:
            self._bump("events")
            self._publish(normalize_channel_event("guild_channel_update", after, before=before))

        @client.event
        async def on_guild_channel_delete(channel) -> None:
            self._bump("events")
            self._publish(normalize_channel_event("guild_channel_delete", channel))

        @client.event
        async def on_raw_reaction_add(payload: discord.RawReactionActionEvent) -> None:
            self._bump("events")
            self._publish(normalize_raw_reaction(payload, "reaction_add"))

        @client.event
        async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent) -> None:
            self._bump("events")
            self._publish(normalize_raw_reaction(payload, "reaction_remove"))

        @client.event
        async def on_interaction(interaction: discord.Interaction) -> None:
            await self._handle_interaction(interaction)

    def _publish_member_event(self, payload: dict) -> None:
        self._bump("events")
        self._publish(payload)

    def _remember_attachment(self, attachment: discord.Attachment) -> None:
        with self._attachments_lock:
            self._attachments[attachment.id] = {
                "id": attachment.id,
                "filename": attachment.filename,
                "size": attachment.size,
                "url": attachment.url,
                "content_type": attachment.content_type,
            }
            # Кэш ограничиваем, чтобы не копить мегабайты метаданных.
            if len(self._attachments) > 5000:
                for key in sorted(self._attachments)[:1000]:
                    self._attachments.pop(key, None)

    # ---------- интеракции ----------

    async def _handle_interaction(self, interaction: discord.Interaction) -> None:
        # ping-интеракции (проверка URL) обработки не требуют.
        if str(getattr(interaction.type, "name", "")) == "ping":
            return

        self.interactions.add(interaction)
        payload = normalize_interaction(interaction)
        self._bump("interactions")
        try:
            self._publish_event("interaction", payload)
            # Для удобства: модалки и автозаполнение дублируются в свои топики.
            if payload.get("type") == "modal_submit":
                self._publish_event("modal_submit", payload)
            elif payload.get("type") == "autocomplete":
                self._publish_event("autocomplete", payload)
        except Exception as e:  # noqa: BLE001
            log(f"не удалось опубликовать интеракцию: {e}")

    def _publish_event(self, suffix: str, payload: dict) -> None:
        try:
            self.interaction_publish(payload, suffix)
            self._bump("publishes")
        except TypeError:
            # Старый колбэк принимает только payload.
            self.interaction_publish(payload)
            self._bump("publishes")
        except Exception as e:  # noqa: BLE001
            self._bump("send_errors", f"publish: {e}")
            log(f"не удалось опубликовать событие: {e}")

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
                raise DiscordTransportError(f"нет доступа к каналу {channel_id}: {e}") from e
        return channel

    async def _send_bot(self, channel_id: int, content: str | None,
                        reply_to: int | None = None, body: dict | None = None):
        channel = await self._channel(channel_id)
        kwargs = message_kwargs(body or {})
        if "content" not in kwargs and content is not None:
            kwargs["content"] = content

        if reply_to:
            try:
                target = await channel.fetch_message(reply_to)
                message = await target.reply(mention_author=True, **kwargs)
                return message
            except Exception:
                # Сообщение удалено или недоступно — шлём без привязки.
                pass

        return await channel.send(**kwargs)

    async def _send_webhook(self, channel_id: int, content: str | None,
                            username: str | None, avatar_url: str | None,
                            files: list[str] | None = None,
                            body: dict | None = None):
        channel = await self._channel(channel_id)

        webhook = None
        try:
            webhooks = await channel.webhooks()
            webhook = next((w for w in webhooks if w.name == self.webhook_name), None)
            if webhook is None:
                webhook = await channel.create_webhook(name=self.webhook_name)
        except discord.Forbidden as e:
            raise DiscordTransportError(f"нет права управлять вебхуками в канале {channel_id}: {e}") from e

        kwargs = {"wait": True}
        if body:
            kwargs.update(message_kwargs(body))
        if content is not None and "content" not in kwargs:
            kwargs["content"] = content
        if username:
            kwargs["username"] = username
        if avatar_url:
            kwargs["avatar_url"] = avatar_url
        if files:
            kwargs["files"] = [discord.File(f) for f in files if os.path.isfile(f)]

        return await webhook.send(**kwargs)

    # ---------- сообщения вебхука ----------

    async def _find_webhook(self, channel, webhook_id: int | None = None):
        """Находит вебхук канала по id или по имени из настроек."""
        try:
            webhooks = await channel.webhooks()
        except discord.Forbidden as e:
            raise DiscordTransportError(
                f"нет права видеть вебхуки канала {getattr(channel, 'id', '?')}: {e}"
            ) from e
        if webhook_id is not None:
            for webhook in webhooks:
                if webhook.id == int(webhook_id):
                    return webhook
            try:
                return await self.client.fetch_webhook(int(webhook_id))
            except discord.NotFound:
                pass
            except discord.Forbidden as e:
                raise DiscordTransportError(f"нет доступа к вебхуку {webhook_id}: {e}") from e
        webhook = next((w for w in webhooks if w.name == self.webhook_name), None)
        if webhook is None:
            raise DiscordTransportError(
                f"вебхук {self.webhook_name!r} не найден в канале {getattr(channel, 'id', '?')}"
            )
        return webhook

    async def _edit_webhook(self, channel_id: int, message_id: int, content: str | None,
                            body: dict | None = None, webhook_id: int | None = None):
        channel = await self._channel(channel_id)
        webhook = await self._find_webhook(channel, webhook_id)
        kwargs = message_kwargs(body or {}, edit=True)
        if "content" not in kwargs and content is not None:
            kwargs["content"] = content
        try:
            return await webhook.edit_message(message_id, **kwargs)
        except discord.NotFound as e:
            raise DiscordTransportError(
                f"сообщение {message_id} не найдено у вебхука {webhook.id}"
            ) from e
        except discord.Forbidden as e:
            raise DiscordTransportError(
                f"нет права править сообщение {message_id} вебхуком {webhook.id}: {e}"
            ) from e

    async def _delete_webhook(self, channel_id: int, message_id: int,
                              webhook_id: int | None = None):
        channel = await self._channel(channel_id)
        webhook = await self._find_webhook(channel, webhook_id)
        try:
            await webhook.delete_message(message_id)
        except discord.NotFound as e:
            raise DiscordTransportError(
                f"сообщение {message_id} не найдено у вебхука {webhook.id}"
            ) from e
        except discord.Forbidden as e:
            raise DiscordTransportError(
                f"нет права удалить сообщение {message_id} вебхуком {webhook.id}: {e}"
            ) from e

    async def _edit_message(self, channel_id: int, message_id: int, content: str | None,
                            body: dict | None = None):
        """Правит сообщение: бота, если оно его, иначе (или по флагу webhook) — вебхука."""
        body = body or {}
        webhook_id = body.get("webhook_id")
        if body.get("webhook"):
            return await self._edit_webhook(channel_id, message_id, content, body, webhook_id)

        channel = await self._channel(channel_id)
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            # Сообщения бота нет — возможно, это сообщение вебхука.
            return await self._edit_webhook(channel_id, message_id, content, body, webhook_id)
        except discord.Forbidden as e:
            raise DiscordTransportError(
                f"нет доступа к сообщению {message_id} в канале {channel_id}: {e}"
            ) from e

        if getattr(message, "webhook_id", None):
            return await self._edit_webhook(channel_id, message_id, content, body, webhook_id)

        kwargs = message_kwargs(body, edit=True)
        if "content" not in kwargs and content is not None:
            kwargs["content"] = content
        try:
            return await message.edit(**kwargs)
        except discord.Forbidden:
            # Бот не владелец сообщения: возможно, оно от вебхука.
            return await self._edit_webhook(channel_id, message_id, content, body, webhook_id)
        except discord.NotFound as e:
            raise DiscordTransportError(f"сообщение {message_id} не найдено") from e

    async def _delete_message(self, channel_id: int, message_id: int,
                              body: dict | None = None):
        """Удаляет сообщение бота или вебхука."""
        body = body or {}
        webhook_id = body.get("webhook_id")
        if body.get("webhook"):
            return await self._delete_webhook(channel_id, message_id, webhook_id)

        channel = await self._channel(channel_id)
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            return await self._delete_webhook(channel_id, message_id, webhook_id)
        except discord.Forbidden as e:
            raise DiscordTransportError(
                f"нет доступа к сообщению {message_id} в канале {channel_id}: {e}"
            ) from e

        if getattr(message, "webhook_id", None):
            return await self._delete_webhook(channel_id, message_id, webhook_id)

        try:
            await message.delete()
        except discord.Forbidden:
            return await self._delete_webhook(channel_id, message_id, webhook_id)
        except discord.NotFound as e:
            raise DiscordTransportError(f"сообщение {message_id} не найдено") from e

    # ---------- публичные синхронные обёртки ----------

    def send(self, channel_id: int, content: str | None, *, reply_to: int | None = None,
             body: dict | None = None) -> dict:
        try:
            message = self.call(self._send_bot(channel_id, content, reply_to, body))
            self._bump("send_ok")
            return {"ok": True, "message_id": message.id, "channel_id": channel_id}
        except DiscordTransportError as e:
            self._bump("send_errors", str(e))
            raise

    def send_webhook(self, channel_id: int, content: str | None, *,
                     username: str | None = None, avatar_url: str | None = None,
                     files: list[str] | None = None, body: dict | None = None) -> dict:
        try:
            message = self.call(
                self._send_webhook(channel_id, content, username, avatar_url, files, body)
            )
            self._bump("webhook_ok")
            return {"ok": True, "message_id": message.id, "channel_id": channel_id}
        except DiscordTransportError as e:
            self._bump("webhook_errors", str(e))
            raise

    def edit(self, channel_id: int, message_id: int, content: str | None,
             body: dict | None = None) -> dict:
        body = body or {}
        try:
            message = self.call(self._edit_message(channel_id, message_id, content, body))
            self._bump("send_ok")
            return {"ok": True, "message_id": getattr(message, "id", message_id)}
        except DiscordTransportError as e:
            self._bump("send_errors", str(e))
            raise

    def delete(self, channel_id: int, message_id: int, body: dict | None = None) -> dict:
        try:
            self.call(self._delete_message(channel_id, message_id, body or {}))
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

        return [channel_info(channel) for channel in guild.channels]

    def guilds(self) -> list[dict]:
        """Список серверов, где состоит бот."""
        return self.call(self._guilds())

    def channels(self, guild_id: int) -> list[dict]:
        """Список каналов сервера."""
        return self.call(self._channels(guild_id))

    # ---------- гильдия, участники, роли ----------

    def _guild(self, guild_id: int):
        guild = self.client.get_guild(int(guild_id))
        if guild is None:
            raise DiscordTransportError(f"гильдия {guild_id} не найдена")
        return guild

    async def _guild_info(self, guild_id: int) -> dict:
        guild = self._guild(guild_id)
        me = self.client.user
        return {
            "id": guild.id,
            "name": guild.name,
            "description": getattr(guild, "description", None),
            "member_count": guild.member_count,
            "owner_id": getattr(guild, "owner_id", None),
            "icon_url": str(guild.icon.url) if getattr(guild, "icon", None) else None,
            "roles": [role_info(role) for role in guild.roles],
            "me": {
                "id": getattr(me, "id", None),
                "name": getattr(me, "name", None),
                "display_name": getattr(guild.me, "display_name", None) if guild.me else None,
            },
            "channels": [channel_info(ch) for ch in guild.channels],
        }

    async def _guild_roles(self, guild_id: int) -> list[dict]:
        guild = self._guild(guild_id)
        return [role_info(role) for role in guild.roles]

    async def _member(self, guild_id: int, user_id: int) -> dict:
        guild = self._guild(guild_id)
        member = guild.get_member(int(user_id))
        if member is None:
            try:
                member = await guild.fetch_member(int(user_id))
            except discord.NotFound as e:
                raise DiscordTransportError(f"участник {user_id} не найден на сервере {guild_id}") from e
        return member_info(member) or {}

    async def _members(self, guild_id: int, role_id: int | None = None,
                       limit: int = 1000) -> list[dict]:
        guild = self._guild(guild_id)
        result: list[dict] = []
        role_id = int(role_id) if role_id is not None else None
        try:
            async for member in guild.fetch_members(limit=int(limit) or 1000):
                if role_id is not None and all(role.id != role_id for role in member.roles):
                    continue
                result.append(member_info(member) or {})
                if len(result) >= int(limit or 1000):
                    break
        except discord.Forbidden as e:
            raise DiscordTransportError("нет доступа к списку участников (нужен GUILD_MEMBERS)") from e
        return result

    async def _set_member_roles(self, guild_id: int, user_id: int,
                                add: list, remove: list, reason: str | None = None) -> dict:
        guild = self._guild(guild_id)
        member = guild.get_member(int(user_id))
        if member is None:
            member = await guild.fetch_member(int(user_id))
        if add:
            await member.add_roles(*[discord.Object(id=int(rid)) for rid in add], reason=reason)
        if remove:
            await member.remove_roles(*[discord.Object(id=int(rid)) for rid in remove], reason=reason)
        return member_info(member) or {}

    async def _user(self, user_id: int) -> dict:
        try:
            user = await self.client.fetch_user(int(user_id))
        except discord.NotFound as e:
            raise DiscordTransportError(f"пользователь {user_id} не найден") from e
        return user_info(user) or {}

    def guild_info(self, guild_id: int) -> dict:
        return self.call(self._guild_info(guild_id))

    def guild_roles(self, guild_id: int) -> list[dict]:
        return self.call(self._guild_roles(guild_id))

    def member(self, guild_id: int, user_id: int) -> dict:
        return self.call(self._member(guild_id, user_id))

    def members(self, guild_id: int, role_id: int | None = None, limit: int = 1000) -> list[dict]:
        return self.call(self._members(guild_id, role_id, limit))

    def set_member_roles(self, guild_id: int, user_id: int, add=None, remove=None,
                         reason: str | None = None) -> dict:
        return self.call(self._set_member_roles(guild_id, user_id, add or [], remove or [], reason))

    def user(self, user_id: int) -> dict:
        return self.call(self._user(user_id))

    # ---------- каналы, сообщения, вебхуки ----------

    async def _channel_get(self, channel_id: int) -> dict:
        channel = await self._channel(int(channel_id))
        info = channel_info(channel) or {}
        if hasattr(channel, "overwrites"):
            overwrites = {}
            for target, value in channel.overwrites.items():
                allow, deny = value.pair()
                overwrites[str(target.id)] = {
                    "allow": allow.value,
                    "deny": deny.value,
                    "type": "role" if isinstance(target, discord.Role) else "member",
                }
            info["overwrites"] = overwrites
        return info

    async def _channel_message(self, channel_id: int, message_id: int) -> dict:
        channel = await self._channel(int(channel_id))
        try:
            message = await channel.fetch_message(int(message_id))
        except discord.NotFound as e:
            raise DiscordTransportError(f"сообщение {message_id} не найдено") from e
        return normalize_message(message)

    async def _create_channel(self, body: dict) -> dict:
        guild = self._guild(body.get("guild_id"))
        name = str(body.get("name") or "").strip()
        if not name:
            raise DiscordTransportError("нужно имя канала")
        kind = str(body.get("type") or "text").strip().lower()

        category = None
        if body.get("category_id") is not None:
            category = guild.get_channel(int(body["category_id"]))
            if category is None:
                raise DiscordTransportError(f"категория {body['category_id']} не найдена")

        overwrites = parse_overwrites(body.get("overwrites"))
        common: dict[str, Any] = {"name": name, "reason": body.get("reason")}
        if category is not None:
            common["category"] = category
        for key in ("position", "nsfw", "slowmode_delay"):
            if body.get(key) is not None:
                common[key] = body[key]
        if overwrites:
            common["overwrites"] = overwrites

        if kind in ("text", "news", "announcement"):
            common["news"] = kind in ("news", "announcement")
            if body.get("topic") is not None:
                common["topic"] = body["topic"]
            channel = await guild.create_text_channel(**common)
        elif kind == "voice":
            for key in ("bitrate", "user_limit", "rtc_region", "video_quality_mode"):
                if body.get(key) is not None:
                    common[key] = body[key]
            channel = await guild.create_voice_channel(**common)
        elif kind == "stage":
            for key in ("bitrate", "user_limit", "rtc_region", "video_quality_mode"):
                if body.get(key) is not None:
                    common[key] = body[key]
            channel = await guild.create_stage_channel(**common)
        elif kind == "forum":
            if body.get("topic") is not None:
                common["topic"] = body["topic"]
            channel = await guild.create_forum(**common)
        elif kind == "category":
            channel = await guild.create_category(
                name=name, overwrites=overwrites or MISSING, reason=body.get("reason"),
            )
        else:
            raise DiscordTransportError(f"неизвестный тип канала {kind!r}")
        return channel_info(channel) or {}

    async def _edit_channel(self, channel_id: int, body: dict) -> dict:
        channel = await self._channel(int(channel_id))
        options: dict[str, Any] = {}
        for key in ("name", "topic", "position", "nsfw", "slowmode_delay", "bitrate",
                    "user_limit", "rtc_region", "video_quality_mode"):
            if key in body and body[key] is not None:
                options[key] = body[key]
        if "category_id" in body:
            category_id = body.get("category_id")
            options["category"] = None
            if category_id is not None and channel.guild is not None:
                options["category"] = channel.guild.get_channel(int(category_id))
        if body.get("overwrites") is not None:
            options["overwrites"] = parse_overwrites(body["overwrites"])
        if body.get("sync_permissions") is not None:
            options["sync_permissions"] = bool(body["sync_permissions"])
        result = await channel.edit(reason=body.get("reason"), **options)
        return channel_info(result or channel) or {}

    async def _channel_webhooks(self, channel_id: int) -> list[dict]:
        channel = await self._channel(int(channel_id))
        webhooks = await channel.webhooks()
        return [
            {
                "id": hook.id,
                "name": hook.name,
                "channel_id": hook.channel_id,
                "type": str(hook.type),
                "url": hook.url,
            }
            for hook in webhooks
        ]

    async def _webhook_send(self, webhook_id: int, body: dict) -> dict:
        try:
            webhook = await self.client.fetch_webhook(int(webhook_id))
        except discord.NotFound as e:
            raise DiscordTransportError(f"вебхук {webhook_id} не найден") from e
        kwargs = message_kwargs(body)
        if body.get("username"):
            kwargs["username"] = body["username"]
        if body.get("avatar_url"):
            kwargs["avatar_url"] = body["avatar_url"]
        kwargs["wait"] = True
        message = await webhook.send(**kwargs)
        return {"ok": True, "message_id": getattr(message, "id", None)}

    async def _voice_channels(self, guild_id: int) -> list[dict]:
        guild = self._guild(guild_id)
        result = []
        for channel in guild.voice_channels:
            info = channel_info(channel) or {}
            info["members"] = [member_info(member) for member in channel.members]
            result.append(info)
        return result

    def channel_get(self, channel_id: int) -> dict:
        return self.call(self._channel_get(channel_id))

    def channel_message(self, channel_id: int, message_id: int) -> dict:
        return self.call(self._channel_message(channel_id, message_id))

    def create_channel(self, body: dict) -> dict:
        return self.call(self._create_channel(body))

    def edit_channel(self, channel_id: int, body: dict) -> dict:
        return self.call(self._edit_channel(channel_id, body))

    def channel_webhooks(self, channel_id: int) -> list[dict]:
        return self.call(self._channel_webhooks(channel_id))

    def webhook_send(self, webhook_id: int, body: dict) -> dict:
        return self.call(self._webhook_send(webhook_id, body))

    def voice_channels(self, guild_id: int) -> list[dict]:
        return self.call(self._voice_channels(guild_id))

    # ---------- вложения ----------

    def download_attachment(self, attachment_id: int) -> dict:
        with self._attachments_lock:
            info = self._attachments.get(int(attachment_id))
        if info is None:
            raise DiscordTransportError(
                f"вложение {attachment_id} неизвестно: транспорт запоминает "
                "вложения из увиденных сообщений"
            )

        import urllib.request

        directory = DATA_DIR / "attachments"
        directory.mkdir(parents=True, exist_ok=True)
        filename = os.path.basename(str(info.get("filename") or f"{attachment_id}.bin"))
        target = directory / f"{attachment_id}_{filename}"
        try:
            with urllib.request.urlopen(str(info["url"]), timeout=60) as response:
                target.write_bytes(response.read())
        except Exception as e:  # noqa: BLE001
            raise DiscordTransportError(f"не удалось скачать вложение: {e}") from e
        return {
            "ok": True,
            "attachment_id": int(attachment_id),
            "local_path": str(target),
            "filename": filename,
            "size": target.stat().st_size,
        }

    # ---------- интеракции: ответы ----------

    def respond(self, interaction_id: str, body: dict) -> dict:
        return self.responder.respond(self, interaction_id, body)

    def defer(self, interaction_id: str, body: dict) -> dict:
        return self.responder.defer(self, interaction_id, body)

    def edit_response(self, interaction_id: str, body: dict) -> dict:
        return self.responder.edit_response(self, interaction_id, body)

    def followup(self, interaction_id: str, body: dict) -> dict:
        return self.responder.followup(self, interaction_id, body)

    def edit_original(self, interaction_id: str, body: dict) -> dict:
        return self.responder.edit_original(self, interaction_id, body)

    def delete_original(self, interaction_id: str) -> dict:
        return self.responder.delete_original(self, interaction_id)

    def interaction_modal(self, interaction_id: str, body: dict) -> dict:
        return self.responder.modal(self, interaction_id, body)

    def interaction_autocomplete(self, interaction_id: str, body: dict) -> dict:
        return self.responder.autocomplete(self, interaction_id, body)

    def interaction_original(self, interaction_id: str) -> dict:
        return self.responder.original(self, interaction_id)

    # ---------- команды ----------

    async def _register_commands(self, body: dict) -> dict:
        await self.client.wait_until_ready()
        commands = body.get("commands") or []
        if not isinstance(commands, list):
            raise DiscordTransportError("commands должен быть списком")

        guild_id = body.get("guild_id")
        guild = _Server(int(guild_id)) if guild_id is not None else None

        if body.get("replace", True):
            self.tree.clear_commands(guild=guild)

        added = []
        errors = []
        for spec in commands:
            try:
                command = build_command(spec)
                self.tree.add_command(command, guild=guild, override=True)
                added.append(command_summary(command))
            except (CommandSpecError, ValueError, TypeError) as e:
                errors.append({"command": spec.get("name") if isinstance(spec, dict) else None,
                               "error": str(e)})

        synced = []
        if body.get("sync", True):
            result = await self.tree.sync(guild=guild)
            synced = [{"name": item.name, "id": item.id, "description": item.description,
                       "guild_id": item.guild_id} for item in result]

        return {"ok": not errors, "registered": added, "errors": errors, "synced": synced}

    async def _remove_command(self, body: dict) -> dict:
        await self.client.wait_until_ready()
        name = str(body.get("name") or "")
        if not name:
            raise DiscordTransportError("нужно имя команды")
        guild_id = body.get("guild_id")
        guild = _Server(int(guild_id)) if guild_id is not None else None
        removed = self.tree.remove_command(name, guild=guild)
        synced = []
        if body.get("sync", True):
            result = await self.tree.sync(guild=guild)
            synced = [{"name": item.name, "id": item.id} for item in result]
        return {"ok": removed is not None, "removed": removed.name if removed else None,
                "synced": synced}

    async def _clear_commands(self, body: dict) -> dict:
        await self.client.wait_until_ready()
        guild_id = body.get("guild_id")
        guild = _Server(int(guild_id)) if guild_id is not None else None
        self.tree.clear_commands(guild=guild)
        synced = []
        if body.get("sync", True):
            result = await self.tree.sync(guild=guild)
            synced = [{"name": item.name, "id": item.id} for item in result]
        return {"ok": True, "synced": synced}

    async def _sync_commands(self, body: dict) -> dict:
        await self.client.wait_until_ready()
        guild_id = body.get("guild_id")
        guild = _Server(int(guild_id)) if guild_id is not None else None
        result = await self.tree.sync(guild=guild)
        return {
            "ok": True,
            "synced": [{"name": item.name, "id": item.id, "description": item.description}
                       for item in result],
        }

    def register_commands(self, body: dict) -> dict:
        return self.call(self._register_commands(body))

    def remove_command(self, body: dict) -> dict:
        return self.call(self._remove_command(body))

    def clear_commands(self, body: dict) -> dict:
        return self.call(self._clear_commands(body))

    def sync_commands(self, body: dict) -> dict:
        return self.call(self._sync_commands(body))

    def list_commands(self, guild_id: int | None = None) -> list[dict]:
        guild = _Server(int(guild_id)) if guild_id is not None else None
        return [command_summary(command) for command in self.tree.get_commands(guild=guild)]


def load_transport(publish, environ: dict[str, str] | None = None, *,
                   interaction_publish=None) -> DiscordTransport:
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
        interaction_publish=interaction_publish,
        members_intent=flag("DISCORD_MEMBERS_INTENT", True),
    )
