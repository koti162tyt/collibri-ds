"""
Хранилище интеракций и ответы на них.

Discord присылает интеракцию (слэш-команда, кнопка, селект, модалка,
автозаполнение) один раз. Транспорт сохраняет объект Interaction в памяти
процесса и отдаёт событие discord.interaction в шину. Соседний модуль
решает, что делать, и отвечает HTTP-методом /interaction/<id>/...
Discord даёт на ответ 3 секунды, а на followup — 15 минут; объект живёт в
памяти до истечения TTL (по умолчанию 15 минут), перезапуск транспорта
открытые интеракции теряет.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from discord import app_commands

from components import build_modal, message_kwargs

# Сколько живёт интеракция в памяти (Discord даёт 15 минут на followup).
DEFAULT_INTERACTION_TTL = 15 * 60.0


class InteractionError(RuntimeError):
    """Интеракция не найдена, истекла или ответ уже давался."""


class InteractionStore:
    """Интеракции в памяти: id → (объект Interaction, время истечения)."""

    def __init__(self, ttl: float = DEFAULT_INTERACTION_TTL) -> None:
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._items: dict[str, tuple[Any, float]] = {}

    def add(self, interaction: Any) -> None:
        key = str(getattr(interaction, "id", ""))
        if not key:
            return
        with self._lock:
            self._items[key] = (interaction, time.monotonic() + self.ttl)
            self._purge_locked()

    def get(self, interaction_id: Any) -> Any:
        key = str(interaction_id)
        with self._lock:
            self._purge_locked()
            item = self._items.get(key)
        if item is None:
            raise InteractionError(f"интеракция {key} не найдена или истекла")
        return item[0]

    def discard(self, interaction_id: Any) -> None:
        with self._lock:
            self._items.pop(str(interaction_id), None)

    def snapshot(self) -> dict:
        with self._lock:
            self._purge_locked()
            return {"size": len(self._items), "ttl": self.ttl, "ids": sorted(self._items)}

    def _purge_locked(self) -> None:
        now = time.monotonic()
        expired = [key for key, (_, expires_at) in self._items.items() if expires_at <= now]
        for key in expired:
            self._items.pop(key, None)


class InteractionResponder:
    """Ответы на интеракции: вызываются в loop discord.py через transport.call."""

    def __init__(self, store: InteractionStore) -> None:
        self.store = store

    # ---------- низкоуровневые ----------

    async def _respond(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        kwargs = message_kwargs(body)
        if body.get("ephemeral"):
            kwargs["ephemeral"] = True
        if body.get("tts"):
            kwargs["tts"] = True
        response = await interaction.response.send_message(**kwargs)
        message_id = getattr(response, "message_id", None)
        return {"ok": True, "message_id": message_id, "interaction_id": int(interaction.id)}

    async def _defer(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        await interaction.response.defer(
            ephemeral=bool(body.get("ephemeral", False)),
            thinking=bool(body.get("thinking", False)),
        )
        return {"ok": True, "interaction_id": int(interaction.id)}

    async def _edit_response(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        kwargs = message_kwargs(body, edit=True)
        await interaction.response.edit_message(**kwargs)
        return {"ok": True, "interaction_id": int(interaction.id)}

    async def _followup(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        kwargs = message_kwargs(body)
        if body.get("ephemeral"):
            kwargs["ephemeral"] = True
        if body.get("tts"):
            kwargs["tts"] = True
        message = await interaction.followup.send(**kwargs)
        return {
            "ok": True,
            "message_id": getattr(message, "id", None),
            "interaction_id": int(interaction.id),
        }

    async def _edit_original(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        kwargs = message_kwargs(body, edit=True)
        message = await interaction.edit_original_response(**kwargs)
        return {
            "ok": True,
            "message_id": getattr(message, "id", None),
            "interaction_id": int(interaction.id),
        }

    async def _delete_original(self, interaction_id: Any) -> dict:
        interaction = self.store.get(interaction_id)
        await interaction.delete_original_response()
        return {"ok": True, "interaction_id": int(interaction.id)}

    async def _modal(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        spec = body.get("modal") if isinstance(body.get("modal"), dict) else body
        modal = build_modal(spec)
        await interaction.response.send_modal(modal)
        return {"ok": True, "interaction_id": int(interaction.id)}

    async def _autocomplete(self, interaction_id: Any, body: dict) -> dict:
        interaction = self.store.get(interaction_id)
        choices = []
        for item in body.get("choices") or []:
            if isinstance(item, dict):
                choices.append(app_commands.Choice(
                    name=str(item.get("name", item.get("value", ""))),
                    value=item.get("value", item.get("name", "")),
                ))
            else:
                choices.append(app_commands.Choice(name=str(item), value=item))
        await interaction.response.autocomplete(choices)
        return {"ok": True, "interaction_id": int(interaction.id)}

    async def _original(self, interaction_id: Any) -> dict:
        interaction = self.store.get(interaction_id)
        message = await interaction.original_response()
        from normalize import normalize_message

        return {"ok": True, "message": normalize_message(message)}

    # ---------- синхронные обёртки (вызываются через transport.call) ----------

    def respond(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._respond(interaction_id, body))

    def defer(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._defer(interaction_id, body))

    def edit_response(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._edit_response(interaction_id, body))

    def followup(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._followup(interaction_id, body))

    def edit_original(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._edit_original(interaction_id, body))

    def delete_original(self, transport, interaction_id: Any) -> dict:
        return transport.call(self._delete_original(interaction_id))

    def modal(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._modal(interaction_id, body))

    def autocomplete(self, transport, interaction_id: Any, body: dict) -> dict:
        return transport.call(self._autocomplete(interaction_id, body))

    def original(self, transport, interaction_id: Any) -> dict:
        return transport.call(self._original(interaction_id))
