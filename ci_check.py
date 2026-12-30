"""Офлайн-проверки Discord-транспорта для CI.

Ничего не качает и не ходит в сеть: Discord подменяется заглушками.
Проверяются разбор окружения, StateStore, шина, HTTP-маршруты web.py,
компоненты/команды/интеракции, нормализация событий, клиентский хелпер
transport_client.py и штатный выход --once.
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
from types import SimpleNamespace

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
    check("настройки из окружения",
          tr.webhook_name == "hook" and tr.include_bots and not tr.include_webhooks)


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def snapshot(self) -> dict:
        return {"messages": 1, "ready": True}

    def guilds(self) -> list[dict]:
        return [{"id": 1, "name": "g"}]

    def channels(self, guild_id: int) -> list[dict]:
        return [{"id": 2, "name": "c"}]

    def send(self, channel_id, content, reply_to=None, body=None):
        self.sent.append(("send", channel_id, content))
        return {"ok": True, "message_id": 9}

    def send_webhook(self, channel_id, content, username=None, avatar_url=None,
                     files=None, body=None):
        self.sent.append(("webhook", channel_id, content))
        return {"ok": True, "message_id": 10}

    def edit(self, channel_id, message_id, content=None, body=None):
        self.sent.append(("edit", channel_id, message_id, content))
        return {"ok": True}

    def delete(self, channel_id, message_id, body=None):
        self.sent.append(("delete", channel_id, message_id))
        return {"ok": True}

    def guild_info(self, guild_id):
        return {"id": guild_id, "name": "g"}

    def guild_roles(self, guild_id):
        return []

    def user(self, user_id):
        return {"id": user_id}

    def members(self, guild_id, role_id=None, limit=1000):
        return [{"id": 10}]

    def member(self, guild_id, user_id):
        return {"id": user_id}

    def set_member_roles(self, guild_id, user_id, add=None, remove=None, reason=None):
        return {"id": user_id, "role_ids": add or []}

    def voice_channels(self, guild_id):
        return [{"id": 3, "type": "voice"}]

    def channel_get(self, channel_id):
        return {"id": channel_id}

    def channel_message(self, channel_id, message_id):
        return {"message_id": message_id, "content": "x"}

    def download_attachment(self, attachment_id):
        return {"attachment_id": attachment_id, "local_path": "x"}

    def respond(self, interaction_id, body):
        return {"ok": True, "interaction_id": interaction_id}

    def defer(self, interaction_id, body):
        return {"ok": True}

    def edit_response(self, interaction_id, body):
        return {"ok": True}

    def followup(self, interaction_id, body):
        return {"ok": True}

    def edit_original(self, interaction_id, body):
        return {"ok": True}

    def delete_original(self, interaction_id):
        return {"ok": True}

    def interaction_modal(self, interaction_id, body):
        return {"ok": True}

    def interaction_autocomplete(self, interaction_id, body):
        return {"ok": True}

    def interaction_original(self, interaction_id):
        return {"message": {}}

    def list_commands(self, guild_id=None):
        return [{"name": "test", "type": "command"}]

    def register_commands(self, body):
        return {"ok": True, "synced": [{"name": "test"}]}

    def remove_command(self, body):
        return {"ok": True}

    def sync_commands(self, body):
        return {"ok": True}

    def clear_commands(self, body):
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
                "events": [{"topic": "discord.send", "payload": {"channel_id": 3, "content": "привет"}}],
                "cursor": 5,
                "dropped": False,
            }
        if self.calls == 2:
            return {
                "events": [
                    {"topic": "discord.command.register",
                     "payload": {"command": {"name": "test", "description": "d"}}},
                ],
                "cursor": 6,
                "dropped": False,
            }
        return {"events": [], "cursor": 6, "dropped": False}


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
        bus.poll_commands()
        check("событие discord.command.register выполнено",
              SS(tmp / "state.json").get("link_cursor") == 6)
        bus.publish_update({"a": 1})
        check("событие discord.update опубликовано",
              bool(fake_link.published) and fake_link.published[0][0] == "discord.update")
        bus.publish_update({"a": 1}, "interaction")
        check("интеракция идёт в discord.interaction",
              fake_link.published[-1][0] == "discord.interaction")

        from web import WebServer, web_config

        os.environ["PANEL_MODULE_PORT"] = "18096"
        os.environ["PANEL_MODULE_HOST"] = "127.0.0.1"
        srv = WebServer(web_config(), bus)
        if not srv.start():
            check("web: сервер поднялся", False)
            return
        time.sleep(0.2)

        def request(path, method="GET", body=None):
            data = None
            headers = {}
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                "http://127.0.0.1:18096" + path, data=data, headers=headers, method=method,
            )
            with urllib.request.urlopen(req, timeout=3) as r:
                return json.loads(r.read().decode())

        try:
            check("web: /health", request("/health") == {"status": "ok"})
            check("web: /guilds", request("/guilds")["guilds"][0]["id"] == 1)
            check("web: /channels", request("/channels/1")["channels"][0]["id"] == 2)
            check("web: /guild", request("/guild/1")["id"] == 1)
            check("web: /guild roles", request("/guild/1/roles")["roles"] == [])
            check("web: /guild members", request("/guild/1/members")["members"][0]["id"] == 10)
            check("web: /guild member", request("/guild/1/member/10")["member"]["id"] == 10)
            check("web: voice_channels", request("/guild/1/voice_channels")["channels"][0]["id"] == 3)
            check("web: /channel", request("/channel/2")["id"] == 2)
            check("web: /channel message", request("/channel/2/message/7")["message"]["message_id"] == 7)
            check("web: /attachment", request("/attachment/4")["attachment_id"] == 4)
            check("web: /send", request("/send", "POST", {"channel_id": 3, "content": "x"})["message_id"] == 9)
            check("web: /send_webhook",
                  request("/send_webhook", "POST", {"channel_id": 3, "content": "x"})["message_id"] == 10)
            check("web: /edit",
                  request("/edit", "POST", {"channel_id": 3, "message_id": 9, "content": "y"})["ok"] is True)
            check("web: /delete",
                  request("/delete", "POST", {"channel_id": 3, "message_id": 9})["ok"] is True)
            check("web: роли участника",
                  request("/guild/1/member/10/roles", "POST", {"add": [5]})["role_ids"] == [5])
            check("web: /interaction/respond",
                  request("/interaction/123/respond", "POST", {"content": "ok"})["ok"] is True)
            check("web: /interaction/defer",
                  request("/interaction/123/defer", "POST", {})["ok"] is True)
            check("web: /interaction/followup",
                  request("/interaction/123/followup", "POST", {"content": "ok"})["ok"] is True)
            check("web: /interaction/modal",
                  request("/interaction/123/modal", "POST", {"modal": {"title": "t"}})["ok"] is True)
            check("web: /commands GET", request("/commands")["commands"][0]["name"] == "test")
            check("web: /commands POST",
                  request("/commands", "POST", {"commands": [{"name": "test"}]})["synced"][0]["name"] == "test")
            check("web: /commands/sync", request("/commands/sync", "POST", {})["ok"] is True)
            check("web: DELETE /commands/<name>",
                  request("/commands/test", "DELETE")["ok"] is True)
        finally:
            srv.stop()
    finally:
        if old is None:
            sys.modules.pop("link", None)
        else:
            sys.modules["link"] = old


def test_components() -> None:
    import components as c

    view = c.build_view([
        {"type": "button", "label": "A", "custom_id": "a", "style": "success"},
        {"type": "select", "custom_id": "s", "options": [{"label": "X", "value": "x"}]},
    ])
    check("components: classic View", view is not None and len(view.children) == 2)

    layout = c.build_view([
        {"type": "container", "components": [
            {"type": "text_display", "content": "hi"},
            {"type": "action_row", "components": [{"type": "button", "label": "B", "custom_id": "b"}]},
            {"type": "separator"},
            {"type": "section", "components": ["text"],
             "accessory": {"type": "button", "label": "?", "custom_id": "q"}},
        ]},
    ])
    check("components: LayoutView", layout is not None and len(layout.to_components()) == 1)

    modal = c.build_modal({"title": "Form", "components": [
        {"type": "text_input", "label": "Name", "custom_id": "n"},
    ]})
    check("components: Modal", len(modal.children) == 1)

    kwargs = c.message_kwargs({"content": "x", "embeds": [{"title": "T"}]})
    check("components: embed", kwargs["embeds"][0].title == "T")

    import base64
    kwargs = c.message_kwargs({"files": [
        {"content_base64": base64.b64encode(b"abc").decode(), "filename": "a.txt"},
    ]})
    check("components: base64 file", kwargs["files"][0].filename == "a.txt")

    check("components: permissions list",
          c.parse_permissions(["administrator"]).administrator is True)
    overwrites = c.parse_overwrites({123: {"allow": ["view_channel"], "deny": ["connect"]}})
    check("components: overwrites", 123 == next(iter(overwrites)).id)

    edit_kwargs = c.message_kwargs({"content": "new"}, edit=True)
    check("components: edit не трогает отсутствующие поля", set(edit_kwargs) == {"content"})

    try:
        c.build_view([{"type": "no_such_component"}])
        check("components: неизвестный тип — ошибка", False)
    except c.ComponentError:
        check("components: неизвестный тип — ошибка", True)


def test_commands() -> None:
    import discord
    from discord import app_commands
    import commands as cmdspec

    client = discord.Client(intents=discord.Intents.none())
    tree = cmdspec.RemoteCommandTree(client)
    command = cmdspec.build_command({
        "name": "test",
        "description": "desc",
        "options": [
            {"name": "word", "description": "w", "type": "string", "required": True},
            {"name": "num", "description": "n", "type": "integer", "min_value": 0, "max_value": 10},
            {"name": "ch", "description": "c", "type": "channel", "channel_types": ["text", "voice"]},
        ],
    })
    payload = command.to_dict(tree)
    check("commands: имя и описание", payload["name"] == "test" and payload["description"] == "desc")
    check("commands: параметры", [o["name"] for o in payload["options"]] == ["word", "num", "ch"])
    check("commands: типы параметров", [o["type"] for o in payload["options"]] == [3, 4, 7])
    tree.add_command(command)
    check("commands: команда в дереве", [c.name for c in tree.get_commands()] == ["test"])

    group = cmdspec.build_command({"name": "grp", "description": "g", "subcommands": [
        {"name": "sub", "description": "s",
         "options": [{"name": "x", "description": "x", "type": "string"}]},
    ]})
    tree.add_command(group)
    check("commands: группа", isinstance(group, app_commands.Group) and group.name == "grp")
    check("commands: дерево с группой",
          sorted(c.name for c in tree.get_commands()) == ["grp", "test"])

    try:
        cmdspec.build_command({"description": "нет имени"})
        check("commands: без имени — ошибка", False)
    except cmdspec.CommandSpecError:
        check("commands: без имени — ошибка", True)

    summary = cmdspec.command_summary(command)
    check("commands: summary", summary["name"] == "test" and summary["options"] == ["word", "num", "ch"])


def test_interactions() -> None:
    import interactions as inter

    store = inter.InteractionStore(ttl=0.2)
    item = SimpleNamespace(id=123)
    store.add(item)
    check("interactions: объект найден", store.get(123) is item)
    time.sleep(0.25)
    try:
        store.get(123)
        check("interactions: TTL истекает", False)
    except inter.InteractionError:
        check("interactions: TTL истекает", True)

    store.add(SimpleNamespace(id=5))
    store.discard(5)
    try:
        store.get(5)
        check("interactions: discard", False)
    except inter.InteractionError:
        check("interactions: discard", True)


def test_normalize() -> None:
    import normalize as nz

    def obj(**kw):
        return SimpleNamespace(**kw)

    user = obj(id=1, name="u", display_name="U", bot=False, avatar_url=None, created_at=None)
    def display_avatar():  # pragma: no cover
        return obj(url="http://avatar")
    user.display_avatar = display_avatar()
    member = obj(
        id=2, name="m", display_name="M", bot=False, created_at=None,
        display_avatar=display_avatar(), roles=[obj(id=10, name="r")],
        guild=obj(id=99), nick=None, joined_at=None,
        guild_permissions=obj(value=8, administrator=True),
    )
    check("normalize: user", nz.user_info(user)["id"] == 1)
    member_data = nz.member_info(member)
    check("normalize: member roles", member_data["role_ids"] == [10] and member_data["administrator"])

    join = nz.normalize_member_join(member)
    check("normalize: member_join", join["kind"] == "member_join" and join["roles"] == [10])

    before = obj(id=2, name="m", display_name="M", bot=False, created_at=None,
                 display_avatar=display_avatar(), roles=[obj(id=10)],
                 guild=obj(id=99), nick=None, joined_at=None,
                 guild_permissions=obj(value=0, administrator=False))
    member_with_extra = obj(id=2, name="m", display_name="M", bot=False, created_at=None,
                            display_avatar=display_avatar(), roles=[obj(id=10), obj(id=11)],
                            guild=obj(id=99), nick=None, joined_at=None,
                            guild_permissions=obj(value=8, administrator=True))
    update = nz.normalize_member_update(before, member_with_extra)
    check("normalize: member_update роли",
          update["added_roles"] == [11] and update["removed_roles"] == [])

    channel = obj(id=5, name="c", type="text", category=obj(name="cat"), category_id=1,
                  guild=obj(id=99), parent_id=None, position=0, nsfw=False,
                  slowmode_delay=None, bitrate=None, user_limit=None, topic=None)
    channel_evt = nz.normalize_channel_event("guild_channel_delete", channel)
    check("normalize: канал", channel_evt["channel_id"] == 5 and channel_evt["kind"] == "guild_channel_delete")

    after = obj(channel=channel, mute=False, deaf=False, self_mute=False, self_deaf=False,
                self_stream=False, self_video=False, suppress=False, afk=False,
                requested_to_speak_at=None)
    voice = nz.normalize_voice_state(member, obj(channel=None), after)
    check("normalize: войс", voice["kind"] == "voice_state_update" and voice["channel_id"] == 5)

    reaction = obj(guild_id=1, channel_id=2, message_id=3, user_id=4, member=None,
                   emoji=obj(name="x", id=None, animated=False), message_author_id=9,
                   burst=False, event_type="REACTION_ADD")
    check("normalize: реакция", nz.normalize_raw_reaction(reaction, "reaction_add")["emoji"]["name"] == "x")

    data = {
        "name": "cmd", "id": 1, "options": [
            {"name": "word", "type": 3, "value": "hi"},
            {"name": "sub", "type": 1, "options": [{"name": "n", "type": 4, "value": 3}]},
        ],
    }
    interaction = obj(
        id=7, type=obj(name="application_command", value=2), data=data,
        user=member, guild=obj(id=99, name="G"), channel=channel, message=None,
        application_id=1, guild_id=99, channel_id=5, locale="ru", guild_locale=None,
        created_at=None, permissions=obj(value=8, administrator=True),
        app_permissions=obj(value=8),
    )
    payload = nz.normalize_interaction(interaction)
    check("normalize: interaction тип", payload["type"] == "slash" and payload["command_name"] == "cmd")
    check("normalize: interaction options",
          payload["options"][0]["name"] == "word" and payload["options"][1]["options"][0]["value"] == 3)
    check("normalize: interaction user", payload["user"]["administrator"] is True)

    component = obj(
        id=8, type=obj(name="component", value=3), data={"custom_id": "b", "component_type": 2, "values": []},
        user=member, guild=None, channel=None, message=obj(id=55, channel=None),
    )
    payload = nz.normalize_interaction(component)
    check("normalize: button", payload["type"] == "button" and payload["component"]["custom_id"] == "b")

    modal = obj(
        id=9, type=obj(name="modal_submit", value=5),
        data={"custom_id": "f", "components": [
            {"type": 1, "components": [{"type": 4, "custom_id": "name", "value": "Ivan"}]},
        ]},
        user=member, guild=None, channel=None, message=None,
    )
    payload = nz.normalize_interaction(modal)
    check("normalize: modal", payload["values"] == {"name": "Ivan"})

    auto = obj(
        id=10, type=obj(name="autocomplete", value=4),
        data={"name": "cmd", "options": [{"name": "q", "type": 3, "value": "a", "focused": True}]},
        user=member, guild=None, channel=None, message=None,
    )
    payload = nz.normalize_interaction(auto)
    check("normalize: autocomplete", payload["focused"]["name"] == "q")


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
            if method == "POST" and path == "/commands":
                return Resp(200, {"ok": True, "registered": [], "errors": [], "synced": []})
            if method == "POST" and path == "/channel":
                return Resp(200, {"id": 1})
            if method == "PATCH":
                return Resp(200, {"id": 1})
            routes = {
                "/send": {"ok": True},
                "/send_webhook": {"ok": True},
                "/edit": {"ok": True},
                "/delete": {"ok": True},
                "/guilds": {"guilds": [{"id": 1}]},
                "/channels/1": {"channels": [{"id": 2}]},
                "/guild/1": {"id": 1},
                "/guild/1/roles": {"roles": []},
                "/guild/1/member/5": {"member": {"id": 5}},
                "/guild/1/members?limit=10": {"members": [{"id": 5}]},
                "/guild/1/member/5/roles": {"member": {"id": 5}},
                "/user/5": {"user": {"id": 5}},
                "/channel/1": {"id": 1},
                "/guild/1/voice_channels": {"channels": []},
                "/channel/1/webhooks": {"webhooks": []},
                "/webhook/1": {"ok": True},
                "/attachment/1": {"attachment_id": 1},
                "/interaction/9/respond": {"ok": True},
                "/interaction/9/defer": {"ok": True},
                "/interaction/9/edit-response": {"ok": True},
                "/interaction/9/followup": {"ok": True},
                "/interaction/9/edit-original": {"ok": True},
                "/interaction/9/delete-original": {"ok": True},
                "/interaction/9/modal": {"ok": True},
                "/interaction/9/autocomplete": {"ok": True},
                "/interaction/9/original": {"message": {}},
                "/commands": {"commands": [{"name": "test"}]},
                "/commands/sync": {"ok": True},
                "/commands/test": {"ok": True},
                "/channel/1/message/2": {"message": {"message_id": 2}},
            }
            if path in routes:
                return Resp(200, routes[path])
            if method == "POST" and path == "/commands":
                return Resp(200, {"ok": True})
            return Resp(404, {"error": "нет"})

        def events(self, since=0, topics=None, limit=100):
            return {"events": [], "cursor": since, "topics": topics}

    ds = tc.DiscordClient(L())
    check("клиент: send", ds.send(1, "hi")["ok"] is True)
    check("клиент: send_webhook", ds.send_webhook(1, "hi", username="u")["ok"] is True)
    check("клиент: edit", ds.edit(1, 2, "c")["ok"] is True)
    check("клиент: edit с webhook: true", ds.edit(1, 2, "c", webhook=True)["ok"] is True)
    check("клиент: edit с webhook_id", ds.edit(1, 2, "c", webhook_id=500)["ok"] is True)
    check("клиент: delete", ds.delete(1, 2)["ok"] is True)
    check("клиент: delete с webhook: true", ds.delete(1, 2, webhook=True)["ok"] is True)
    check("клиент: fetch_message", ds.fetch_message(1, 2)["message_id"] == 2)
    check("клиент: guilds", ds.guilds() == [{"id": 1}])
    check("клиент: channels", ds.channels(1) == [{"id": 2}])
    check("клиент: guild", ds.guild(1)["id"] == 1)
    check("клиент: roles", ds.roles(1) == [])
    check("клиент: member", ds.member(1, 5)["id"] == 5)
    check("клиент: set_member_roles", ds.set_member_roles(1, 5, add=[9])["id"] == 5)
    check("клиент: user", ds.user(5)["id"] == 5)
    check("клиент: channel", ds.channel(1)["id"] == 1)
    check("клиент: voice_channels", ds.voice_channels(1) == [])
    check("клиент: webhooks", ds.webhooks(1) == [])
    check("клиент: send_webhook_by_id", ds.send_webhook_by_id(1, "hi")["ok"] is True)
    check("клиент: download_attachment", ds.download_attachment(1)["attachment_id"] == 1)
    check("клиент: interaction respond", ds.interaction_respond(9, content="ok")["ok"] is True)
    check("клиент: interaction defer", ds.interaction_defer(9)["ok"] is True)
    check("клиент: interaction edit", ds.interaction_edit_message(9, content="x")["ok"] is True)
    check("клиент: interaction followup", ds.interaction_followup(9, content="x")["ok"] is True)
    check("клиент: interaction edit original", ds.interaction_edit_original(9)["ok"] is True)
    check("клиент: interaction delete original", ds.interaction_delete_original(9)["ok"] is True)
    check("клиент: interaction modal", ds.interaction_modal(9, {"title": "t"})["ok"] is True)
    check("клиент: interaction autocomplete", ds.interaction_autocomplete(9, [])["ok"] is True)
    check("клиент: interaction original", ds.interaction_original(9) == {})
    check("клиент: register_commands", ds.register_commands([{"name": "test"}])["ok"] is True)
    check("клиент: list_commands", ds.list_commands()[0]["name"] == "test")
    check("клиент: remove_command", ds.remove_command("test")["ok"] is True)
    check("клиент: sync_commands", ds.sync_commands()["ok"] is True)
    check("клиент: watch_updates", ds.watch_updates(0)["topics"] == ["discord.update"])
    check("клиент: watch_interactions", ds.watch_interactions(0)["topics"] == ["discord.interaction"])

    class ErrLink(L):
        def call(self, *a, **k):
            return Resp(400, {"error": "bad"})

    try:
        tc.DiscordClient(ErrLink()).send(1, "x")
        check("клиент: ошибка поднимается", False)
    except tc.TransportError as e:
        check("клиент: ошибка поднимается", "bad" in str(e), str(e))


def test_webhook_edit_delete() -> None:
    """Правка/удаление сообщений бота и вебхука, ошибки 404/403."""
    import asyncio

    import discord

    import worker as wmod

    tmp = Path(tempfile.mkdtemp(prefix="ds-ci-"))
    tr = wmod.DiscordTransport("x", lambda p: None, webhook_name="collibri-bridge")
    tr.state = wmod.StateStore(tmp / "state.json") if hasattr(tr, "state") else None

    def http_error(cls, status: int):
        response = SimpleNamespace(status=status, reason="err")
        return cls(response, "err")

    class FakeWebhook:
        def __init__(self, hook_id: int = 500, name: str = "collibri-bridge") -> None:
            self.id = hook_id
            self.name = name
            self.calls: list[tuple] = []
            self.error = None

        async def edit_message(self, message_id, **kwargs):
            self.calls.append(("edit", message_id, kwargs))
            if self.error:
                raise self.error
            return SimpleNamespace(id=message_id)

        async def delete_message(self, message_id):
            self.calls.append(("delete", message_id))
            if self.error:
                raise self.error

    class FakeMessage:
        def __init__(self, message_id: int, webhook_id: int | None) -> None:
            self.id = message_id
            self.webhook_id = webhook_id
            self.edited = []

        async def edit(self, **kwargs):
            self.edited.append(kwargs)
            return SimpleNamespace(id=self.id)

        async def delete(self):
            self.deleted = True

    class FakeChannel:
        def __init__(self) -> None:
            self.id = 456
            self.hooks = [FakeWebhook()]
            self.messages: dict[int, FakeMessage] = {}
            self.fetch_error = None

        async def webhooks(self):
            return self.hooks

        async def fetch_message(self, message_id):
            if self.fetch_error:
                raise self.fetch_error
            message = self.messages.get(message_id)
            if message is None:
                raise http_error(discord.NotFound, 404)
            return message

    channel = FakeChannel()
    tr._channel = lambda channel_id: _async_value(channel)

    async def edit(message_id, content, body=None):
        return await tr._edit_message(456, message_id, content, body or {})

    async def delete(message_id, body=None):
        return await tr._delete_message(456, message_id, body or {})

    # сообщение бота: обычная правка и удаление
    bot_message = FakeMessage(10, None)
    channel.messages[10] = bot_message
    asyncio.run(edit(10, "новый"))
    check("вебхук-правка: сообщение бота правится через message.edit",
          bot_message.edited and bot_message.edited[0].get("content") == "новый",
          str(bot_message.edited))
    asyncio.run(delete(10))
    check("вебхук-удаление: сообщение бота удаляется через message.delete",
          getattr(bot_message, "deleted", False) is True)

    # сообщение вебхука: fetch_message нашёл его, но webhook_id выставлен
    hook_message = FakeMessage(11, webhook_id=500)
    channel.messages[11] = hook_message
    hook = channel.hooks[0]
    asyncio.run(edit(11, "через вебхук"))
    check("вебхук-правка: сообщение вебхука правится через webhook.edit_message",
          any(c[0] == "edit" and c[1] == 11 for c in hook.calls), str(hook.calls))
    asyncio.run(delete(11))
    check("вебхук-удаление: сообщение вебхука удаляется через webhook.delete_message",
          ("delete", 11) in hook.calls, str(hook.calls))

    # сообщения бота нет — автоопределение уходит в вебхук
    channel.messages.pop(12, None)
    asyncio.run(edit(12, "сообщение вебхука"))
    check("вебхук-правка: нет сообщения бота — правим как вебхук",
          any(c[0] == "edit" and c[1] == 12 for c in hook.calls), str(hook.calls))

    # явный флаг webhook: true — сразу вебхук, даже если сообщение бота есть
    bot_message2 = FakeMessage(13, None)
    channel.messages[13] = bot_message2
    before = len(hook.calls)
    asyncio.run(edit(13, "явно", {"webhook": True}))
    check("вебхук-правка: флаг webhook: true идёт в вебхук",
          len(hook.calls) == before + 1 and not bot_message2.edited, str(hook.calls))

    # ошибки: 404 — сообщение не найдено у вебхука, 403 — нет прав
    hook.error = http_error(discord.NotFound, 404)
    try:
        asyncio.run(edit(14, "x"))
        check("вебхук-правка: NotFound → ошибка", False)
    except wmod.DiscordTransportError as e:
        check("вебхук-правка: NotFound → ошибка", "не найдено" in str(e), str(e))

    hook.error = http_error(discord.Forbidden, 403)
    try:
        asyncio.run(delete(14))
        check("вебхук-удаление: Forbidden → ошибка", False)
    except wmod.DiscordTransportError as e:
        check("вебхук-удаление: Forbidden → ошибка", "нет права" in str(e), str(e))

    # вебхука с именем нет в канале — понятная ошибка
    channel.hooks = []
    hook.error = None
    try:
        asyncio.run(edit(14, "x"))
        check("вебхук не найден — ошибка", False)
    except wmod.DiscordTransportError as e:
        check("вебхук не найден — ошибка", "не найден" in str(e), str(e))

    # HTTP: /edit и /delete передают флаг webhook и возвращают правильные коды
    from web import WebServer, web_config

    class HandleTransport:
        def __init__(self) -> None:
            self.calls: list[tuple] = []
            self.error = None
            self.after: list[tuple] = []

        def edit(self, channel_id, message_id, content=None, body=None):
            self.calls.append(("edit", channel_id, message_id, body))
            if self.error:
                raise self.error
            return {"ok": True, "message_id": message_id}

        def delete(self, channel_id, message_id, body=None):
            self.calls.append(("delete", channel_id, message_id, body))
            if self.error:
                raise self.error
            return {"ok": True}

        def snapshot(self):
            return {}

    class HandleBus:
        transport = HandleTransport()

    os.environ["PANEL_MODULE_PORT"] = "18098"
    os.environ["PANEL_MODULE_HOST"] = "127.0.0.1"
    srv = WebServer(web_config(), HandleBus())
    if not srv.start():
        check("web онбординг: сервер поднялся", False)
        return
    time.sleep(0.15)

    def post(path, body):
        req = urllib.request.Request(
            "http://127.0.0.1:18098" + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read().decode())

    def status(path, body):
        try:
            post(path, body)
            return 200
        except urllib.error.HTTPError as e:
            return e.code

    try:
        check("web: /edit webhook: true",
              post("/edit", {"channel_id": 1, "message_id": 2, "content": "x", "webhook": True})["ok"] is True
              and HandleBus.transport.calls[-1][3].get("webhook") is True,
              str(HandleBus.transport.calls))
        check("web: /delete webhook: true",
              post("/delete", {"channel_id": 1, "message_id": 2, "webhook": True})["ok"] is True
              and HandleBus.transport.calls[-1][3].get("webhook") is True,
              str(HandleBus.transport.calls))
        HandleBus.transport.error = wmod.DiscordTransportError("сообщение 2 не найдено у вебхука")
        check("web: 404 при NotFound", status("/edit", {"channel_id": 1, "message_id": 2}) == 404)
        HandleBus.transport.error = wmod.DiscordTransportError("нет права править сообщение 2 вебхуком")
        check("web: 403 при Forbidden", status("/delete", {"channel_id": 1, "message_id": 2}) == 403)
    finally:
        srv.stop()


def _async_value(value):
    """Корутина, возвращающая значение (заглушка для async _channel)."""
    async def coro():
        return value
    return coro()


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
        wmod.load_transport = lambda publish, environ=None, interaction_publish=None: FakeTr(publish)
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
    test_components()
    test_commands()
    test_interactions()
    test_normalize()
    test_client()
    test_webhook_edit_delete()
    test_once()

    print()
    if failures:
        print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
        sys.exit(1)
    print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
