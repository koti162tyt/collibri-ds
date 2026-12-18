"""
Клиентский хелпер транспортов для соседних модулей Collibri.

Не требует зависимостей (только стандартная библиотека) и работает через
шину панели (`link.py`). Модулю-потребителю достаточно скопировать этот файл
к себе рядом с `link.py`.

    from link import Link
    from transport_client import TelegramClient, DiscordClient

    tg = TelegramClient(Link())          # ключ модуля по умолчанию collibri-tg
    tg.send(-100123, "Привет", sender="ai")

    ds = DiscordClient(Link())           # ключ по умолчанию collibri-ds
    ds.send(456, "Привет")

Действия выполняются HTTP-вызовом через панель (`link.call`), чтобы
вернуть результат (message_id, ошибку). Для необязательных уведомлений
можно публиковать событие `telegram.send` / `discord.send` напрямую через
`Link.publish`.
"""

from __future__ import annotations

from typing import Any


class TransportError(RuntimeError):
    """Транспорт вернул ошибку или недоступен."""


class _BaseClient:
    """Общее: вызов HTTP-метода транспорта через шину."""

    module_key = ""

    def __init__(self, link, module_key: str | None = None) -> None:
        self.link = link
        if module_key:
            self.module_key = module_key

    def _call(self, path: str, method: str = "GET", body: Any = None) -> Any:
        response = self.link.call(self.module_key, path, method=method, body=body)
        if not response.ok():
            try:
                error = response.json().get("error")
            except Exception:
                error = None
            raise TransportError(
                error or f"{self.module_key} {path}: код {response.status}"
            )
        try:
            return response.json()
        except Exception as e:
            raise TransportError(
                f"{self.module_key} {path}: ответ не JSON: {response.text()[:200]}"
            ) from e


class TelegramClient(_BaseClient):
    """Вызовы Telegram-транспорта (`collibri-tg`)."""

    module_key = "collibri-tg"

    def send(
        self,
        chat_id: int,
        text: str,
        *,
        sender: str = "main",
        thread_id: int | None = None,
        reply_to: int | None = None,
        parse_mode: str | None = "HTML",
        disable_preview: bool = True,
    ) -> dict:
        """Отправить текст. Возвращает {"ok": True, "message_id": ...}."""
        return self._call("/send", "POST", {
            "chat_id": chat_id,
            "text": text,
            "sender": sender,
            "thread_id": thread_id,
            "reply_to": reply_to,
            "parse_mode": parse_mode,
            "disable_preview": disable_preview,
        })

    def send_media(
        self,
        chat_id: int,
        media: str,
        *,
        kind: str = "document",
        caption: str | None = None,
        sender: str = "main",
        thread_id: int | None = None,
        reply_to: int | None = None,
    ) -> dict:
        """Отправить фото/видео/документ (file_id, URL или локальный путь)."""
        return self._call("/send_media", "POST", {
            "chat_id": chat_id,
            "media": media,
            "kind": kind,
            "caption": caption,
            "sender": sender,
            "thread_id": thread_id,
            "reply_to": reply_to,
        })

    def get_chat(self, chat_id: int) -> dict:
        return self._call(f"/chat/{int(chat_id)}").get("chat") or {}

    def download_file(self, file_id: str, *, sender: str = "main") -> dict:
        """Скачать файл Telegram по file_id в data/ транспорта."""
        return self._call("/file", "POST", {"file_id": file_id, "sender": sender})

    def bots(self) -> list[str]:
        return self._call("/bots").get("bots") or []

    def add_bot(self, name: str, token: str) -> dict:
        """Добавить бота на ходу и запустить его поллинг."""
        return self._call("/bots", "POST", {"name": name, "token": token})

    def remove_bot(self, name: str) -> bool:
        return bool(self._call(f"/bots/{name}", "DELETE").get("ok"))

    def watch_updates(self, since: int = 0, limit: int = 100) -> dict:
        """Забрать события telegram.update по курсору."""
        return self.link.events(since=since, topics=["telegram.update"], limit=limit)


class DiscordClient(_BaseClient):
    """Вызовы Discord-транспорта (`collibri-ds`)."""

    module_key = "collibri-ds"

    def send(
        self,
        channel_id: int,
        content: str | None = None,
        *,
        reply_to: int | None = None,
    ) -> dict:
        return self._call("/send", "POST", {
            "channel_id": channel_id,
            "content": content,
            "reply_to": reply_to,
        })

    def send_webhook(
        self,
        channel_id: int,
        content: str | None = None,
        *,
        username: str | None = None,
        avatar_url: str | None = None,
        files: list[str] | None = None,
    ) -> dict:
        return self._call("/send_webhook", "POST", {
            "channel_id": channel_id,
            "content": content,
            "username": username,
            "avatar_url": avatar_url,
            "files": files,
        })

    def edit(self, channel_id: int, message_id: int, content: str) -> dict:
        return self._call("/edit", "POST", {
            "channel_id": channel_id,
            "message_id": message_id,
            "content": content,
        })

    def delete(self, channel_id: int, message_id: int) -> dict:
        return self._call("/delete", "POST", {
            "channel_id": channel_id,
            "message_id": message_id,
        })

    def guilds(self) -> list[dict]:
        return self._call("/guilds").get("guilds") or []

    def channels(self, guild_id: int) -> list[dict]:
        return self._call(f"/channels/{int(guild_id)}").get("channels") or []

    def watch_updates(self, since: int = 0, limit: int = 100) -> dict:
        """Забрать события discord.update по курсору."""
        return self.link.events(since=since, topics=["discord.update"], limit=limit)
