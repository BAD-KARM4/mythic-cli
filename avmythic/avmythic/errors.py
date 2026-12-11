"""Типизированные ошибки адаптера.

Главный принцип адаптера: не маскировать ошибки под пустые/булевы результаты.
Любая проблема - это исключение с внятным текстом, которое доходит до вызывающего
агента, а не превращается в `False`/`None`/generic-строку.
"""

from __future__ import annotations


class AdapterError(Exception):
    """Базовая ошибка адаптера."""


class ParamError(AdapterError):
    """Параметры команды не соответствуют её схеме в Mythic."""


class CommandUnavailable(AdapterError):
    """Команда не поддерживается данным типом payload (например, mimikatz у poseidon)."""

    def __init__(self, command: str, payload_type: str):
        self.command = command
        self.payload_type = payload_type
        super().__init__(
            f"Команда '{command}' недоступна для агента типа '{payload_type}'"
        )


class AgentNotFound(AdapterError):
    """Нет активного callback с таким display_id."""

    def __init__(self, agent_id: int):
        self.agent_id = agent_id
        super().__init__(f"Активный агент с id={agent_id} не найден")


class TaskError(AdapterError):
    """Задача в Mythic завершилась с ошибкой."""
