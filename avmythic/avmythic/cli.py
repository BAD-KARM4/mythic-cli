"""Точка входа: поднять MCP-сервер по stdio.

Креды берутся из аргументов или переменных окружения (MYTHIC_USERNAME,
MYTHIC_PASSWORD, MYTHIC_HOST, MYTHIC_PORT), чтобы не хранить пароль в конфиге.
"""

from __future__ import annotations

import argparse
import asyncio
import os

from .client import MythicClient
from .server import build_server


def _arg(value: str | None, env: str) -> str | None:
    return value if value is not None else os.environ.get(env)


async def _main(client: MythicClient) -> None:
    await client.connect()
    mcp = build_server(client)
    await mcp.run_stdio_async()


def main() -> None:
    parser = argparse.ArgumentParser(description="Типизированный MCP-адаптер Mythic C2")
    parser.add_argument("username", nargs="?", help="Mythic API username (или MYTHIC_USERNAME)")
    parser.add_argument("password", nargs="?", help="Mythic API password (или MYTHIC_PASSWORD)")
    parser.add_argument("host", nargs="?", help="Mythic host (или MYTHIC_HOST)")
    parser.add_argument("port", nargs="?", help="Mythic port (или MYTHIC_PORT)")
    parser.add_argument("--no-ssl", action="store_true", help="Отключить TLS")
    parser.add_argument("--connect-timeout", type=int, default=30)
    args = parser.parse_args()

    username = _arg(args.username, "MYTHIC_USERNAME")
    password = _arg(args.password, "MYTHIC_PASSWORD")
    host = _arg(args.host, "MYTHIC_HOST")
    port = _arg(args.port, "MYTHIC_PORT")

    missing = [n for n, v in
               [("username", username), ("password", password), ("host", host), ("port", port)]
               if not v]
    if missing:
        parser.error(f"Не заданы: {', '.join(missing)}")

    client = MythicClient(
        username=username,
        password=password,
        server_ip=host,
        server_port=int(port),
        ssl=not args.no_ssl,
        connect_timeout=args.connect_timeout,
    )
    asyncio.run(_main(client))


if __name__ == "__main__":
    main()
