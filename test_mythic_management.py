"""Проверки mythic-management без панели: чистые функции и клиент против местного сервера-заглушки.

Запуск: python3 -m unittest test_mythic_management
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import importlib.util
import json
import os
import pathlib
import re
import socket
import subprocess
import tempfile
import threading
import types
import unittest
import zipfile
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

SOURCE = pathlib.Path(__file__).with_name("mythic-management")


def load() -> types.ModuleType:
    spec = importlib.util.spec_from_loader("mythic_management", loader=None)
    module = importlib.util.module_from_spec(spec)
    exec(compile(SOURCE.read_text(), str(SOURCE), "exec"), module.__dict__)
    return module


cli = load()


class _Stub(http.server.BaseHTTPRequestHandler):
    """Панель-заглушка: запоминает запросы, отвечает как настоящая панель."""

    seen: list[tuple[str, str, dict, bytes]] = []

    def log_message(self, *_: object) -> None:
        return

    def _reply(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        _Stub.seen.append(("POST", self.path, dict(self.headers), body))
        if self.path == "/auth":
            account = json.loads(body)
            if account["password"] == "secret":
                self._reply(
                    200,
                    json.dumps(
                        {
                            "access_token": "h."
                            + base64.urlsafe_b64encode(b'{"exp":9999999999}').decode().rstrip("=")
                            + ".s"
                        }
                    ).encode(),
                )
            else:
                self._reply(401, b'{"error": "unauthorized"}')
        elif self.path == "/v1/graphql":
            request = json.loads(body)
            query = request["query"]
            if "zero" in query:
                self._reply(200, b'{"data": {"answer": {"affected_rows": 0}}}')
            elif "affected" in query:
                self._reply(200, b'{"data": {"answer": {"affected_rows": 2}}}')
            elif "consuming_container" in query:
                services = [
                    {"name": "logger", "type": "logging", "subscriptions": ["new_callback", "new_file"]},
                    {"name": "hooks", "type": "webhook", "subscriptions": "[]"},
                ]
                self._reply(200, json.dumps({"data": {"consuming_container": services}}).encode())
            elif "consumingServicesTest" in query:
                self._reply(200, b'{"data": {"probe": {"status": "success", "error": ""}}}')
            elif "filemeta" in query:
                self._reply(200, b'{"data": {"answer": [{"agent_file_id": "binary-uuid"}]}}')
            elif "previewFile" in query:
                content = (
                    b"\x00\xff" if request["variables"]["f"] == "binary-uuid" else "текст файла\n".encode()
                )
                answer = {
                    "status": "success",
                    "error": "",
                    "contents": base64.b64encode(content).decode(),
                    "filename": "a.txt",
                    "full_remote_path": "/tmp/a.txt",
                    "host": "PC-1",
                    "size": "13",
                }
                self._reply(200, json.dumps({"data": {"answer": answer}}).encode())
            elif "broken" in query:
                self._reply(200, b'{"errors": [{"message": "not a valid graphql query"}]}')
            elif "failing" in query:
                self._reply(
                    200, b'{"data": {"answer": {"status": "error", "error": "Function not implemented"}}}'
                )
            elif "empty" in query:
                self._reply(200, b'{"data": {"answer": []}}')
            else:
                self._reply(200, json.dumps({"data": {"answer": [{"status": "success", "id": 7}]}}).encode())
        elif self.path.startswith("/api/v1.4/task_upload_file_webhook"):
            self._reply(200, b'{"agent_file_id": "file-uuid", "status": "success"}')
        else:
            self._reply(404, b"404 page not found", "text/plain")

    def do_GET(self) -> None:  # noqa: N802
        _Stub.seen.append(("GET", self.path, dict(self.headers), b""))
        if self.path == "/direct/download/file-uuid":
            self._reply(200, b"file-content", "application/octet-stream")
        elif self.path == "/direct/download/report-uuid":
            self._reply(200, b'{"activity": []}')
        else:
            self._reply(404, b"404 page not found", "text/plain")


class PlainTests(unittest.TestCase):
    def test_base64_text_is_decoded_even_with_line_breaks(self) -> None:
        packed = base64.b64encode("uid=0(root)\nmythic-management-beacon\n".encode()).decode()
        self.assertEqual(cli.plain(packed[:20] + "\n" + packed[20:]), "uid=0(root)\nmythic-management-beacon\n")

    def test_plain_text_stays_as_is(self) -> None:
        for value in ("", "done", "Error: creating task", None, 5):
            self.assertEqual(cli.plain(value), value)


class CoerceTests(unittest.TestCase):
    def test_values_take_the_type_of_the_parameter(self) -> None:
        self.assertEqual(cli.coerce("0", "Number", "depth"), 0)
        self.assertEqual(cli.coerce("1.5", "Number", "x"), 1.5)
        self.assertIs(cli.coerce("true", "Boolean", "flag"), True)
        self.assertIs(cli.coerce("0", "Boolean", "flag"), False)
        self.assertEqual(cli.coerce("", "Array", "list"), [])
        self.assertEqual(cli.coerce('["http","websocket"]', "Array", "list"), ["http", "websocket"])
        self.assertEqual(cli.coerce("", "Dictionary", "headers"), {})
        self.assertEqual(cli.coerce('{"a": "b"}', "Dictionary", "headers"), {"a": "b"})
        self.assertEqual(cli.coerce("/etc", "String", "path"), "/etc")
        self.assertEqual(cli.coerce(5, "String", "path"), 5)

    def test_wrong_values_name_the_parameter(self) -> None:
        for kind, value, words in (
            ("Number", "abc", "число"),
            ("Boolean", "maybe", "true или false"),
            ("Dictionary", "[1]", "объект JSON"),
            ("Dictionary", "x", "JSON"),
        ):
            with self.subTest(kind=kind, value=value), self.assertRaisesRegex(cli.ToolError, words):
                cli.coerce(value, kind, "param")


class ChoiceTests(unittest.TestCase):
    def test_common_names_map_to_the_choices_of_the_parameter(self) -> None:
        parameter = {"name": "architecture", "choices": ["AMD_x64", "ARM_x64"]}
        self.assertEqual(cli.choice_value(parameter, "AMD_x64"), "AMD_x64")
        self.assertEqual(cli.choice_value(parameter, "amd64"), "AMD_x64")
        self.assertEqual(cli.choice_value(parameter, "arm64"), "ARM_x64")
        with self.assertRaisesRegex(cli.ToolError, "AMD_x64, ARM_x64"):
            cli.choice_value(parameter, "mips")


class SelectionTests(unittest.TestCase):
    def test_only_given_conditions_are_declared_and_passed(self) -> None:
        empty = cli.Selection()
        query, variables = empty.query("task", "id", 10)
        self.assertEqual((query, variables), ("{ task(order_by:{id:desc}, limit:10) { id } }", {}))

        one = cli.Selection()
        one.add("c", "Int", "{callback:{display_id:{_eq:$c}}}", 1)
        one.add("s", "String", "{status:{_eq:$s}}", None)
        query, variables = one.query("task", "id", 10)
        self.assertEqual(variables, {"c": 1})
        self.assertIn(
            "query($c:Int){ task(order_by:{id:desc}, limit:10, where:{callback:{display_id:{_eq:$c}}}) { id } }",
            query,
        )

        two = cli.Selection()
        two.add("c", "Int", "{a:{_eq:$c}}", 1)
        two.add("s", "String", "{b:{_eq:$s}}", "x")
        query, variables = two.query("task", "id", 10)
        self.assertEqual(variables, {"c": 1, "s": "x"})
        self.assertIn("where:{_and:[{a:{_eq:$c}},{b:{_eq:$s}}]}", query)


class CredentialsTests(unittest.TestCase):
    def test_env_file_is_parsed_like_a_credentials_file(self) -> None:
        values = cli.parse_env_file('# comment\nMYTHIC_HOST=10.0.0.1\nexport MYTHIC_PORT="8443"\nBROKEN\n')
        self.assertEqual(values, {"MYTHIC_HOST": "10.0.0.1", "MYTHIC_PORT": "8443"})


class PanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _Stub.seen = []
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _Stub)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        _Stub.protocol_version = "HTTP/1.0"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def panel(self, password: str = "secret") -> object:
        return cli.Panel(f"http://127.0.0.1:{self.server.server_port}", "alfa-vector-admin", password)

    def test_login_and_graphql(self) -> None:
        panel = self.panel()
        self.assertEqual(
            panel.gql("query($x:Int!){ answer(where:{id:{_eq:$x}}) { status id } }", x=7),
            {"answer": [{"status": "success", "id": 7}]},
        )
        method, path, headers, body = _Stub.seen[-1]
        self.assertEqual((method, path), ("POST", "/v1/graphql"))
        self.assertEqual(json.loads(body)["variables"], {"x": 7})
        self.assertIn("Bearer h.", headers["Authorization"])

    def test_panel_errors_become_tool_errors(self) -> None:
        panel = self.panel()
        with self.assertRaisesRegex(cli.ToolError, "вход в панель не удался"):
            self.panel("wrong").login()
        with self.assertRaisesRegex(cli.ToolError, "not a valid graphql query"):
            panel.gql("broken")
        with self.assertRaisesRegex(cli.ToolError, "Function not implemented"):
            panel.checked("mutation{ failing { status error } }")
        with self.assertRaisesRegex(cli.ToolError, "нет объекта"):
            panel.one("query{ empty { id } }")
        with self.assertRaisesRegex(cli.ToolError, "недоступна"):
            cli.Panel("http://127.0.0.1:9", "u", "p").login()

    def test_upload_and_download_use_the_paths_of_the_mythic_library(self) -> None:
        panel = self.panel()
        source = pathlib.Path(__file__)
        self.assertEqual(panel.upload(source), "file-uuid")
        method, path, headers, body = _Stub.seen[-1]
        self.assertEqual((method, path.split("?")[0]), ("POST", "/api/v1.4/task_upload_file_webhook"))
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="file"; filename="test_mythic_cli.py"', body)
        self.assertEqual(panel.download("file-uuid"), b"file-content")
        with self.assertRaisesRegex(cli.ToolError, "загрузка файла не удалась"):
            panel.download("missing")
        with self.assertRaisesRegex(cli.ToolError, "файл не найден"):
            panel.upload("/nonexistent/file")
        # отчёт панель отдаёт JSON — это тоже файл, он сохраняется как пришёл
        self.assertEqual(panel.download("report-uuid"), b'{"activity": []}')

    def test_affected_rows(self) -> None:
        panel = self.panel()
        self.assertEqual(panel.affected("mutation{ affected { affected_rows } }"), 2)
        with self.assertRaisesRegex(cli.ToolError, "нет объекта"):
            panel.affected("mutation{ zero { affected_rows } }")

    def test_preview_decodes_text_and_names_binary(self) -> None:
        panel = self.panel()
        text = cli.cmd_file_preview(panel, types.SimpleNamespace(ref="file-uuid"))
        self.assertEqual(
            (text["contents"], text.get("binary"), text["filename"], text["host"]),
            ("текст файла\n", None, "a.txt", "PC-1"),
        )
        # по номеру файла инструмент сам находит его agent_file_id
        binary = cli.cmd_file_preview(panel, types.SimpleNamespace(ref="7"))
        self.assertEqual((binary["contents"], binary["binary"]), ("", True))


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _Stub.seen = []
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _Stub)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_a_service_must_run_and_be_subscribed(self) -> None:
        original = cli.current_operation
        cli.current_operation = lambda panel: {"id": 1}
        try:
            panel = cli.Panel(f"http://127.0.0.1:{self.server.server_port}", "u", "secret")
            names = [service["name"] for service in cli.subscribed_services(panel, "log", "new_callback")]
            self.assertEqual(names, ["logger"])
            self.assertEqual(cli.subscribed_services(panel, "log", "new_payload"), [])
            self.assertEqual(cli.subscribed_services(panel, "webhook", "new_callback"), [])
            with self.assertRaisesRegex(cli.ToolError, "нет работающего сервиса-потребителя"):
                cli.cmd_service_test(panel, types.SimpleNamespace(kind="log", type="new_payload"))
            answer = cli.cmd_service_test(panel, types.SimpleNamespace(kind="log", type="new_callback"))
            self.assertEqual((answer["status"], answer["error"]), ("success", ""))
        finally:
            cli.current_operation = original


class InputObjectTests(unittest.TestCase):
    def test_nested_objects_are_written_as_graphql_literals(self) -> None:
        self.assertEqual(
            cli.input_object({"host": "A", "extra": {"a": [1, "x"], "b": {"c": True}}, "n": None}),
            '{host:"A", extra:{a:[1, "x"], b:{c:true}}, n:null}',
        )


class JsonSourceTests(unittest.TestCase):
    def test_document_comes_from_file_or_string(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            path = pathlib.Path(work, "config.json")
            path.write_text('{"callback_port": "8443"}', encoding="utf-8")
            self.assertEqual(cli.read_json(path, None, "набор"), {"callback_port": "8443"})
        self.assertEqual(cli.read_json(None, "[1]", "типы"), [1])
        for file, text, words in (
            (None, None, "нужен либо"),
            ("a", "b", "нужен либо"),
            (None, "{", "ждёт JSON"),
            ("/nonexistent/config.json", None, "файл не найден"),
        ):
            with self.subTest(file=file, text=text), self.assertRaisesRegex(cli.ToolError, words):
                cli.read_json(file, text, "набор")

    def test_invite_code_is_taken_from_the_link(self) -> None:
        self.assertEqual(cli.invite_code("https://panel/new/invite?code=abc123"), "abc123")
        self.assertEqual(cli.invite_code(""), "")

    def test_settings_patch_is_merged_into_current_ones(self) -> None:
        current = {"preferences": {}, "server_config": {"name": "mythic", "debug_agent_message": False}}
        self.assertEqual(
            cli.merge_settings(current, {"server_config": {"debug_agent_message": True}}),
            {"preferences": {}, "server_config": {"name": "mythic", "debug_agent_message": True}},
        )
        self.assertEqual(current["server_config"]["debug_agent_message"], False)


class ArgumentsTests(unittest.TestCase):
    def test_common_flags_are_accepted_in_any_position(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(
            cli.split_globals(["--config", "/tmp/creds", "shell", "1", "uptime", "--timeout", "30"], parser)
        )
        self.assertEqual(
            (args.config, args.timeout, args.group, args.callback, args.command),
            ("/tmp/creds", 30.0, "shell", 1, "uptime"),
        )
        args = parser.parse_args(
            cli.split_globals(
                ["task", "create", "1", "ls", "--arg", "path=/etc", "--no-wait", "--timeout", "5"],
                parser,
            )
        )
        self.assertEqual(
            (args.group, args.action, args.command, args.arg, args.no_wait, args.timeout),
            ("task", "create", "ls", ["path=/etc"], True, 5.0),
        )
        args = parser.parse_args(["task", "create", "1", "shell", "cat", "/etc/hosts"])
        self.assertEqual(args.text, ["cat", "/etc/hosts"])
        self.assertEqual(cli.split_globals(["--no-ssl", "status"], parser), ["--no-ssl", "status"])

    def test_a_flag_of_the_command_itself_stays_with_the_command(self) -> None:
        """--host, --username, --password, --config есть и у команд: их общий смысл не должен их забирать."""
        parser = cli.build_parser()
        args = parser.parse_args(
            cli.split_globals(
                ["operator", "add", "--username", "bob", "--password", "pw", "--email", "b@x"], parser
            )
        )
        self.assertEqual(
            (args.group, args.action, args.name, args.secret, args.email, args.username, args.password),
            ("operator", "add", "bob", "pw", "b@x", None, None),
        )
        args = parser.parse_args(
            cli.split_globals(
                ["--host", "10.0.0.1", "payload", "host-add", "--payload", "uuid", "--host", "PC-1"], parser
            )
        )
        self.assertEqual((args.host, args.host_name, args.payload), ("10.0.0.1", "PC-1", "uuid"))
        args = parser.parse_args(
            cli.split_globals(
                ["eventing", "update", "3", "--inactive", "--config", "{}", "--timeout", "5"],
                parser,
            )
        )
        self.assertEqual(
            (args.action, args.definition, args.inactive, args.config, args.timeout),
            ("update", "{}", True, None, 5.0),
        )
        args = parser.parse_args(cli.split_globals(["payload", "list", "--host", "10.0.0.1"], parser))
        self.assertEqual((args.host, args.limit), ("10.0.0.1", 50))

    def test_no_command_reuses_the_name_of_a_common_flag_value(self) -> None:
        """Значение команды не должно перекрывать подключение к панели."""
        common = set(cli.GLOBAL_WITH_VALUE.values()) | set(cli.GLOBAL_FLAGS.values())
        clashing: list[str] = []

        def walk(parser: object, path: str) -> None:
            for action in getattr(parser, "_actions"):
                if action.dest in common:
                    clashing.append(f"{path} --{action.dest}")
            for name, deeper in cli._subcommands(parser).items():
                walk(deeper, f"{path} {name}")

        for name, deeper in cli._subcommands(cli.build_parser()).items():
            walk(deeper, name)
        self.assertEqual(clashing, [])

    def test_bad_key_value_names_the_item(self) -> None:
        with self.assertRaisesRegex(cli.ToolError, "«broken»"):
            cli.kv_items(["broken"], "аргумент")
        self.assertEqual(cli.kv_items(["a=1", "b=x=y"], "аргумент"), {"a": "1", "b": "x=y"})


class CallbackHostTests(unittest.TestCase):
    def test_scheme_of_the_listener_profile_is_added(self) -> None:
        # «10.0.0.1» без схемы — неисправный адрес: маяк молча не выходит на связь
        self.assertEqual(cli.callback_host("websocket", "10.0.0.1"), "ws://10.0.0.1")
        self.assertEqual(cli.callback_host("http", " 10.0.0.1/ "), "http://10.0.0.1")

    def test_scheme_already_there_stays(self) -> None:
        self.assertEqual(cli.callback_host("websocket", "wss://10.0.0.1"), "wss://10.0.0.1")
        self.assertEqual(cli.callback_host("http", "HTTPS://10.0.0.1"), "https://10.0.0.1")

    def test_scheme_of_another_profile_is_refused(self) -> None:
        with self.assertRaisesRegex(cli.ToolError, re.escape("ws:// или wss://")):
            cli.callback_host("websocket", "http://10.0.0.1")

    def test_unknown_profile_keeps_the_address_as_given(self) -> None:
        self.assertEqual(cli.callback_host("tcp", "10.0.0.1"), "10.0.0.1")

    def test_empty_address_is_refused(self) -> None:
        with self.assertRaisesRegex(cli.ToolError, "callback_host"):
            cli.callback_host("websocket", " ")


class _BuildPanel:
    """Панель для сборки: слушатель websocket на 20001, тип poseidon; панель принимает нагрузку."""

    host = "10.0.0.9"

    def __init__(self) -> None:
        self.definitions: list[str] = []

    def listeners(self) -> list[dict[str, object]]:
        return [
            {"profile": "websocket", "ports": [20001], "running": True, "container_running": True}
        ]

    def one(self, query: str, **variables: object) -> dict[str, object]:
        if "buildparameters" in query:
            return {
                "name": "poseidon",
                "supported_os": ["Linux"],
                "file_extension": "bin",
                "buildparameters": [
                    {
                        "name": "architecture",
                        "parameter_type": "String",
                        "required": True,
                        "default_value": None,
                        "choices": ["AMD_x64"],
                    }
                ],
            }
        return {
            "uuid": "u-1",
            "os": "Linux",
            "build_phase": "success",
            "build_message": "",
            "filemetum": None,
        }

    def gql(self, query: str, **variables: object) -> dict[str, object]:
        return {
            "c2profileparameters": [
                {
                    "name": "callback_host",
                    "default_value": "ws://127.0.0.1",
                    "parameter_type": "String",
                },
                {
                    "name": "callback_port",
                    "default_value": "8081",
                    "parameter_type": "String",  # у websocket порт — строковый параметр
                },
            ]
        }

    def checked(self, query: str, **variables: object) -> dict[str, object]:
        self.definitions.append(str(variables["j"]))
        return {"status": "success", "uuid": "u-1"}


class BuildTests(unittest.TestCase):
    def build(self, *extra: str) -> tuple[dict[str, object], dict[str, object]]:
        parser = cli.build_parser()
        argv = cli.split_globals(
            [
                "payload", "build", "--type", "poseidon", "--arch", "amd64",
                "--listener", "20001", "--no-wait", *extra,
            ],
            parser,
        )
        panel = _BuildPanel()
        namespace = parser.parse_args(argv)
        # адрес узла слушателей приписывает аргументам connect() — из файла учётных данных
        namespace.callback_host = ""
        data = cli.cmd_payload_build(panel, namespace)  # type: ignore[arg-type]
        definition = json.loads(panel.definitions[0])
        return data, definition["c2_profiles"][0]["c2_profile_parameters"]

    def test_address_without_scheme_gets_the_scheme_of_the_listener(self) -> None:
        data, parameters = self.build("--c2", "callback_host=10.0.0.9")
        self.assertEqual(
            (parameters["callback_host"], parameters["callback_port"]), ("ws://10.0.0.9", "20001")
        )
        self.assertEqual(data["notes"], ["callback_host: схема дописана → ws://10.0.0.9"])

    def test_address_comes_from_the_listener_unless_given(self) -> None:
        data, parameters = self.build()
        self.assertEqual(
            (parameters["callback_host"], parameters["callback_port"]), ("ws://10.0.0.9", "20001")
        )
        self.assertNotIn("notes", data)

    def test_port_of_another_listener_is_refused(self) -> None:
        with self.assertRaisesRegex(cli.ToolError, re.escape("у профиля «websocket» это 20001")):
            self.build("--c2", "callback_port=20000")

    def test_scheme_of_another_profile_is_refused(self) -> None:
        with self.assertRaisesRegex(cli.ToolError, "ws:// или wss://"):
            self.build("--c2", "callback_host=http://10.0.0.9")


class _CheckPanel:
    """Панель для пробного запуска: файл нагрузки — сценарий, маяк появляется с заданного опроса."""

    def __init__(self, port: int, register_on: int | None, os: str = "Linux") -> None:
        self.port, self.register_on, self.os = port, register_on, os
        self.polls = 0
        self.removed: list[int] = []

    def one(self, query: str, **variables: object) -> dict[str, object]:
        return {
            "uuid": "u-1",
            "os": self.os,
            "build_phase": "success",
            "deleted": False,
            "filemetum": {"agent_file_id": "file-1"},
            "buildparameterinstances": [
                {"value": "AMD_x64", "buildparameter": {"name": "architecture"}}
            ],
            "c2profileparametersinstances": [
                {"value": "ws://127.0.0.1", "c2profileparameter": {"name": "callback_host"}},
                {"value": self.port, "c2profileparameter": {"name": "callback_port"}},
            ],
        }

    def download(self, file_id: str) -> bytes:
        return b"#!/bin/sh\nexec sleep 60\n"

    def gql(self, query: str, **variables: object) -> dict[str, object]:
        if "order_by" not in query:
            return {"callback": []}
        self.polls += 1
        if self.register_on is not None and self.polls >= self.register_on:
            return {
                "callback": [
                    {
                        "display_id": 5,
                        "host": "pod",
                        "user": "root",
                        "ip": ["172.17.0.2"],
                        "payload": {"uuid": "u-1"},
                    }
                ]
            }
        return {"callback": []}

    def checked(self, query: str, **variables: object) -> dict[str, object]:
        self.removed.append(int(variables["c"]))
        return {"status": "success"}


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        # слушатель нагрузки — настоящий, но закрытый на подключение сокет рядом
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        self.port = self.listener.getsockname()[1]
        self.stopped: list[subprocess.Popen] = []
        original = cli.stop_process_group

        def remember(process: subprocess.Popen) -> None:
            self.stopped.append(process)
            original(process)

        cli.stop_process_group = remember  # type: ignore[assignment]
        self.addCleanup(self.listener.close)
        self.addCleanup(setattr, cli, "stop_process_group", original)

    def check(self, panel: _CheckPanel, *extra: str) -> dict[str, object]:
        parser = cli.build_parser()
        argv = cli.split_globals(["payload", "check", "u-1", "--timeout", "4", *extra], parser)
        namespace = parser.parse_args(argv)
        return cli.cmd_payload_check(panel, namespace)  # type: ignore[arg-type]

    def leftovers(self) -> list[str]:
        return [
            name for name in os.listdir(tempfile.gettempdir()) if name.startswith("mythic-management-check-")
        ]

    def test_registered_beacon_is_reported_and_removed(self) -> None:
        panel = _CheckPanel(self.port, register_on=2)
        data = self.check(panel)
        self.assertTrue(data["registered"])
        self.assertEqual((data["callback"]["display_id"], data["callback"]["user"]), (5, "root"))
        self.assertEqual(
            (data["listener"], panel.removed), ({"host": "127.0.0.1", "port": self.port}, [5])
        )
        self.assertTrue(all(process.poll() is not None for process in self.stopped))
        self.assertEqual(self.leftovers(), [])

    def test_silent_payload_is_a_tool_error(self) -> None:
        panel = _CheckPanel(self.port, register_on=None)
        with self.assertRaisesRegex(cli.ToolError, "не зарегистрировался"):
            self.check(panel)
        self.assertEqual(panel.removed, [])
        self.assertTrue(all(process.poll() is not None for process in self.stopped))
        self.assertEqual(self.leftovers(), [])

    def test_payload_for_another_os_or_dead_listener_is_not_started(self) -> None:
        with self.assertRaisesRegex(cli.ToolError, "под Linux"):
            self.check(_CheckPanel(self.port, register_on=1, os="Windows"))
        closed = _CheckPanel(1, register_on=1)
        with self.assertRaisesRegex(cli.ToolError, "не отвечает из контейнера"):
            self.check(closed)
        self.assertEqual(self.stopped, [])


class _HostPanel:
    """Панель с профилем http на 20000 и размещённым на нём файлом; мутация размещения меняет config.json."""

    host = "10.0.0.9"

    def __init__(self) -> None:
        self.placed = {"/upd/x": (20000, "f-1")}
        self.ports = [20000]
        self.calls: list[tuple[str, dict[str, object]]] = []

    def profiles(self) -> list[dict[str, object]]:
        return [{"id": 7, "name": "http"}]

    def profile(self, name: str) -> dict[str, object]:
        return self.profiles()[0]

    def profile_config(self, name: str) -> dict[str, object]:
        payloads = {
            path: file_id
            for path, (port, file_id) in self.placed.items()
            if port == 20000
        }
        return {"instances": [{"port": 20000, "payloads": payloads}]}

    def profile_ports(self, name: str) -> list[int]:
        return self.ports

    def upload(self, path: str, *, delete_after_fetch: bool = False) -> str:
        return "f-new"

    def download(self, file_id: str) -> bytes:
        return b"binary"

    def gql(self, query: str, **variables: object) -> dict[str, object]:
        if "tag(" in query:
            return {
                "tag": [
                    {
                        "data": {
                            "http; /upd/x": {
                                "c2_profile": "http",
                                "host_url": "/upd/x",
                                "agent_file_id": "f-1",
                                "alert_on_download": True,
                            }
                        },
                        "filemeta_id": None,
                        "tagtype": {"name": "FileHosted"},
                    },
                    {
                        "data": {
                            "2026-12-14 15:54:53 Z": "a.bin was downloaded at 15:54:53"
                        },
                        "filemeta_id": 11,
                        "tagtype": {"name": "FileDownloaded"},
                    },
                ]
            }
        return {
            "filemeta": [
                {
                    "id": 11,
                    "agent_file_id": "f-1",
                    "filename_text": "YS5iaW4=",  # base64 от a.bin
                    "chunk_size": 6,
                }
            ]
        }

    def checked(self, query: str, **variables: object) -> dict[str, object]:
        self.calls.append((query, variables))
        if "remove:true" in query:
            self.placed.pop(variables["u"])
        else:
            self.placed[str(variables["u"])] = (20000, str(variables["f"]))
        return {"status": "success", "error": ""}


def host_args(*words: str) -> argparse.Namespace:
    parser = cli.build_parser()
    namespace = parser.parse_args(cli.split_globals(["host", *words], parser))
    namespace.callback_host = ""
    return namespace


class SaveFileTests(unittest.TestCase):
    filemeta: ClassVar[dict[str, object]] = {
        "agent_file_id": "f-1",
        "filename_text": "a.bin",
    }

    def test_missing_path_without_extension_is_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            missing = os.path.join(root, "pl")
            saved = cli.save_file(_HostPanel(), self.filemeta, missing)
            self.assertEqual(
                (saved, os.path.isdir(missing)), (os.path.join(missing, "a.bin"), True)
            )
            self.assertEqual(os.listdir(missing), ["a.bin"])

    def test_missing_path_with_extension_is_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            deep = os.path.join(root, "new", "pl.bin")
            saved = cli.save_file(_HostPanel(), self.filemeta, deep)
            self.assertEqual((saved, os.path.isfile(deep)), (deep, True))
            self.assertEqual(os.listdir(os.path.join(root, "new")), ["pl.bin"])


class HostAddTests(unittest.TestCase):
    def test_file_is_waited_for_on_the_listener_and_described(self) -> None:
        panel = _HostPanel()
        panel.placed = {}
        with tempfile.TemporaryDirectory() as root:
            agent = os.path.join(root, "agent")
            pathlib.Path(agent).write_bytes(b"agent")
            namespace = host_args(
                "add", "--profile", "http", "--file", agent, "--url", "upd/x"
            )
            checks: list[dict[str, tuple[int, str]]] = []
            placed = panel.profile_config

            def watching(name: str) -> dict[str, object]:
                checks.append(dict(panel.placed))
                return placed(name)

            with (
                mock.patch.object(cli, "HOST_WAIT", 1),
                mock.patch.object(cli.time, "sleep", lambda seconds: None),
                mock.patch.object(panel, "profile_config", watching),
                mock.patch.object(cli, "served_now", lambda url, size: True),
            ):
                data = cli.cmd_host_add(panel, namespace)
        url = "http://10.0.0.9:20000/upd/x"
        self.assertEqual(
            (data["path"], data["urls"], data["served"], data["agent_file_id"]),
            ("/upd/x", [url], {url: True}, "f-new"),
        )
        self.assertEqual(data["sha256"], hashlib.sha256(b"agent").hexdigest())
        self.assertEqual(checks, [{"/upd/x": (20000, "f-new")}])
        mutation, variables = panel.calls[0]
        self.assertIn("c2HostFile", mutation)
        self.assertEqual((variables["f"], variables["u"]), ("f-new", "/upd/x"))

    def test_payload_is_hosted_by_its_uuid_without_a_second_copy(self) -> None:
        panel = _HostPanel()
        panel.placed = {}
        panel.one = lambda query, **variables: {"filemetum": {"agent_file_id": "f-1"}}  # type: ignore[method-assign]
        namespace = host_args(
            "add", "--profile", "http", "--payload", "u-1", "--url", "upd/u1"
        )
        with (
            mock.patch.object(cli.time, "sleep", lambda seconds: None),
            mock.patch.object(cli, "served_now", lambda url, size: True),
        ):
            data = cli.cmd_host_add(panel, namespace)
        self.assertEqual((data["agent_file_id"], data["path"]), ("f-1", "/upd/u1"))
        self.assertEqual(panel.calls[0][1]["f"], "f-1")
        # размер и контрольная сумма — из панели: файла на диске нет
        self.assertEqual(
            (data["size"], data["sha256"]), (6, hashlib.sha256(b"binary").hexdigest())
        )

    def test_file_unknown_to_the_panel_is_explained(self) -> None:
        panel = _HostPanel()

        def refusing(query: str, **variables: object) -> dict[str, object]:
            raise cli.ToolError(
                "панель не выполнила операцию: {'status': 'error', 'error': 'sql: no rows in result set'}"
            )

        panel.checked = refusing  # type: ignore[method-assign]
        namespace = host_args(
            "add", "--profile", "http", "--file", "f-x", "--url", "upd/x"
        )
        with self.assertRaisesRegex(cli.ToolError, "--payload <uuid>"):
            cli.cmd_host_add(panel, namespace)


class HostListTests(unittest.TestCase):
    def test_files_come_from_the_profile_with_facts_and_downloads(self) -> None:
        self.assertEqual(
            cli.cmd_host_list(_HostPanel(), host_args("list"))["files"],
            [
                {
                    "profile": "http",
                    "port": 20000,
                    "path": "/upd/x",
                    "url": "http://10.0.0.9:20000/upd/x",
                    "agent_file_id": "f-1",
                    "id": 11,
                    "filename_text": "a.bin",
                    "chunk_size": 6,
                    "alert_on_download": True,
                    "downloads": 1,
                    "last_download": "a.bin was downloaded at 15:54:53",
                }
            ],
        )

    def test_one_profile_and_nothing_placed(self) -> None:
        self.assertEqual(
            cli.cmd_host_list(_HostPanel(), host_args("list", "--profile", "http"))[
                "files"
            ][0]["path"],
            "/upd/x",
        )
        panel = _HostPanel()
        panel.placed = {}
        self.assertEqual(
            cli.cmd_host_list(panel, host_args("list")),
            {"host": "10.0.0.9", "files": []},
        )

    def test_profile_that_keeps_no_config_is_skipped_unless_named(self) -> None:
        panel = _HostPanel()

        def broken(name: str) -> dict[str, object]:
            raise cli.ToolError(f"профиль «{name}» не отдал файл: no such file")

        panel.profiles = lambda: [
            {"id": 7, "name": "http"},
            {"id": 8, "name": "builder"},
        ]  # type: ignore[method-assign]
        original = panel.profile_config
        panel.profile_config = lambda name: (
            broken(name) if name == "builder" else original(name)
        )  # type: ignore[method-assign]
        self.assertEqual(len(cli.cmd_host_list(panel, host_args("list"))["files"]), 1)
        with self.assertRaisesRegex(cli.ToolError, "не отдал файл"):
            cli.cmd_host_list(panel, host_args("list", "--profile", "builder"))


class HostRemoveTests(unittest.TestCase):
    def test_file_is_taken_from_the_profile_by_path_and_checked_to_be_gone(
        self,
    ) -> None:
        panel = _HostPanel()
        with (
            mock.patch.object(cli.time, "sleep", lambda seconds: None),
            mock.patch.object(cli, "answer_length", lambda url: None),
        ):
            data = cli.cmd_host_remove(
                panel, host_args("remove", "--profile", "http", "--url", "upd/x")
            )
        self.assertEqual((data["path"], data["agent_file_id"]), ("/upd/x", "f-1"))
        mutation, variables = panel.calls[0]
        self.assertIn("remove:true", mutation)
        # панель сверяет файл и путь с её меткой: путь — с первым слэшем
        self.assertEqual((variables["f"], variables["u"]), ("f-1", "/upd/x"))
        self.assertEqual(panel.placed, {})

    def test_nothing_placed_is_refused_without_a_mutation(self) -> None:
        panel = _HostPanel()
        with self.assertRaisesRegex(cli.ToolError, "ничего не размещено"):
            cli.cmd_host_remove(
                panel, host_args("remove", "--profile", "http", "--url", "upd/y")
            )
        self.assertEqual(panel.calls, [])

    def test_file_that_stays_served_is_an_error(self) -> None:
        panel = _HostPanel()
        panel.checked = lambda query, **variables: {"status": "success", "error": ""}  # type: ignore[method-assign]
        with (
            mock.patch.object(cli, "HOST_WAIT", 0),
            self.assertRaisesRegex(cli.ToolError, "по-прежнему отдаётся"),
        ):
            cli.cmd_host_remove(
                panel, host_args("remove", "--profile", "http", "--url", "upd/x")
            )

def tool_args(*words: str) -> argparse.Namespace:
    parser = cli.build_parser()
    namespace = parser.parse_args(cli.split_globals(["tool", *words], parser))
    namespace.callback_host = ""
    return namespace


class _ToolPanel:
    """Панель с набором из трёх файлов (у одного файл удалён); задачи upload создаёт и не ждёт."""

    host = "10.0.0.9"

    def __init__(self) -> None:
        self.tasks: list[tuple[int, str, object, list[tuple[str, str]] | None]] = []

    def gql(self, query: str, **variables: object) -> dict[str, object]:
        if "tag(where" in query:
            return {
                "tag": [
                    {
                        "id": 1,
                        "filemeta_id": 11,
                        "data": {
                            "Windows/Rubeus.exe": {
                                "agent_file_id": "f-rubeus",
                                "size": 474112,
                                "sha256": "ab" * 32,
                            }
                        },
                    },
                    {
                        "id": 2,
                        "filemeta_id": 12,
                        "data": {
                            "Windows/gone.exe": {
                                "agent_file_id": "f-gone",
                                "size": 1,
                                "sha256": "cd" * 32,
                            }
                        },
                    },
                    {
                        "id": 3,
                        "filemeta_id": 13,
                        "data": {
                            "Linux/probe": {
                                "agent_file_id": "f-probe",
                                "size": 3,
                                "sha256": "ef" * 32,
                            }
                        },
                    },
                ]
            }
        if "filemeta(where:{id" in query:
            return {
                "filemeta": [
                    {"id": 11, "deleted": False},
                    {"id": 12, "deleted": True},
                    {"id": 13, "deleted": False},
                ]
            }
        if "command(where" in query:
            return {
                "command": [
                    {
                        "commandparameters": [
                            {
                                "name": "file_id",
                                "cli_name": None,
                                "type": "File",
                                "required": True,
                                "default_value": None,
                                "choices": None,
                            },
                            {
                                "name": "remote_path",
                                "cli_name": None,
                                "type": "String",
                                "required": True,
                                "default_value": None,
                                "choices": None,
                            },
                        ]
                    }
                ]
            }
        raise AssertionError(query)

    def one(self, query: str, **variables: object) -> dict[str, object]:
        return {"display_id": 5, "payload": {"payloadtype": {"name": "poseidon"}}}

    def checked(self, query: str, **variables: object) -> dict[str, object]:
        assert "createTask" in query, query
        self.tasks.append(
            (
                variables["c"],
                variables["cmd"],
                json.loads(variables["params"]),
                list(
                    zip(
                        variables["files"] or [],
                        ["Rubeus.exe"] * len(variables["files"] or []),
                    )
                ),
            )
        )
        return {"status": "success", "error": "", "id": 1, "display_id": 9}


class ToolSetTests(unittest.TestCase):
    def test_list_shows_live_files_with_their_paths(self) -> None:
        data = cli.cmd_tool_list(_ToolPanel(), tool_args("list"))
        self.assertEqual(
            [
                (item["path"], item["agent_file_id"], item["size"])
                for item in data["tools"]
            ],
            [("Linux/probe", "f-probe", 3), ("Windows/Rubeus.exe", "f-rubeus", 474112)],
        )
        self.assertEqual(data["tools"][1]["sha256"], "ab" * 32)

    def test_push_gives_the_beacon_an_upload_task_with_the_file_from_the_panel(
        self,
    ) -> None:
        panel = _ToolPanel()
        data = cli.cmd_tool_push(
            panel,
            tool_args(
                "push", "5", "Windows/Rubeus.exe", "C:\\Temp\\r.exe", "--no-wait"
            ),
        )
        self.assertEqual(
            (data["tool"], data["remote"], data["id"]),
            ("Windows/Rubeus.exe", "C:\\Temp\\r.exe", 9),
        )
        self.assertEqual(
            panel.tasks,
            [
                (
                    5,
                    "upload",
                    {"file_id": "f-rubeus", "remote_path": "C:\\Temp\\r.exe"},
                    [("f-rubeus", "Rubeus.exe")],
                )
            ],
        )

    def test_unknown_path_names_what_is_in_the_set(self) -> None:
        panel = _ToolPanel()
        with self.assertRaisesRegex(
            cli.ToolError,
            "в наборе нет файла «Windows/nope.exe».*Linux/probe, Windows/Rubeus.exe",
        ):
            cli.cmd_tool_push(
                panel, tool_args("push", "5", "Windows/nope.exe", "/tmp/n")
            )
        self.assertEqual(panel.tasks, [])

    def test_host_places_the_file_under_its_name_by_default(self) -> None:
        with mock.patch.object(
            cli, "cmd_host_add", return_value={"served": {}}
        ) as placed:
            data = cli.cmd_tool_host(
                _ToolPanel(), tool_args("host", "Windows/Rubeus.exe", "--alert")
            )
        namespace = placed.call_args.args[1]
        self.assertEqual(
            (namespace.file, namespace.url, namespace.alert, namespace.profile),
            ("f-rubeus", "tools/Rubeus.exe", True, "http"),
        )
        self.assertEqual((data["tool"], data["served"]), ("Windows/Rubeus.exe", {}))

    def test_host_takes_the_path_from_the_operator(self) -> None:
        with mock.patch.object(
            cli, "cmd_host_add", return_value={"served": {}}
        ) as placed:
            cli.cmd_tool_host(
                _ToolPanel(),
                tool_args(
                    "host", "Linux/probe", "--url", "tools/p", "--profile", "websocket"
                ),
            )
        namespace = placed.call_args.args[1]
        self.assertEqual(
            (namespace.file, namespace.url, namespace.profile),
            ("f-probe", "tools/p", "websocket"),
        )


class _SyncPanel:
    """Панель для tool sync: помнит загрузки и метки, файлы набора по меткам."""

    host = "10.0.0.9"

    def __init__(self) -> None:
        self.uploads: list[str] = []
        self.tagtypes: list[dict[str, object]] = []
        self.tags: list[dict[str, object]] = []
        self.refuse: set[str] = set()
        self.silent = 0  # сколько запросов подряд панель ещё не отвечает
        self.hollow = 0  # сколько запросов подряд панель отвечает без данных

    def gql(self, query: str, **variables: object) -> dict[str, object]:
        if "__typename" in query:
            if self.silent:
                self.silent -= 1
                raise cli.ToolError("панель ответила не JSON: 502")
            if self.hollow:
                self.hollow -= 1
                return None  # 200 без данных и без ошибки — как панель в первые секунды
            return {"__typename": "query_root"}
        if "tagtype(where" in query:
            return {
                "tagtype": [
                    item for item in self.tagtypes if item["name"] == variables["n"]
                ]
            }
        if "insert_tagtype_one" in query:
            made = {"id": 7, "name": variables["n"]}
            self.tagtypes.append(made)
            return {"insert_tagtype_one": made}
        if "tag(where" in query:
            return {"tag": [dict(tag) for tag in self.tags]}
        if "filemeta(where:{id" in query:
            return {
                "filemeta": [
                    {"id": number, "deleted": False} for number in variables["i"]
                ]
            }
        if "filemeta(where" in query:
            return {"filemeta": [{"id": int(variables["a"].removeprefix("file-"))}]}
        if "createTag" in query:
            tag = {
                "id": len(self.tags) + 1,
                "data": variables["d"],
                "filemeta_id": variables["f"],
                "source": variables["s"],
            }
            self.tags.append(tag)
            return {"createTag": {"id": tag["id"], "status": "success"}}
        raise AssertionError(query)

    def checked(self, query: str, **variables: object) -> dict[str, object]:
        # как панель: мутация обязана сообщить об успехе, иначе — ошибка
        answer = next(iter(self.gql(query, **variables).values()))
        if not isinstance(answer, dict) or answer.get("status") != "success":
            raise cli.ToolError(f"панель не выполнила операцию: {answer}")
        return answer

    def upload(self, path: str) -> str:
        name = pathlib.Path(path).name
        if name in self.refuse:
            raise cli.ToolError("панель не приняла файл: отказ")
        self.uploads.append(name)
        return f"file-{len(self.uploads)}"


def _tool_args(*words: str) -> argparse.Namespace:
    parser = cli.build_parser()
    namespace = parser.parse_args(cli.split_globals(["tool", *words], parser))
    namespace.callback_host = ""
    return namespace


def _packed(
    files: dict[str, bytes], password: str | None = None, method: str = "ZipCrypto"
) -> bytes:
    """zip-архив с файлами; с паролем — только через 7z: стандартная библиотека лишь читает такие."""
    with tempfile.TemporaryDirectory() as room:
        for name, content in files.items():
            place = pathlib.Path(room).joinpath(*name.split("/"))
            place.parent.mkdir(parents=True, exist_ok=True)
            place.write_bytes(content)
        archive = pathlib.Path(room) / "packed.zip"
        if password is None:
            with zipfile.ZipFile(archive, "w") as plain:
                for name in files:
                    plain.write(pathlib.Path(room) / name, name)
        else:
            subprocess.run(  # 7z из PATH, свои аргументы
                [
                    "7z",
                    "a",
                    f"-p{password}",
                    f"-mem={method}",
                    "-tzip",
                    "-y",
                    "-bso0",
                    "-bsp0",
                    archive.name,
                    *files.keys(),
                ],
                cwd=room,
                check=True,
                capture_output=True,
            )
        return archive.read_bytes()


def _repository(tmp_path: pathlib.Path, members: dict[str, bytes]) -> pathlib.Path:
    archive = tmp_path / "repository.zip"
    archive.write_bytes(_packed(members))
    return archive


class ToolUnpackTests(unittest.TestCase):
    def test_every_archive_becomes_a_file_named_without_zip(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            archive = _repository(
                room,
                {
                    "bin-tools-main/README.md": b"# set",
                    "bin-tools-main/Windows/probe.exe.zip": _packed(
                        {"probe.exe": b"probe"}, "secret"
                    ),
                    "bin-tools-main/Linux/.gitkeep": b"",
                },
            )
            data = cli.cmd_tool_unpack(
                None,
                _tool_args(
                    "unpack",
                    str(archive),
                    str(room / "set"),
                    "--archive-password",
                    "secret",
                ),
            )

            placed = room / "set" / "Windows" / "probe.exe"
            self.assertEqual(
                (data["unpacked"], data["skipped"]),
                (["Windows/probe.exe"], ["README.md", "Linux/.gitkeep"]),
            )
            self.assertEqual(
                (placed.read_bytes(), oct(placed.stat().st_mode & 0o777)),
                (b"probe", "0o755"),
            )
            self.assertFalse((room / "set" / "bin-tools-main").exists())

    def test_wrong_password_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            archive = _repository(
                room, {"Windows/probe.zip": _packed({"probe": b"p"}, "secret")}
            )
            with self.assertRaisesRegex(cli.ToolError, "не открывается этим паролем"):
                cli.cmd_tool_unpack(
                    None,
                    _tool_args(
                        "unpack",
                        str(archive),
                        str(room / "set"),
                        "--archive-password",
                        "other",
                    ),
                )

    def test_aes_archives_go_through_7z(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            archive = _repository(
                room,
                {"Windows/probe.zip.zip": _packed({"probe": b"p"}, "secret", "AES256")},
            )
            data = cli.cmd_tool_unpack(
                None,
                _tool_args(
                    "unpack",
                    str(archive),
                    str(room / "set"),
                    "--archive-password",
                    "secret",
                ),
            )

            self.assertEqual(
                (room / "set" / "Windows" / "probe.zip").read_bytes(), b"p"
            )
            self.assertEqual(data["unpacked"], ["Windows/probe.zip"])


class ToolSyncTests(unittest.TestCase):
    def _set(self, root: pathlib.Path) -> None:
        (root / "Windows" / ".git").mkdir(parents=True)
        (root / "Windows" / ".git" / "config").write_bytes(b"[core]")
        (root / "Windows" / "Rubeus.exe").write_bytes(b"rubeus")
        (root / "README.md").write_bytes(b"# set")

    def test_files_go_to_the_panel_tagged_with_their_paths(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            self._set(room)
            panel = _SyncPanel()

            data = cli.cmd_tool_sync(
                panel, _tool_args("sync", root, "--ready-file", str(room / "ready"))
            )

            self.assertEqual(
                (data["loaded"], data["skipped"], data["failed"]),
                (["Windows/Rubeus.exe"], [], []),
            )
            self.assertEqual(
                panel.uploads, ["Rubeus.exe"]
            )  # .git и README в набор не входят
            self.assertEqual(
                panel.tags[0]["data"],
                {
                    "Windows/Rubeus.exe": {
                        "agent_file_id": "file-1",
                        "size": 6,
                        "sha256": hashlib.sha256(b"rubeus").hexdigest(),
                    }
                },
            )
            self.assertEqual((room / "ready").read_text(), "ready")

    def test_what_the_panel_already_has_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            self._set(room)
            panel = _SyncPanel()
            cli.cmd_tool_sync(panel, _tool_args("sync", root))

            data = cli.cmd_tool_sync(panel, _tool_args("sync", root))

            self.assertEqual(
                (data["loaded"], data["skipped"]), ([], ["Windows/Rubeus.exe"])
            )
            self.assertEqual(panel.uploads, ["Rubeus.exe"])

    def test_a_refused_file_is_reported_and_the_rest_is_loaded(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            self._set(room)
            (room / "Windows" / "late.exe").write_bytes(b"late")
            panel = _SyncPanel()
            panel.refuse = {"Rubeus.exe"}

            data = cli.cmd_tool_sync(
                panel, _tool_args("sync", root, "--ready-file", str(room / "ready"))
            )

            self.assertEqual(
                (data["loaded"], data["failed"]),
                (
                    ["Windows/late.exe"],
                    ["Windows/Rubeus.exe: панель не приняла файл: отказ"],
                ),
            )
            self.assertEqual((room / "ready").read_text(), "partial")

    def test_sync_waits_for_the_panel_to_answer(self) -> None:
        # панель при старте отвечает ошибкой или пустым ответом без данных — обе не считаются готовностью
        with tempfile.TemporaryDirectory() as root:
            room = pathlib.Path(root)
            self._set(room)
            panel = _SyncPanel()
            panel.silent = 2
            panel.hollow = 3
            clock = iter(range(100000))
            with mock.patch.object(
                cli,
                "time",
                SimpleNamespace(
                    monotonic=lambda: next(clock), sleep=lambda seconds: None
                ),
            ):
                data = cli.cmd_tool_sync(
                    panel, _tool_args("sync", root, "--wait", "30")
                )
                self.assertEqual(data["loaded"], ["Windows/Rubeus.exe"])
                self.assertEqual((panel.silent, panel.hollow), (0, 0))

                # пока панель не отдала данные, синхронизация повторяется; не дождались — честный отказ
                panel.silent = 100000
                with self.assertRaisesRegex(
                    cli.ToolError, "панель не поднялась за 30 секунд"
                ):
                    cli.cmd_tool_sync(panel, _tool_args("sync", root, "--wait", "30"))
                self.assertEqual(panel.uploads, ["Rubeus.exe"])


if __name__ == "__main__":
    unittest.main()
