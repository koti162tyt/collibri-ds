"""
Точка входа модуля collibri-ds: Discord-транспорт для Collibri.

Каркас повторяет example-module: сигналы, коды выхода, логирование в stdout
с flush, штатный выход по --once. Вся логика — в worker.py, HTTP-часть —
в web.py.

Запуск под панелью:
    python bot.py

Автономно (для отладки):
    DISCORD_TOKEN_MAIN=... python bot.py
    DISCORD_TOKEN_MAIN=... python bot.py --once
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from worker import (  # noqa: E402
    DiscordTransportError,
    StateStore,
    load_transport,
)

EXIT_OK = 0
EXIT_FAILED = 1

# Интервал опроса шины на команды discord.send и команды-регистрации.
EVENTS_INTERVAL = 1.5

COMMAND_TOPICS = (
    "discord.send",
    "discord.command.register",
    "discord.command.remove",
    "discord.command.sync",
)

TOPIC_SUFFIX = {
    "interaction": "discord.interaction",
    "modal_submit": "discord.modal_submit",
    "autocomplete": "discord.autocomplete",
}


def log(message: str) -> None:
    print(f"[collibri-ds] {message}", flush=True)


# ============================================================
# ШИНА
# ============================================================

class Bus:
    """Публикация событий и приём команд из шины."""

    def __init__(self, transport, state: StateStore) -> None:
        self.transport = transport
        self.state = state
        self._link = None
        self._cursor = int(state.get("link_cursor") or 0)
        self._lock = threading.Lock()
        self.available = False

        try:
            from link import Link
            self._link = Link()
            self.available = getattr(self._link, "available", False)
        except Exception as e:  # noqa: BLE001
            log(f"шина недоступна при импорте: {e}")

        if self.available:
            log(f"шина доступна, ключ: {os.getenv('PANEL_MODULE_KEY') or '?'}")
        else:
            log("шина недоступна: модуль запущен автономно")

    def publish_update(self, payload: dict, suffix: str | None = None) -> None:
        """Публикует событие. suffix: None → discord.update, иначе свой топик."""
        if not self.available:
            return
        topic = TOPIC_SUFFIX.get(suffix, "discord.update") if suffix else "discord.update"
        self._link.publish(topic, payload)

    def poll_commands(self) -> None:
        if not self.available:
            return

        try:
            result = self._link.events(since=self._cursor, topics=list(COMMAND_TOPICS))
        except Exception as e:  # noqa: BLE001
            log(f"ошибка чтения событий: {e}")
            return

        if result.get("dropped"):
            log(
                "часть событий шины потеряна: модуль опрашивал реже, чем "
                "переполнялся буфер"
            )

        events = result.get("events") or []
        cursor = int(result.get("cursor", self._cursor))

        for event in events:
            topic = event.get("topic") or ""
            payload = event.get("payload") or {}
            try:
                if topic == "discord.command.register":
                    self._register_commands(payload)
                elif topic == "discord.command.remove":
                    self.transport.remove_command(payload)
                elif topic == "discord.command.sync":
                    self.transport.sync_commands(payload)
                else:
                    self._execute(payload)
            except Exception as e:  # noqa: BLE001
                log(f"событие {topic} не выполнено: {e}")

        # Курсор сохраняем после обработки пачки: при падении между
        # командами события не потеряются, а в худшем случае повторятся.
        if cursor != self._cursor:
            with self._lock:
                self._cursor = cursor
                self.state.set("link_cursor", cursor)

    def _register_commands(self, payload: dict) -> None:
        # Событие может нести одну команду (command) или пачку (commands).
        if "commands" not in payload and "command" in payload:
            payload = {
                "commands": [payload["command"]],
                "guild_id": payload.get("guild_id"),
                "replace": payload.get("replace", False),
                "sync": payload.get("sync", True),
            }
        self.transport.register_commands(payload)

    def _execute(self, payload: dict) -> None:
        channel_id = payload.get("channel_id")
        if channel_id is None:
            log("discord.send без channel_id")
            return

        action = (payload.get("action") or "send").lower()

        try:
            if action == "edit":
                self.transport.edit(
                    channel_id, payload["message_id"],
                    payload.get("content"), body=payload,
                )
            elif action == "delete":
                self.transport.delete(channel_id, payload["message_id"])
            elif action == "webhook":
                self.transport.send_webhook(
                    channel_id,
                    payload.get("content"),
                    username=payload.get("username"),
                    avatar_url=payload.get("avatar_url"),
                    files=payload.get("files"),
                    body=payload,
                )
            else:
                self.transport.send(
                    channel_id,
                    payload.get("content"),
                    reply_to=payload.get("reply_to"),
                    body=payload,
                )
        except DiscordTransportError as e:
            log(f"действие {action} не удалось: {e}")


# ============================================================
# ЗАПУСК
# ============================================================

def main() -> int:
    once = "--once" in sys.argv[1:]

    stop = threading.Event()

    def handle_signal(signum, frame):
        log(f"сигнал {signum} — останавливаюсь")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            pass

    bus = None

    def publish_update(payload: dict, suffix: str | None = None) -> None:
        if bus is not None:
            bus.publish_update(payload, suffix)

    try:
        transport = load_transport(publish_update, interaction_publish=publish_update,
                                   environ=dict(os.environ))
    except RuntimeError as e:
        log(f"не запускаюсь: {e}")
        return EXIT_FAILED

    state = StateStore()
    bus = Bus(transport, state)

    log("старт модуля")

    # HTTP-часть: под панелью порт даёт она; автономно — 8091.
    web = None
    try:
        from web import WebServer, web_config

        web = WebServer(web_config(), bus)
        if not web.start():
            web = None
    except Exception as e:  # noqa: BLE001
        # Падение веб-части не должно убивать транспорт.
        log(f"HTTP не поднялся: {type(e).__name__}: {e}")
        web = None

    transport.start()

    # Ждём готовности (движок подключён) не дольше 60 с. В режиме --once
    # ждём меньше, чтобы проверка штатного выхода не висела минуту.
    ready_wait = 1 if once else 60
    for _ in range(ready_wait):
        if transport.client.is_ready():
            break
        stop.wait(1)

    log("транспорт запущен")

    ticks = 0
    try:
        while not stop.is_set():
            bus.poll_commands()
            ticks += 1

            if once:
                log("режим --once: одна итерация, штатный выход")
                break

            wait = EVENTS_INTERVAL
            while wait > 0 and not stop.is_set():
                step = min(0.5, wait)
                stop.wait(step)
                wait -= step
    except KeyboardInterrupt:
        log("прервано с клавиатуры")
    finally:
        transport.stop()
        if web is not None:
            web.stop()

    log(f"остановлен штатно после {ticks} итераций")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
