"""A printer with a filament box loads, unloads and cuts its filament by itself, so Kiln leaves that to the printer.

Each tool is called as an AI app calls it, at a small Creality printer that
answers on this computer and writes down everything it is told.  With a box on
it, nothing may be sent: no heat, no turn of the extruder, and no answer that
reads as done.  With none, it gets the same commands as any other printer.
"""

from __future__ import annotations

import copy
import json
import re
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
import responses
import yaml
from click.testing import CliRunner

from kiln import server
from kiln.cli.main import cli
from kiln.plugin_loader import register_all_plugins
from kiln.printers.base import PrinterError
from kiln.printers.creality import CrealityAdapter
from kiln.printers.moonraker import MoonrakerAdapter

from .test_creality_filament_box import _NO_UNIT, _box, _unit

NAME = "k2"
TOOLS = ("load_filament", "unload_filament", "purge_filament")
#: How each refusal opens, and the button it names.
SAYS = {
    "load_filament": ("Kiln did not load filament: ", "tap Load"),
    "unload_filament": ("Kiln did not unload filament: ", "tap Unload"),
    "purge_filament": ("Kiln did not push filament through the nozzle: ", "tap Load"),
}
#: What a printer with no box is told, in order, at 210 degrees.
WITH_NO_BOX = {
    "load_filament": ["M104 S210", "M83\nG1 E60 F180\nM82", "M83\nG1 E-0.8 F1800\nM82", "M104 S0"],
    "unload_filament": ["M104 S210", "M83\nG1 E-80 F180\nM82", "M104 S0"],
    "purge_filament": ["M104 S210", "M83\nG1 E30 F180\nM82", "M83\nG1 E-0.8 F1800\nM82", "M104 S0"],
}
SPOOLS_IN_IT = _box()
NO_SPOOLS_IN_IT = _box(_unit(vender=("none",) * 4, length=("0",) * 4, color=("-1",) * 4, material=("-1",) * 4))
NO_BOX_ON_IT = _box(dict(_NO_UNIT), state="disconnect")
#: The filament commands a K2's own firmware lists.
MACROS = ("LOAD_MATERIAL", "QUIT_MATERIAL", "BOX_LOAD_MATERIAL", "BOX_QUIT_MATERIAL")


class _Printer(BaseHTTPRequestHandler):
    """Answers as Moonraker does; ``told`` is every command it was sent."""

    def log_message(self, *_args: Any) -> None: ...

    def do_GET(self) -> None:
        printer: Any = self.server
        url = urlsplit(self.path)
        asked = dict(parse_qsl(url.query, keep_blank_values=True))
        answers: dict[str, Any] = {
            "/server/info": {"klippy_connected": True, "klippy_state": "ready", "components": []},
            "/printer/info": {"state": "ready", "hostname": NAME, "software_version": "v0.12"},
            "/printer/objects/list": {"objects": list(printer.status)},
            "/printer/objects/query": {
                "status": {name: printer.status.get(name, {}) for name in asked if name != printer.left_out},
            },
            "/printer/gcode/help": dict.fromkeys(printer.commands, "G-Code macro"),
            "/server/history/list": {"count": 0, "jobs": []},
        }
        unread = printer.unread is not None and (url.path == printer.unread or printer.unread in asked)
        self._answer(400 if unread or url.path not in answers else 200, answers.get(url.path))

    def do_POST(self) -> None:
        printer: Any = self.server
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = urlsplit(self.path)
        script = re.sub(r"\n; kiln [0-9a-f]{8}$", "", dict(parse_qsl(url.query)).get("script", ""))
        printer.told.append(script or url.path)
        if heat := re.fullmatch(r"M104 S(\d+)", script):
            printer.status["extruder"] = _nozzle(float(heat[1]))
        self._answer(200, "ok")

    def _answer(self, code: int, result: Any) -> None:
        body = json.dumps({"result": result} if code == 200 else {"error": {"code": code, "message": "no"}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _nozzle(target: float) -> dict[str, Any]:
    return {"temperature": target or 25.0, "target": target, "can_extrude": target >= 170}


@pytest.fixture(scope="module")
def printer() -> Iterator[Any]:
    """One printer for the file, answering on this computer, and the tools registered as an app finds them."""
    running: Any = ThreadingHTTPServer(("127.0.0.1", 0), _Printer)
    running.daemon_threads = True
    threading.Thread(target=running.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    register_all_plugins(server.mcp)
    yield running
    running.shutdown()
    running.server_close()


@pytest.fixture
def turned_on(printer: Any) -> Callable[..., Any]:
    """``turned_on(box)``: the printer, just switched on, with *box* as its report of its filament box."""

    def turn_on(box: dict[str, Any] | None, *, doing: str = "standby", also: dict[str, Any] | None = None) -> Any:
        printer.told, printer.unread, printer.left_out = [], None, None
        printer.commands = ("G28", *MACROS)
        printer.status = {
            "print_stats": {"state": doing, "filename": "part.gcode" if doing != "standby" else ""},
            "virtual_sdcard": {"progress": 0.4 if doing != "standby" else 0.0, "is_active": doing == "printing"},
            "toolhead": {"extruder": "extruder", "homed_axes": "xyz"}, "webhooks": {"state": "ready"},
            "extruder": _nozzle(0.0), "heater_bed": {"temperature": 25.0, "target": 0.0},
            **{f"gcode_macro {name}": {} for name in MACROS}, **copy.deepcopy(also or {}),
        }
        if box is not None:
            printer.status["box"] = copy.deepcopy(box)
        return printer

    return turn_on


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Callable[..., dict[str, Any]]:
    """``ask(tool, printer)``: the tool's answer, called by the name an AI app calls it by."""
    monkeypatch.setattr("kiln._pro_motion_bridge._served_plan", lambda request: None)
    monkeypatch.setattr(server, "_check_rate_limit", lambda *_a, **_k: None)

    def ask(
        tool: str, printer: Any, *, model: str | None = "k2_plus", saved_as: str = "creality", **given: Any,
    ) -> dict[str, Any]:
        host = f"http://127.0.0.1:{printer.server_port}"
        if saved_as == "moonraker":
            adapter: Any = MoonrakerAdapter(host, timeout=5, retries=1)
            adapter.declare_printer_model(model)
        else:
            adapter = CrealityAdapter(host, model=model, timeout=5, retries=1)
        monkeypatch.setattr(server, "_resolve_control_target", lambda name=None: (adapter, NAME))
        return server.mcp._tool_manager._tools[tool].fn(**given)

    return ask


def _left_to_the_printer(answer: dict[str, Any], tool: str) -> None:
    opens, button = SAYS[tool]
    said = answer["error"]["message"]
    assert answer["success"] is False and answer["outcome"] == "failed" and answer["error"]["code"] == "UNSUPPORTED"
    assert said.startswith(opens + "this printer feeds and cuts its filament itself, through its filament box")
    assert "Nothing was heated or moved." in said
    assert "the printer's own screen" in said and "Filament page" in said and button in said
    assert not re.search(r"MMU|Happy|BOX_|G-code|extruder", said, re.IGNORECASE)


class TestAPrinterWithABox:
    @pytest.mark.parametrize("tool", TOOLS)
    @pytest.mark.parametrize("box", [SPOOLS_IN_IT, NO_SPOOLS_IN_IT], ids=["spools in it", "no spools in it"])
    @pytest.mark.parametrize("saved_as", ["creality", "moonraker"])
    def test_nothing_is_heated_or_moved(self, turned_on, ask, tool, box, saved_as):
        printer = turned_on(box)
        _left_to_the_printer(ask(tool, printer, saved_as=saved_as, temperature=210), tool)
        assert printer.told == []

    @pytest.mark.parametrize("tool", TOOLS)
    def test_a_box_its_firmware_reports_another_way(self, turned_on, ask, tool):
        slots = {"cfs": {"boxsInfo": [{"boxId": 0, "materialId": "PLA", "color": "#FFFFFF", "remain": 82}]}}
        printer = turned_on(None, also=slots)
        _left_to_the_printer(ask(tool, printer, temperature=210), tool)
        assert printer.told == []

    @pytest.mark.parametrize("model", ["k2", "K2 Pro", "Creality Hi Combo", "k2_se", "k1_max", None])
    @pytest.mark.parametrize("tool", TOOLS)
    def test_whatever_the_model(self, turned_on, ask, tool, model):
        printer = turned_on(SPOOLS_IN_IT)
        _left_to_the_printer(ask(tool, printer, model=model, temperature=210), tool)
        assert printer.told == []

    @pytest.mark.parametrize("tool", TOOLS)
    def test_no_temperature_is_asked_for_first(self, turned_on, ask, tool):
        """Naming a plastic or a slot would not have helped."""
        given = {} if tool == "unload_filament" else {"slot": 2}
        _left_to_the_printer(ask(tool, turned_on(SPOOLS_IN_IT), **given), tool)

    @pytest.mark.parametrize("tool", TOOLS)
    def test_asking_twice_changes_nothing(self, turned_on, ask, tool):
        printer = turned_on(SPOOLS_IN_IT)
        assert ask(tool, printer, temperature=210) == ask(tool, printer, temperature=210)
        assert printer.told == []

    @pytest.mark.parametrize("tool", TOOLS)
    def test_a_paused_print_too(self, turned_on, ask, tool):
        printer = turned_on(SPOOLS_IN_IT, doing="paused")
        _left_to_the_printer(ask(tool, printer, temperature=210), tool)
        assert printer.told == []

    def test_wiping_the_nozzle_has_its_own_answer(self, turned_on, ask):
        printer = turned_on(SPOOLS_IN_IT)
        assert "no nozzle-wipe routine" in ask("wipe_nozzle", printer, temperature=210)["error"]["message"]
        assert printer.told == []

    def test_a_running_print_is_said_first(self, turned_on, ask):
        printer = turned_on(SPOOLS_IN_IT, doing="printing")
        assert "while a print is running" in ask("unload_filament", printer, temperature=210)["error"]["message"]
        assert printer.told == []


class TestAPrinterThatDoesNotSay:
    @pytest.mark.parametrize("tool", TOOLS)
    @pytest.mark.parametrize("saved_as", ["creality", "moonraker"])
    @pytest.mark.parametrize("how", ["unread", "left_out"])
    def test_a_box_that_could_not_be_read_is_not_no_box(self, turned_on, ask, tool, saved_as, how):
        printer = turned_on(SPOOLS_IN_IT)
        setattr(printer, how, "box")
        answer = ask(tool, printer, saved_as=saved_as, temperature=210)
        assert answer["success"] is False and printer.told == []
        assert "did not say whether a filament box is on it" in answer["error"]["message"]
        assert "the printer's own screen" in answer["error"]["message"]

    @pytest.mark.parametrize("tool", TOOLS)
    def test_whatever_its_firmware_calls_the_box(self, turned_on, ask, tool):
        printer = turned_on(None, also={"cfs": {}})
        printer.unread = "cfs"
        answer = ask(tool, printer, temperature=210)
        assert answer["success"] is False and printer.told == []
        assert "did not say whether a filament box is on it" in answer["error"]["message"]

    @pytest.mark.parametrize("tool", TOOLS)
    @pytest.mark.parametrize("saved_as", ["creality", "moonraker"])
    def test_nor_is_a_printer_that_lists_nothing(self, turned_on, ask, tool, saved_as):
        printer = turned_on(SPOOLS_IN_IT)
        printer.unread = "/printer/objects/list"
        assert ask(tool, printer, saved_as=saved_as, temperature=210)["success"] is False and printer.told == []


    @pytest.mark.parametrize("tool", TOOLS)
    @pytest.mark.parametrize("saved_as", ["creality", "moonraker"])
    def test_nor_is_a_printer_just_switched_on(self, turned_on, ask, tool, saved_as):
        """A printer just switched on has not yet said whether a filament box is on it."""
        started = {"extruder": "extruder", "homed_axes": "", "estimated_print_time": 35.0}
        printer = turned_on(NO_BOX_ON_IT, also={"toolhead": started})
        answer = ask(tool, printer, saved_as=saved_as, temperature=210)
        assert answer["success"] is False and printer.told == []
        assert "did not say whether a filament box is on it" in answer["error"]["message"]
        printer.status["toolhead"]["estimated_print_time"] = 300.0
        assert ask(tool, printer, saved_as=saved_as, temperature=210)["success"] is True

    @pytest.mark.parametrize("tool", TOOLS)
    @pytest.mark.parametrize("saved_as", ["creality", "moonraker"])
    def test_whichever_one_read_is_missed(self, turned_on, ask, monkeypatch, tool, saved_as):
        real, asked = MoonrakerAdapter._get_json, []

        def but_one(self, path, **given):
            asked.append(path)
            if len(asked) == missed:
                raise PrinterError("The printer did not answer.")
            return real(self, path, **given)

        monkeypatch.setattr(MoonrakerAdapter, "_get_json", but_one)
        for missed in range(1, 14):
            printer = turned_on(SPOOLS_IN_IT)
            asked.clear()
            answer = ask(tool, printer, saved_as=saved_as, temperature=210)
            assert answer["success"] is False and printer.told == [], (missed, asked[missed - 1:missed])


class TestAPrinterWithNoBox:
    @pytest.mark.parametrize("tool", TOOLS)
    @pytest.mark.parametrize(("saved_as", "model", "box"), [
        ("creality", "k2_plus", NO_BOX_ON_IT), ("creality", "k2_plus", None), ("creality", "k1c", None),
        ("moonraker", "k2_plus", NO_BOX_ON_IT), ("moonraker", "voron_2", None),
    ], ids=["none on it", "nowhere to put one", "another model", "none on it, saved as moonraker", "another make"])
    def test_it_is_told_what_any_printer_is(self, turned_on, ask, tool, saved_as, model, box):
        printer = turned_on(box)
        answer = ask(tool, printer, model=model, saved_as=saved_as, temperature=210)
        assert answer["success"] is True and answer["outcome"] == "accepted"
        assert printer.told == WITH_NO_BOX[tool]


#: Units Kiln does not run: what the printer reports, what the answer names, and what is another unit's.
UNITS = {
    "Happy Hare": (
        {"mmu": {"num_gates": 4, "gate_status": [1, 1, 1, 1]}, "mmu_machine": {}},
        ("Happy Hare", "MMU_LOAD", "MMU_UNLOAD"), ("TOOL_LOAD", "TOOL_UNLOAD"),
    ),
    "AFC": (
        {"AFC": {"lanes": {"lane1": {"map": "T0", "load": True}}}},
        ("AFC", "`TOOL_LOAD LANE=lane1`", "`TOOL_UNLOAD`", "Nothing was heated or moved."), ("MMU", "Happy"),
    ),
    "a QIDI Box": (
        {"box_stepper slot0": {}, "box_stepper slot1": {}},
        ("QIDI Box", "the printer's own screen", "Nothing was heated or moved."), ("MMU", "Happy", "TOOL_", "console"),
    ),
}


class TestAnotherUnit:
    @pytest.mark.parametrize("saved_as", ["creality", "moonraker"])
    @pytest.mark.parametrize("tool", ["load_filament", "unload_filament"])
    @pytest.mark.parametrize("unit", UNITS)
    def test_each_is_told_the_step_that_works_on_it(self, turned_on, ask, unit, tool, saved_as):
        reports, named, anothers = UNITS[unit]
        printer = turned_on(None, also=reports)
        said = ask(tool, printer, model="k1_max", saved_as=saved_as, temperature=210)["error"]["message"]
        assert all(words in said for words in named), said
        assert not any(words in said for words in anothers), said
        assert printer.told == []


@pytest.fixture
def saved(turned_on, tmp_path, monkeypatch) -> Iterator[Callable[[dict[str, Any] | None], Any]]:
    """``saved(box)``: a printer turned on, and a Kiln on this computer with it set up."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for var in ("KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("kiln._pro_motion_bridge._served_plan", lambda request: None)
    monkeypatch.setattr(server, "_check_rate_limit", lambda *_a, **_k: None)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as others:
        def save(box: dict[str, Any] | None) -> Any:
            printer = turned_on(box)
            host = f"http://127.0.0.1:{printer.server_port}"
            others.add_passthru(host)
            (tmp_path / ".kiln").mkdir(exist_ok=True)
            entry = {"type": "creality", "host": host, "printer_model": "k2_plus"}
            (tmp_path / ".kiln" / "config.yaml").write_text(
                yaml.safe_dump({"active_printer": NAME, "printers": {NAME: entry}}), encoding="utf-8",
            )
            return printer

        yield save


class TestAtTheTerminal:
    @pytest.mark.parametrize("verb", ["load", "unload", "purge"])
    def test_it_ends_with_an_error_and_the_same_words(self, saved, verb):
        printer = saved(SPOOLS_IN_IT)
        ran = CliRunner().invoke(cli, ["filament", verb, "--temp", "210", "--printer", NAME, "--json"])
        said = json.loads(ran.output[ran.output.index("{"):])["error"]["message"]
        assert ran.exit_code == 1 and said.startswith(SAYS[f"{verb}_filament"][0])
        assert printer.told == []

    def test_the_checkup_sends_the_person_to_the_screen(self, saved, monkeypatch):
        monkeypatch.setattr("kiln.print_doors.summarize", lambda: (True, "not walked here"))

        def line(box: dict[str, Any] | None, unread: str | None = None) -> str:
            saved(box).unread = unread
            ran = CliRunner().invoke(cli, ["doctor", "--json"])
            checks = json.loads(ran.output[ran.output.index("{"):])["checks"]
            return next(c["detail"] for c in checks if c["name"] == "filament_handling")

        assert line(SPOOLS_IN_IT) == (
            "this printer's filament box feeds and cuts its filament by itself — "
            "load, unload, and purge from the printer's own screen"
        )
        assert line(SPOOLS_IN_IT, unread="box") == "not checked: the printer did not say whether a filament box is on it"
        assert line(NO_BOX_ON_IT).startswith("load / unload / purge available")
