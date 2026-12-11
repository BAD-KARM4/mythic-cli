"""Клиент Mythic: тонкая корректная обёртка над библиотекой `mythic`.

Принципы (и причины):
  * Параметры строятся по схеме команды конкретного payload type (schema.py),
    а не хардкодятся под apollo.
  * Выдача задач асинхронная: issue() не ждёт бесконечно. Ожидание вывода -
    отдельный шаг с КОНЕЧНЫМ таймаутом, поэтому нет мнимых «зависаний».
  * Результат правдив: статус/ошибка задачи берутся из Mythic, а не из
    самодельного булева значения.
  * Ошибки - исключения с текстом, а не False/None.
  * Поддержан жизненный цикл: гашение callback, смена sleep, exit.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, datetime

from mythic import mythic

from .errors import AgentNotFound, CommandUnavailable, TaskError
from .schema import CommandSpec, build_parameters
from .state import parse_sleep_info

_CALLBACK_QUERY = """
query ActiveCallbacks {
  callback(where: {active: {_eq: true}}, order_by: {display_id: asc}) {
    display_id host user pid process_name os architecture domain
    integrity_level last_checkin active description
    payload { payloadtype { name } }
  }
}
"""

_COMMANDS_QUERY = """
query CommandList($pt: String!) {
  command(where: {payloadtype: {name: {_eq: $pt}}, deleted: {_eq: false}},
          order_by: {cmd: asc}) {
    cmd
  }
}
"""

_PARAMS_QUERY = """
query CommandParams($cmd: String!, $pt: String!) {
  commandparameters(where: {command: {cmd: {_eq: $cmd},
                     payloadtype: {name: {_eq: $pt}}}}) {
    name cli_name type required default_value parameter_group_name choices
  }
}
"""

# Task snapshot WITHOUT waiting: the task's own status/completion plus its
# callback liveness (check-in, sleep, active). The background poll needs it to
# tell a long task (beacon alive, executing) from a dead one (beacon silent or
# inactive, nobody to pick it up).
_TASK_SNAPSHOT_QUERY = """
query TaskSnapshot($tid: Int!) {
  task(where: {display_id: {_eq: $tid}}) {
    status completed
    callback { last_checkin sleep_info active }
  }
}
"""


@dataclass
class CallbackInfo:
    display_id: int
    host: str
    user: str
    pid: int
    process_name: str
    os: str
    architecture: str
    domain: str
    integrity_level: int
    last_checkin: str
    description: str
    payload_type: str

    @classmethod
    def from_row(cls, row: dict) -> CallbackInfo:
        return cls(
            display_id=row["display_id"],
            host=row.get("host") or "",
            user=row.get("user") or "",
            pid=row.get("pid") or 0,
            process_name=row.get("process_name") or "",
            os=(row.get("os") or "").replace("\n", " ").strip(),
            architecture=row.get("architecture") or "",
            domain=row.get("domain") or "",
            integrity_level=row.get("integrity_level") or 0,
            last_checkin=row.get("last_checkin") or "",
            description=row.get("description") or "",
            payload_type=row["payload"]["payloadtype"]["name"],
        )

    def seconds_since_checkin(self) -> float | None:
        if not self.last_checkin:
            return None
        try:
            ts = datetime.fromisoformat(self.last_checkin)
        except ValueError:
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return (datetime.now(UTC) - ts).total_seconds()


@dataclass
class TaskResult:
    task_id: int
    completed: bool
    timed_out: bool
    status: str
    errored: bool
    output: str


@dataclass
class TaskSnapshot:
    """Instant snapshot of a task and its beacon liveness (no waiting)."""

    task_id: int
    status: str
    completed: bool
    callback_active: bool | None
    seconds_since_checkin: float | None
    sleep_interval: int | None
    sleep_jitter: int | None


class MythicClient:
    def __init__(
        self,
        username: str,
        password: str,
        server_ip: str,
        server_port: int,
        ssl: bool = True,
        connect_timeout: int = 30,
    ):
        self._creds = dict(
            username=username, password=password,
            server_ip=server_ip, server_port=int(server_port), ssl=ssl,
        )
        self._connect_timeout = connect_timeout
        self._m = None
        self._payload_cache: dict[int, str] = {}
        self._commands_cache: dict[str, set[str]] = {}
        self._spec_cache: dict[tuple[str, str], CommandSpec] = {}

    async def connect(self) -> None:
        # Конечный timeout вместо прежнего -1: исключаем бесконечные ожидания.
        self._m = await mythic.login(timeout=self._connect_timeout, **self._creds)

    # ---- справочники ------------------------------------------------------

    async def callbacks(self) -> list[CallbackInfo]:
        res = await mythic.execute_custom_query(mythic=self._m, query=_CALLBACK_QUERY)
        infos = [CallbackInfo.from_row(r) for r in res["callback"]]
        self._payload_cache = {c.display_id: c.payload_type for c in infos}
        return infos

    async def payload_type(self, agent_id: int) -> str:
        if agent_id not in self._payload_cache:
            await self.callbacks()
        if agent_id not in self._payload_cache:
            raise AgentNotFound(agent_id)
        return self._payload_cache[agent_id]

    async def commands(self, payload_type: str) -> set[str]:
        if payload_type not in self._commands_cache:
            res = await mythic.execute_custom_query(
                mythic=self._m, query=_COMMANDS_QUERY, variables={"pt": payload_type}
            )
            self._commands_cache[payload_type] = {c["cmd"] for c in res["command"]}
        return self._commands_cache[payload_type]

    async def command_spec(self, payload_type: str, command: str) -> CommandSpec:
        key = (payload_type, command)
        if key not in self._spec_cache:
            res = await mythic.execute_custom_query(
                mythic=self._m,
                query=_PARAMS_QUERY,
                variables={"cmd": command, "pt": payload_type},
            )
            self._spec_cache[key] = CommandSpec.from_graphql(
                command, payload_type, res["commandparameters"]
            )
        return self._spec_cache[key]

    # ---- task snapshot (for the background poll) --------------------------

    async def task_snapshot(self, task_id: int) -> TaskSnapshot:
        """Read task status and its beacon liveness in one query, without waiting."""
        res = await mythic.execute_custom_query(
            mythic=self._m, query=_TASK_SNAPSHOT_QUERY, variables={"tid": task_id}
        )
        rows = res.get("task") or []
        if not rows:
            raise TaskError(f"Task with display_id={task_id} not found")
        row = rows[0]
        cb = row.get("callback") or {}
        interval, jitter = parse_sleep_info(cb.get("sleep_info"))
        return TaskSnapshot(
            task_id=task_id,
            status=row.get("status") or "",
            completed=bool(row.get("completed")),
            callback_active=cb.get("active"),
            seconds_since_checkin=_seconds_since(cb.get("last_checkin")),
            sleep_interval=interval,
            sleep_jitter=jitter,
        )

    async def collect_output(self, task_id: int) -> str:
        """Public wrapper over task output collection (for the background poll)."""
        return await self._collect_output(task_id)

    # ---- выдача задач -----------------------------------------------------

    async def issue(
        self,
        agent_id: int,
        command: str,
        *,
        args: dict | None = None,
        command_line: str | None = None,
        file_ids: list[str] | None = None,
    ) -> int:
        """Выдать задачу без ожидания. Возвращает task display_id."""
        payload_type = await self.payload_type(agent_id)
        if command not in await self.commands(payload_type):
            raise CommandUnavailable(command, payload_type)

        extra_files = list(file_ids or [])

        if command_line is not None:
            parameters: str | dict = command_line
        else:
            spec = await self.command_spec(payload_type, command)
            if not spec.has_parameters:
                # Команда без структурных параметров (напр. poseidon cat):
                # аргумент - командной строкой.
                parameters = "" if args is None else _args_to_line(args)
            else:
                params, built_files, _ = build_parameters(spec, args)
                parameters = params
                extra_files.extend(f for f in built_files if f not in extra_files)

        # wait_for_complete=False -> немедленный возврат, без бесконечного ожидания.
        result = await mythic.issue_task(
            mythic=self._m,
            command_name=command,
            parameters=parameters,
            callback_display_id=agent_id,
            file_ids=extra_files or None,
            wait_for_complete=False,
        )
        return result["display_id"]

    async def task_result(self, task_id: int, timeout: int = 20) -> TaskResult:
        """Дождаться завершения задачи с КОНЕЧНЫМ таймаутом и собрать вывод."""
        task = await mythic.waitfor_task_complete(
            mythic=self._m, task_display_id=task_id, timeout=timeout
        )
        timed_out = not task
        status = (task or {}).get("status") or ""
        completed = bool((task or {}).get("completed"))
        errored = "error" in status.casefold()

        output = await self._collect_output(task_id)

        return TaskResult(
            task_id=task_id,
            completed=completed,
            timed_out=timed_out,
            status=status,
            errored=errored,
            output=output,
        )

    async def _collect_output(self, task_id: int) -> str:
        """Собрать и декодировать вывод задачи (и её подзадач) из base64."""
        out = b""
        responses = await mythic.get_all_task_output_by_id(
            mythic=self._m, task_display_id=task_id
        )
        for r in responses:
            out += _b64decode(r.get("response_text"))
        try:
            subtasks = await mythic.get_all_subtask_ids(
                mythic=self._m, task_display_id=task_id, fetch_display_id_instead=True
            )
        except Exception:
            subtasks = []
        for sub in subtasks:
            sresp = await mythic.get_all_task_output_by_id(
                mythic=self._m, task_display_id=sub
            )
            for r in sresp:
                out += _b64decode(r.get("response_text"))
        return out.decode("utf-8", errors="replace")

    async def run_and_wait(
        self,
        agent_id: int,
        command: str,
        *,
        args: dict | None = None,
        command_line: str | None = None,
        file_ids: list[str] | None = None,
        timeout: int = 20,
    ) -> TaskResult:
        task_id = await self.issue(
            agent_id, command, args=args, command_line=command_line, file_ids=file_ids
        )
        return await self.task_result(task_id, timeout=timeout)

    # ---- высокоуровневые помощники (schema-driven, payload-aware) ----------

    async def issue_read_file(self, agent_id: int, path: str) -> int:
        """Issue a file read (cat/download per schema) without waiting - return task_id."""
        payload_type = await self.payload_type(agent_id)
        command = "cat" if "cat" in await self.commands(payload_type) else "download"
        spec = await self.command_spec(payload_type, command)
        if spec.has_parameters:
            param = spec.find("path") or spec.first_of_type("String")
            if param is None:
                raise TaskError(f"У команды '{command}' нет строкового параметра пути")
            return await self.issue(agent_id, command, args={param.name: path})
        return await self.issue(agent_id, command, command_line=path)

    async def read_file(self, agent_id: int, path: str, timeout: int = 20) -> TaskResult:
        return await self.task_result(await self.issue_read_file(agent_id, path), timeout=timeout)

    async def issue_upload(
        self, agent_id: int, filename: str, remote_path: str, contents: bytes
    ) -> int:
        """Issue an upload without waiting - return task_id."""
        payload_type = await self.payload_type(agent_id)
        spec = await self.command_spec(payload_type, "upload")
        file_param = spec.first_of_type("File")
        path_param = spec.find("remote_path") or spec.find("path")
        if file_param is None or path_param is None:
            raise TaskError("Схема 'upload' не содержит ожидаемых параметров File/path")
        group = file_param.group
        file_id = await mythic.register_file(
            mythic=self._m, filename=filename, contents=contents
        )
        args = {file_param.name: file_id, path_param.name: remote_path}
        # Выдаём строго в группе File-параметра, чтобы не смешать parameter groups.
        return await self._issue_in_group(agent_id, "upload", args, group, [file_id])

    async def upload_file(
        self, agent_id: int, filename: str, remote_path: str, contents: bytes, timeout: int = 30
    ) -> TaskResult:
        task_id = await self.issue_upload(agent_id, filename, remote_path, contents)
        return await self.task_result(task_id, timeout=timeout)

    async def _issue_in_group(
        self, agent_id: int, command: str, args: dict, group: str, file_ids: list[str]
    ) -> int:
        payload_type = await self.payload_type(agent_id)
        spec = await self.command_spec(payload_type, command)
        params, built_files, _ = build_parameters(spec, args, group=group)
        extra = list(file_ids)
        extra.extend(f for f in built_files if f not in extra)
        result = await mythic.issue_task(
            mythic=self._m,
            command_name=command,
            parameters=params,
            callback_display_id=agent_id,
            file_ids=extra or None,
            wait_for_complete=False,
        )
        return result["display_id"]

    async def issue_mimikatz(self, agent_id: int, commands) -> int:
        cmds = commands if isinstance(commands, list) else [commands]
        # 'commands' is Array type; the list goes through correctly (no per-char split).
        return await self.issue(agent_id, "mimikatz", args={"commands": cmds})

    async def execute_mimikatz(
        self, agent_id: int, commands, timeout: int = 90
    ) -> TaskResult:
        return await self.task_result(
            await self.issue_mimikatz(agent_id, commands), timeout=timeout
        )

    async def issue_make_token(
        self, agent_id: int, username: str, password: str, net_only: bool = True
    ) -> int:
        return await self.issue(
            agent_id,
            "make_token",
            args={"username": username, "password": password, "netOnly": net_only},
        )

    async def make_token(
        self, agent_id: int, username: str, password: str, net_only: bool = True,
        timeout: int = 20,
    ) -> TaskResult:
        return await self.task_result(
            await self.issue_make_token(agent_id, username, password, net_only=net_only),
            timeout=timeout,
        )

    # ---- жизненный цикл ---------------------------------------------------

    async def remove_callback(self, agent_id: int) -> dict:
        """Погасить callback (active=False) - аналог удаления в UI."""
        await self.payload_type(agent_id)  # проверка существования
        res = await mythic.update_callback(
            mythic=self._m, callback_display_id=agent_id, active=False
        )
        self._payload_cache.pop(agent_id, None)
        return res

    async def issue_set_sleep(
        self, agent_id: int, interval: int, jitter: int | None = None
    ) -> int:
        args: dict = {"interval": interval}
        if jitter is not None:
            args["jitter"] = jitter
        return await self.issue(agent_id, "sleep", args=args)

    async def set_sleep(
        self, agent_id: int, interval: int, jitter: int | None = None, timeout: int = 20
    ) -> TaskResult:
        return await self.task_result(
            await self.issue_set_sleep(agent_id, interval, jitter=jitter), timeout=timeout
        )

    async def issue_exit(self, agent_id: int) -> int:
        return await self.issue(agent_id, "exit")

    async def exit_agent(self, agent_id: int, timeout: int = 10) -> TaskResult:
        return await self.task_result(await self.issue_exit(agent_id), timeout=timeout)


def _seconds_since(last_checkin: object) -> float | None:
    """Seconds since the callback's last check-in; None if empty/unparseable."""
    if not last_checkin or not isinstance(last_checkin, str):
        return None
    try:
        ts = datetime.fromisoformat(last_checkin)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (datetime.now(UTC) - ts).total_seconds()


def _args_to_line(args: dict) -> str:
    """Свести простые аргументы к командной строке для беспараметрических команд."""
    return " ".join(str(v) for v in args.values())


def _b64decode(value) -> bytes:
    """Mythic хранит response_text в base64; декодируем, не падая на мусоре."""
    if not value:
        return b""
    if isinstance(value, str):
        value = value.encode()
    try:
        return base64.b64decode(value)
    except (binascii.Error, ValueError):
        return value if isinstance(value, bytes) else bytes(value)
