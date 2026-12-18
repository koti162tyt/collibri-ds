"""Офлайн-проверки Discord-транспорта для CI.

Ничего не качает и не ходит в сеть: Discord подменяется заглушками.
Проверяются разбор окружения, StateStore, шина, HTTP-маршруты web.py,
клиентский хелпер transport_client.py и штатный выход --once.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


from worker import DiscordTransport, StateStore, load_transport  # noqa: E402


def test_state() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="ds-ci-"))
    st = StateStore(tmp / "state.json")
    st.set("link_cursor", 7)
    check("StateStore переживает перезапуск", StateStore(tmp / "state.json").get("link_cursor") == 7)


def test_load() -> None:
    try:
        load_transport(lambda p: None, environ={})
        check("без токена — ошибка", False)
    except RuntimeError as e:
        check("без токена — ошибка", "DISCORD_TOKEN_MAIN" in str(e), str(e))

    tr = load_transport(
        lambda p: None,
        environ={
            "DISCORD_TOKEN_MAIN": "x",
            "DISCORD_WEBHOOK_NAME": "hook",
            "DISCORD_INCLUDE_BOTS": "true",
        },
    )
    check("настройки из окружения", tr.webhook_name == "hook" and tr.include_bots and not tr.include_webhooks)


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def snapshot(self) -> dict:
        return {"messages": 1, "ready": True}

    def guilds(self) -> list[dict]:
        return [{"id": 1, "name": "g"}]

    def channels(self, guild_id: int) -> list[dict]:
        return [{"id": 2, "name": "c"}]

    def send(self, channel_id, content, reply_to=None):
        self.sent.append(("send", channel_id, content))
        return {"ok": True, "message_id": 9}

    def send_webhook(self, channel_id, content, **kwargs):
        self.sent.append(("webhook", channel_id, content))
        return {"ok": True, "message_id": 10}

    def edit(self, channel_id, message_id, content):
        self.sent.append(("edit", channel_id, message_id, content))
        return {"ok": True}

    def delete(self, channel_id, message_id):
        self.sent.append(("delete", channel_id, message_id))
        return {"ok": True}


class FakeLink:
    available = True

    def __init__(self) -> None:
        self.published: list[tuple] = []
        self.calls = 0

    def publish(self, topic, payload) -> None:
        self.published.append((topic, payload))

    def events(self, since=0, topics=None, limit=100) -> dict:
        self.calls += 1
        if self.calls == 1:
            return {
                "events": [{"payload": {"channel_id": 3, "content": "привет"}}],
                "cursor": 5,
                "dropped": False,
            }
        return {"events": [], "cursor": 5, "dropped": False}


def test_bus() -> None:
    fake_link = FakeLink()
    mod = types.ModuleType("link")
    mod.Link = lambda: fake_link
    old = sys.modules.get("link")
    sys.modules["link"] = mod
    try:
        import bot as bmod
        from worker import StateStore as SS

        tmp = Path(tempfile.mkdtemp(prefix="ds-ci-"))
        fake = FakeTransport()
        bus = bmod.Bus(fake, SS(tmp / "state.json"))
        check("шина доступна", bus.available)
        bus.poll_commands()
        check("команда discord.send выполнена", ("send", 3, "привет") in fake.sent, str(fake.sent))
        check("курсор шины сохранён", SS(tmp / "state.json").get("link_cursor") == 5)
        bus.publish_update({"a": 1})
        check("событие discord.update опубликовано",
              bool(fake_link.published) and fake_link.published[0][0] == "discord.update")

        from web import WebServer, web_config

        os.environ["PANEL_MODULE_PORT"] = "18096"
        os.environ["PANEL_MODULE_HOST"] = "127.0.0.1"
        srv = WebServer(web_config(), bus)
        if not srv.start():
            check("web: сервер поднялся", False)
            return
        time.sleep(0.2)

        def get(path):
            with urllib.request.urlopen("http://127.0.0.1:18096" + path, timeout=3) as r:
                return json.loads(r.read().decode())

        def post(path, body):
            req = urllib.request.Request(
                "http://127.0.0.1:18096" + path,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                return json.loads(r.read().decode())

        try:
            check("web: /health", get("/health") == {"status": "ok"})
            check("web: /guilds", get("/guilds")["guilds"][0]["id"] == 1)
            check("web: /channels", get("/channels/1")["channels"][0]["id"] == 2)
            check("web: /send", post("/send", {"channel_id": 3, "content": "x"})["message_id"] == 9)
            check("web: /send_webhook", post("/send_webhook", {"channel_id": 3, "content": "x"})["message_id"] == 10)
            check("web: /edit", post("/edit", {"channel_id": 3, "message_id": 9, "content": "y"})["ok"] is True)
            check("web: /delete", post("/delete", {"channel_id": 3, "message_id": 9})["ok"] is True)
        finally:
            srv.stop()
    finally:
        if old is None:
            sys.modules.pop("link", None)
        else:
            sys.modules["link"] = old


def test_client() -> None:
    import transport_client as tc

    class Resp:
        def __init__(self, status: int, payload: dict) -> None:
            self.status = status
            self._payload = payload

        def ok(self) -> bool:
            return 200 <= self.status < 300

        def json(self) -> dict:
            return self._payload

        def text(self) -> str:
            return str(self._payload)

    class L:
        def call(self, key, path, method="GET", body=None):
            routes = {
                "/send": {"ok": True},
                "/send_webhook": {"ok": True},
                "/edit": {"ok": True},
                "/delete": {"ok": True},
                "/guilds": {"guilds": [{"id": 1}]},
                "/channels/1": {"channels": [{"id": 2}]},
            }
            return Resp(200, routes.get(path, {"error": "нет"}))

        def events(self, since=0, topics=None, limit=100):
            return {"events": [], "cursor": since, "topics": topics}

    ds = tc.DiscordClient(L())
    check("клиент: send", ds.send(1, "hi")["ok"] is True)
    check("клиент: send_webhook", ds.send_webhook(1, "hi", username="u")["ok"] is True)
    check("клиент: edit", ds.edit(1, 2, "c")["ok"] is True)
    check("клиент: delete", ds.delete(1, 2)["ok"] is True)
    check("клиент: guilds", ds.guilds() == [{"id": 1}])
    check("клиент: channels", ds.channels(1) == [{"id": 2}])
    check("клиент: watch_updates", ds.watch_updates(0)["topics"] == ["discord.update"])


def test_once() -> None:
    import bot as bmod
    import worker as wmod

    class FakeClient:
        def is_ready(self) -> bool:
            return True

        def is_closed(self) -> bool:
            return False

    class FakeTr:
        def __init__(self, publish=None) -> None:
            self.client = FakeClient()

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def snapshot(self) -> dict:
            return {}

    tmp = Path(tempfile.mkdtemp(prefix="ds-ci-"))
    old_load = wmod.load_transport
    old_data = wmod.DATA_DIR
    old_state = wmod.STATE_FILE
    try:
        wmod.load_transport = lambda publish, environ=None: FakeTr(publish)
        bmod.load_transport = wmod.load_transport
        wmod.DATA_DIR = tmp
        wmod.STATE_FILE = tmp / "state.json"
        os.environ["PANEL_MODULE_PORT"] = "18097"
        argv = sys.argv
        sys.argv = ["bot.py", "--once"]
        try:
            code = bmod.main()
        finally:
            sys.argv = argv
        check("bot.py --once возвращает 0", code == 0, str(code))
    finally:
        wmod.load_transport = old_load
        wmod.DATA_DIR = old_data
        wmod.STATE_FILE = old_state


if __name__ == "__main__":
    test_state()
    test_load()
    test_bus()
    test_client()
    test_once()

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        sys.exit(1)
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
