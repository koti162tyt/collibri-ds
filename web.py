"""
Веб-интерфейс модуля collibri-ds.

Работает по правилам раннера: модуль не открывает порт наружу. Панель
выдаёт локальный порт (PANEL_MODULE_PORT) и проксирует к нему запросы по
адресу /m/<ключ>/... (модуль при этом отвечает на корневые пути /send и т.д.).

Сервер живёт в отдельном потоке и не блокирует клиент Discord.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# Порт для автономного запуска, когда панели нет.
DEFAULT_WEB_PORT = int(os.getenv("DISCORD_WEB_PORT") or 8091)


def log(message: str) -> None:
    print(f"[collibri-ds] {message}", flush=True)


def web_config() -> dict:
    """Настройки веб-сервера из окружения.

    Под панелью порт даёт PANEL_MODULE_PORT; автономно — DISCORD_WEB_PORT
    или 8091, чтобы HTTP-методы можно было проверить без панели.
    """
    raw_port = (os.getenv("PANEL_MODULE_PORT") or "").strip()
    port = int(raw_port) if raw_port.isdigit() else DEFAULT_WEB_PORT

    return {
        "host": (os.getenv("PANEL_MODULE_HOST") or "127.0.0.1").strip(),
        "port": port,
        "key": (os.getenv("PANEL_MODULE_KEY") or "").strip(),
        "public_path": (os.getenv("PANEL_PUBLIC_PATH") or "").strip() or "/",
    }


class WebServer:
    """
    HTTP API транспорта Discord на стандартной библиотеке.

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

    def __init__(self, config: dict, bus) -> None:
        self.config = config
        self.bus = bus
        self.transport = bus.transport
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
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
                path = urlparse(self.path).path

                if path == "/health":
                    return self._send_json(200, {"status": "ok"})

                if path == "/stats":
                    return self._send_json(200, api.transport.snapshot())

                if path == "/guilds":
                    try:
                        guilds = api.transport.guilds()
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"guilds": guilds})

                if path.startswith("/channels/"):
                    guild_id = path[len("/channels/"):]
                    try:
                        channels = api.transport.channels(int(guild_id))
                    except Exception as e:  # noqa: BLE001
                        return self._send_json(400, {"error": str(e)})
                    return self._send_json(200, {"channels": channels})

                return self._send_json(404, {"error": "нет такого пути"})

            def do_POST(self):
                path = urlparse(self.path).path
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

                except Exception as e:  # noqa: BLE001
                    return self._send_json(400, {"error": str(e)})

                return self._send_json(404, {"error": "нет такого пути"})

        try:
            self._httpd = ThreadingHTTPServer((self.config["host"], self.config["port"]), Handler)
        except OSError as e:
            log(f"не удалось занять порт {self.config['port']}: {e}")
            return False

        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            daemon=True,
            name="collibri-ds-web",
        )
        self._thread.start()
        log(f"HTTP слушает {self.config['host']}:{self.config['port']}")
        return True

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
