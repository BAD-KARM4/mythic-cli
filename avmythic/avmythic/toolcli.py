"""Console tool for controlling Mythic C2.

Why a CLI and not an MCP server. The agent runs tools as ordinary commands in
its own environment, not over the network, so C2 control is shipped as a console
tool invoked the same way as any other tool. All domain logic (payload-type
command schema, async issue and poll, output decoding, lifecycle) is reused from
the avmythic package unchanged - only the shell differs.

Output contract - always JSON on stdout, envelope `{ok, action, data?, error?}`.
Exit code 0 when `ok=true`, otherwise 1. Long operations do not hang the call:
the tool itself owns the wait. `task` returns a snapshot immediately and hands
the wait to a background process; `run` waits in the foreground up to a finite
window and then hands off too; a dead beacon is detected and returned
terminally, so nothing hangs and the agent does not have to poll.

Connecting to Mythic - from the MYTHIC_USERNAME/PASSWORD/HOST/PORT environment
variables (injected into the environment), from the matching flags, or from a
credentials file (see --config).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .client import MythicClient, TaskResult, TaskSnapshot
from .errors import AdapterError
from .state import (
    DONE,
    ERRORED,
    RUNNING,
    TIMED_OUT,
    UNREACHABLE,
    dead_threshold,
    decide_state,
    is_terminal,
)

# Upper bound of the SYNCHRONOUS wait in a single call: exec into the pod is
# capped by a timeout, so we do not wait longer in the foreground - past that the
# background process holds the wait and the call returns a non-terminal snapshot.
_MAX_WAIT = 110
_DEFAULT_WAIT = 20


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# Background-poll parameters (the tool itself owns the loop, not the agent).
# Overridable via environment variables - handy for different beacon profiles.
_POLL_INTERVAL = _env_int("MYTHICCTL_POLL_INTERVAL", 5)  # Mythic poll period, s
_DEAD_FACTOR = _env_float("MYTHICCTL_DEAD_FACTOR", 3.0)  # overdue multiple that means death
_DEAD_FLOOR = _env_int("MYTHICCTL_DEAD_FLOOR", 90)  # lower bound of beacon death, s
_MAX_TOTAL = _env_int("MYTHICCTL_MAX_TOTAL", 1800)  # absolute wait ceiling, s

# Credentials file: written once when the environment is provisioned, so
# credentials are NOT passed on every call. Resolution precedence: CLI flag >
# environment variable > this file.
_CONFIG_ENV = "MYTHICCTL_CONFIG"
_CONFIG_DEFAULTS = ("/etc/mythicctl/credentials", "~/.config/mythicctl/credentials")

# Task spool on the pod: the background process writes the result here, the agent
# reads it locally (no network, no loop). The directory persists within a run.
_SPOOL_ENV = "MYTHICCTL_SPOOL"
_SPOOL_DEFAULTS = (
    "/workspace/.mythicctl/tasks",
    "~/.mythicctl/tasks",
    "/tmp/.mythicctl/tasks",
)


def _emit(action: str, *, data: object | None = None, error: str | None = None) -> int:
    """Print the JSON envelope and return the process exit code."""
    ok = error is None
    envelope: dict = {"ok": ok, "action": action}
    if data is not None:
        envelope["data"] = data
    if error is not None:
        envelope["error"] = error
    json.dump(envelope, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0 if ok else 1


def _task_dict(tr: TaskResult) -> dict:
    return {
        "task_id": tr.task_id,
        "status": tr.status,
        "completed": tr.completed,
        "timed_out": tr.timed_out,
        "errored": tr.errored,
        "output": tr.output,
    }


# ---- credentials from a file (point 2) --------------------------------------


def _parse_env_file(text: str) -> dict:
    """Parse a dotenv-like KEY=VALUE file into a dict. Tolerant of #, blanks, quotes."""
    result: dict = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def load_config_file(path: str | None = None) -> dict:
    """Read the credentials file. Explicit path, else MYTHICCTL_CONFIG, else defaults.

    No file - empty dict (not an error: credentials may come from env/flags).
    """
    candidates: list[str] = []
    if path:
        candidates.append(path)
    elif os.environ.get(_CONFIG_ENV):
        candidates.append(os.environ[_CONFIG_ENV])
    else:
        candidates.extend(_CONFIG_DEFAULTS)
    for cand in candidates:
        p = Path(cand).expanduser()
        if p.is_file():
            try:
                return _parse_env_file(p.read_text(encoding="utf-8"))
            except OSError:
                return {}
    return {}


# ---- task spool on the pod (point 1: the background process writes results) ---


def _spool_dir() -> Path:
    """First writable spool directory; created with mode 0700."""
    candidates = []
    if os.environ.get(_SPOOL_ENV):
        candidates.append(os.environ[_SPOOL_ENV])
    candidates.extend(_SPOOL_DEFAULTS)
    last_err: Exception | None = None
    for cand in candidates:
        p = Path(cand).expanduser()
        try:
            p.mkdir(parents=True, exist_ok=True)
            os.chmod(p, 0o700)
            return p
        except OSError as exc:
            last_err = exc
            continue
    raise AdapterError(f"No writable spool directory available: {last_err}")


def _spool_path(task_id: int) -> Path:
    return _spool_dir() / f"{task_id}.json"


def _write_spool(task_id: int, record: dict) -> None:
    """Atomically write the task record (tmp + rename) so a reader never sees a half-file."""
    record["updated_at"] = time.time()
    path = _spool_path(task_id)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_spool(task_id: int) -> dict | None:
    path = _spool_path(task_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _poll_after(snap: TaskSnapshot | None) -> int:
    """Suggested pause before the next collect: the beacon interval or the poll period."""
    if snap is not None and snap.sleep_interval:
        return max(2, int(snap.sleep_interval))
    return max(2, _POLL_INTERVAL)


def _reason(state: str, snap: TaskSnapshot | None) -> str:
    if state == UNREACHABLE:
        if snap is not None and snap.callback_active is False:
            return "callback inactive - the beacon will not pick the task up"
        return "beacon check-in overdue - nobody to pick the task up"
    if state == TIMED_OUT:
        return f"absolute wait ceiling reached ({_MAX_TOTAL} s), the task may still be alive"
    return ""


def _record(
    task_id: int,
    *,
    agent_id: int | None,
    command: str | None,
    state: str,
    snap: TaskSnapshot | None,
    output: str = "",
    reason: str = "",
    submitted_at: float | None = None,
) -> dict:
    """Build the task record for the spool and for the collect/task/run envelope."""
    terminal = is_terminal(state)
    return {
        "task_id": task_id,
        "agent_id": agent_id,
        "command": command,
        "state": state,
        "status": "" if snap is None else snap.status,
        "completed": state == DONE,
        "errored": state == ERRORED,
        "output": output,
        "reason": reason,
        "poll_after": 0 if terminal else _poll_after(snap),
        "submitted_at": submitted_at if submitted_at is not None else time.time(),
    }


def _conn_env(ns: argparse.Namespace) -> dict:
    """Resolved connection parameters as MYTHIC_* variables for the child process.

    Passed via the environment rather than argv: the password must not show up in `ps`.
    """
    return {
        "MYTHIC_USERNAME": ns._username,
        "MYTHIC_PASSWORD": ns._password,
        "MYTHIC_HOST": ns._host,
        "MYTHIC_PORT": str(ns._port),
    }


def _spawn_waiter(
    task_id: int, agent_id: int | None, command: str | None, ns: argparse.Namespace
) -> None:
    """Start a detached background-poll process in the pod (survives exec close).

    start_new_session detaches it from the exec connection's session; stdio to
    /dev/null. The process polls Mythic itself, detects beacon death and writes
    the terminal result to the spool - the wait hangs neither on exec nor on the
    agent.
    """
    argv = [sys.executable, "-m", "avmythic.toolcli"]
    if ns.no_ssl:
        argv.append("--no-ssl")
    argv += ["_watch", str(task_id)]
    if agent_id is not None:
        argv += ["--agent-id", str(agent_id)]
    if command:
        argv += ["--command", command]
    child_env = {**os.environ, **_conn_env(ns)}
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
        env=child_env,
    )


async def _evaluate(
    cli: MythicClient, task_id: int, picked: bool, start: float
) -> tuple[TaskSnapshot, str]:
    """Take a task snapshot and classify it (the pure decision is in state.decide_state)."""
    snap = await cli.task_snapshot(task_id)
    thr = dead_threshold(
        snap.sleep_interval, snap.sleep_jitter, factor=_DEAD_FACTOR, floor=_DEAD_FLOOR
    )
    state = decide_state(
        status=snap.status,
        completed=snap.completed,
        picked=picked,
        callback_active=snap.callback_active,
        seconds_since_checkin=snap.seconds_since_checkin,
        dead_threshold=thr,
        elapsed=time.time() - start,
        max_total=_MAX_TOTAL,
    )
    return snap, state


async def _terminal_output(cli: MythicClient, task_id: int, state: str) -> str:
    if state not in (DONE, ERRORED):
        return ""
    try:
        return await cli.collect_output(task_id)
    except Exception as exc:  # output collection must not crash the poll
        return f"[output collection failed: {type(exc).__name__}: {exc}]"


def _parse_kv(pairs: list[str] | None) -> dict:
    """Parse repeatable `--arg KEY=VALUE` into a dict of string values.

    Type coercion to the command schema (Array/Number/Boolean/...) is done by
    build_parameters in schema.py - here the values stay strings, we do NOT
    interpret them.
    """
    result: dict = {}
    for item in pairs or []:
        if "=" not in item:
            raise AdapterError(f"Argument '{item}' is not in KEY=VALUE form")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise AdapterError(f"Empty parameter name in '{item}'")
        result[key] = value
    return result


def _build_args(ns: argparse.Namespace) -> dict | None:
    """Assemble command arguments from --arg and --json-args (json takes priority)."""
    args = _parse_kv(getattr(ns, "arg", None))
    raw = getattr(ns, "json_args", None)
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AdapterError(f"--json-args does not parse as JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise AdapterError("--json-args must be a JSON object")
        args.update(parsed)
    return args or None


def _wait(ns: argparse.Namespace) -> int:
    requested = getattr(ns, "timeout", _DEFAULT_WAIT)
    return max(1, min(int(requested), _MAX_WAIT))


# ---- subcommand handlers (each returns an exit code) ------------------------


async def _cmd_agents(cli: MythicClient, ns: argparse.Namespace) -> int:
    rows = []
    for a in await cli.callbacks():
        secs = a.seconds_since_checkin()
        rows.append(
            {
                "id": a.display_id,
                "payload_type": a.payload_type,
                "host": a.host,
                "user": a.user,
                "domain": a.domain,
                "pid": a.pid,
                "process": a.process_name,
                "os": a.os,
                "arch": a.architecture,
                "integrity": a.integrity_level,
                "seconds_since_checkin": None if secs is None else int(secs),
                "description": a.description,
            }
        )
    return _emit("agents", data={"count": len(rows), "agents": rows})


async def _cmd_commands(cli: MythicClient, ns: argparse.Namespace) -> int:
    pt = await cli.payload_type(ns.agent_id)
    cmds = sorted(await cli.commands(pt))
    return _emit("commands", data={"agent_id": ns.agent_id, "payload_type": pt, "commands": cmds})


async def _cmd_describe(cli: MythicClient, ns: argparse.Namespace) -> int:
    pt = await cli.payload_type(ns.agent_id)
    spec = await cli.command_spec(pt, ns.command)
    params = [
        {
            "name": p.name,
            "cli_name": p.cli_name,
            "type": p.type,
            "required": p.required,
            "default": p.default_value,
            "group": p.group,
            "choices": p.choices,
        }
        for p in spec.parameters
    ]
    return _emit(
        "describe",
        data={
            "agent_id": ns.agent_id,
            "payload_type": pt,
            "command": ns.command,
            "has_parameters": spec.has_parameters,
            "groups": spec.groups(),
            "parameters": params,
        },
    )


async def _track(
    cli: MythicClient,
    ns: argparse.Namespace,
    action: str,
    *,
    agent_id: int | None,
    command: str | None,
    task_id: int,
    foreground: int,
) -> int:
    """Poll the task in the foreground up to `foreground` s, then hand off to a background process.

    A short command finishes right here, in a single call (no background process
    is needed - no zombies). A long one, once the window is exhausted, is handed
    to a detached process that keeps polling on its own; the call returns a
    non-terminal snapshot. A dead beacon is detected and returned terminally
    while still in the foreground - the call does not hang.
    """
    submitted_at = (_read_spool(task_id) or {}).get("submitted_at") or time.time()
    deadline = submitted_at + max(0, foreground)
    picked = False
    rec: dict | None = None
    while True:
        snap, state = await _evaluate(cli, task_id, picked, submitted_at)
        if state == RUNNING:
            picked = True
        if is_terminal(state):
            output = await _terminal_output(cli, task_id, state)
            rec = _record(
                task_id, agent_id=agent_id, command=command, state=state, snap=snap,
                output=output, reason=_reason(state, snap), submitted_at=submitted_at,
            )
            _write_spool(task_id, rec)
            return _emit(action, data=rec)
        rec = _record(
            task_id, agent_id=agent_id, command=command, state=state, snap=snap,
            submitted_at=submitted_at,
        )
        _write_spool(task_id, rec)
        if time.time() >= deadline:
            break
        await asyncio.sleep(min(_POLL_INTERVAL, max(1, deadline - time.time())))

    # Window exhausted, task still alive - the background process holds the wait, not the agent.
    _spawn_waiter(task_id, agent_id, command, ns)
    rec = {**(rec or {}), "handed_off": True}
    return _emit(action, data=rec)


async def _cmd_task(cli: MythicClient, ns: argparse.Namespace) -> int:
    """Issue a task and return a snapshot at once, handing the wait to a background process."""
    task_id = await cli.issue(
        ns.agent_id, ns.command, args=_build_args(ns), command_line=ns.command_line
    )
    return await _track(
        cli, ns, "task", agent_id=ns.agent_id, command=ns.command,
        task_id=task_id, foreground=0,
    )


async def _cmd_run(cli: MythicClient, ns: argparse.Namespace) -> int:
    """Issue a task and wait in the foreground; hand a long one to a background process."""
    task_id = await cli.issue(
        ns.agent_id, ns.command, args=_build_args(ns), command_line=ns.command_line
    )
    return await _track(
        cli, ns, "run", agent_id=ns.agent_id, command=ns.command,
        task_id=task_id, foreground=_wait(ns),
    )


async def _cmd_collect(cli: MythicClient, ns: argparse.Namespace) -> int:
    """Collect the result of a previously issued task. A terminal one is read from the local spool.

    Without --timeout (collect default) and with a ready spool record the answer
    is instant, no network and no loop - the background process already wrote it.
    If the result is not ready yet and a wait is requested, we top it up with a
    bounded poll and, if needed, re-spawn the background process (in case the pod
    was restarted).
    """
    rec = _read_spool(ns.task_id)
    wait_requested = bool(getattr(ns, "timeout", 0) and ns.timeout > 0)
    if rec is not None and is_terminal(rec.get("state", "")):
        return _emit(ns.cmd, data=rec)
    if rec is not None and not wait_requested:
        return _emit(ns.cmd, data=rec)  # instant local non-terminal snapshot
    agent_id = rec.get("agent_id") if rec else None
    command = rec.get("command") if rec else None
    return await _track(
        cli, ns, ns.cmd, agent_id=agent_id, command=command,
        task_id=ns.task_id, foreground=_wait(ns) if wait_requested else 0,
    )


async def _cmd_watch(cli: MythicClient, ns: argparse.Namespace) -> int:
    """Background poll (detached process): loop until a terminal state, writing the spool.

    An internal subcommand, launched by the tool itself via _spawn_waiter. Prints
    nothing (stdio to /dev/null); its only result is the terminal spool record
    that collect then reads instantly.
    """
    task_id = ns.task_id
    existing = _read_spool(task_id)
    if existing is not None and is_terminal(existing.get("state", "")):
        return 0
    submitted_at = (existing or {}).get("submitted_at") or time.time()
    start = time.time()
    picked = False
    while True:
        try:
            snap, state = await _evaluate(cli, task_id, picked, start)
        except Exception as exc:  # a transient query error must not crash the poll
            if time.time() - start >= _MAX_TOTAL:
                _write_spool(task_id, _record(
                    task_id, agent_id=ns.agent_id, command=ns.command, state=TIMED_OUT,
                    snap=None, reason=f"poll interrupted: {type(exc).__name__}: {exc}",
                    submitted_at=submitted_at,
                ))
                return 0
            await asyncio.sleep(_POLL_INTERVAL)
            continue
        if state == RUNNING:
            picked = True
        if is_terminal(state):
            output = await _terminal_output(cli, task_id, state)
            _write_spool(task_id, _record(
                task_id, agent_id=ns.agent_id, command=ns.command, state=state, snap=snap,
                output=output, reason=_reason(state, snap), submitted_at=submitted_at,
            ))
            return 0
        _write_spool(task_id, _record(
            task_id, agent_id=ns.agent_id, command=ns.command, state=state, snap=snap,
            submitted_at=submitted_at,
        ))
        await asyncio.sleep(_POLL_INTERVAL)


async def _cmd_shell(cli: MythicClient, ns: argparse.Namespace) -> int:
    command_line = " ".join(ns.cmd).strip()
    if not command_line:
        raise AdapterError("Empty shell command")
    task_id = await cli.issue(ns.agent_id, "shell", command_line=command_line)
    return await _track(
        cli, ns, "shell", agent_id=ns.agent_id, command="shell",
        task_id=task_id, foreground=_DEFAULT_WAIT,
    )


async def _cmd_read_file(cli: MythicClient, ns: argparse.Namespace) -> int:
    task_id = await cli.issue_read_file(ns.agent_id, ns.path)
    return await _track(
        cli, ns, "read-file", agent_id=ns.agent_id, command="read-file",
        task_id=task_id, foreground=_wait(ns),
    )


def _read_local(path_str: str) -> tuple[str, bytes]:
    local = Path(path_str)
    if not local.is_file():
        raise AdapterError(f"Local file not found: {local}")
    return local.name, local.read_bytes()


async def _cmd_upload(cli: MythicClient, ns: argparse.Namespace) -> int:
    filename, contents = await asyncio.to_thread(_read_local, ns.local_path)
    task_id = await cli.issue_upload(ns.agent_id, filename, ns.remote_path, contents)
    return await _track(
        cli, ns, "upload", agent_id=ns.agent_id, command="upload",
        task_id=task_id, foreground=_wait(ns),
    )


async def _cmd_mimikatz(cli: MythicClient, ns: argparse.Namespace) -> int:
    task_id = await cli.issue_mimikatz(ns.agent_id, list(ns.commands))
    return await _track(
        cli, ns, "mimikatz", agent_id=ns.agent_id, command="mimikatz",
        task_id=task_id, foreground=_wait(ns),
    )


async def _cmd_make_token(cli: MythicClient, ns: argparse.Namespace) -> int:
    task_id = await cli.issue_make_token(
        ns.agent_id, ns.username, ns.password, net_only=not ns.no_net_only
    )
    return await _track(
        cli, ns, "make-token", agent_id=ns.agent_id, command="make_token",
        task_id=task_id, foreground=_wait(ns),
    )


async def _cmd_remove_callback(cli: MythicClient, ns: argparse.Namespace) -> int:
    res = await cli.remove_callback(ns.agent_id)
    return _emit("remove-callback", data={"agent_id": ns.agent_id, "result": res})


async def _cmd_set_sleep(cli: MythicClient, ns: argparse.Namespace) -> int:
    task_id = await cli.issue_set_sleep(ns.agent_id, ns.interval, jitter=ns.jitter)
    return await _track(
        cli, ns, "set-sleep", agent_id=ns.agent_id, command="sleep",
        task_id=task_id, foreground=_wait(ns),
    )


async def _cmd_exit_agent(cli: MythicClient, ns: argparse.Namespace) -> int:
    task_id = await cli.issue_exit(ns.agent_id)
    return await _track(
        cli, ns, "exit-agent", agent_id=ns.agent_id, command="exit",
        task_id=task_id, foreground=_wait(ns),
    )


# ---- parser assembly --------------------------------------------------------


def _add_wait(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--timeout", type=int, default=_DEFAULT_WAIT,
        help=f"wait, s (default {_DEFAULT_WAIT}, max {_MAX_WAIT})",
    )


def _add_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--arg", action="append", metavar="KEY=VALUE",
                   help="command parameter (repeatable); type coerced per the Mythic schema")
    p.add_argument("--json-args", metavar="JSON",
                   help="parameters as a single JSON object (takes priority over --arg)")
    p.add_argument("--command-line", metavar="STR",
                   help="pass an operator-string argument instead of structured parameters")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mythicctl",
        description="Control Mythic C2 (output - JSON).",
    )
    parser.add_argument("--username", help="Mythic API username (or MYTHIC_USERNAME)")
    parser.add_argument("--password", help="Mythic API password (or MYTHIC_PASSWORD)")
    parser.add_argument("--host", help="Mythic host (or MYTHIC_HOST)")
    parser.add_argument("--port", help="Mythic port (or MYTHIC_PORT)")
    parser.add_argument("--no-ssl", action="store_true", help="disable TLS")
    parser.add_argument("--connect-timeout", type=int, default=30)
    parser.add_argument(
        "--config", metavar="FILE",
        help="credentials file (default MYTHICCTL_CONFIG or /etc/mythicctl/credentials); "
             "precedence flag > env > file",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("agents", help="list active callbacks").set_defaults(fn=_cmd_agents)

    p = sub.add_parser("commands", help="commands available to the agent type")
    p.add_argument("agent_id", type=int)
    p.set_defaults(fn=_cmd_commands)

    p = sub.add_parser("describe", help="command parameter schema")
    p.add_argument("agent_id", type=int)
    p.add_argument("command")
    p.set_defaults(fn=_cmd_describe)

    p = sub.add_parser("task", help="issue a task, return a snapshot; wait runs in the background")
    p.add_argument("agent_id", type=int)
    p.add_argument("command")
    _add_args(p)
    p.set_defaults(fn=_cmd_task)

    p = sub.add_parser("run", help="issue and wait in foreground; long ones run in background")
    p.add_argument("agent_id", type=int)
    p.add_argument("command")
    _add_args(p)
    _add_wait(p)
    p.set_defaults(fn=_cmd_run)

    # output - active collection (waits in the foreground, default timeout); collect -
    # instant local (reads the spool, no network, no wait). Both read the terminal
    # result from the spool, written by the background process.
    p = sub.add_parser("output", help="top up the task output by task_id (waits in the foreground)")
    p.add_argument("task_id", type=int)
    _add_wait(p)
    p.set_defaults(fn=_cmd_collect)

    p = sub.add_parser("collect", help="fetch result from local spool (instant, no network)")
    p.add_argument("task_id", type=int)
    p.add_argument("--timeout", type=int, default=0,
                   help="0 - instant local snapshot (default); >0 - top up with an active poll")
    p.set_defaults(fn=_cmd_collect)

    # Internal background-poll subcommand (launched by the tool itself, not the operator).
    p = sub.add_parser("_watch")
    p.add_argument("task_id", type=int)
    p.add_argument("--agent-id", dest="agent_id", type=int, default=None)
    p.add_argument("--command", default=None)
    p.set_defaults(fn=_cmd_watch)

    # cmd takes the whole rest of the line (including flags like -la), so shell has
    # no --timeout of its own: it would be swallowed by the command. For a different
    # timeout use `run <agent> shell --command-line "<cmd>" --timeout N`.
    p = sub.add_parser("shell", help="quick `shell <cmd...>` (default wait)")
    p.add_argument("agent_id", type=int)
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="the whole command (to end of line)")
    p.set_defaults(fn=_cmd_shell)

    p = sub.add_parser("read-file", help="read a file (cat/download per schema)")
    p.add_argument("agent_id", type=int)
    p.add_argument("path")
    _add_wait(p)
    p.set_defaults(fn=_cmd_read_file)

    p = sub.add_parser("upload", help="upload a local file to the agent host")
    p.add_argument("agent_id", type=int)
    p.add_argument("local_path")
    p.add_argument("remote_path")
    _add_wait(p)
    p.set_defaults(fn=_cmd_upload)

    p = sub.add_parser("mimikatz", help="run mimikatz (Array argument)")
    p.add_argument("agent_id", type=int)
    p.add_argument("commands", nargs="+", help="one or more mimikatz commands")
    _add_wait(p)
    p.set_defaults(fn=_cmd_mimikatz)

    p = sub.add_parser("make-token", help="make_token (impersonate by credentials)")
    p.add_argument("agent_id", type=int)
    p.add_argument("username")
    p.add_argument("password")
    p.add_argument("--no-net-only", action="store_true", help="not network-only (logon type 9)")
    _add_wait(p)
    p.set_defaults(fn=_cmd_make_token)

    p = sub.add_parser("remove-callback", help="kill the callback (active=False)")
    p.add_argument("agent_id", type=int)
    p.set_defaults(fn=_cmd_remove_callback)

    p = sub.add_parser("set-sleep", help="change the poll interval")
    p.add_argument("agent_id", type=int)
    p.add_argument("interval", type=int)
    p.add_argument("--jitter", type=int, default=None)
    _add_wait(p)
    p.set_defaults(fn=_cmd_set_sleep)

    p = sub.add_parser("exit-agent", help="terminate the agent on the host")
    p.add_argument("agent_id", type=int)
    _add_wait(p)
    p.set_defaults(fn=_cmd_exit_agent)

    return parser


def _resolve(value: str | None, env: str, file_creds: dict) -> str | None:
    """Resolve a parameter: CLI flag > environment variable > credentials file."""
    if value is not None:
        return value
    if os.environ.get(env):
        return os.environ[env]
    return file_creds.get(env)


def _try_local_collect(ns: argparse.Namespace) -> int | None:
    """Answer a collect/output locally from the spool, with no network or credentials.

    Possible only when no network is needed: a terminal spool record (always
    local), or `collect` without a wait (--timeout 0) and a record present. Any
    other case needs Mythic and is handled after connecting.
    """
    if getattr(ns, "fn", None) is not _cmd_collect:
        return None
    rec = _read_spool(ns.task_id)
    if rec is None:
        return None
    wait_requested = bool(getattr(ns, "timeout", 0) and ns.timeout > 0)
    if is_terminal(rec.get("state", "")) or not wait_requested:
        return _emit(ns.cmd, data=rec)
    return None


async def _run(ns: argparse.Namespace) -> int:
    local = _try_local_collect(ns)
    if local is not None:
        return local

    file_creds = load_config_file(getattr(ns, "config", None))
    username = _resolve(ns.username, "MYTHIC_USERNAME", file_creds)
    password = _resolve(ns.password, "MYTHIC_PASSWORD", file_creds)
    host = _resolve(ns.host, "MYTHIC_HOST", file_creds)
    port = _resolve(ns.port, "MYTHIC_PORT", file_creds)
    missing = [n for n, v in
               [("username", username), ("password", password), ("host", host), ("port", port)]
               if not v]
    if missing:
        return _emit(ns.cmd, error=f"connection parameters not set: {', '.join(missing)}")

    # Stash connection parameters on ns - _spawn_waiter builds the child process
    # environment from them (the password is passed via the environment, not argv,
    # so it does not show up in ps).
    ns._username, ns._password, ns._host, ns._port = username, password, host, port

    cli = MythicClient(
        username=username, password=password, server_ip=host, server_port=int(port),
        ssl=not ns.no_ssl, connect_timeout=ns.connect_timeout,
    )
    try:
        await cli.connect()
        return await ns.fn(cli, ns)
    except AdapterError as exc:
        # Expected domain errors (command unavailable, parameters, no agent) - as text.
        return _emit(ns.cmd, error=f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # any other error is also reported truthfully, no stacktrace crash
        return _emit(ns.cmd, error=f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    ns = build_parser().parse_args(argv)
    return asyncio.run(_run(ns))


if __name__ == "__main__":
    raise SystemExit(main())
