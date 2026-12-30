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
from urllib.parse import parse_qs, urlparse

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
      GET    /health
      GET    /stats
      GET    /guilds
      GET    /channels/<guild_id>
      GET    /guild/<guild_id>
      GET    /guild/<guild_id>/roles
      GET    /guild/<guild_id>/member/<user_id>
      GET    /guild/<guild_id>/members?role=<role_id>&limit=<n>
      GET    /guild/<guild_id>/voice_channels
      GET    /user/<user_id>
      GET    /channel/<channel_id>
      GET    /channel/<channel_id>/webhooks
      GET    /channel/<channel_id>/message/<message_id>
      GET    /attachment/<attachment_id>
      GET    /interaction/<id>/original
      GET    /commands?guild_id=<id>
      POST   /send                 {channel_id, content?, reply_to?, ...}
      POST   /send_webhook         {channel_id, content?, username?, avatar_url?, files?, ...}
      POST   /edit                 {channel_id, message_id, content?, ...}
      POST   /delete               {channel_id, message_id}
      POST   /guild/<guild_id>/member/<user_id>/roles  {add, remove, reason}
      POST   /channel              {guild_id, name, type?, ...} — создать канал
      POST   /channel/<id>/message/<msg_id> — fetch_message (дубль GET)
      PATCH  /channel/<id>         {name?, topic?, overwrites?, ...} — изменить канал
      POST   /webhook/<id>         {content, username?, ...} — отправить вебхуком
      POST   /interaction/<id>/respond
      POST   /interaction/<id>/defer
      POST   /interaction/<id>/edit-response
      POST   /interaction/<id>/followup
      POST   /interaction/<id>/edit-original
      POST   /interaction/<id>/delete-original
      POST   /interaction/<id>/modal
      POST   /interaction/<id>/autocomplete
      POST   /commands             {commands, guild_id?, replace?, sync?}
      POST   /commands/sync        {guild_id?}
      DELETE /commands/<name>?guild_id=<id>
      DELETE /commands?guild_id=<id>
    """

    def __init__(self, config: dict, bus) -> None:
        self.config = config
        self.bus = bus
        self.transport = bus.transport
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _optional_id(value):
        """Число или None; нечисловая строка — None."""
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None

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
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    return {}
                return data if isinstance(data, dict) else {}

            def _query(self) -> dict:
                return {key: values[-1] for key, values in parse_qs(urlparse(self.path).query).items()}

            def _optional_id(self, value):
                if value is None:
                    return None
                text = str(value).strip()
                if not text:
                    return None
                try:
                    return int(text)
                except ValueError:
                    return text

            def _call(self, func, *args, **kwargs) -> None:
                try:
                    result = func(*args, **kwargs)
                except Exception as e:  # noqa: BLE001
                    message = str(e)
                    low = message.lower()
                    status = 400
                    if "нет доступа" in low or "forbidden" in low or "нет права" in low:
                        status = 403
                    elif "не найден" in low or "not found" in low or "не найдено" in low:
                        status = 404
                    return self._send_json(status, {"error": message})
                if isinstance(result, dict):
                    return self._send_json(200, result)
                return self._send_json(200, {"ok": True, "result": result})

            # ---------- GET ----------

            def do_GET(self):
                path = urlparse(self.path).path.rstrip("/") or "/"
                query = self._query()
                parts = [p for p in path.split("/") if p]

                if path == "/health":
                    return self._send_json(200, {"status": "ok"})
                if path == "/stats":
                    return self._send_json(200, api.transport.snapshot())
                if path == "/guilds":
                    return self._call(lambda: {"guilds": api.transport.guilds()})
                if path == "/commands":
                    guild_id = query.get("guild_id")
                    return self._call(lambda: {
                        "commands": api.transport.list_commands(int(guild_id) if guild_id else None)
                    })
                if path == "/channels" or path == "/channels/":
                    return self._send_json(404, {"error": "нет такого пути"})

                if len(parts) == 2 and parts[0] == "channels":
                    guild_id = api._optional_id(parts[1])
                    if isinstance(guild_id, int):
                        return self._call(lambda: {"channels": api.transport.channels(guild_id)})
                    return self._send_json(404, {"error": "нет такого пути"})

                if parts and parts[0] == "guild" and len(parts) >= 2:
                    guild_id = api._optional_id(parts[1])
                    if not isinstance(guild_id, int):
                        return self._send_json(404, {"error": "нет такого пути"})
                    if len(parts) == 2:
                        return self._call(lambda: api.transport.guild_info(guild_id))
                    if len(parts) == 3 and parts[2] == "roles":
                        return self._call(lambda: {"roles": api.transport.guild_roles(guild_id)})
                    if len(parts) == 3 and parts[2] == "voice_channels":
                        return self._call(lambda: {"channels": api.transport.voice_channels(guild_id)})
                    if len(parts) == 3 and parts[2] == "members":
                        role_id = api._optional_id(query.get("role"))
                        limit = api._optional_id(query.get("limit")) or 1000
                        return self._call(lambda: {
                            "members": api.transport.members(guild_id, role_id, int(limit))
                        })
                    if len(parts) == 4 and parts[2] == "member":
                        user_id = api._optional_id(parts[3])
                        if not isinstance(user_id, int):
                            return self._send_json(404, {"error": "нет такого пути"})
                        return self._call(lambda: {"member": api.transport.member(guild_id, user_id)})

                if parts and parts[0] == "user" and len(parts) == 2:
                    user_id = api._optional_id(parts[1])
                    if isinstance(user_id, int):
                        return self._call(lambda: {"user": api.transport.user(user_id)})

                if parts and parts[0] == "channel" and len(parts) == 2:
                    channel_id = api._optional_id(parts[1])
                    if isinstance(channel_id, int):
                        return self._call(lambda: api.transport.channel_get(channel_id))

                if parts and parts[0] == "channel" and len(parts) == 3 and parts[2] == "webhooks":
                    channel_id = api._optional_id(parts[1])
                    if isinstance(channel_id, int):
                        return self._call(lambda: {"webhooks": api.transport.channel_webhooks(channel_id)})

                if parts and parts[0] == "channel" and len(parts) == 4 and parts[2] == "message":
                    channel_id = api._optional_id(parts[1])
                    message_id = api._optional_id(parts[3])
                    if isinstance(channel_id, int) and isinstance(message_id, int):
                        return self._call(lambda: {
                            "message": api.transport.channel_message(channel_id, message_id)
                        })

                if parts and parts[0] == "attachment" and len(parts) == 2:
                    attachment_id = api._optional_id(parts[1])
                    if isinstance(attachment_id, int):
                        return self._call(lambda: api.transport.download_attachment(attachment_id))

                if parts and parts[0] == "interaction" and len(parts) == 3 and parts[2] == "original":
                    interaction_id = parts[1]
                    return self._call(lambda: api.transport.interaction_original(interaction_id))

                return self._send_json(404, {"error": "нет такого пути"})

            # ---------- DELETE ----------

            def do_DELETE(self):
                path = urlparse(self.path).path.rstrip("/") or "/"
                query = self._query()
                parts = [p for p in path.split("/") if p]
                guild_id = api._optional_id(query.get("guild_id"))
                body = {"guild_id": guild_id, "sync": True}

                if path == "/commands":
                    return self._call(lambda: api.transport.clear_commands(body))
                if len(parts) == 2 and parts[0] == "commands":
                    body["name"] = parts[1]
                    return self._call(lambda: api.transport.remove_command(body))

                return self._send_json(404, {"error": "нет такого пути"})

            # ---------- PATCH ----------

            def do_PATCH(self):
                path = urlparse(self.path).path.rstrip("/") or "/"
                parts = [p for p in path.split("/") if p]
                body = self._body()

                if len(parts) == 2 and parts[0] == "channel":
                    channel_id = api._optional_id(parts[1])
                    if isinstance(channel_id, int):
                        return self._call(lambda: api.transport.edit_channel(channel_id, body))

                return self._send_json(404, {"error": "нет такого пути"})

            # ---------- POST ----------

            def do_POST(self):
                path = urlparse(self.path).path.rstrip("/") or "/"
                parts = [p for p in path.split("/") if p]
                body = self._body()

                if path == "/send":
                    channel_id = api._optional_id(body.get("channel_id"))
                    if channel_id is None:
                        return self._send_json(400, {"error": "нужен channel_id"})
                    return self._call(lambda: api.transport.send(
                        int(channel_id), body.get("content"), reply_to=body.get("reply_to"), body=body,
                    ))

                if path == "/send_webhook":
                    channel_id = api._optional_id(body.get("channel_id"))
                    if channel_id is None:
                        return self._send_json(400, {"error": "нужен channel_id"})
                    return self._call(lambda: api.transport.send_webhook(
                        int(channel_id), body.get("content"),
                        username=body.get("username"),
                        avatar_url=body.get("avatar_url"),
                        files=body.get("files") if isinstance(body.get("files"), list) and body.get("files") and isinstance(body["files"][0], str) else None,
                        body=body,
                    ))

                if path == "/edit":
                    if body.get("channel_id") is None or body.get("message_id") is None:
                        return self._send_json(400, {"error": "нужны channel_id и message_id"})
                    return self._call(lambda: api.transport.edit(
                        int(body["channel_id"]), int(body["message_id"]),
                        body.get("content"), body=body,
                    ))

                if path == "/delete":
                    if body.get("channel_id") is None or body.get("message_id") is None:
                        return self._send_json(400, {"error": "нужны channel_id и message_id"})
                    return self._call(lambda: api.transport.delete(
                        int(body["channel_id"]), int(body["message_id"]), body=body,
                    ))

                # ----- каналы -----

                if path == "/channel":
                    return self._call(lambda: api.transport.create_channel(body))

                if len(parts) == 4 and parts[0] == "channel" and parts[2] == "message":
                    channel_id = api._optional_id(parts[1])
                    message_id = api._optional_id(parts[3])
                    if isinstance(channel_id, int) and isinstance(message_id, int):
                        return self._call(lambda: {
                            "message": api.transport.channel_message(channel_id, message_id)
                        })

                # ----- вебхук по id -----

                if len(parts) == 2 and parts[0] == "webhook":
                    webhook_id = api._optional_id(parts[1])
                    if isinstance(webhook_id, int):
                        return self._call(lambda: api.transport.webhook_send(webhook_id, body))

                # ----- роли участника -----

                if len(parts) == 5 and parts[0] == "guild" and parts[2] == "member" and parts[4] == "roles":
                    guild_id = api._optional_id(parts[1])
                    user_id = api._optional_id(parts[3])
                    if isinstance(guild_id, int) and isinstance(user_id, int):
                        return self._call(lambda: api.transport.set_member_roles(
                            guild_id, user_id,
                            add=body.get("add") or [], remove=body.get("remove") or [],
                            reason=body.get("reason"),
                        ))

                # ----- интеракции -----

                if len(parts) == 3 and parts[0] == "interaction":
                    interaction_id = parts[1]
                    action = parts[2]
                    handlers = {
                        "respond": lambda: api.transport.respond(interaction_id, body),
                        "defer": lambda: api.transport.defer(interaction_id, body),
                        "edit-response": lambda: api.transport.edit_response(interaction_id, body),
                        "followup": lambda: api.transport.followup(interaction_id, body),
                        "edit-original": lambda: api.transport.edit_original(interaction_id, body),
                        "delete-original": lambda: api.transport.delete_original(interaction_id),
                        "modal": lambda: api.transport.interaction_modal(interaction_id, body),
                        "autocomplete": lambda: api.transport.interaction_autocomplete(interaction_id, body),
                    }
                    handler = handlers.get(action)
                    if handler is not None:
                        return self._call(handler)

                # ----- команды -----

                if path == "/commands":
                    return self._call(lambda: api.transport.register_commands(body))

                if path == "/commands/sync":
                    return self._call(lambda: api.transport.sync_commands(body))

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
