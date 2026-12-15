"""
Точка входа модуля collibri-ds: Discord-транспорт для Collibri.

Что делает:
  * держит одного Discord-бота, получает события (сообщения, правки,
    удаления) и публикует их в шину как discord.update;
  * отправляет сообщения ботом или вебхуком (от имени участника),
    редактирует и удаляет сообщения бота;
  * принимает исходящие двумя путями: HTTP-методы через панель и события
    discord.send из шины;
  * отдаёт статус и список каналов.

Чего НЕ делает: привязки, карма, картинки, логика моста. Это модули ядра.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

from discord_transport import (  # noqa: E402
    DiscordTransport,
    DiscordTransportError,
    load_transport,
)

EXIT_OK = 0
EXIT_FAILED = 1

DEFAULT_WEB_PORT = int(os.getenv("DISCORD_WEB_PORT") or 8091)
EVENTS_INTERVAL = 1.5


def log(message: str) -> None:
    print(f"[collibri-ds] {message}", flush=True)


# ============================================================
# ШИНА
# ============================================================

class Bus:
    """Публикация событий и приём команд discord.send из шины."""

    def __init__(self, transport: DiscordTransport) -> None:
        self.transport = transport
        self._link = None
        self._cursor = 0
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

    def publish_update(self, payload: dict) -> None:
        if not self.available:
            return
        self._link.publish("discord.update", payload)

    def poll_commands(self) -> None:
        if not self.available:
            return

        try:
            result = self._link.events(since=self._cursor, topics=["discord.send"])
        except Exception as e:  # noqa: BLE001
            log(f"ошибка чтения событий: {e}")
            return

        events = result.get("events") or []
        with self._lock:
            self._cursor = result.get("cursor", self._cursor)

        for event in events:
            payload = event.get("payload") or {}
            try:
                self._execute(payload)
            except Exception as e:  # noqa: BLE001
                log(f"discord.send не выполнен: {e}")

    def _execute(self, payload: dict) -> None:
        channel_id = payload.get("channel_id")
        if channel_id is None:
            log("discord.send без channel_id")
            return

        action = (payload.get("action") or "send").lower()

        try:
            if action == "edit":
                self.transport.edit(channel_id, payload["message_id"], payload.get("content") or "")
            elif action == "delete":
                self.transport.delete(channel_id, payload["message_id"])
            elif action == "webhook":
                self.transport.send_webhook(
                    channel_id,
                    payload.get("content"),
                    username=payload.get("username"),
                    avatar_url=payload.get("avatar_url"),
                    files=payload.get("files"),
                )
            else:
                self.transport.send(
                    channel_id,
                    payload.get("content"),
                    reply_to=payload.get("reply_to"),
                )
        except DiscordTransportError as e:
            log(f"действие {action} не удалось: {e}")


# ============================================================
# HTTP-ЧАСТЬ
# ============================================================

def _web_config() -> dict:
    raw_port = (os.getenv("PANEL_MODULE_PORT") or "").strip()
    port = int(raw_port) if raw_port.isdigit() else DEFAULT_WEB_PORT

    return {
        "host": (os.getenv("PANEL_MODULE_HOST") or "127.0.0.1").strip(),
        "port": port,
        "key": (os.getenv("PANEL_MODULE_KEY") or "").strip(),
        "public_path": (os.getenv("PANEL_PUBLIC_PATH") or "").strip() or "/",
    }


class HttpApi:
    """
    Маршруты:
      GET  /health
      GET  /stats
      GET  /guilds
      GET  /channels/<guild_id>
      POST /send                       {channel_id, content?, reply_to?}
      POST /send_webhook               {channel_id, content?, username?, avatar_url?, files?}
      POST /edit                       {channel_id, message_id, content}
      POST /delete                     {channel_id, message_id}
    """

    def __init__(self, config: dict, bus: Bus) -> None:
        self.config = config
        self.bus = bus
        self.transport = bus.transport
        self._httpd = None

    def start(self) -> bool:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send_json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                if not length:
                    return {}
                raw = self.rfile.read(length)
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}

            def do_GET(self):
                path = self.path.split("?")[0]

                if path == "/health":
                    return self._send_json(200, {"status": "ok"})

                if path == "/stats":
                    return self._send_json(200, api.transport.snapshot())

                if path == "/guilds":
                    try:
                        guilds = api.transport.call(api._guilds())
                    except DiscordTransportError as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"guilds": guilds})

                if path.startswith("/channels/"):
                    guild_id = path[len("/channels/"):]
                    try:
                        channels = api.transport.call(api._channels(int(guild_id)))
                    except (DiscordTransportError, ValueError) as e:
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"channels": channels})

                return self._send_json(404, {"error": "нет такого пути"})

            def do_POST(self):
                path = self.path.split("?")[0]
                body = self._body()

                try:
                    if path == "/send":
                        channel_id = body.get("channel_id")
                        if channel_id is None:
                            return self._send_json(400, {"error": "нужен channel_id"})
                        result = api.transport.send(
                            int(channel_id),
                            body.get("content"),
                            reply_to=body.get("reply_to"),
                        )
                        return self._send_json(200, result)

                    if path == "/send_webhook":
                        channel_id = body.get("channel_id")
                        if channel_id is None:
                            return self._send_json(400, {"error": "нужен channel_id"})
                        result = api.transport.send_webhook(
                            int(channel_id),
                            body.get("content"),
                            username=body.get("username"),
                            avatar_url=body.get("avatar_url"),
                            files=body.get("files"),
                        )
                        return self._send_json(200, result)

                    if path == "/edit":
                        if body.get("channel_id") is None or body.get("message_id") is None:
                            return self._send_json(400, {"error": "нужны channel_id и message_id"})
                        result = api.transport.edit(
                            int(body["channel_id"]),
                            int(body["message_id"]),
                            body.get("content") or "",
                        )
                        return self._send_json(200, result)

                    if path == "/delete":
                        if body.get("channel_id") is None or body.get("message_id") is None:
                            return self._send_json(400, {"error": "нужны channel_id и message_id"})
                        result = api.transport.delete(
                            int(body["channel_id"]),
                            int(body["message_id"]),
                        )
                        return self._send_json(200, result)

                except DiscordTransportError as e:
                    return self._send_json(400, {"error": str(e)})

                return self._send_json(404, {"error": "нет такого пути"})

        try:
            self._httpd = ThreadingHTTPServer((self.config["host"], self.config["port"]), Handler)
        except OSError as e:
            log(f"не удалось занять порт {self.config['port']}: {e}")
            return False

        self._httpd.daemon_threads = True
        threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
            name="collibri-ds-web",
        ).start()
        log(f"HTTP слушает {self.config['host']}:{self.config['port']}")
        return True

    async def _guilds(self) -> list[dict]:
        return [
            {
                "id": guild.id,
                "name": guild.name,
                "member_count": guild.member_count,
            }
            for guild in self.transport.client.guilds
        ]

    async def _channels(self, guild_id: int) -> list[dict]:
        guild = self.transport.client.get_guild(guild_id)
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

    def stop(self) -> None:
        if self._httpd is None:
            return
        try:
            self._httpd.shutdown()
        except Exception:
            pass
        try:
            self._httpd.server_close()
        except Exception:
            pass
        self._httpd = None


# ============================================================
# ЗАПУСК
# ============================================================

def main() -> int:
    bus = None

    def publish_update(payload: dict) -> None:
        if bus is not None:
            bus.publish_update(payload)

    try:
        transport = load_transport(publish_update)
    except RuntimeError as e:
        log(f"не запускаюсь: {e}")
        return EXIT_FAILED

    bus = Bus(transport)

    stop = threading.Event()

    def handle_signal(signum, frame):
        log(f"сигнал {signum} — останавливаюсь")
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            pass

    web = HttpApi(_web_config(), bus)
    web.start()

    transport.start()

    # Ждём готовности (движок подключён) не дольше 60 с.
    for _ in range(60):
        if transport.client.is_ready():
            break
        time.sleep(1)

    log("транспорт запущен")

    try:
        while not stop.is_set():
            bus.poll_commands()
            stop.wait(EVENTS_INTERVAL)
    except KeyboardInterrupt:
        log("прервано с клавиатуры")
    finally:
        transport.stop()
        web.stop()

    log("остановлен штатно")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
