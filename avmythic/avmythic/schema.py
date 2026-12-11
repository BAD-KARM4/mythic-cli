"""Схема команд Mythic и типобезопасная сборка параметров.

Этот модуль - ядро схемы: параметры задачи строятся по РЕАЛЬНОЙ схеме
команды конкретного payload type (вытянутой из Mythic), а не по догадкам.

Почему это важно - два характерных бага:
  * mimikatz: параметр `commands` имеет тип Array. Передача строки "coffee"
    приводила к посимвольному разбору -> "c o f f e e". Здесь скаляр для Array
    всегда оборачивается в список, строка НИКОГДА не итерируется по символам.
  * upload/cat: у apollo и poseidon разные имена и наборы параметров
    (file/File vs file_id; у poseidon `cat` параметров нет вовсе). Здесь имя и
    тип берутся из схемы, а не хардкодятся.

Модуль чистый (без сети) и покрыт юнит-тестами.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .errors import ParamError

_MISSING = object()


@dataclass(frozen=True)
class CommandParameter:
    name: str
    cli_name: str
    type: str
    required: bool
    default_value: str = ""
    group: str = "Default"
    choices: list = field(default_factory=list)

    @classmethod
    def from_graphql(cls, row: dict) -> CommandParameter:
        return cls(
            name=row["name"],
            cli_name=row.get("cli_name") or row["name"],
            type=row["type"],
            required=bool(row.get("required")),
            default_value=row.get("default_value") or "",
            group=row.get("parameter_group_name") or "Default",
            choices=row.get("choices") or [],
        )


@dataclass(frozen=True)
class CommandSpec:
    command: str
    payload_type: str
    parameters: tuple[CommandParameter, ...]

    @classmethod
    def from_graphql(cls, command: str, payload_type: str, rows: list[dict]) -> CommandSpec:
        params = tuple(CommandParameter.from_graphql(r) for r in rows)
        return cls(command=command, payload_type=payload_type, parameters=params)

    @property
    def has_parameters(self) -> bool:
        return len(self.parameters) > 0

    def groups(self) -> list[str]:
        seen: list[str] = []
        for p in self.parameters:
            if p.group not in seen:
                seen.append(p.group)
        return seen

    def params_in_group(self, group: str) -> list[CommandParameter]:
        return [p for p in self.parameters if p.group == group]

    def find(self, key: str, group: str | None = None) -> CommandParameter | None:
        """Найти параметр по name или cli_name (регистронезависимо)."""
        k = key.casefold()
        for p in self.parameters:
            if group is not None and p.group != group:
                continue
            if p.name.casefold() == k or p.cli_name.casefold() == k:
                return p
        return None

    def first_of_type(self, type_name: str, group: str | None = None) -> CommandParameter | None:
        for p in self.parameters:
            if group is not None and p.group != group:
                continue
            if p.type == type_name:
                return p
        return None


def _coerce_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().casefold()
        if v in {"true", "1", "yes", "y", "on"}:
            return True
        if v in {"false", "0", "no", "n", "off", ""}:
            return False
    raise ParamError(f"Не удалось привести значение {value!r} к Boolean")


def _coerce_number(value):
    if isinstance(value, bool):
        raise ParamError("Boolean передан там, где ожидается Number")
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        s = value.strip()
        try:
            return int(s)
        except ValueError:
            try:
                return float(s)
            except ValueError as exc:
                raise ParamError(f"Не удалось привести {value!r} к Number") from exc
    raise ParamError(f"Не удалось привести {value!r} к Number")


def coerce_value(param: CommandParameter, value):
    """Привести значение к типу параметра по схеме Mythic."""
    t = param.type

    if t in {"Array", "ChooseMultiple"}:
        # КРИТИЧНО: строка - это ОДИН элемент, а не последовательность символов.
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]

    if t == "Number":
        return _coerce_number(value)

    if t == "Boolean":
        return _coerce_bool(value)

    if t == "CredentialJson":
        if isinstance(value, (dict, list)):
            return value
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return value
        return value

    if t == "ChooseOne":
        sval = str(value)
        if param.choices and sval not in param.choices:
            raise ParamError(
                f"Значение {sval!r} не входит в допустимые для '{param.name}': {param.choices}"
            )
        return sval

    # String, File (file_id как строка) и прочие типы - строкой.
    return str(value)


def select_group(spec: CommandSpec, args: dict, group: str | None) -> str:
    groups = spec.groups()
    if not groups:
        return "Default"
    if group is not None:
        if group not in groups:
            raise ParamError(
                f"Группа параметров '{group}' не найдена у '{spec.command}'. Доступные: {groups}"
            )
        return group

    provided = {k.casefold() for k in args}

    def required_missing(g: str) -> int:
        missing = 0
        for p in spec.params_in_group(g):
            if not p.required or p.default_value:
                continue
            if p.name.casefold() in provided or p.cli_name.casefold() in provided:
                continue
            missing += 1
        return missing

    # Меньше недостающих обязательных - лучше; при равенстве предпочитаем "Default".
    return min(groups, key=lambda g: (required_missing(g), 0 if g == "Default" else 1))


def build_parameters(
    spec: CommandSpec, args: dict | None, group: str | None = None
) -> tuple[dict, list[str], str | None]:
    """Построить словарь параметров (ключ = name) и список file_ids по схеме.

    Возвращает (params, file_ids, group_name). Для команды без параметров
    возвращает ({}, [], None) - вызывающий код должен использовать command_line.
    """
    args = args or {}

    if not spec.has_parameters:
        if args:
            raise ParamError(
                f"Команда '{spec.command}' ({spec.payload_type}) не имеет структурных "
                f"параметров - передайте аргумент строкой (command_line), а не словарём"
            )
        return {}, [], None

    chosen = select_group(spec, args, group)
    group_params = spec.params_in_group(chosen)
    by_key = {}
    for p in group_params:
        by_key[p.name.casefold()] = p
        by_key[p.cli_name.casefold()] = p

    # Неизвестные ключи - это ошибка, а не молчаливый пропуск (как раньше).
    unknown = [k for k in args if k.casefold() not in by_key]
    if unknown:
        valid = sorted({p.name for p in group_params})
        raise ParamError(
            f"Неизвестные параметры {unknown} для '{spec.command}' "
            f"(группа '{chosen}'). Допустимые: {valid}"
        )

    result: dict = {}
    file_ids: list[str] = []
    consumed: set[str] = set()

    for key, value in args.items():
        param = by_key[key.casefold()]
        if param.name in consumed:
            continue
        coerced = coerce_value(param, value)
        result[param.name] = coerced
        consumed.add(param.name)
        if param.type == "File" and isinstance(coerced, str) and coerced:
            file_ids.append(coerced)

    # Проверка обязательных без значения по умолчанию.
    missing = [
        p.name
        for p in group_params
        if p.required and not p.default_value and p.name not in consumed
    ]
    if missing:
        raise ParamError(
            f"Не заданы обязательные параметры {missing} для '{spec.command}' (группа '{chosen}')"
        )

    return result, file_ids, chosen
