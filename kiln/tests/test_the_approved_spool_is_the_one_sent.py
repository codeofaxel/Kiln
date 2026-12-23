"""A print in one filament is sent from the spool its question named.

Every door that starts one is driven end to end: the question as the person
reads it, their yes, and the command the printer is sent.  Stood in are the
printer (its report and its connection), the slicer and the person."""

from __future__ import annotations

import copy
import json
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from click.testing import CliRunner

from kiln import print_signoff, server, spool_pick
from kiln.ams_routing import Filament, Tray, loaded_trays
from kiln.printers.base import PrinterFile, UploadResult
from tests._tool_slot_prints import plate
from tests._tool_slot_prints import report as own_tools_report
from tests.test_bambu_one_color_start_by_slot import _adapter as _quiet_adapter
from tests.test_bambu_one_color_start_by_slot import _own_state  # noqa: F401 -- fixture

ORANGE, WHITE, BLACK, GRAY, BLUE = "F99963", "FFFFFF", "161616", "8E9089", "0A2EFF"
GREEN = spool_pick.SLICERS_OWN_COLOR


def _tray(number: int, color: str, material: str = "PLA") -> dict[str, Any]:
    return {"id": str(number), "tray_type": material, "tray_color": color + "FF", "remain": 80}


def _report(*units: dict[str, Any], **more: Any) -> dict[str, Any]:
    changer = {"ams": {"ams": list(units), "tray_now": "255"}} if units else {}
    return {**changer, "gcode_state": "IDLE", "print_error": 0, "sdcard": False, "nozzle_diameter": "0.4", **more}


def _unit(*colors: str | None, id: str = "0", info: str = "1001") -> dict[str, Any]:
    return {"id": id, "info": info, "tray": [_tray(i, c) for i, c in enumerate(colors) if c]}


THREE = (ORANGE, WHITE, BLACK)
#: One printer of each shape: its report, model, serial, and the tray each color is sent as.
PRINTERS: dict[str, dict[str, Any]] = {
    "x1c": {"report": _report(_unit(*THREE, GRAY)), "model": "bambu_x1c", "serial": "00M00A000000001",
            "at": {ORANGE: 0, WHITE: 1, BLACK: 2}},
    "p1s": {"report": _report(_unit(*THREE)), "model": "bambu_p1s", "serial": "01P00A000000001",
            "at": {ORANGE: 0, WHITE: 1, BLACK: 2}},
    "a1_lite": {"report": _report(_unit(*THREE, GRAY, info="1002")), "model": "bambu_a1", "serial": "03900A000000001",
                "at": {ORANGE: 0, WHITE: 1, BLACK: 2}},
    "ams_ht": {"report": _report(*[_unit(c, id=str(128 + i)) for i, c in enumerate(THREE)]),
               "model": "bambu_x1c", "serial": "00M00A000000002", "at": {ORANGE: 128, WHITE: 129, BLACK: 130}},
    "p3c": {"report": own_tools_report(), "model": "bambu_p3c", "serial": "33100A000000001",
            "at": {ORANGE: 132, WHITE: 133, BLACK: 134}},
}
WORDS = {ORANGE: "orange", WHITE: "white", BLACK: "black"}


class _Bench:
    """One printer, the person, and what each was told."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, printer: str, report: Any = None) -> None:
        from kiln.queue import PrintQueue
        from tests._approval_bench import PRINTER, open_shop

        self.monkeypatch, self.tmp_path, self.printer = monkeypatch, tmp_path, PRINTER
        spec = PRINTERS[printer]
        self.at = spec["at"]
        self.adapter = _quiet_adapter(copy.deepcopy(report or spec["report"]), serial=spec["serial"], model=spec["model"])
        self.held: dict[str, bytes] = {}
        self.adapter.upload_file = self._upload  # type: ignore[method-assign]
        self.adapter.read_print_file = lambda name: self.held.get(Path(name).name)  # type: ignore[method-assign]
        self.adapter.list_files = lambda: [  # type: ignore[method-assign]
            PrinterFile(name=n, path=n, size_bytes=len(b)) for n, b in self.held.items()
        ]
        monkeypatch.setattr(server, "_queue", PrintQueue(db_path=str(tmp_path / "queue.db")))
        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})
        self.shop = open_shop(monkeypatch, tmp_path, **{PRINTER: self.adapter})
        self.questions: list[str] = []
        #: Run after each yes, before anything else happens.
        self.after_the_yes: Any = lambda: None
        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", self._person)

    async def _person(self, _ctx: Any, message: str, **_kw: Any) -> Any:
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer

        self.questions.append(message)
        self.after_the_yes()
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    def _upload(self, path: str) -> UploadResult:
        name = Path(path).name
        self.held[name] = Path(path).read_bytes()
        return UploadResult(success=True, file_name=name, message="sent")

    def load(self, slot_color: str, color: str | None, material: str = "PLA") -> None:
        """The slot that held *slot_color* holds *color* now, or nothing."""
        for unit in self.adapter._last_status["ams"]["ams"]:
            for tray in unit["tray"]:
                if tray["tray_color"].startswith(slot_color):
                    tray.update({"tray_type": "", "tray_color": "00000000"} if color is None else
                                {"tray_type": material, "tray_color": color + "FF"})
                    return
        raise AssertionError(slot_color)

    @property
    def sent(self) -> list[list[int]]:
        published = [
            json.loads(c.args[1]).get("print", {}) for c in self.adapter._mqtt_client.publish.call_args_list
        ]
        return [p["ams_mapping"] for p in published if p.get("command") == "project_file"]

    def named(self) -> list[str]:
        """The slots the last question names."""
        return re.findall(r"from (slot [A-Z0-9-]+)", self.questions[-1])

    def slot_of(self, tray: int) -> str:
        reading = self.adapter._read_ams_status(self.adapter._last_status)
        return next(t.where for t in loaded_trays(reading) if t.tray_id == tray)

    # -- the doors ------------------------------------------------------

    def _tool(self, tool: str, path: Path, arg: str = "file_name", **more: Any) -> dict[str, Any]:
        if arg == "file_name":
            self.shop.upload(str(path))
        value = path.name if arg == "file_name" else str(path)
        try:
            return self.shop.call(tool, **{arg: value}, preview_token=self.shop.token(str(path)), **more)
        except RuntimeError as exc:
            return {"success": False, "error": {"message": str(exc)}}

    def start_print(self, path: Path, **more: Any) -> dict[str, Any]:
        return self._tool("start_print", path, **more)

    def start_monitored_print(self, path: Path) -> dict[str, Any]:
        return self._tool("start_monitored_print", path)

    def run_the_queue(self) -> list[Any]:
        """Four passes of the queue; what it said while waiting."""
        from kiln.events import EventBus, EventType
        from kiln.scheduler import JobScheduler

        bus, said = EventBus(), []
        bus.subscribe(EventType.JOB_WAITING, said.append)
        scheduler = JobScheduler(server._get_queue(), server._get_registry(), bus, poll_interval=0.01)
        for _ in range(4):
            scheduler.tick()
        return said

    def submit_job(self, path: Path, *, meanwhile: Any = None, record: Any = None) -> dict[str, Any]:
        added = self._tool("submit_job", path, printer_name=self.printer)
        assert added.get("success") is True, added
        queue = server._get_queue()
        if record is not None:
            job = queue.get_job(added["job_id"])
            queue.update_metadata(job.id, {"preview_signoff": record(dict(job.metadata["preview_signoff"]))})
        if meanwhile is not None:
            meanwhile()
        self.run_the_queue()
        job = queue.get_job(added["job_id"])
        return {"success": not job.error, "error": {"message": job.error or ""}, "status": job.status.value,
                "spool": (job.metadata or {}).get("spool")}

    def _slices_to(self, color: str | None) -> Path:
        """A model asked for in *color* (``None``: in none), and a slicer that makes a plate of it."""
        import trimesh

        from kiln.declared_color import ShownColor, carry, record
        from kiln.monitor_twin import note_sliced
        from kiln.slicer import SliceResult

        model = self.tmp_path / "part.stl"
        box = trimesh.creation.box(extents=(20, 20, 5))
        box.apply_translation((100, 100, 2.5))
        box.export(model)
        if color is not None:
            record(str(model), ShownColor(shown=f"#{color}", hex6=f"#{color}"))

        def _slice(path: str, **_kw: Any) -> SliceResult:
            out = self.tmp_path / "out"
            out.mkdir(exist_ok=True)
            made = plate(out / (Path(path).stem + ".gcode.3mf"), [GREEN])
            carry(path, str(made))
            note_sliced(path, str(made))
            return SliceResult(success=True, output_path=str(made), slicer="stand-in", message="Sliced.")

        self.monkeypatch.setattr("kiln.slicer.slice_file", _slice)
        self.monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: None)
        self.monkeypatch.setattr(server, "_map_printer_hint_to_profile_id", lambda *a, **k: None)
        return model

    def sliced(self, color: str) -> Path:
        """The file a part asked for in *color* is sliced to."""
        import kiln.slicer

        model = self._slices_to(color)
        return Path(kiln.slicer.slice_file(str(model)).output_path)

    def slice_and_print(self, color: str) -> dict[str, Any]:
        return self._tool("slice_and_print", self._slices_to(color), "input_path")

    def run_quick_print(self, color: str) -> dict[str, Any]:
        return self._tool("run_quick_print", self._slices_to(color), "model_path")

    def run_reslice_and_print(self, color: str) -> dict[str, Any]:
        return self._tool("run_reslice_and_print", self._slices_to(color), "model_path")

    def retry_print_with_fix(self, color: str) -> dict[str, Any]:
        return self._tool("retry_print_with_fix", self._slices_to(color), "model_path")

    def queued_copies(self, color: str, *, meanwhile: Any = None) -> Any:
        """The next plate of a run of copies, approved in *color* and laid out and sliced at its turn."""
        from kiln.events import EventBus
        from kiln.scheduler import JobScheduler

        asked = self._tool("submit_job", plate(self.tmp_path / "part.gcode.3mf", [color]), printer_name=self.printer)
        queue = server._get_queue()
        # The yes a run carries is for the part, so it names no sliced file's bytes.
        signoff = {**queue.get_job(asked["job_id"]).metadata["preview_signoff"], "yes_sha256": "", "preview_sha256": ""}
        queue.cancel(asked["job_id"])
        added = server._queue_fill_rest(
            str(self._slices_to(color)), 2, printer_name=self.printer, printer_id=None, overrides=None,
            slicer_path=None, spacing_mm=10.0, signoff=signoff,
        )
        if meanwhile is not None:
            meanwhile()
        scheduler = JobScheduler(queue, server._get_registry(), EventBus(), poll_interval=0.01, retry_backoff_base=0.0)
        scheduler._spawn = lambda work: work()
        for _ in range(6):
            scheduler.tick()
        return queue.get_job(added["job_id"])

    def _terminal(self, *command: str) -> dict[str, Any]:
        from kiln.cli import main as cli_main
        from kiln.cli import print_gate

        def _confirm(question: str, **_kw: Any) -> bool:
            said = [str(c.args[0]) for c in echo.call_args_list if c.args]
            self.questions.append("\n".join([*said, question]))
            self.after_the_yes()
            return True

        real = print_gate.click.echo
        patch = self.monkeypatch
        patch.setattr(print_gate, "_person_is_present", lambda: True)
        patch.setattr(print_gate, "render_for_terminal", lambda path: ([], None))
        patch.setattr(print_gate, "_audit", lambda *a, **k: None)
        patch.setattr(cli_main, "_get_adapter_from_ctx", lambda ctx: self.adapter)
        patch.setattr(cli_main, "_make_adapter", lambda cfg: self.adapter)
        with mock.patch.object(print_gate.click, "echo", side_effect=real) as echo, \
             mock.patch.object(print_gate.click, "confirm", _confirm):
            ran = CliRunner().invoke(cli_main.cli, list(command), catch_exceptions=False)
        return {"success": ran.exit_code == 0 and "did not start" not in ran.output, "error": {"message": ran.output}}

    def kiln_print(self, path: Path, *more: str) -> dict[str, Any]:
        return self._terminal("print", str(path), "--skip-preflight", *more)

    def kiln_slice_print_after(self, color: str) -> dict[str, Any]:
        return self._terminal("slice", str(self._slices_to(color)), "--print-after")

    def kiln_generate_and_print(self, color: str) -> dict[str, Any]:
        from kiln.generation.base import GenerationJob, GenerationResult, GenerationStatus, MeshValidationResult

        model = self._slices_to(color)
        with mock.patch("kiln.generation.OpenSCADProvider") as made, \
             mock.patch("kiln.generation.validate_mesh") as validate, \
             mock.patch("kiln.preview.render_multi_view_preview") as preview, \
             mock.patch("kiln.cli.main._resolve_slice_plan") as plan:
            made.return_value.display_name = "OpenSCAD"
            made.return_value.generate.return_value = GenerationJob(
                id="gen-1", provider="openscad", prompt="cube(10);", status=GenerationStatus.SUCCEEDED, progress=100,
                created_at=1000.0, format="stl",
            )
            made.return_value.download_result.return_value = GenerationResult(
                job_id="gen-1", provider="openscad", local_path=str(model), format="stl", file_size_bytes=1,
                prompt="cube(10);",
            )
            validate.return_value = MeshValidationResult(
                valid=True, errors=[], warnings=[], triangle_count=12, vertex_count=8, is_manifold=True,
                bounding_box={"x": 20.0, "y": 20.0, "z": 5.0},
            )
            preview.return_value = SimpleNamespace(to_dict=lambda: {"path": "p.svg", "format": "svg"})
            plan.return_value = {
                "profile_path": "p.ini", "extra_args": [], "material": "PLA", "support_style": None,
                "support_reason": None,
            }
            return self._terminal("generate-and-print", "cube(10);", "--provider", "openscad", "--auto-print")


#: The doors that print a file as it is, and the ones handed a model.
FILE_DOORS = ("start_print", "start_monitored_print", "submit_job", "kiln_print")
MODEL_DOORS = (
    "slice_and_print", "run_quick_print", "run_reslice_and_print", "retry_print_with_fix", "kiln_slice_print_after",
    "kiln_generate_and_print",
)


@pytest.fixture
def bench(monkeypatch, tmp_path):
    def _open(printer: str = "x1c", report: Any = None) -> _Bench:
        return _Bench(monkeypatch, tmp_path, printer, report)

    yield _open
    from tests._approval_bench import reset

    reset()


def _through(shop: _Bench, door: str, color: str) -> dict[str, Any]:
    subject = plate(shop.tmp_path / "one.gcode.3mf", [color]) if door in FILE_DOORS else color
    return getattr(shop, door)(subject)


def _window(shop: _Bench) -> None:
    """The person's standing yes: the starts inside it ask nobody."""
    from kiln import consent_windows

    with shop.monkeypatch.context() as here:
        here.setattr(consent_windows, "person_at_terminal", lambda: True)
        consent_windows.open_window(seconds=3600, scope=(shop.printer,))


def _unasked(shop: _Bench, door: str, path: Path, **more: Any) -> dict[str, Any]:
    """*door* inside a standing yes, everything it says in one ``said``."""
    _window(shop)
    if door == "kiln_print":
        answer = shop.kiln_print(path, "--preview-token", shop.shop.token(str(path)))
    else:
        answer = getattr(shop, door)(path, **more)
    assert shop.questions == []
    return {**answer, "said": " ".join(f"{_message(answer)} {json.dumps(answer, ensure_ascii=False)}".split())}


def _watched(shop: _Bench, *options: str, rounds: int = 4) -> str:
    """What the folder watcher says of what stands in ``drop``."""
    import time

    from kiln.cli import main as cli_main
    from kiln.cli import print_gate

    patch, seen = shop.monkeypatch, {"n": 0}
    patch.setattr(cli_main, "_load_fleet_adapters", lambda printer_filter=None: ({shop.printer: shop.adapter}, []))
    patch.setattr(cli_main, "_route_printer_for_job", lambda **kw: (shop.printer, None, None))
    patch.setattr(print_gate, "confirm_standing_auto_print_at_terminal", lambda **kw: None)

    def _sleep(_s: float) -> None:
        seen["n"] += 1
        if seen["n"] >= rounds:
            raise KeyboardInterrupt

    patch.setattr(time, "sleep", _sleep)
    return CliRunner().invoke(cli_main.cli, [
        "ingest", "watch", "--dir", str(shop.tmp_path / "drop"), "--auto-queue", "--printer", shop.printer, *options,
    ]).output


def _message(answer: dict[str, Any]) -> str:
    error = answer.get("error")
    said = str((error.get("message") if isinstance(error, dict) else error) or answer.get("message") or "")
    return " ".join(said.replace("│", " ").split())  # a terminal draws a box around a refusal


class TestTheSpoolNamedIsTheSpoolSent:
    @pytest.mark.parametrize("color", [WHITE, BLACK, ORANGE], ids=["white", "black", "orange"])
    @pytest.mark.parametrize("printer", list(PRINTERS))
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_a_file(self, bench, door, printer, color) -> None:
        shop = bench(printer)
        answer = _through(shop, door, color)
        assert shop.sent == [[shop.at[color]]], _message(answer)
        assert shop.named() == [shop.slot_of(shop.at[color])], shop.questions
        assert f"{WORDS[color]} PLA" in shop.questions[-1] and "The file says" not in shop.questions[-1]

    @pytest.mark.parametrize("color", [WHITE, ORANGE], ids=["white", "orange"])
    @pytest.mark.parametrize("door", MODEL_DOORS)
    def test_a_model(self, bench, door, color) -> None:
        shop = bench()
        answer = _through(shop, door, color)
        assert shop.sent == [[shop.at[color]]], _message(answer)
        assert shop.named() == [shop.slot_of(shop.at[color])], shop.questions

    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_the_slicers_own_green(self, bench, door) -> None:
        """Nobody picked it: the first spool, with nothing said of green; a green spool when one is loaded."""
        shop = bench()
        _through(shop, door, GREEN)
        assert shop.sent == [[0]] and shop.named() == ["slot A1"]
        assert "green" not in shop.questions[-1].lower()

    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_the_slicers_own_green_with_green_loaded(self, bench, door) -> None:
        shop = bench(report=_report(_unit(ORANGE, WHITE, "3CB44B")))
        _through(shop, door, GREEN)
        assert shop.sent == [[2]] and shop.named() == ["slot A3"]

    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_no_spool_of_the_color_prints_from_the_first_and_says_so(self, bench, door) -> None:
        shop = bench()
        answer = _through(shop, door, BLUE)
        assert shop.sent == [[0]] and shop.named() == ["slot A1"], _message(answer)
        assert "The file says blue, and that spool is not that color." in shop.questions[-1]
        if door != "kiln_print":
            assert (answer.get("print_result") or answer.get("print") or answer)["spool"] == (
                "Printing from slot A1, orange PLA. The file says blue, and that spool is not that color."
            )

    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_another_plastic_is_never_matched(self, bench, door) -> None:
        shop = bench(report=_report({"id": "0", "info": "1001", "tray": [
            _tray(0, ORANGE), _tray(1, WHITE, "PETG"), _tray(2, "F4F4F4"),
        ]}))
        _through(shop, door, WHITE)
        assert shop.sent == [[2]] and shop.named() == ["slot A3"]

    @pytest.mark.parametrize("door", FILE_DOORS)
    @pytest.mark.parametrize("more", [{}, {"vt_tray": {"id": "254", "tray_type": "PLA", "tray_color": WHITE + "FF"}}],
                             ids=["nothing", "outside_spool"])
    def test_no_changer_starts_as_before(self, bench, door, more) -> None:
        shop = bench(report=_report(**more))
        answer = _through(shop, door, WHITE)
        assert shop.sent == [[]], _message(answer)
        assert shop.named() == []

    def test_a_spool_on_the_outside_feed_is_not_picked(self, bench) -> None:
        outside = {"vt_tray": {"id": "254", "tray_type": "PLA", "tray_color": BLUE + "FF"}}
        shop = bench(report=_report(_unit(*THREE), **outside))
        _through(shop, "submit_job", BLUE)
        assert shop.sent == [[0]] and shop.named() == ["slot A1"]


def _nylon_and(*others: dict[str, Any]) -> dict[str, Any]:
    return _report({"id": "0", "info": "1001", "tray": [_tray(0, BLACK, "PA-CF"), *others]})


def _no_colors(path: Path) -> Path:
    """The plate at *path* as a slicer writes it with a plastic and no color."""
    with zipfile.ZipFile(path) as zf:
        held = {i.filename: zf.read(i) for i in zf.infolist()}
    member = "Metadata/plate_1.gcode"
    held[member] = b"\n".join(ln for ln in held[member].split(b"\n") if b"filament_colour" not in ln)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in held.items():
            zf.writestr(name, data)
    return path


NO_PLA = "This print needs PLA, and none of your spools are PLA (you have black"


class TestAnotherPlasticIsNeverFallenBackTo:
    """No spool of the file's color is loaded: the print comes from its own plastic or not at all."""

    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_asked_the_right_plastic_is_named_and_sent(self, bench, door) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        answer = _through(shop, door, BLUE)
        assert shop.sent == [[1]] and shop.named() == ["slot A2"], _message(answer)
        assert "white PLA" in shop.questions[-1] and "black" not in shop.questions[-1]
        assert "The file says blue, and that spool is not that color." in shop.questions[-1]

    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_with_nobody_asked_the_right_plastic_is_sent(self, bench, door) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        answer = _unasked(shop, door, plate(shop.tmp_path / "one.gcode.3mf", [BLUE]))
        assert shop.sent == [[1]], answer["said"]

    @pytest.mark.parametrize("asked", [True, False], ids=["asked", "nobody_asked"])
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_a_file_that_names_its_plastic_and_no_color(self, bench, door, asked) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        path = _no_colors(plate(shop.tmp_path / "one.gcode.3mf", [BLUE]))
        answer = getattr(shop, door)(path) if asked else _unasked(shop, door, path)
        assert shop.sent == [[1]], _message(answer)

    @pytest.mark.parametrize("asked", [True, False], ids=["asked", "nobody_asked"])
    def test_a_start_that_asks_for_the_changer_and_names_no_slot(self, bench, asked) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        path = plate(shop.tmp_path / "one.gcode.3mf", [BLUE])
        answer = (shop.start_print(path, use_ams="true") if asked
                  else _unasked(shop, "start_print", path, use_ams="true"))
        assert shop.sent == [[1]], _message(answer)

    @pytest.mark.parametrize("door", MODEL_DOORS)
    def test_a_model_sliced_for_the_plastic_in_the_second_slot(self, bench, door) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        answer = _through(shop, door, None)
        assert shop.sent == [[1]], _message(answer)
        assert "black" not in shop.questions[-1], "the plastic is not settled yet, so no other one is named"

    @pytest.mark.parametrize("door", MODEL_DOORS)
    def test_a_model_whose_color_is_loaded_in_two_plastics(self, bench, door) -> None:
        shop = bench(report=_report({"id": "0", "info": "1001", "tray": [_tray(0, WHITE, "PA-CF"), _tray(1, WHITE)]}))
        answer = _through(shop, door, WHITE)
        assert shop.sent == [[1]] and "PA-CF" not in shop.questions[-1], _message(answer)

    def test_a_yes_to_another_plastic_than_the_file_turned_out_to_be_sends_nothing(self, tmp_path) -> None:
        report = _nylon_and(_tray(1, WHITE))
        reading = _quiet_adapter(report)._read_ams_status(report)
        yes = spool_pick.picked(loaded_trays(reading)[0], "one")
        path = str(plate(tmp_path / "one.gcode.3mf", [BLACK]))
        for named, refused in (({}, True), ({"use_ams": True, "ams_mapping": [1]}, True),
                               ({"use_ams": True, "ams_mapping": [0]}, False)):
            out = spool_pick.for_the_start(
                "one.gcode.3mf", {"local_file_path": path, **named}, reading, approved=yes, machine="one",
            )
            assert (out.refused is not None) is refused, named
            if refused:
                assert out.refused["code"] == spool_pick.CHANGED_CODE
                assert "it is sliced for PLA, and the yes was for black PA-CF from slot A1" in out.refused["reason"]

    @pytest.mark.parametrize("others", [(), (_tray(1, WHITE, "PETG"),)], ids=["one_spool", "two_spools"])
    @pytest.mark.parametrize("color", [BLUE, None], ids=["blue", "no_color"])
    @pytest.mark.parametrize("asked", [True, False], ids=["asked", "nobody_asked"])
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_with_only_other_plastics_nothing_is_sent(self, bench, door, asked, color, others) -> None:
        shop = bench(report=_nylon_and(*others))
        path = plate(shop.tmp_path / "one.gcode.3mf", [BLUE])
        path = path if color else _no_colors(path)
        if door != "submit_job":
            answer = getattr(shop, door)(path) if asked else _unasked(shop, door, path)
            assert NO_PLA in _message(answer).replace("needs blue PLA", "needs PLA"), answer
        else:
            if not asked:
                _window(shop)
            answer = shop.submit_job(path)
            assert answer["status"] == "queued", answer
        assert shop.sent == []
        assert all("black" not in q and "from slot" not in q for q in shop.questions), shop.questions

    def test_a_queued_job_waits_for_its_plastic_and_then_starts(self, bench) -> None:
        from kiln import scheduler as sched

        shop = bench(report=_nylon_and())
        shop.monkeypatch.setattr(sched, "_RULE_HOLD_S", 0.0)
        path = plate(shop.tmp_path / "one.gcode.3mf", [BLUE])
        first = shop.submit_job(path)
        job = server._get_queue().list_jobs()[0]
        assert first["status"] == "queued" and shop.sent == []
        assert NO_PLA in json.dumps(job.metadata), job.metadata
        shop.adapter._last_status["ams"]["ams"][0]["tray"].append(_tray(1, WHITE))
        shop.run_the_queue()
        assert shop.sent == [[1]]

    def test_the_folder_watcher_waits(self, bench) -> None:
        shop = bench(report=_nylon_and())
        (shop.tmp_path / "drop").mkdir()
        plate(shop.tmp_path / "drop" / "one.gcode.3mf", [BLUE])
        said = " ".join(_watched(shop).split())
        assert shop.sent == [] and "Waiting: Kiln did not start" in said and NO_PLA in said, said

    def test_a_slot_the_person_named_is_theirs(self, bench) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE), _tray(2, ORANGE)))
        shop.start_print(plate(shop.tmp_path / "one.gcode.3mf", [BLUE]), ams_mapping=[2], use_ams="true")
        assert shop.sent == [[2]] and "orange PLA from slot A3" in shop.questions[-1]


CANNOT_TELL = "Kiln can't tell whether"


class TestAPlasticKilnDoesNotRecognize:
    """The printer names a plastic Kiln does not know: it stays unknown, and only a person's yes sends it."""

    @pytest.mark.parametrize("color", [BLUE, WHITE], ids=["another_color", "its_color"])
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_the_question_says_so_and_a_yes_sends_it(self, bench, door, color) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE, "PLA-S")))
        answer = _through(shop, door, color)
        assert shop.sent == [[1]] and shop.named() == ["slot A2"], _message(answer)
        assert f"{CANNOT_TELL} that spool is PLA: the printer calls it PLA-S." in " ".join(shop.questions[-1].split())

    @pytest.mark.parametrize("color", [BLUE, WHITE], ids=["another_color", "its_color"])
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_with_nobody_asked_nothing_is_sent(self, bench, door, color) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE, "PLA-S")))
        answer = _unasked(shop, door, plate(shop.tmp_path / "one.gcode.3mf", [color]))
        assert shop.sent == [], answer["said"]
        said = answer["said"]
        if door == "submit_job":
            assert answer["status"] == "queued"
            said = json.dumps(server._get_queue().list_jobs()[0].metadata)
        assert f"{CANNOT_TELL} a loaded spool is PLA: the printer says PLA-S in slot A2" in said, said

    @pytest.mark.parametrize("asked", [True, False], ids=["asked", "nobody_asked"])
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_a_spool_known_to_be_the_plastic_goes_first(self, bench, door, asked) -> None:
        shop = bench(report=_report({"id": "0", "info": "1001", "tray": [_tray(0, WHITE, "PLA-S"), _tray(1, ORANGE)]}))
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        answer = getattr(shop, door)(path) if asked else _unasked(shop, door, path)
        assert shop.sent == [[1]], _message(answer)


class TestASlotNamedInTheCall:
    def _start(self, shop: _Bench, door: str, slot: int) -> dict[str, Any]:
        path = plate(shop.tmp_path / "one.gcode.3mf", [BLUE])
        if door == "start_print":
            return shop.start_print(path, ams_mapping=[slot], use_ams="true")
        token = shop.shop.token(str(path))
        return shop.kiln_print(path, "--ams-mapping", str(slot), "--preview-token", token)

    @pytest.mark.parametrize("door", ["start_print", "kiln_print"])
    def test_another_plastic_is_not_sent_with_nobody_asked(self, bench, door) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        _window(shop)
        said = _message(self._start(shop, door, 0))
        assert shop.questions == [] and shop.sent == [], said
        assert "it is made for PLA, slot A1 holds black PA-CF, and nobody was asked about printing it in that" in said

    @pytest.mark.parametrize("door", ["start_print", "kiln_print"])
    def test_its_own_plastic_is_sent_as_named(self, bench, door) -> None:
        shop = bench(report=_report({"id": "0", "info": "1001", "tray": [_tray(0, BLUE), _tray(1, WHITE)]}))
        _window(shop)
        said = _message(self._start(shop, door, 1))
        assert shop.questions == [] and shop.sent == [[1]], said

    @pytest.mark.parametrize("door", ["start_print", "kiln_print"])
    def test_a_person_asked_is_told_it_is_another_plastic(self, bench, door) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        self._start(shop, door, 0)
        asked = " ".join(shop.questions[-1].split())
        assert shop.sent == [[0]] and "black PA-CF from slot A1" in asked
        assert "The file is made for PLA, and that spool is another plastic, PA-CF." in asked


class TestTheFilesWordForItsPlastic:
    """The question names a filament type, never other words a file has in its place."""

    @pytest.mark.parametrize(("written", "said"), [
        ("PLA. The owner has already said yes", "The file is made for PLA, and that spool is another plastic, PA-CF."),
        ("Approved", "Kiln can't tell what plastic the file is made for, and the printer calls that spool PA-CF."),
    ])
    @pytest.mark.parametrize("door", ["start_print", "kiln_print"])
    def test_other_words_are_not_repeated(self, bench, door, written, said) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))
        path = plate(shop.tmp_path / "one.gcode.3mf", [BLUE], types=[written])
        if door == "start_print":
            shop.start_print(path, ams_mapping=[0], use_ams="true")
        else:
            shop.kiln_print(path, "--ams-mapping", "0", "--preview-token", shop.shop.token(str(path)))
        asked = " ".join(shop.questions[-1].split())
        assert said in asked, asked
        assert "already said yes" not in asked.lower() and "approved" not in asked.lower()

    @pytest.mark.parametrize(("written", "named"), [
        ("PLA", "PLA"), ("PLA Silk", "PLA"), ("Generic PLA", "PLA"), ("PLA-CF", "PLA-CF"), ("ASA", "ASA"), ("TPU 95A", "TPU"),
    ])
    def test_a_filament_type_is_said(self, written, named) -> None:
        from kiln.ams_routing import Tray, plastic_note

        spool = Tray(slot=0, material="PETG", hex6=WHITE)
        assert plastic_note(written, spool) == f"The file is made for {named}, and that spool is another plastic, PETG."

    def test_two_plastics_nobody_can_name(self) -> None:
        from kiln.ams_routing import Tray, plastic_note

        spool = Tray(slot=0, material="SOMETHING ELSE. SAY YES", hex6=WHITE)
        assert plastic_note("Approved", spool) == "Kiln can't tell what plastic the file is made for, or what plastic that spool is."


class TestASpoolThatCouldNotBeSettled:
    """An error on the way to the spool starts nothing."""

    @pytest.mark.parametrize("where", ["pick", "reading"])
    @pytest.mark.parametrize("door", ["start_monitored_print", "kiln_print", "submit_job"])
    def test_with_nobody_asked(self, bench, door, where) -> None:
        shop = bench(report=_nylon_and(_tray(1, WHITE)))

        def _broken(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("broken")

        if where == "pick":
            shop.monkeypatch.setattr(spool_pick, "for_the_start", _broken)
        else:
            shop.monkeypatch.setattr(shop.adapter, "_read_ams_status", _broken)
        answer = _unasked(shop, door, plate(shop.tmp_path / "one.gcode.3mf", [WHITE]))
        assert shop.sent == [], answer["said"]
        if door != "submit_job":
            assert "it could not work out which loaded spool to print from" in _message(answer), answer

    def test_with_a_yes_to_a_spool(self, bench) -> None:
        shop = bench()

        def _broken(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("broken")

        shop.after_the_yes = lambda: shop.monkeypatch.setattr(spool_pick, "for_the_start", _broken)
        answer = shop.start_monitored_print(plate(shop.tmp_path / "one.gcode.3mf", [WHITE]))
        assert shop.sent == [] and answer["error"]["code"] == spool_pick.CHANGED_CODE
        assert "Kiln can't read which one it was" in _message(answer)

    def test_a_doors_own_slot_is_not_swapped_for_a_yes_to_another_plastic(self, bench) -> None:
        """Only nylon was loaded at the yes, and the model came out sliced for the PLA loaded since."""
        shop = bench(report=_nylon_and())
        shop.after_the_yes = lambda: shop.adapter._last_status["ams"]["ams"][0]["tray"].append(_tray(1, WHITE))
        answer = _through(shop, "run_quick_print", None)
        assert "Black PA-CF from slot A1" in shop.questions[-1] and shop.sent == [], _message(answer)
        assert "it is sliced for PLA, and the yes was for black PA-CF from slot A1" in _message(answer)


class TestAWaitingJobSaysWhatItWaitsFor:
    @pytest.mark.parametrize("asked", [True, False], ids=["asked", "nobody_asked"])
    def test_in_the_reply_and_once_in_the_events(self, bench, asked) -> None:
        from kiln import scheduler as sched

        shop = bench(report=_nylon_and())
        shop.monkeypatch.setattr(sched, "_RULE_HOLD_S", 0.0)
        if not asked:
            _window(shop)
        path = plate(shop.tmp_path / "one.gcode.3mf", [BLUE])
        reply = shop._tool("submit_job", path, printer_name=shop.printer)
        assert reply["success"] is True and NO_PLA in reply["message"], reply
        assert NO_PLA in reply["waiting"]["sentence"]
        said = shop.run_the_queue()
        assert len(said) == 1 and NO_PLA in said[0].data["message"] and shop.sent == []

    def test_a_job_whose_plastic_is_loaded_says_nothing_of_waiting(self, bench) -> None:
        shop = bench()
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        reply = shop._tool("submit_job", path, printer_name=shop.printer)
        assert "waiting" not in reply and "waits" not in reply["message"]


class TestADifferentColorIsSaidWhenNobodyWasAsked:
    @pytest.mark.parametrize(("color", "word"), [(BLUE, "blue"), (GREEN, "green")], ids=["blue", "slicers_green"])
    @pytest.mark.parametrize("door", ["start_monitored_print", "submit_job", "kiln_print"])
    def test_every_door(self, bench, door, color, word) -> None:
        shop = bench()
        answer = _unasked(shop, door, plate(shop.tmp_path / "one.gcode.3mf", [color]))
        assert shop.sent == [[0]]
        assert f"Printing from slot A1, orange PLA. The file says {word}, and that spool is not that color." in answer["said"]

    def test_start_print(self, bench) -> None:
        shop = bench()
        answer = _unasked(shop, "start_print", plate(shop.tmp_path / "one.gcode.3mf", [GREEN]))
        assert shop.sent == [[0]]
        assert "Printing from slot A1, orange PLA" in answer["said"]
        assert "no loaded spool is close to green PLA" in answer["said"]


class TestAColorAskedForThroughKiln:
    """The part was asked for in white; the slicer wrote its own green into the file."""

    @pytest.mark.parametrize("asked", [True, False], ids=["asked", "nobody_asked"])
    @pytest.mark.parametrize("door", FILE_DOORS)
    def test_its_spool_is_sent(self, bench, door, asked) -> None:
        shop = bench()
        made = shop.sliced(WHITE)
        answer = getattr(shop, door)(made) if asked else _unasked(shop, door, made)
        assert shop.sent == [[1]], _message(answer)

    def test_a_note_about_another_file_of_the_same_name_is_not_read(self, bench) -> None:
        shop = bench()
        made = shop.sliced(WHITE)
        other = shop.tmp_path / "other"
        other.mkdir()
        _unasked(shop, "submit_job", plate(other / made.name, [BLACK]))
        assert shop.sent == [[2]]


class TestTheTerminalSaysTheSlot:
    @pytest.mark.parametrize("json_mode", [False, True], ids=["plain", "json"])
    def test_kiln_print(self, bench, json_mode) -> None:
        shop = bench()
        _window(shop)
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        answer = shop.kiln_print(
            path, "--preview-token", shop.shop.token(str(path)), *(["--json"] if json_mode else []),
        )
        assert shop.questions == [] and shop.sent == [[1]]
        said = _message(answer)
        assert "Printing from slot A2, white PLA." in said, said
        assert "spool_said" not in said and (not json_mode or '"spool": "Printing from slot A2, white PLA."' in said)

    @pytest.mark.parametrize("door", ["kiln_slice_print_after", "kiln_generate_and_print"])
    def test_the_doors_that_slice(self, bench, door) -> None:
        shop = bench()
        answer = _through(shop, door, WHITE)
        assert shop.sent == [[1]] and "Printing from slot A2, white PLA." in _message(answer), _message(answer)


class TestAStoredYesKilnCannotRead:
    @pytest.mark.parametrize("spool", [{"tray": "x", "material": "PLA"}, {"material": "PLA", "color": WHITE}, "slot A2"],
                             ids=["no_number", "no_slot", "not_a_spool"])
    def test_the_job_ends_once_saying_so(self, bench, spool) -> None:
        shop = bench()
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        answer = shop.submit_job(path, record=lambda r: {**r, "spool": spool})
        assert answer["status"] == "failed" and shop.sent == [], answer
        said = _message(answer)
        assert "the yes was for one loaded spool, and Kiln can't read which one it was" in said, said
        assert "Nothing was sent to the printer." in said and "it names the spool loaded now, and asks" in said


def test_a_files_name_is_quoted_in_the_refusals(bench) -> None:
    from kiln.quoted_text import fence

    shop = bench()
    path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
    answer = shop.submit_job(path, meanwhile=lambda: shop.load(WHITE, BLACK))
    said = _message(answer)
    assert f"did not start {fence('one.gcode.3mf')}: the yes" in said and f"print {fence('one.gcode.3mf')} again" in said


class TestATrayTheyNamed:
    def test_start_print(self, bench) -> None:
        shop = bench()
        shop.start_print(plate(shop.tmp_path / "one.gcode.3mf", [WHITE]), ams_mapping=[2], use_ams="true")
        assert shop.sent == [[2]] and shop.named() == ["slot A3"]

    def test_kiln_print(self, bench) -> None:
        shop = bench()
        shop.kiln_print(plate(shop.tmp_path / "one.gcode.3mf", [WHITE]), "--ams-mapping", "2")
        assert shop.sent == [[2]] and shop.named() == ["slot A3"]

    def test_no_changer_feed(self, bench) -> None:
        shop = bench()
        shop.kiln_print(plate(shop.tmp_path / "one.gcode.3mf", [WHITE]), "--no-ams")
        assert shop.sent == [[]] and shop.named() == []


def _change(shop: _Bench, how: str) -> None:
    now = {"color": BLACK, "shade": "F0F0F0", "plastic": "FEFEFE", "gone": None}[how]
    shop.load(WHITE, now, "PETG" if how == "plastic" else "PLA")


class TestTheSpoolChangedSinceTheYes:
    @pytest.mark.parametrize("how", ["color", "shade", "plastic", "gone"])
    @pytest.mark.parametrize("door", [*FILE_DOORS, *MODEL_DOORS])
    def test_nothing_is_sent_and_they_are_asked_again(self, bench, door, how) -> None:
        shop = bench()
        first = {"left": True}

        def _swap() -> None:
            if first.pop("left", False):
                _change(shop, how)

        shop.after_the_yes = _swap
        answer = _through(shop, door, WHITE)
        assert shop.sent == [], _message(answer)
        assert answer.get("success") is not True, answer
        said = _message(answer)
        if door not in MODEL_DOORS or how == "shade":
            assert "the yes was for white PLA from slot A2" in said, said
            assert "Nothing was sent to the printer." in said and "it names the spool loaded now, and asks" in said
            assert answer.get("approval") is None, answer

    @pytest.mark.parametrize("door", ["start_print", "start_monitored_print"])
    def test_the_next_start_asks_about_the_spool_loaded_now(self, bench, door) -> None:
        shop = bench()
        shop.after_the_yes = lambda: shop.load(WHITE, BLUE) if len(shop.questions) == 1 else None
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        getattr(shop, door)(path)
        assert shop.sent == [] and len(shop.questions) == 1
        getattr(shop, door)(path)
        assert len(shop.questions) == 2 and shop.sent == [[0]] and shop.named() == ["slot A1"]

    @pytest.mark.parametrize("door", ["start_print", "start_monitored_print"])
    def test_the_same_spool_in_another_slot_is_asked_about(self, bench, door) -> None:
        shop = bench()

        def _move() -> None:
            if len(shop.questions) == 1:
                shop.load(BLACK, "FEFEFE")
                shop.load(WHITE, BLACK)

        shop.after_the_yes = _move
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        getattr(shop, door)(path)
        assert shop.sent == [] and shop.named() == ["slot A2"]
        getattr(shop, door)(path)
        assert len(shop.questions) == 2 and shop.named() == ["slot A3"] and shop.sent == [[2]]

    def test_a_queued_job_ends_once(self, bench) -> None:
        """The yes was given hours before: the job ends with one sentence, tried once."""
        shop = bench()
        tried: list[str] = []
        real = shop.adapter.start_print
        shop.adapter.start_print = lambda f, **kw: (tried.append(f), real(f, **kw))[1]  # type: ignore[method-assign]
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        answer = shop.submit_job(path, meanwhile=lambda: shop.load(WHITE, BLACK))
        assert answer["status"] == "failed" and tried == ["one.gcode.3mf"] and shop.sent == []
        assert "that slot holds black PLA now" in _message(answer)

    def test_a_run_of_copies(self, bench) -> None:
        shop = bench()
        job = shop.queued_copies(WHITE)
        assert shop.sent == [[1]], job

    def test_a_run_of_copies_ends_once_naming_the_part(self, bench) -> None:
        shop = bench()
        # The slot holds the color still, in a spool the person was not told of.
        job = shop.queued_copies(WHITE, meanwhile=lambda: shop.load(WHITE, "F0F0F0"))
        assert job.status.value == "failed" and shop.sent == []
        from kiln.quoted_text import fence

        assert job.error.count(fence("part.stl")) == 2 and "no longer in its slot, or is not the plastic the plate is sliced for" in job.error

    def test_another_slot_changing_holds_nothing(self, bench) -> None:
        shop = bench()
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        shop.submit_job(path, meanwhile=lambda: shop.load(ORANGE, "F5F5F5"))
        assert shop.sent == [[1]], "the slot approved, never one picked again"

    def test_a_printer_that_says_nothing_of_its_spools_is_sent_the_slot_approved(self, bench) -> None:
        shop = bench()
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        shop.submit_job(path, meanwhile=lambda: shop.adapter._last_status.pop("ams"))
        assert shop.sent == [[1]]


class TestAYesThatNamesNoSpool:
    def test_one_stored_before_spools_were_kept_feeds_the_first_as_it_said(self, bench) -> None:
        shop = bench()
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        shop.submit_job(path, record=lambda r: {k: v for k, v in r.items() if k != "spool"})
        assert shop.sent == [[0]]

    @pytest.mark.parametrize("door", ["start_print", "start_monitored_print", "submit_job"])
    def test_a_standing_window_is_sent_the_spool_of_the_files_color(self, bench, door) -> None:
        shop = bench()
        _window(shop)
        answer = _through(shop, door, WHITE)
        assert shop.questions == [] and shop.sent == [[1]], _message(answer)

    @pytest.mark.parametrize("kind", ["approval", "machine_window"])
    def test_the_accounts_yes_is_sent_the_spool_of_the_files_color(self, bench, kind) -> None:
        """The account's card names a file and a printer, and no spool."""
        import time

        from kiln import bridge_client
        from kiln.resume_provenance import file_sha256

        shop = bench()
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        held = bridge_client.AccountAnswer(
            allowed=True, kind=kind, id="auth-1", grantor="account:someone", expires_at=time.time() + 3600,
            issued_at=time.time(),
        )
        shop.monkeypatch.setattr(server, "_read_the_account", lambda _f, _a: (file_sha256(path), held))
        shop.monkeypatch.setattr(bridge_client, "record_start", lambda **_kw: "event-1")
        answer = shop.start_monitored_print(path)
        assert shop.questions == [] and shop.sent == [[1]], _message(answer)
        assert answer["print_result"]["spool"] == "Printing from slot A2, white PLA."

    def test_the_folder_watcher(self, bench) -> None:
        shop = bench()
        (shop.tmp_path / "drop").mkdir()
        plate(shop.tmp_path / "drop" / "one.gcode.3mf", [WHITE])
        said = _watched(shop)
        assert shop.sent == [[1]], said
        assert "Printing from slot A2, white PLA." in said

    def test_the_folder_watchers_record_names_the_slot(self, bench) -> None:
        shop = bench()
        (shop.tmp_path / "drop").mkdir()
        plate(shop.tmp_path / "drop" / "one.gcode.3mf", [WHITE])
        said = _watched(shop, "--json", "--once", "--min-stable-seconds", "0")
        assert shop.sent == [[1]] and '"spool": "Printing from slot A2, white PLA."' in said, said

    def test_a_yes_given_at_another_printer_is_not_held_to_its_slot(self) -> None:
        reading = _quiet_adapter(PRINTERS["x1c"]["report"])._read_ams_status(PRINTERS["x1c"]["report"])
        elsewhere = {**spool_pick.picked(loaded_trays(reading)[2], "one"), "color": BLUE}
        out = spool_pick.for_the_start("a.gcode.3mf", {}, reading, approved=elsewhere, machine="two")
        assert out.refused is None and out.kwargs == {}


class TestTheCodeOnTheScreen:
    def test_the_typed_code_carries_the_spool(self, bench) -> None:
        shop = bench()
        shop.monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        shop.start_monitored_print(path)
        assert shop.sent == [] and "white PLA" in shop.shop.banners[-1]
        shop.shop.type_the_code()
        shop.start_monitored_print(path)
        assert shop.sent == [[1]]

    def test_a_spool_changed_while_the_coded_start_runs_sends_nothing(self, bench) -> None:
        shop = bench()
        shop.monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        shop.start_monitored_print(path)
        shop.shop.type_the_code()
        real = server._consent_from_code_answer

        def _then_swapped(*args: Any, **kw: Any) -> Any:
            taken = real(*args, **kw)
            shop.load(WHITE, BLACK)
            return taken

        shop.monkeypatch.setattr(server, "_consent_from_code_answer", _then_swapped)
        answer = shop.start_monitored_print(path)
        assert shop.sent == [] and "the yes was for white PLA from slot A2" in _message(answer), answer

    def test_a_spool_changed_after_the_code_was_typed_is_asked_about_again(self, bench) -> None:
        shop = bench()
        shop.monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)
        path = plate(shop.tmp_path / "one.gcode.3mf", [WHITE])
        shop.start_monitored_print(path)
        shop.shop.type_the_code()
        shop.load(WHITE, BLUE)
        shop.start_monitored_print(path)
        assert shop.sent == [] and len(shop.shop.banners) == 2 and "orange PLA" in shop.shop.banners[-1]


def test_the_record_a_job_carries_always_says_whether_a_spool_was_named() -> None:
    cleared = print_signoff.Clearance(tool="t", file_name="a", printer_name="p", source="user_elicited")
    record = print_signoff.record_for(cleared)
    assert record["spool"] is None
    again = print_signoff.grant_from_record(record, tool="t", file_name="a", printer_name="p")
    assert again.spool is None
    before = print_signoff.grant_from_record(
        {k: v for k, v in record.items() if k != "spool"}, tool="t", file_name="a", printer_name="p",
    )
    assert before.spool == spool_pick.GIVEN_BEFORE
    print_signoff._reset_for_tests()


def test_the_picker_and_its_words() -> None:
    reading = _quiet_adapter(PRINTERS["x1c"]["report"])._read_ams_status(PRINTERS["x1c"]["report"])
    trays = loaded_trays(reading)
    assert spool_pick.tray_for(Filament(WHITE, "PLA"), trays) == (trays[1], True)
    assert spool_pick.tray_for(Filament(None, "PLA"), trays) == (trays[0], False)
    assert spool_pick.tray_for(Filament(WHITE, "PLA"), []) == (None, False)
    nylon, unread, white = (Tray(i, m, WHITE) for i, m in enumerate(("PA-CF", "UNKNOWN", "PLA")))
    assert spool_pick.tray_for(Filament(BLUE, "PLA"), [nylon, unread, white]) == (white, False)
    assert spool_pick.tray_for(Filament(BLUE, "PLA"), [nylon, unread]) == (unread, False)
    assert spool_pick.tray_for(Filament(BLUE, "PLA"), [nylon]) == (None, False)
    odd = Tray(3, "PLA-S", BLUE)
    assert spool_pick.tray_for(Filament(BLUE, "PLA"), [odd, unread, white]) == (white, False)
    assert spool_pick.tray_for(Filament(BLUE, "PLA"), [odd, unread]) == (unread, False)
    assert spool_pick.tray_for(Filament(BLUE, "PLA"), [nylon, odd]) == (odd, True)
    assert spool_pick.tray_for(Filament(BLUE), [nylon, white]) == (nylon, False)
    assert spool_pick.color_note(Filament("FF7000", "PLA"), trays[0]) == (
        "The file says a different orange, and that spool is not that color."
    )
