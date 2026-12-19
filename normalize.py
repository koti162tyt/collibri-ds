"""
Нормализация объектов Discord в плоские словари для шины.

Здесь собраны все преобразования discord.py → JSON-совместимые структуры:
пользователи, участники, каналы, роли, сообщения, состояния войса,
интеракции и реакции. Worker не знает, какие поля нужны модулям, и отдаёт
широкий, но стабильный снимок.
"""

from __future__ import annotations

from typing import Any


def _attrs(value: Any, *names: str) -> Any:
    if value is None:
        return None
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return None


def user_info(user: Any) -> dict | None:
    if user is None:
        return None
    try:
        avatar = str(user.display_avatar.url) if getattr(user, "display_avatar", None) else None
    except Exception:
        avatar = None
    return {
        "id": user.id,
        "name": getattr(user, "name", None),
        "display_name": getattr(user, "display_name", None) or getattr(user, "name", None),
        "bot": bool(getattr(user, "bot", False)),
        "avatar_url": avatar,
        "created_at": user.created_at.isoformat() if getattr(user, "created_at", None) else None,
    }


def member_info(member: Any) -> dict | None:
    """Снимок участника: роли, права, ник, дата входа."""
    if member is None:
        return None
    data = user_info(member) or {"id": getattr(member, "id", None)}
    role_ids = [role.id for role in (getattr(member, "roles", None) or [])]
    data.update({
        "roles": role_ids,
        "role_ids": role_ids,
        "guild_id": getattr(getattr(member, "guild", None), "id", None),
        "nick": getattr(member, "nick", None),
        "joined_at": member.joined_at.isoformat() if getattr(member, "joined_at", None) else None,
    })
    permissions = getattr(member, "guild_permissions", None)
    if permissions is not None:
        data["guild_permissions"] = permissions.value
        data["administrator"] = bool(permissions.administrator)
    return data


def role_info(role: Any) -> dict:
    permissions = getattr(role, "permissions", None)
    color = getattr(role, "color", None)
    return {
        "id": role.id,
        "name": getattr(role, "name", None),
        "color": getattr(color, "value", color if isinstance(color, int) else None),
        "position": getattr(role, "position", None),
        "permissions": permissions.value if permissions is not None else None,
        "managed": bool(getattr(role, "managed", False)),
        "mentionable": bool(getattr(role, "mentionable", False)),
        "hoist": bool(getattr(role, "hoist", False)),
        "created_at": role.created_at.isoformat() if getattr(role, "created_at", None) else None,
    }


def channel_info(channel: Any) -> dict | None:
    if channel is None:
        return None
    guild = getattr(channel, "guild", None)
    category = getattr(channel, "category", None)
    return {
        "id": getattr(channel, "id", None),
        "name": getattr(channel, "name", None),
        "type": str(getattr(channel, "type", "unknown")),
        "type_value": getattr(getattr(channel, "type", None), "value", None),
        "category": getattr(category, "name", None),
        "category_id": getattr(channel, "category_id", None),
        "guild_id": getattr(guild, "id", None) if guild is not None else None,
        "parent_id": getattr(channel, "parent_id", None),
        "position": getattr(channel, "position", None),
        "nsfw": bool(getattr(channel, "nsfw", False)),
        "slowmode_delay": getattr(channel, "slowmode_delay", None),
        "bitrate": getattr(channel, "bitrate", None),
        "user_limit": getattr(channel, "user_limit", None),
        "topic": getattr(channel, "topic", None),
    }


def attachment_info(attachment: Any) -> dict:
    return {
        "id": getattr(attachment, "id", None),
        "filename": getattr(attachment, "filename", None),
        "size": getattr(attachment, "size", None),
        "url": getattr(attachment, "url", None),
        "proxy_url": getattr(attachment, "proxy_url", None),
        "content_type": getattr(attachment, "content_type", None),
        "width": getattr(attachment, "width", None),
        "height": getattr(attachment, "height", None),
    }


def embed_info(embed: Any) -> dict:
    try:
        return embed.to_dict()
    except Exception:
        return {
            "title": getattr(embed, "title", None),
            "description": getattr(embed, "description", None),
            "url": getattr(embed, "url", None),
        }


def normalize_message(message: Any, *, kind: str = "message", before: Any = None) -> dict:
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
        "channel_id": getattr(channel, "id", None),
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


def normalize_member_join(member: Any) -> dict:
    info = member_info(member) or {}
    return {
        "kind": "member_join",
        "guild_id": info.get("guild_id"),
        "member_id": info.get("id"),
        "user": user_info(member),
        "member": info,
        "roles": info.get("role_ids") or [],
        "display_name": info.get("display_name"),
        "avatar_url": info.get("avatar_url"),
        "joined_at": info.get("joined_at"),
        "created_at": info.get("created_at"),
    }


def normalize_member_update(before: Any, after: Any) -> dict:
    before_info = member_info(before) or {}
    after_info = member_info(after) or {}
    before_roles = set(before_info.get("role_ids") or [])
    after_roles = set(after_info.get("role_ids") or [])
    return {
        "kind": "member_update",
        "guild_id": after_info.get("guild_id"),
        "member_id": after_info.get("id"),
        "user": user_info(after),
        "member": after_info,
        "before": before_info,
        "roles": after_info.get("role_ids") or [],
        "before_roles": sorted(before_roles),
        "after_roles": sorted(after_roles),
        "added_roles": sorted(after_roles - before_roles),
        "removed_roles": sorted(before_roles - after_roles),
        "display_name": after_info.get("display_name"),
        "avatar_url": after_info.get("avatar_url"),
        "nick": after_info.get("nick"),
        "before_nick": before_info.get("nick"),
    }


def voice_state_info(state: Any) -> dict | None:
    if state is None:
        return None
    channel = getattr(state, "channel", None)
    return {
        "channel_id": getattr(channel, "id", None) if channel is not None else None,
        "channel": channel_info(channel) if channel is not None else None,
        "mute": bool(getattr(state, "mute", False)),
        "deaf": bool(getattr(state, "deaf", False)),
        "self_mute": bool(getattr(state, "self_mute", False)),
        "self_deaf": bool(getattr(state, "self_deaf", False)),
        "self_stream": bool(getattr(state, "self_stream", False)),
        "self_video": bool(getattr(state, "self_video", False)),
        "suppress": bool(getattr(state, "suppress", False)),
        "afk": bool(getattr(state, "afk", False)),
        "requested_to_speak_at": getattr(state, "requested_to_speak_at", None),
    }


def normalize_voice_state(member: Any, before: Any, after: Any) -> dict:
    info = member_info(member) or {}
    after_channel = getattr(after, "channel", None)
    before_channel = getattr(before, "channel", None)
    return {
        "kind": "voice_state_update",
        "guild_id": info.get("guild_id"),
        "member_id": info.get("id"),
        "user": user_info(member),
        "member": info,
        "channel_id": getattr(after_channel, "id", None) if after_channel is not None else None,
        "channel": channel_info(after_channel) if after_channel is not None else None,
        "before_channel_id": getattr(before_channel, "id", None) if before_channel is not None else None,
        "after_channel_id": getattr(after_channel, "id", None) if after_channel is not None else None,
        "before": voice_state_info(before),
        "after": voice_state_info(after),
    }


def normalize_channel_event(kind: str, channel: Any, *, before: Any = None) -> dict:
    info = channel_info(channel) or {}
    payload = {
        "kind": kind,
        "guild_id": info.get("guild_id"),
        "channel_id": info.get("id"),
        "channel": info,
        "name": info.get("name"),
        "type": info.get("type"),
    }
    if before is not None:
        payload["before"] = channel_info(before)
        payload["after"] = info
    return payload


def normalize_raw_reaction(event: Any, kind: str) -> dict:
    emoji = getattr(event, "emoji", None)
    member = getattr(event, "member", None)
    user = getattr(event, "user_id", None)
    if member is not None:
        user = getattr(member, "id", user)
    return {
        "kind": kind,
        "guild_id": getattr(event, "guild_id", None),
        "channel_id": getattr(event, "channel_id", None),
        "message_id": getattr(event, "message_id", None),
        "user_id": user,
        "user": user_info(member) if member is not None else {"id": user},
        "emoji": {
            "name": getattr(emoji, "name", None),
            "id": getattr(emoji, "id", None),
            "animated": bool(getattr(emoji, "animated", False)),
            "str": str(emoji) if emoji is not None else None,
        },
        "message_author_id": getattr(event, "message_author_id", None),
        "burst": bool(getattr(event, "burst", False)),
        "event_type": str(getattr(event, "event_type", "")),
    }


def normalize_options(options: Any) -> list[dict]:
    result = []
    for option in options or []:
        if not isinstance(option, dict):
            continue
        item = {
            "name": option.get("name"),
            "type": option.get("type"),
            "value": option.get("value"),
        }
        if option.get("options") is not None:
            item["options"] = normalize_options(option.get("options"))
        if option.get("focused"):
            item["focused"] = True
        result.append(item)
    return result


def option_values(options: Any) -> dict:
    result: dict[str, Any] = {}
    for option in options or []:
        if not isinstance(option, dict):
            continue
        if option.get("options") is not None:
            result.update(option_values(option.get("options")))
        elif "value" in option:
            result[option.get("name")] = option.get("value")
    return result


def _modal_fields(components: Any) -> tuple[list[dict], dict]:
    fields: list[dict] = []
    values: dict[str, Any] = {}

    def walk(items: Any) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == 1 and item.get("components") is not None:
                walk(item.get("components"))
                continue
            custom_id = item.get("custom_id")
            if custom_id is None:
                continue
            field = {
                "custom_id": custom_id,
                "type": kind,
                "value": item.get("value"),
                "values": item.get("values"),
            }
            fields.append(field)
            values[custom_id] = item.get("values") if item.get("values") is not None else item.get("value")

    walk(components)
    return fields, values


def interaction_type_name(interaction: Any) -> str:
    kind = getattr(getattr(interaction, "type", None), "name", "")
    if kind == "application_command":
        return "slash"
    if kind == "component":
        data = getattr(interaction, "data", None) or {}
        component_type = data.get("component_type")
        if component_type == 2:
            return "button"
        if component_type in (3, 5, 6, 7, 8):
            return "select"
        return "component"
    if kind == "autocomplete":
        return "autocomplete"
    if kind == "modal_submit":
        return "modal_submit"
    return kind or "unknown"


def component_kind_name(component_type: Any) -> str:
    return {
        2: "button",
        3: "string_select",
        4: "text_input",
        5: "user_select",
        6: "role_select",
        7: "mentionable_select",
        8: "channel_select",
    }.get(component_type, "component")


def normalize_interaction(interaction: Any) -> dict:
    """Снимок интеракции для события discord.interaction."""
    data = getattr(interaction, "data", None) or {}
    kind = interaction_type_name(interaction)
    user = getattr(interaction, "user", None)
    guild = getattr(interaction, "guild", None)
    channel = getattr(interaction, "channel", None)
    message = getattr(interaction, "message", None)

    user_data = member_info(user) if hasattr(user, "roles") else user_info(user)
    if user_data is None:
        user_data = {}
    try:
        permissions = getattr(interaction, "permissions", None)
        if permissions is not None:
            user_data["permissions"] = permissions.value
            user_data["administrator"] = bool(permissions.administrator)
    except Exception:
        pass
    try:
        app_permissions = getattr(interaction, "app_permissions", None)
        if app_permissions is not None:
            user_data["app_permissions"] = app_permissions.value
    except Exception:
        pass

    payload: dict[str, Any] = {
        "kind": "interaction",
        "id": getattr(interaction, "id", None),
        "type": kind,
        "interaction_type": getattr(getattr(interaction, "type", None), "value", None),
        "application_id": getattr(interaction, "application_id", None),
        "guild_id": getattr(interaction, "guild_id", None),
        "guild_name": getattr(guild, "name", None) if guild is not None else None,
        "channel_id": getattr(interaction, "channel_id", None),
        "channel": channel_info(channel) if channel is not None else None,
        "message_id": getattr(message, "id", None) if message is not None else None,
        "user": user_data,
        "locale": getattr(interaction, "locale", None),
        "guild_locale": getattr(interaction, "guild_locale", None),
        "created_at": interaction.created_at.isoformat() if getattr(interaction, "created_at", None) else None,
        "data": {
            "name": data.get("name"),
            "custom_id": data.get("custom_id"),
            "component_type": data.get("component_type"),
            "values": data.get("values"),
            "options": normalize_options(data.get("options")),
        },
    }

    if kind == "slash":
        payload["command_name"] = data.get("name")
        payload["command_id"] = data.get("id")
        payload["options"] = normalize_options(data.get("options"))
        payload["option_values"] = option_values(data.get("options"))
        options = data.get("options") or []
        if options and options[0].get("type") in (1, 2):
            payload["subcommand"] = (options[0].get("options") or [{}])[0].get("name") if options[0].get("type") == 1 else options[0].get("name")
        payload["resolved"] = data.get("resolved")
    elif kind in ("button", "select", "component"):
        component_type = data.get("component_type")
        payload["command_name"] = data.get("name")
        payload["custom_id"] = data.get("custom_id")
        payload["component_type"] = component_type
        payload["component_kind"] = component_kind_name(component_type)
        payload["values"] = data.get("values") or []
        payload["component"] = {
            "custom_id": data.get("custom_id"),
            "type": component_type,
            "kind": component_kind_name(component_type),
            "values": data.get("values") or [],
        }
        payload["resolved"] = data.get("resolved")
    elif kind == "modal_submit":
        fields, values = _modal_fields(data.get("components"))
        payload["command_name"] = data.get("name")
        payload["custom_id"] = data.get("custom_id")
        payload["fields"] = fields
        payload["values"] = values
        payload["modal"] = {
            "custom_id": data.get("custom_id"),
            "fields": fields,
            "values": values,
        }
        payload["resolved"] = data.get("resolved")
    elif kind == "autocomplete":
        options = normalize_options(data.get("options"))
        focused = next((opt for opt in options if opt.get("focused")), None)
        payload["command_name"] = data.get("name")
        payload["options"] = options
        payload["option_values"] = option_values(data.get("options"))
        payload["focused"] = focused
        payload["resolved"] = data.get("resolved")

    return payload
