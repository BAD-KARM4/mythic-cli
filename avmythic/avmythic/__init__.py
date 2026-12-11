"""avmythic: типизированный адаптер управления Mythic C2."""

from .client import CallbackInfo, MythicClient, TaskResult
from .errors import (
    AdapterError,
    AgentNotFound,
    CommandUnavailable,
    ParamError,
    TaskError,
)
from .schema import CommandParameter, CommandSpec, build_parameters, coerce_value

__all__ = [
    "AdapterError",
    "AgentNotFound",
    "CallbackInfo",
    "CommandParameter",
    "CommandSpec",
    "CommandUnavailable",
    "MythicClient",
    "ParamError",
    "TaskError",
    "TaskResult",
    "build_parameters",
    "coerce_value",
]
