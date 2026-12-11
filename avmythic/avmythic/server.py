"""MCP-инструменты поверх MythicClient.

Правила слоя:
  * Инструменты правдивы: возвращают реальный статус/вывод/ошибку задачи,
    отличают «ещё выполняется» (таймаут) от «ошибка» и от «успех».
  * Долгие операции не блокируют вызов бесконечно: ожидание ограничено, а при
    превышении возвращается task_id для последующего опроса (get_task_output).
  * Ошибки адаптера доходят до вызывающего текстом, а не маскируются.
"""

from __future__ import annotations

import base64
import json

from mcp.server.fastmcp import FastMCP

from .client import CallbackInfo, MythicClient, TaskResult
from .errors import AdapterError

# Потолок ожидания в одном вызове: держим ниже клиентского лимита инструмента,
# чтобы вызов не «подвисал» и не уходил в фон.
_MAX_WAIT = 110

_INTEGRITY = {0: "unknown", 1: "low", 2: "medium", 3: "high", 4: "system"}


def _clamp(timeout: int) -> int:
    return max(1, min(int(timeout), _MAX_WAIT))


def _fmt_agent(c: CallbackInfo) -> str:
    secs = c.seconds_since_checkin()
    if secs is None:
        liveness = "last_checkin: н/д"
    else:
        state = "жив" if secs < 60 else ("тихо" if secs < 600 else "вероятно мёртв")
        liveness = f"last_checkin: {c.last_checkin} ({int(secs)} c назад, {state})"
    integ = _INTEGRITY.get(c.integrity_level, str(c.integrity_level))
    return (
        f"ID {c.display_id} | {c.payload_type} | {c.host} | {c.user}"
        f"{('@' + c.domain) if c.domain else ''} | os: {c.os or 'н/д'} | "
        f"integrity: {integ} | pid: {c.pid} ({c.process_name}) | {liveness}"
    )


def _fmt_result(tr: TaskResult) -> str:
    lines = [f"task_id: {tr.task_id}", f"status: {tr.status or '(ещё нет статуса)'}"]
    if tr.timed_out:
        lines.append(
            "ОЖИДАНИЕ ПРЕВЫШЕНО: задача продолжает выполняться. "
            f"Опросите позже: get_task_output(task_id={tr.task_id})."
        )
    elif tr.errored:
        lines.append("ЗАДАЧА ЗАВЕРШИЛАСЬ С ОШИБКОЙ (см. вывод).")
    elif tr.completed:
        lines.append("задача завершена успешно.")
    lines.append("--- output ---")
    lines.append(tr.output if tr.output else "(вывод пуст)")
    return "\n".join(lines)


def build_server(client: MythicClient) -> FastMCP:
    mcp = FastMCP("avmythic_mcp")

    async def _guard(coro):
        try:
            return await coro
        except AdapterError as exc:
            return f"ERROR: {exc}"
        except Exception as exc:  # не прячем неожиданное - показываем тип и текст
            return f"ERROR ({type(exc).__name__}): {exc}"

    @mcp.tool()
    async def list_agents() -> str:
        """Список активных агентов с типом payload, ОС, integrity и временем last check-in."""
        async def _run():
            agents = await client.callbacks()
            if not agents:
                return "Активных агентов нет."
            return "\n".join(_fmt_agent(c) for c in agents)
        return await _guard(_run())

    @mcp.tool()
    async def list_commands(agent_id: int) -> str:
        """Перечислить команды, доступные данному агенту (по его типу payload)."""
        async def _run():
            pt = await client.payload_type(agent_id)
            cmds = sorted(await client.commands(pt))
            return f"payload_type: {pt}\ncommands ({len(cmds)}):\n" + ", ".join(cmds)
        return await _guard(_run())

    @mcp.tool()
    async def describe_command(agent_id: int, command: str) -> str:
        """Показать схему параметров команды для типа payload данного агента."""
        async def _run():
            pt = await client.payload_type(agent_id)
            spec = await client.command_spec(pt, command)
            if not spec.has_parameters:
                return f"{command} ({pt}): структурных параметров нет - передавайте аргумент строкой."
            rows = [f"{command} ({pt}):"]
            for p in spec.parameters:
                req = "required" if p.required else "optional"
                rows.append(
                    f"  [{p.group}] {p.name} (cli: {p.cli_name}) : {p.type} : {req}"
                    + (f" : default={p.default_value}" if p.default_value else "")
                )
            return "\n".join(rows)
        return await _guard(_run())

    @mcp.tool()
    async def run_command(
        agent_id: int, command: str, arguments_json: str = "{}", timeout_seconds: int = 20
    ) -> str:
        """Выдать команду с типизированными аргументами (JSON-объект по именам параметров).

        Аргументы валидируются и приводятся по реальной схеме команды из Mythic.
        """
        async def _run():
            try:
                args = json.loads(arguments_json) if arguments_json else {}
            except json.JSONDecodeError as exc:
                return f"ERROR: arguments_json - невалидный JSON: {exc}"
            if not isinstance(args, dict):
                return "ERROR: arguments_json должен быть JSON-объектом"
            tr = await client.run_and_wait(
                agent_id, command, args=args, timeout=_clamp(timeout_seconds)
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def run_command_line(
        agent_id: int, command: str, command_line: str = "", timeout_seconds: int = 20
    ) -> str:
        """Выдать команду в оператор-стиле (строкой). Mythic сам разбирает синтаксис."""
        async def _run():
            tr = await client.run_and_wait(
                agent_id, command, command_line=command_line, timeout=_clamp(timeout_seconds)
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def run_shell(agent_id: int, command_line: str, timeout_seconds: int = 20) -> str:
        """Выполнить команду через shell агента."""
        async def _run():
            tr = await client.run_and_wait(
                agent_id, "shell", command_line=command_line, timeout=_clamp(timeout_seconds)
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def get_task_output(task_id: int, timeout_seconds: int = 20) -> str:
        """Опросить статус и вывод ранее выданной задачи по её task_id."""
        async def _run():
            tr = await client.task_result(task_id, timeout=_clamp(timeout_seconds))
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def read_file(agent_id: int, path: str, timeout_seconds: int = 20) -> str:
        """Прочитать файл на хосте агента (команда подбирается под тип payload)."""
        async def _run():
            tr = await client.read_file(agent_id, path, timeout=_clamp(timeout_seconds))
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def upload_file(
        agent_id: int, file_name: str, remote_path: str, content_b64: str,
        timeout_seconds: int = 30,
    ) -> str:
        """Загрузить файл на хост агента. content_b64 - содержимое в base64."""
        async def _run():
            try:
                data = base64.b64decode(content_b64, validate=True)
            except (ValueError, Exception) as exc:
                return f"ERROR: content_b64 - невалидный base64: {exc}"
            tr = await client.upload_file(
                agent_id, file_name, remote_path, data, timeout=_clamp(timeout_seconds)
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def execute_mimikatz(
        agent_id: int, commands: str, timeout_seconds: int = 90
    ) -> str:
        """Выполнить mimikatz. commands - одна команда или JSON-массив команд.

        Внимание: mimikatz может быть долгим; при превышении ожидания вернётся
        task_id для опроса через get_task_output.
        """
        async def _run():
            parsed = commands
            if commands.strip().startswith("["):
                try:
                    parsed = json.loads(commands)
                except json.JSONDecodeError:
                    parsed = commands
            tr = await client.execute_mimikatz(
                agent_id, parsed, timeout=_clamp(timeout_seconds)
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def make_token(
        agent_id: int, username: str, password: str, net_only: bool = True,
        timeout_seconds: int = 20,
    ) -> str:
        """Создать токен другого пользователя (make_token; только Windows-агенты)."""
        async def _run():
            tr = await client.make_token(
                agent_id, username, password, net_only, timeout=_clamp(timeout_seconds)
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def remove_callback(agent_id: int) -> str:
        """Погасить callback (active=False) - убрать агента из активных."""
        async def _run():
            res = await client.remove_callback(agent_id)
            status = (res or {}).get("status", "unknown")
            return f"callback {agent_id}: active=false, status={status}"
        return await _guard(_run())

    @mcp.tool()
    async def set_sleep(
        agent_id: int, interval: int, jitter: int = -1, timeout_seconds: int = 20
    ) -> str:
        """Изменить интервал (и jitter) опроса агента. jitter=-1 - не менять."""
        async def _run():
            tr = await client.set_sleep(
                agent_id, interval,
                None if jitter < 0 else jitter,
                timeout=_clamp(timeout_seconds),
            )
            return _fmt_result(tr)
        return await _guard(_run())

    @mcp.tool()
    async def exit_agent(agent_id: int, timeout_seconds: int = 10) -> str:
        """Завершить работу агента на хосте (команда exit)."""
        async def _run():
            tr = await client.exit_agent(agent_id, timeout=_clamp(timeout_seconds))
            return _fmt_result(tr)
        return await _guard(_run())

    return mcp
