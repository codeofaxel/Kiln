"""Someone who asks to print with no printer set up is told both ways to get the part.

Every tool that starts or queues a print answers that nothing was sent to
print, that a printer can be set up now, and that a print service can make
the part and mail it.  The terminal's print commands say the same and name
the commands to run.  Every other printer door keeps its short sentence.
Which tools count is read from the source, so a new one cannot be left out.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import inspect
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from tests import _order_service as order_service
from tests._signed_in import sign_in
from tests.test_plate_objects import _GCODE, _PLATE_JSON

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"

IN_CHAT = (
    "No printer is set up in Kiln yet, so nothing was sent to print. You can set one up now. Or Kiln can get a "
    "price to have a print service make this and mail it. A price needs the country it ships to, and asking for one "
    "orders nothing. When you're ready to order, say so here: you check the part and the address, then pay on the "
    "print service's page. Nothing is printed until you pay."
)
AT_A_TERMINAL = (
    "No printer is set up in Kiln yet, so nothing was sent to print. You can set one up now. Or Kiln can get a "
    "price to have a print service make this and mail it. A price needs the country it ships to, and asking for one "
    "orders nothing. For a price, run `kiln order materials` to pick a material, then `kiln order quote`. When "
    "you're ready to order, run `kiln order place`. You check the part and the address, then pay on the print "
    "service's page. Nothing is printed until you pay."
)
#: What every other printer door says.
SHORT = "No printer is set up in Kiln yet."
MAIL_STEP = "If they want it mailed, ask which country it ships to, then get the price with fulfillment_quote."

#: One call of each print tool that looks for a printer.
CALLS: dict[str, Any] = {
    "download_and_upload": lambda model: {"file_id": "1", "source": "thingiverse"},
    "generate_and_print": lambda model: {"prompt": "cube(20);", "provider": "openscad"},
    "multi_color_copies": lambda model: {"model_path": model, "copies": 2},
    "multi_copy_print": lambda model: {"model_path": model, "copies": 2},
    "multi_material_print": lambda model: {
        "objects_json": json.dumps([{"file_path": model, "material_id": "PLA"}]),
        "extra_overrides": json.dumps({"temperature": "210", "bed_temperature": "60"}),
    },
    "print_plate_object": lambda model: {"file_path": _plate_of_two(Path(model).parent), "object_name": "lid"},
    "reprint_with_material": lambda model: {"file_path": model, "material_id": "PETG"},
    "retry_print_with_fix": lambda model: {"model_path": model},
    "run_quick_print": lambda model: {"model_path": model},
    "run_reslice_and_print": lambda model: {"model_path": model},
    "slice_and_print": lambda model: {"input_path": model},
    "smart_reprint": lambda model: {
        "file_name": Path(model).name, "material_id": "PETG", "search_dirs": json.dumps([str(Path(model).parent)]),
    },
    "start_monitored_print": lambda model: {"file_name": "part.gcode"},
    "start_print": lambda model: {"file_name": "part.gcode"},
}
#: The print tools that answer something else, printer or not.
LOOKS_FOR_NO_PRINTER = {
    "plan_multi_copy_split": "it asks for the plan it is part of first",
    "submit_job": "it puts the job in the queue, where it waits for a printer",
}


def _plate_of_two(folder: Path) -> str:
    """A sliced plate holding a body and a lid."""
    plate = folder / "plate.gcode.3mf"
    with zipfile.ZipFile(plate, "w") as package:
        package.writestr("Metadata/plate_1.json", json.dumps(_PLATE_JSON))
        package.writestr("Metadata/plate_1.gcode", _GCODE)
    return str(plate)


@pytest.fixture(autouse=True)
def no_printer(monkeypatch, tmp_path) -> None:
    """No printer in the environment, saved or registered, and the preview already approved."""
    from kiln import server
    from kiln.cli import config
    from kiln.registry import PrinterRegistry

    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_PRINTER_HOST", "")
    monkeypatch.setattr(server, "_registry", PrinterRegistry())
    monkeypatch.setattr(server, "_runtime_config_resolved", True)
    monkeypatch.setattr(server, "_tool_limiter", server._ToolRateLimiter())
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")


@pytest.fixture
def model(tmp_path) -> str:
    """A 20 mm cube standing on the plate."""
    import trimesh

    cube = trimesh.creation.box(extents=(20, 20, 20))
    cube.apply_translation((0, 0, 10))
    path = tmp_path / "part.stl"
    cube.export(str(path))
    return str(path)


@pytest.fixture
def sliced(monkeypatch, tmp_path) -> str:
    """A slicer that writes a short print file."""
    from kiln import slicer

    gcode = tmp_path / "part.gcode"
    gcode.write_text("G28\nG1 X10 Y10 Z0.2 E1 F1200\n")
    done = slicer.SliceResult(success=True, output_path=str(gcode), slicer="prusaslicer", message="Sliced.")
    monkeypatch.setattr(slicer, "slice_file", lambda *_a, **_k: done)
    monkeypatch.setattr(slicer, "find_slicer", lambda *_a, **_k: slicer.SlicerInfo("prusa-slicer", "prusaslicer"))
    return str(gcode)


@pytest.fixture
def maker(monkeypatch, model) -> MagicMock:
    """A model service that makes *model* at once, for the tool and the command."""
    from kiln import generation, preview
    from kiln.cli import main as cli_main
    from kiln.generation import GenerationJob, GenerationResult, GenerationStatus
    from kiln.plugins import generation_ai_tools

    made = MagicMock(display_name="OpenSCAD")
    made.generate.return_value = GenerationJob(
        id="g-1", provider="openscad", prompt="cube(20);", status=GenerationStatus.SUCCEEDED, progress=100,
        created_at=0.0, format="stl", error=None,
    )
    made.download_result.return_value = GenerationResult(
        job_id="g-1", provider="openscad", local_path=model, format="stl", file_size_bytes=684, prompt="cube(20);",
    )
    monkeypatch.setattr(generation_ai_tools, "provider_or_handoff", lambda *_a, **_k: (made, None))
    monkeypatch.setattr(cli_main, "_resolve_generation_provider", lambda _name: made)
    monkeypatch.setattr(generation, "validate_mesh", lambda _path: SimpleNamespace(triangle_count=12))
    monkeypatch.setattr(preview, "render_multi_view_preview", MagicMock(side_effect=RuntimeError("no renderer")))
    return made


def _call(name: str, **args: Any) -> dict[str, Any]:
    """A registered tool, called the way an AI app calls it."""
    from kiln import server

    reply = asyncio.run(server.mcp.call_tool(name, args))
    content = getattr(reply, "content", None) or (reply[0] if isinstance(reply, tuple) else reply)
    return json.loads(content[0].text)


def _terminal(*args: str) -> tuple[int, str]:
    """The exit code and the words of a real ``kiln`` command, its box and line breaks taken off."""
    from kiln.cli.main import cli

    out = CliRunner().invoke(cli, list(args))
    return out.exit_code, " ".join(re.sub(r"[│╭╮╰╯─]", " ", out.output).split())


class TestInChat:
    @pytest.mark.parametrize("tool", sorted(CALLS))
    def test_a_tool_asked_to_print_says_both_ways_to_get_the_part(self, tool, model, sliced, maker):
        reply = _call(tool, **CALLS[tool](model))
        assert reply["success"] is False
        assert reply["error"] == {"code": "NO_PRINTER_CONFIGURED", "message": IN_CHAT, "retryable": False}
        mail, setup = reply["agent_hint"].split("\n", 1)
        assert mail == MAIL_STEP
        assert "register_printer" in setup

    @pytest.mark.parametrize("named", ["file_path", "remote_file"])
    def test_the_check_before_a_print_says_it_when_it_names_the_file(self, named, model):
        reply = _call("preflight_check", **{named: model})
        assert reply["error"] == {"code": "NO_PRINTER_CONFIGURED", "message": IN_CHAT, "retryable": False}
        assert reply["agent_hint"].startswith(MAIL_STEP + "\n")

    def test_the_check_with_no_file_offers_nothing_and_tells_the_agent_how(self):
        reply = _call("preflight_check")
        assert reply["error"]["message"] == SHORT
        assert reply["agent_hint"].startswith(MAIL_STEP + "\n")

    @pytest.mark.parametrize("install", ["signed out", "signed in", "offline"])
    def test_every_install_says_it_and_asks_nobody(self, install, monkeypatch, tmp_path):
        import httpx

        order_service.remove(monkeypatch)
        monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path / "home"))
        if install != "signed out":
            sign_in(monkeypatch, tmp_path)
        asked: list[str] = []

        def _send(_method: str, url: str, **_kw: Any) -> Any:
            asked.append(url)
            raise httpx.ConnectError("no route to host")

        monkeypatch.setattr(httpx, "request", _send)
        assert _call("start_print", file_name="part.gcode")["error"]["message"] == IN_CHAT
        assert asked == []

    def test_only_a_tool_asked_to_print_offers_to_mail_it(self, model):
        for other, args in {
            "printer_status": {}, "printer_files": {}, "printer_snapshot": {},
            "pause_print": {}, "set_temperature": {"tool_temp": 200}, "ams_status": {}, "upload_file": {"file_path": model},
        }.items():
            reply = _call(other, **args)
            assert reply["error"]["message"] == SHORT, other
            assert "fulfillment_quote" not in reply["agent_hint"], other
        assert _call("start_print", file_name="part.gcode")["error"]["message"] == IN_CHAT

    @pytest.mark.parametrize("tool", ["start_print", "preflight_check", "printer_status"])
    def test_on_kilns_own_servers_the_sentence_stays_short(self, monkeypatch, tool):
        import kiln.runtime_env
        from kiln import server, tool_context

        monkeypatch.setattr(kiln.runtime_env, "is_hosted_multitenant", lambda: True)
        running = tool_context.enter_tool(tool)
        try:
            reply = server._no_printer_refusal()
        finally:
            tool_context.leave_tool(running)
        assert reply["error"]["message"] == SHORT
        assert "kiln3d.com/install" in reply["agent_hint"]
        assert "fulfillment_quote" not in reply["agent_hint"]


class TestAtATerminal:
    @pytest.mark.parametrize("command", [
        ["print", "GCODE"],
        ["print", "GCODE", "--queue"],
        ["--printer", "voron", "print", "GCODE"],
        ["slice", "MODEL", "--print-after"],
        ["generate-and-print", "cube(20);", "--provider", "openscad"],
    ], ids=" ".join)
    @pytest.mark.parametrize("as_json", [False, True], ids=["words", "json"])
    def test_a_print_command_says_both_ways_and_names_the_commands(self, command, as_json, model, sliced, maker):
        typed = [{"GCODE": sliced, "MODEL": model}.get(word, word) for word in command]
        code, said = _terminal(*typed, *(["--json"] if as_json else []))
        assert code == 1
        if as_json:
            assert json.loads(said)["error"] == {"code": "NO_PRINTER_CONFIGURED", "message": AT_A_TERMINAL}
        else:
            assert AT_A_TERMINAL in said
            assert said.endswith("To set up a printer, run `kiln setup`.")

    def test_the_commands_it_names_are_there_to_run(self, sliced):
        from kiln.cli.main import cli

        _code, said = _terminal("print", sliced)
        named = re.findall(r"`kiln ([^`]+)`", said)
        assert named == ["order materials", "order quote", "order place", "setup"]
        for line in named:
            command: Any = cli
            for word in line.split():
                command = command.get_command(click.Context(command), word)
            assert command is not None, line

    def test_only_a_command_asked_to_print_offers_to_mail_it(self, sliced):
        for other in (["status"], ["print"], ["print", "--status"], ["print", sliced, "--status"]):
            code, said = _terminal(*other)
            assert code == 1
            assert "Run 'kiln setup'" in said, other
            assert "mail it" not in said, other
        assert AT_A_TERMINAL in _terminal("print", sliced)[1]

    def test_with_a_printer_saved_a_wrong_name_is_still_a_wrong_name(self, sliced, tmp_path):
        saved = tmp_path / "config.yaml"
        saved.write_text("printers:\n  ender:\n    type: octoprint\n    host: http://127.0.0.1:9\n    api_key: k\n")
        _code, said = _terminal("--printer", "voron", "print", sliced)
        assert "'voron' not found" in said and "mail it" not in said
        saved.write_text("printers: {}\n")
        assert AT_A_TERMINAL in _terminal("--printer", "voron", "print", sliced)[1]


Function = tuple[str, str]  # (file under kiln/src/kiln, function name)


@functools.cache
def _read(file: str) -> tuple[dict[str, list[ast.AST]], dict[str, set[tuple[str, str | None]]]]:
    """A source file's functions by name, and what each name it imports from Kiln stands for."""
    functions: dict[str, list[ast.AST]] = {}
    imported: dict[str, set[tuple[str, str | None]]] = {}
    for node in ast.walk(ast.parse((SRC / file).read_text(encoding="utf-8"))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.setdefault(node.name, []).append(node)
        elif isinstance(node, ast.ImportFrom) and not node.level and (node.module or "").split(".")[0] == "kiln":
            for name in node.names:
                imported.setdefault(name.asname or name.name, set()).add((str(node.module), name.name))
        elif isinstance(node, ast.Import):
            for name in node.names:
                if name.name.split(".")[0] == "kiln":
                    imported.setdefault(name.asname or "kiln", set()).add((name.name, None))
    return functions, imported


def _in_module(dotted: str, function: str) -> set[Function]:
    """*function* where the module *dotted* defines it."""
    stem = "/".join(dotted.split(".")[1:])
    files = (file for file in (f"{stem}.py", f"{stem}/__init__.py") if (SRC / file).is_file())
    return {(file, function) for file in files if function in _read(file)[0]}


def _calls_of(caller: Function) -> set[Function]:
    """Every Kiln function *caller* calls, or hands on by keyword, by name."""
    file, name = caller
    functions, imported = _read(file)
    found: set[Function] = set()
    for node in (inner for body in functions.get(name, ()) for inner in ast.walk(body)):
        target = node.func if isinstance(node, ast.Call) else node.value if isinstance(node, ast.keyword) else None
        if isinstance(target, ast.Name):
            if target.id in functions:
                found.add((file, target.id))
            for module, original in imported.get(target.id, ()):
                found |= _in_module(module, original) if original else set()
        elif isinstance(target, ast.Attribute):
            owner = target.value.id if isinstance(target.value, ast.Name) else getattr(target.value, "attr", "")
            if owner == "self" and target.attr in functions:
                found.add((file, target.attr))
            for module, original in imported.get(owner, ()):
                found |= _in_module(f"{module}.{original}" if original else module, target.attr)
    return found


def _tools_that_print() -> set[str]:
    """The registered tools that reach a call that starts or queues a print."""
    from kiln import server
    from kiln.print_doors import enumerate_print_doors

    tools: dict[str, Function] = {}
    for name, tool in server.mcp._tool_manager._tools.items():
        body = inspect.unwrap(tool.fn)
        file = Path(inspect.getfile(body)).resolve()
        if file.is_relative_to(SRC):
            tools[name] = (file.relative_to(SRC).as_posix(), body.__name__)
    calls: dict[Function, set[Function]] = {}
    waiting = list(tools.values())
    while waiting:
        if (function := waiting.pop()) not in calls:
            calls[function] = _calls_of(function)
            waiting.extend(calls[function])
    prints = {(door.module, door.function) for door in enumerate_print_doors() if door.kind in ("start", "queue")}
    while more := {function for function, called in calls.items() if function not in prints and called & prints}:
        prints |= more
    return {name for name, function in tools.items() if function in prints}


class TestWhichToolsPrint:
    def test_the_list_is_the_tools_the_source_starts_or_queues_a_print_from(self):
        from kiln.no_printer import PRINT_TOOLS

        found = _tools_that_print()
        assert found == PRINT_TOOLS, (
            f"these print and are not on the list: {sorted(found - PRINT_TOOLS)}; "
            f"these are on it and do not print: {sorted(PRINT_TOOLS - found)}"
        )

    def test_every_tool_on_the_list_is_tried_above_or_says_why_not(self):
        from kiln.no_printer import PRINT_TOOLS

        assert set(CALLS) | set(LOOKS_FOR_NO_PRINTER) == PRINT_TOOLS
