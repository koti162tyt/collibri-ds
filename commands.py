"""
Регистрация слэш-команд из JSON-описаний.

Соседний модуль присылает описание команд (имя, описание, параметры,
гильдия/глобально), а транспорт создаёт объекты app_commands и
синхронизирует CommandTree с Discord. Сами команды транспорт не исполняет:
приход интеракции публикуется в шину событием discord.interaction, а ответ
модуль присылает HTTP-методом /interaction/<id>/...

Дерево-обёртка RemoteCommandTree не запускает локальные обработчики:
discord.py при получении слэш-команды зовёт tree._from_interaction, а мы
делаем там no-op, чтобы штатный on_interaction опубликовал событие.
"""

from __future__ import annotations

from typing import Any

import discord
from discord import AppCommandOptionType, app_commands
from discord.app_commands.commands import CommandParameter
from discord.utils import MISSING

# ============================================================
# ТИПЫ
# ============================================================

OPTION_TYPES: dict[str, AppCommandOptionType] = {
    "string": AppCommandOptionType.string,
    "str": AppCommandOptionType.string,
    "integer": AppCommandOptionType.integer,
    "int": AppCommandOptionType.integer,
    "boolean": AppCommandOptionType.boolean,
    "bool": AppCommandOptionType.boolean,
    "user": AppCommandOptionType.user,
    "channel": AppCommandOptionType.channel,
    "role": AppCommandOptionType.role,
    "mentionable": AppCommandOptionType.mentionable,
    "number": AppCommandOptionType.number,
    "float": AppCommandOptionType.number,
    "attachment": AppCommandOptionType.attachment,
}

CHANNEL_TYPE_NAMES = {
    "text": discord.ChannelType.text,
    "voice": discord.ChannelType.voice,
    "category": discord.ChannelType.category,
    "news": discord.ChannelType.news,
    "announcement": discord.ChannelType.news,
    "stage_voice": discord.ChannelType.stage_voice,
    "stage": discord.ChannelType.stage_voice,
    "forum": discord.ChannelType.forum,
    "media": discord.ChannelType.media,
    "public_thread": discord.ChannelType.public_thread,
    "private_thread": discord.ChannelType.private_thread,
    "news_thread": discord.ChannelType.news_thread,
    "thread": discord.ChannelType.public_thread,
}


class CommandSpecError(ValueError):
    """Не удалось собрать команду из JSON-описания."""


class RemoteCommandTree(app_commands.CommandTree):
    """CommandTree, который не исполняет команды локально.

    discord.py при получении слэш-команды вызывает _from_interaction; здесь
    он ничего не делает, а интеракция дальше уходит в on_interaction и в
    шину. Сами команды нужны дереву, чтобы их можно было синхронизировать
    с Discord через tree.sync().
    """

    def _from_interaction(self, interaction) -> None:  # noqa: ANN001
        return None


# ============================================================
# СБОРКА
# ============================================================

async def _noop_callback(interaction) -> None:  # noqa: ANN001
    return None


async def _noop_autocomplete(interaction, current) -> None:  # noqa: ANN001
    return None


def _channel_types(value: Any) -> list[discord.ChannelType]:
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


def _default_permissions(value: Any) -> discord.Permissions | None:
    if value is None:
        return None
    if isinstance(value, int):
        return discord.Permissions(value)
    names: list[str] = []
    if isinstance(value, str):
        names = [value]
    elif isinstance(value, (list, tuple, set)):
        names = [str(name) for name in value]
    elif isinstance(value, dict):
        names = [str(name) for name, enabled in value.items() if enabled]
    else:
        return None

    # Неизвестное имя не должно ронять регистрацию всей пачки команд:
    # права просто не применяются, а команда остаётся.
    valid = discord.Permissions.VALID_FLAGS
    kwargs = {name: True for name in names if name in valid}
    return discord.Permissions(**kwargs)


def _build_options(specs: Any) -> dict[str, CommandParameter]:
    params: dict[str, CommandParameter] = {}
    for spec in specs or []:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or "").strip()
        if not name:
            raise CommandSpecError("у параметра нет имени")

        kind = str(spec.get("type", "string")).strip().lower()
        option_type = OPTION_TYPES.get(kind)
        if option_type is None:
            raise CommandSpecError(f"неизвестный тип параметра {kind!r} у {name!r}")

        choices = []
        for choice in spec.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            value = choice.get("value")
            if option_type is AppCommandOptionType.integer:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    value = 0
            elif option_type is AppCommandOptionType.number:
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    value = 0.0
            elif option_type is AppCommandOptionType.string:
                value = str(value if value is not None else choice.get("name") or "")
            choices.append(app_commands.Choice(name=str(choice.get("name") or value), value=value))

        min_value = spec.get("min_value", spec.get("min_length"))
        max_value = spec.get("max_value", spec.get("max_length"))

        params[name] = CommandParameter(
            name=name,
            description=str(spec.get("description") or "—"),
            required=bool(spec.get("required", False)),
            type=option_type,
            choices=choices or MISSING,
            channel_types=_channel_types(spec.get("channel_types")) or MISSING,
            min_value=min_value,
            max_value=max_value,
            autocomplete=_noop_autocomplete if spec.get("autocomplete") else None,
        )
    return params


def build_command(spec: dict) -> app_commands.Command | app_commands.Group:
    """Собирает Command или Group из JSON-описания."""
    if not isinstance(spec, dict):
        raise CommandSpecError("описание команды должно быть объектом")

    name = str(spec.get("name") or "").strip()
    if not name:
        raise CommandSpecError("у команды нет имени")
    description = str(spec.get("description") or "—")

    default_permissions = _default_permissions(spec.get("default_permissions"))
    guild_only = bool(spec.get("guild_only", False))

    subcommands = spec.get("subcommands")
    if subcommands:
        group = app_commands.Group(
            name=name,
            description=description,
            guild_only=guild_only,
            default_permissions=default_permissions,
            nsfw=bool(spec.get("nsfw", False)),
        )
        for child in subcommands:
            command = build_command(child)
            if not isinstance(command, app_commands.Command):
                raise CommandSpecError(f"в группе {name!r} поддерживаются только подкоманды")
            group.add_command(command, override=True)
        return group

    command = app_commands.Command(
        name=name,
        description=description,
        callback=_noop_callback,
        nsfw=bool(spec.get("nsfw", False)),
    )
    command._params = _build_options(spec.get("options"))
    if default_permissions is not None:
        command.default_permissions = default_permissions
    command.guild_only = guild_only
    return command


def command_summary(command) -> dict:
    """Краткое описание зарегистрированной команды для ответа."""
    if isinstance(command, app_commands.Group):
        return {
            "name": command.name,
            "description": command.description,
            "type": "group",
            "subcommands": [child.name for child in command.commands],
        }
    return {
        "name": command.name,
        "description": command.description,
        "type": "command",
        "options": [param.display_name for param in (command.parameters or [])],
    }
