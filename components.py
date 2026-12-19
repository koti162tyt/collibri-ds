"""
Сборка объектов discord.py из JSON-описаний.

Транспорт не разбирает смысл кнопок и меню: соседний модуль присылает
описание компонентов, вложений и эмбедов в JSON, а этот модуль превращает
его в объекты discord.ui / discord.Embed / discord.File.

Поддерживаются:
  * классические View: кнопки, string/channel/role/user/mentionable-select;
  * Components V2 (LayoutView): container, action_row, text_display, section,
    separator, thumbnail, media_gallery;
  * модалки: modal с text_input;
  * эмбеды: discord.Embed.from_dict;
  * файлы: локальный путь, base64 или URL.
"""

from __future__ import annotations

import base64
import io
import os
import urllib.request
from typing import Any

import discord

# ============================================================
# КОНСТАНТЫ
# ============================================================

V2_TYPES = {
    "action_row", "row", "container", "text_display", "section",
    "separator", "thumbnail", "media_gallery", "gallery",
}

BUTTON_STYLES: dict[str, discord.ButtonStyle] = {
    "primary": discord.ButtonStyle.primary,
    "blurple": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "grey": discord.ButtonStyle.secondary,
    "gray": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "green": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
    "red": discord.ButtonStyle.danger,
    "link": discord.ButtonStyle.link,
    "premium": discord.ButtonStyle.premium,
}

TEXT_STYLES: dict[str, discord.TextStyle] = {
    "short": discord.TextStyle.short,
    "paragraph": discord.TextStyle.long,
    "long": discord.TextStyle.long,
}

SEPARATOR_SPACING = {
    "small": discord.SeparatorSpacing.small,
    "large": discord.SeparatorSpacing.large,
}

CHANNEL_TYPE_NAMES = {
    "text": discord.ChannelType.text,
    "private": discord.ChannelType.private,
    "voice": discord.ChannelType.voice,
    "group": discord.ChannelType.group,
    "category": discord.ChannelType.category,
    "news": discord.ChannelType.news,
    "announcement": discord.ChannelType.news,
    "news_thread": discord.ChannelType.news_thread,
    "public_thread": discord.ChannelType.public_thread,
    "private_thread": discord.ChannelType.private_thread,
    "stage_voice": discord.ChannelType.stage_voice,
    "stage": discord.ChannelType.stage_voice,
    "forum": discord.ChannelType.forum,
    "media": discord.ChannelType.media,
}


class ComponentError(ValueError):
    """Не удалось собрать компонент из JSON."""


# ============================================================
# ОБЩИЕ ПАРСЕРЫ
# ============================================================

def _emoji(value: Any):
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return discord.PartialEmoji(
            name=value.get("name") or "",
            id=value.get("id"),
            animated=bool(value.get("animated", False)),
        )
    if isinstance(value, int):
        return discord.PartialEmoji(name="", id=value)
    return discord.PartialEmoji.from_str(str(value))


def _style(value: Any, mapping: dict, default):
    if value is None:
        return default
    if isinstance(value, int):
        try:
            return discord.ButtonStyle(value) if mapping is BUTTON_STYLES else discord.TextStyle(value)
        except ValueError:
            return default
    key = str(value).strip().lower()
    return mapping.get(key, default)


def parse_permissions(value: Any) -> discord.Permissions:
    """Права из числа, списка имён или словаря {имя: bool}."""
    if value is None:
        return discord.Permissions.none()
    if isinstance(value, int):
        return discord.Permissions(value)
    if isinstance(value, (list, tuple, set)):
        return discord.Permissions(**{str(name): True for name in value})
    if isinstance(value, dict):
        return discord.Permissions(**{str(k): bool(v) for k, v in value.items()})
    raise ComponentError(f"непонятные права: {value!r}")


def parse_channel_types(value: Any) -> list[discord.ChannelType]:
    if not value:
        return []
    result: list[discord.ChannelType] = []
    for item in value:
        if isinstance(item, int):
            try:
                result.append(discord.ChannelType(item))
            except ValueError:
                continue
        else:
            channel_type = CHANNEL_TYPE_NAMES.get(str(item).strip().lower())
            if channel_type is not None:
                result.append(channel_type)
    return result


def parse_overwrites(value: Any) -> dict:
    """overwrites: {id: {"allow": int|[...], "deny": int|[...]}} → PermissionOverwrite."""
    if not value:
        return {}
    result = {}
    for target_id, spec in value.items():
        if not isinstance(spec, dict):
            continue
        allow = parse_permissions(spec.get("allow"))
        deny = parse_permissions(spec.get("deny"))
        result[discord.Object(id=int(target_id))] = discord.PermissionOverwrite.from_pair(allow, deny)
    return result


# ============================================================
# КОМПОНЕНТЫ
# ============================================================

def _type_of(spec: dict) -> str:
    raw = spec.get("type")
    if isinstance(raw, int):
        # Числовые ComponentType из Discord API.
        return {
            1: "action_row", 2: "button", 3: "select", 4: "text_input",
            5: "user_select", 6: "role_select", 7: "mentionable_select",
            8: "channel_select", 9: "section", 10: "text_display",
            11: "thumbnail", 12: "media_gallery", 14: "separator",
            17: "container",
        }.get(raw, "unknown")
    return str(raw or "").strip().lower()


def _build_button(spec: dict) -> discord.ui.Button:
    return discord.ui.Button(
        style=_style(spec.get("style"), BUTTON_STYLES, discord.ButtonStyle.secondary),
        label=spec.get("label"),
        disabled=bool(spec.get("disabled", False)),
        custom_id=spec.get("custom_id"),
        url=spec.get("url"),
        emoji=_emoji(spec.get("emoji")),
        row=spec.get("row"),
    )


def _build_select(spec: dict, cls, select_type: str):
    kwargs: dict[str, Any] = {
        "custom_id": spec.get("custom_id") or "",
        "placeholder": spec.get("placeholder"),
        "min_values": int(spec.get("min_values", 1)),
        "max_values": int(spec.get("max_values", 1)),
        "disabled": bool(spec.get("disabled", False)),
        "required": bool(spec.get("required", False)),
        "row": spec.get("row"),
    }

    if select_type == "channel_select":
        types = parse_channel_types(spec.get("channel_types"))
        if types:
            kwargs["channel_types"] = types
    elif select_type == "string_select":
        options = []
        for option in spec.get("options") or []:
            options.append(discord.SelectOption(
                label=str(option.get("label", "")),
                value=str(option.get("value", option.get("label", ""))),
                description=option.get("description"),
                emoji=_emoji(option.get("emoji")),
                default=bool(option.get("default", False)),
            ))
        kwargs["options"] = options or [discord.SelectOption(label="—", value="—")]

    defaults = spec.get("default_values")
    if defaults:
        kwargs["default_values"] = [
            discord.Object(id=int(item["id"] if isinstance(item, dict) else item))
            for item in defaults
        ]

    if cls is discord.ui.Select:
        return discord.ui.Select(**kwargs)
    return cls(**kwargs)


def _build_text_display(spec: dict) -> discord.ui.TextDisplay:
    return discord.ui.TextDisplay(content=str(spec.get("content", "")))


def _build_separator(spec: dict) -> discord.ui.Separator:
    spacing = SEPARATOR_SPACING.get(str(spec.get("spacing", "small")).lower(), discord.SeparatorSpacing.small)
    return discord.ui.Separator(visible=bool(spec.get("visible", True)), spacing=spacing)


def _build_thumbnail(spec: dict) -> discord.ui.Thumbnail:
    return discord.ui.Thumbnail(
        media=str(spec.get("media", "")),
        description=spec.get("description"),
        spoiler=bool(spec.get("spoiler", False)),
    )


def _build_media_gallery(spec: dict) -> discord.ui.MediaGallery:
    items = []
    for item in spec.get("items") or []:
        items.append(discord.MediaGalleryItem(
            media=str(item.get("media", "")) if isinstance(item, dict) else str(item),
            description=item.get("description") if isinstance(item, dict) else None,
            spoiler=bool(item.get("spoiler", False)) if isinstance(item, dict) else False,
        ))
    return discord.ui.MediaGallery(*items)


def _build_section(spec: dict) -> discord.ui.Section:
    children = []
    for child in spec.get("components") or []:
        if isinstance(child, str):
            children.append(discord.ui.TextDisplay(child))
        else:
            children.append(_build_item(child))
    accessory_spec = spec.get("accessory")
    if accessory_spec is None:
        raise ComponentError("у section нужен accessory")
    accessory = _build_item(accessory_spec)
    return discord.ui.Section(*children, accessory=accessory)


def _build_container(spec: dict) -> discord.ui.Container:
    container = discord.ui.Container(
        accent_color=spec.get("accent_color", spec.get("accent_colour")),
        spoiler=bool(spec.get("spoiler", False)),
    )
    for child in spec.get("components") or []:
        container.add_item(_build_item(child))
    return container


def _build_action_row(spec: dict) -> discord.ui.ActionRow:
    row = discord.ui.ActionRow()
    for child in spec.get("components") or []:
        row.add_item(_build_item(child))
    return row


def _build_item(spec: dict):
    if not isinstance(spec, dict):
        raise ComponentError(f"компонент должен быть объектом, получено {type(spec).__name__}")
    kind = _type_of(spec)

    if kind == "button":
        return _build_button(spec)
    if kind in ("select", "string_select"):
        return _build_select(spec, discord.ui.Select, "string_select")
    if kind == "channel_select":
        return _build_select(spec, discord.ui.ChannelSelect, "channel_select")
    if kind == "role_select":
        return _build_select(spec, discord.ui.RoleSelect, "role_select")
    if kind == "user_select":
        return _build_select(spec, discord.ui.UserSelect, "user_select")
    if kind == "mentionable_select":
        return _build_select(spec, discord.ui.MentionableSelect, "mentionable_select")
    if kind == "text_display":
        return _build_text_display(spec)
    if kind == "separator":
        return _build_separator(spec)
    if kind == "thumbnail":
        return _build_thumbnail(spec)
    if kind in ("media_gallery", "gallery"):
        return _build_media_gallery(spec)
    if kind == "section":
        return _build_section(spec)
    if kind == "container":
        return _build_container(spec)
    if kind in ("action_row", "row"):
        return _build_action_row(spec)
    raise ComponentError(f"неизвестный тип компонента: {kind!r}")


def _looks_like_layout(components: list[dict]) -> bool:
    for spec in components:
        if isinstance(spec, dict) and _type_of(spec) in V2_TYPES:
            return True
    return False


def build_view(spec: Any):
    """Собирает View или LayoutView из JSON.

    spec — None, список компонентов или объект {"components": [...],
    "timeout": ..., "layout": true}. Возвращает None, если компонентов нет.
    """
    if spec is None:
        return None

    if isinstance(spec, list):
        body: dict = {"components": spec}
    elif isinstance(spec, dict):
        body = spec
    else:
        raise ComponentError("components должен быть списком или объектом")

    components = body.get("components")
    if not components:
        return None

    timeout = body.get("timeout")
    layout = bool(body.get("layout")) or bool(body.get("v2")) or _looks_like_layout(components)

    if layout:
        view = discord.ui.LayoutView(timeout=timeout)
        for child in components:
            view.add_item(_build_item(child))
        return view

    view = discord.ui.View(timeout=timeout)
    for child in components:
        if isinstance(child, dict) and _type_of(child) in ("action_row", "row"):
            for item in child.get("components") or []:
                view.add_item(_build_item(item))
        else:
            view.add_item(_build_item(child))
    return view


def build_modal(spec: Any) -> discord.ui.Modal:
    """Собирает Modal из JSON: {"title", "custom_id", "components": [...]}."""
    if isinstance(spec, str):
        spec = {"title": spec}
    if not isinstance(spec, dict):
        raise ComponentError("modal должен быть объектом")

    kwargs: dict[str, Any] = {"title": str(spec.get("title", "Форма"))}
    if spec.get("custom_id"):
        kwargs["custom_id"] = str(spec["custom_id"])
    if spec.get("timeout") is not None:
        kwargs["timeout"] = spec["timeout"]

    modal = discord.ui.Modal(**kwargs)
    for child in spec.get("components") or []:
        if not isinstance(child, dict):
            continue
        if _type_of(child) in ("action_row", "row"):
            for item in child.get("components") or []:
                modal.add_item(_build_text_input(item))
        else:
            modal.add_item(_build_text_input(child))
    return modal


def _build_text_input(spec: dict) -> discord.ui.TextInput:
    return discord.ui.TextInput(
        label=spec.get("label"),
        style=_style(spec.get("style"), TEXT_STYLES, discord.TextStyle.short),
        custom_id=spec.get("custom_id") or "",
        placeholder=spec.get("placeholder"),
        default=spec.get("default", spec.get("value")),
        required=bool(spec.get("required", True)),
        min_length=spec.get("min_length"),
        max_length=spec.get("max_length"),
        row=spec.get("row"),
    )


# ============================================================
# ЭМБЕДЫ, ФАЙЛЫ, СООБЩЕНИЕ
# ============================================================

def _embeds(body: dict) -> list:
    if "embeds" in body and body["embeds"] is not None:
        return [discord.Embed.from_dict(e) if isinstance(e, dict) else e for e in body["embeds"]]
    if "embed" in body and body["embed"] is not None:
        return [discord.Embed.from_dict(body["embed"])]
    return []


def _file_from_spec(spec: Any) -> discord.File:
    if isinstance(spec, str):
        if not os.path.isfile(spec):
            raise ComponentError(f"файл не найден: {spec}")
        return discord.File(spec)
    if isinstance(spec, dict):
        if spec.get("content_base64"):
            raw = base64.b64decode(spec["content_base64"])
            return discord.File(io.BytesIO(raw), filename=spec.get("filename") or "file.bin")
        if spec.get("url"):
            with urllib.request.urlopen(str(spec["url"]), timeout=30) as response:
                raw = response.read()
            return discord.File(io.BytesIO(raw), filename=spec.get("filename") or "file.bin")
        path = spec.get("path")
        if path and os.path.isfile(path):
            return discord.File(path, filename=spec.get("filename"))
    raise ComponentError(f"непонятный файл: {str(spec)[:100]}")


def build_files(body: dict) -> list:
    files = body.get("files")
    if not files:
        return []
    return [_file_from_spec(item) for item in files]


def message_kwargs(body: dict, *, edit: bool = False) -> dict:
    """kwargs для send/edit/followup из JSON-тела запроса.

    Возвращает только те ключи, которые явно есть в теле: для edit это
    важно, иначе отсутствующее поле сбросило бы содержимое сообщения.
    """
    kwargs: dict[str, Any] = {}

    if "content" in body:
        kwargs["content"] = body["content"]

    if "embeds" in body or "embed" in body:
        kwargs["embeds"] = _embeds(body)

    if "components" in body:
        components = body["components"]
        kwargs["view"] = build_view({"components": components, "timeout": body.get("timeout")}) if components else None
    elif "view" in body:
        view = body["view"]
        kwargs["view"] = build_view(view) if view is not None else None

    files = build_files(body)
    if files:
        kwargs["attachments" if edit else "files"] = files

    return kwargs
