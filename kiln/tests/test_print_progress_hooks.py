"""Each printer that reports where a print is gets its layers recorded, per
machine, and the record goes only when the print is really over.

The real adapters, with only the wire replaced: a USB printer printing from
its own card (the Marlin stand-in, answering ``M27`` with how far it has
read), OctoPrint and Klipper hosts answering their job readings with a
position in the file, and a Bambu printer reporting its layer.  Each reads
the file Kiln sliced and sent.  A record survives a printer that went dark
(a power cut), and says Kiln saw it stop only when Kiln was watching right
up to it; a finish the printer names, a cancel Kiln sends and the next print
Kiln starts there remove it.  Several printers printing at once keep a
record each.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from kiln import auto_record_hook, monitor_twin, print_progress
from kiln.print_progress import last
from kiln.printers.base import name_printer_for_outcomes
from kiln.registry import get_printer_registry
from kiln.runtime_env import hosted_multitenant

from ._marlin_stand_in import MarlinStandIn, port_factory


@pytest.fixture(autouse=True)
def _own_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln_home"))
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", tmp_path / "slices.json")
    print_progress._WRITTEN.clear()
    print_progress._LAST_SEEN.clear()
    print_progress._NAMES.clear()
    auto_record_hook._HOOK_STATE._prev_by_printer.clear()
    yield
    auto_record_hook._HOOK_STATE._prev_by_printer.clear()


def _layers_text(count: int, *, bambu: bool = False) -> str:
    lines = ["; sliced for a test", "M140 S60", "M104 S200", "G28 ; home", "G1 Z5 F3000"]
    for number in range(1, count + 1):
        z = round(0.2 * number, 2)
        if bambu:
            lines += [
                "; CHANGE_LAYER", f"; Z_HEIGHT: {z}", "; LAYER_HEIGHT: 0.2",
                f"; layer num/total_layer_count: {number}/{count}",
            ]
        else:
            lines += [";LAYER_CHANGE", f";Z:{z}", ";HEIGHT:0.2"]
        lines += [f"G1 Z{z} F720", f"G1 X{10 + number} Y10 E1.2 F1200 ; wall", f"G1 X{10 + number} Y20 E1.2"]
    lines += ["G1 Z20 F600", "M84"]
    return "\n".join(lines) + "\n"


def _sliced(tmp_path: Path, name: str, text: str) -> str:
    """A file Kiln sliced: on disk, in the slice ledger Kiln keeps."""
    model, gcode = tmp_path / f"{Path(name).stem}.stl", tmp_path / name
    model.write_text("solid t\nendsolid t\n")
    gcode.write_text(text)
    monitor_twin.note_sliced(str(model), str(gcode))
    return str(gcode)


def _in_a_fresh_process(*pieces: str) -> str:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    code = "\n".join(textwrap.dedent(piece) for piece in pieces)
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _where(printer: Any) -> tuple[int, float] | None:
    point = last(printer)
    return None if point is None else (point.layer, point.z_mm)


def _poll(adapter: Any) -> None:
    """One reading, as the watch Kiln keeps on a print takes it."""
    adapter.get_state()
    adapter.get_job()


# ---------------------------------------------------------------------------
# A USB printer printing from its own card
# ---------------------------------------------------------------------------


@dataclass
class _PrintingCard(MarlinStandIn):
    """The Marlin stand-in, printing a card file it has read ``read_to``
    bytes of (what ``M27`` reports)."""

    read_to: int = 0
    selected: str | None = None

    def _command(self, command: str) -> None:
        word, _, rest = command.partition(" ")
        word = word.upper()
        if self.saving is None and word == "M27":
            if self.printing in self.files:
                self._say(f"SD printing byte {self.read_to}/{len(self.files[self.printing])}", "ok")
            else:
                self._say("Not SD printing", "ok")
            return
        if self.saving is None and word == "M23":
            self.selected = rest.strip().upper()
        super()._command(command)
        if self.saving is None and word == "M24":
            self.printing = self.selected

    def lost_power(self) -> None:
        """Back on after a cut: printing nothing, naming no ending."""
        self.printing = None
        self.read_to = 0

    def into_layer(self, z: float) -> None:
        """Read past the first command of the layer laid at *z*."""
        card = self.files[self.printing]
        self.read_to = card.index(f"G1 Z{z} F720\r\n".encode()) + 1


def _usb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layers: int = 4) -> tuple[Any, _PrintingCard, str]:
    from kiln.printers.serial_adapter import SerialPrinterAdapter

    printer = _PrintingCard()
    port = types.ModuleType("serial")
    port.Serial = port_factory(printer)  # type: ignore[attr-defined]
    port.SerialException = type("SerialException", (OSError,), {})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", port)
    adapter = SerialPrinterAdapter("/dev/stand-in", timeout=0.3, printer_name="ender")
    name_printer_for_outcomes(adapter, "ender")
    gcode = _sliced(tmp_path, "cube.gcode", _layers_text(layers))
    upload = adapter.upload_file(gcode)
    assert upload.success, upload.message
    started = adapter.start_print(upload.file_name)
    assert started.success, started.message
    return adapter, printer, upload.file_name


class TestAUSBPrinterPrintingFromItsCard:
    def test_each_layer_is_recorded_and_a_fresh_process_reads_where_it_stopped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        adapter, printer, card_name = _usb(monkeypatch, tmp_path)

        seen = []
        for z in (0.2, 0.4, 0.6):
            printer.into_layer(z)
            _poll(adapter)
            seen.append(_where(adapter))

        assert seen == [(1, 0.2), (2, 0.4), (3, 0.6)]
        point = last(adapter)
        assert point.job == card_name and point.file == str(tmp_path / "cube.gcode") and point.printer == "ender"
        said = _in_a_fresh_process(
            """
            from kiln.print_progress import last

            class Machine:  # the same USB printer, on the same port
                name, host, serial = "ender", "/dev/stand-in", ""

            point = last(Machine())
            print(point.job, point.layer, point.z_mm)
            """
        )
        assert said == f"{card_name} 3 0.6"

    def test_a_printer_that_went_dark_while_watched_keeps_its_record_and_says_kiln_saw_it_stop(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        adapter, printer, _card = _usb(monkeypatch, tmp_path)
        printer.into_layer(0.4)
        _poll(adapter)
        written = last(adapter).recorded_at
        assert last(adapter).seen_stop_at is None  # running: no stop seen yet

        printer.lost_power()
        before = time.time()
        _poll(adapter)
        _poll(adapter)

        point = last(adapter)
        assert (point.layer, point.z_mm) == (2, 0.4)
        assert point.seen_stop_at is not None and before - 1 <= point.seen_stop_at <= time.time()
        assert point.recorded_at == written

    def test_a_finished_print_leaves_no_record(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        adapter, printer, card_name = _usb(monkeypatch, tmp_path)
        printer.into_layer(0.8)
        _poll(adapter)
        assert _where(adapter) == (4, 0.8)

        printer.read_to = len(printer.files[card_name])  # read to the end: the printer says done
        _poll(adapter)

        assert last(adapter) is None

    def test_a_cancel_kiln_sends_removes_the_record_unless_it_keeps_the_heat(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        adapter, printer, _card = _usb(monkeypatch, tmp_path)
        printer.into_layer(0.4)
        _poll(adapter)

        with print_progress.kept_through_cancel():
            assert adapter.cancel_print().success
        assert _where(adapter) == (2, 0.4)
        assert last(adapter).seen_stop_at is not None  # Kiln stopped it, right after reading it

        assert adapter.cancel_print().success
        assert last(adapter) is None

    def test_the_next_print_kiln_starts_removes_the_last_ones_record(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        adapter, printer, card_name = _usb(monkeypatch, tmp_path)
        printer.into_layer(0.6)
        _poll(adapter)
        assert last(adapter) is not None

        assert adapter.start_print(card_name).success

        assert last(adapter) is None

    def test_a_card_copy_of_another_size_records_nothing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        adapter, printer, card_name = _usb(monkeypatch, tmp_path)
        printer.into_layer(0.2)
        _poll(adapter)
        assert _where(adapter) == (1, 0.2)

        printer.files[card_name] += b"G1 X1\r\n"  # no longer the file Kiln sent
        printer.into_layer(0.6)
        _poll(adapter)

        assert _where(adapter) == (1, 0.2)


def test_kilns_cancel_engine_keeps_the_record_for_a_cancel_that_keeps_the_heat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import kiln.server as server

    adapter, printer, _card = _usb(monkeypatch, tmp_path)
    printer.into_layer(0.4)
    _poll(adapter)
    print_progress._LAST_SEEN.clear()  # the engine reads the print itself, just before it stops it

    server._cancel_print_on(adapter, "ender", preserve_temperatures=True)
    point = last(adapter)
    assert (point.layer, point.z_mm) == (2, 0.4) and point.seen_stop_at is not None

    server._cancel_print_on(adapter, "ender")
    assert last(adapter) is None


# ---------------------------------------------------------------------------
# Hosts that report a position in the file: OctoPrint and Klipper
# ---------------------------------------------------------------------------


class _Host:
    """Answers an adapter's ``_get_json`` the way the host's API does."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer

    def __call__(self, path: str, **kwargs: Any) -> dict[str, Any]:
        return self.answer(path, kwargs.get("params") or {})


def _octoprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, host: str = "http://octopi.stand-in", name: str = "octo",
) -> tuple[Any, dict[str, Any], bytes]:
    from kiln.printers.octoprint import OctoPrintAdapter

    raw = Path(_sliced(tmp_path, "cube.gcode", _layers_text(4))).read_bytes()
    state = {"flags": {"printing": True, "operational": True}, "pos": 0, "completion": 0.0}

    def answer(path: str, _params: dict[str, Any]) -> dict[str, Any]:
        if path == "/api/printer":
            return {"state": {"flags": state["flags"]}, "temperature": {"tool0": {"actual": 200, "target": 200}}}
        if path == "/api/job":
            return {
                "job": {"file": {"name": "cube.gcode", "size": len(raw)}},
                "progress": {"completion": state["completion"], "filepos": state["pos"], "printTime": 60},
            }
        return {}

    adapter = OctoPrintAdapter(host=host, api_key="k")
    monkeypatch.setattr(adapter, "_get_json", _Host(answer))
    name_printer_for_outcomes(adapter, name)
    return adapter, state, raw


def _into(raw: bytes, z: float) -> int:
    """A position just past the first command of the layer laid at *z*."""
    return raw.index(f"G1 Z{z} F720".encode()) + 3


class TestOctoPrint:
    def test_each_layer_it_has_sent_is_recorded(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter, host, raw = _octoprint(tmp_path, monkeypatch)

        seen = []
        for z in (0.2, 0.4, 0.6):
            host["pos"] = _into(raw, z)
            _poll(adapter)
            seen.append(_where(adapter))

        assert seen == [(1, 0.2), (2, 0.4), (3, 0.6)]

    def test_a_connection_lost_while_watched_keeps_the_record_and_says_kiln_saw_it_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        adapter, host, raw = _octoprint(tmp_path, monkeypatch)
        host["pos"] = _into(raw, 0.6)
        _poll(adapter)

        host["flags"] = {"error": True, "closedOrError": True}  # OctoPrint after the printer lost power
        _poll(adapter)

        assert _where(adapter) == (3, 0.6)
        assert last(adapter).seen_stop_at is not None

    def test_a_print_read_to_its_end_leaves_no_record(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter, host, raw = _octoprint(tmp_path, monkeypatch)
        host["pos"] = _into(raw, 0.8)
        _poll(adapter)
        assert _where(adapter) == (4, 0.8)

        host.update(flags={"operational": True, "ready": True}, pos=len(raw), completion=100.0)
        _poll(adapter)

        assert last(adapter) is None

    def test_a_job_reading_left_over_from_a_stopped_print_records_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        adapter, host, raw = _octoprint(tmp_path, monkeypatch)
        host["pos"] = _into(raw, 0.4)
        _poll(adapter)
        assert _where(adapter) == (2, 0.4)

        # Stopped, and the job reading still names the file further on.
        host.update(flags={"operational": True, "ready": True}, pos=_into(raw, 0.8), completion=70.0)
        _poll(adapter)

        assert _where(adapter) == (2, 0.4)

    def test_a_print_seen_running_again_takes_the_stop_off(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter, host, raw = _octoprint(tmp_path, monkeypatch)
        host["pos"] = _into(raw, 0.4)
        _poll(adapter)
        host["flags"] = {"error": True, "closedOrError": True}
        _poll(adapter)
        assert last(adapter).seen_stop_at is not None

        host.update(flags={"printing": True, "operational": True}, pos=_into(raw, 0.6))  # resumed
        _poll(adapter)

        assert _where(adapter) == (3, 0.6) and last(adapter).seen_stop_at is None


_KILLED_CHILD = """
    import os
    from pathlib import Path

    from kiln import monitor_twin
    from kiln.printers.base import name_printer_for_outcomes
    from kiln.printers.octoprint import OctoPrintAdapter

    monitor_twin._SLICES_FILE = Path(__SLICES__)
    raw = Path(__GCODE__).read_bytes()
    position = raw.index(b"G1 Z0.4 F720") + 3

    def answer(path, **_kwargs):
        if path == "/api/printer":
            return {"state": {"flags": {"printing": True, "operational": True}}, "temperature": {}}
        if path == "/api/job":
            return {"job": {"file": {"name": "cube.gcode", "size": len(raw)}},
                    "progress": {"completion": 30.0, "filepos": position, "printTime": 60}}
        return {}

    adapter = OctoPrintAdapter(host="http://octopi-killed.stand-in", api_key="k")
    adapter._get_json = answer
    name_printer_for_outcomes(adapter, "killed")
    for _ in range(3):
        adapter.get_state()
        adapter.get_job()
    os._exit(0)  # Kiln is killed while the printer goes on printing
"""

_READ_BOTH = """
    from kiln.print_progress import last

    class Machine:
        def __init__(self, host):
            self.name, self.host, self.serial = "octoprint", host, ""

    for name, host in (("watched", "http://octopi-watched.stand-in"), ("killed", "http://octopi-killed.stand-in")):
        point = last(Machine(host))
        print(name, point.layer, point.z_mm, "seen" if point.seen_stop_at else "not seen")
"""


def test_a_stop_is_vouched_for_only_when_kiln_was_watching_up_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One printer Kiln watches until it goes dark.
    watched, host, raw = _octoprint(tmp_path, monkeypatch, host="http://octopi-watched.stand-in", name="watched")
    host["pos"] = _into(raw, 0.6)
    _poll(watched)
    host["flags"] = {"error": True, "closedOrError": True}
    _poll(watched)
    assert last(watched).seen_stop_at is not None

    # Another printer: the Kiln process watching it is killed mid-print.
    child = _KILLED_CHILD.replace("__SLICES__", repr(str(tmp_path / "slices.json")))
    child = child.replace("__GCODE__", repr(str(tmp_path / "cube.gcode")))
    _in_a_fresh_process(child)
    killed, killed_host, _raw = _octoprint(tmp_path, monkeypatch, host="http://octopi-killed.stand-in", name="killed")
    assert _where(killed) == (2, 0.4)  # what the killed process wrote

    # Later the power goes; the Kiln that is running now never saw that print run.
    killed_host["flags"] = {"error": True, "closedOrError": True}
    _poll(killed)
    _poll(killed)

    assert last(killed).seen_stop_at is None
    assert _in_a_fresh_process(_READ_BOTH).splitlines() == ["watched 3 0.6 seen", "killed 2 0.4 not seen"]


def _klipper(tmp_path: Path) -> tuple[_Host, dict[str, Any], bytes]:
    """A Klipper host printing the file Kiln sliced, read to ``pos`` bytes."""
    raw = Path(_sliced(tmp_path, "cube.gcode", _layers_text(4))).read_bytes()
    host = {"state": "printing", "pos": _into(raw, 0.4)}

    def answer(path: str, _params: dict[str, Any]) -> dict[str, Any]:
        if path == "/printer/info":
            return {"result": {"state": "ready"}}
        if path == "/printer/objects/query":
            return {"result": {"status": {
                "print_stats": {"state": host["state"], "filename": "cube.gcode", "print_duration": 60.0},
                "virtual_sdcard": {"progress": host["pos"] / len(raw), "file_position": host["pos"],
                                   "file_size": len(raw), "is_active": host["state"] == "printing"},
                "extruder": {"temperature": 200.0, "target": 200.0},
            }}}
        return {}

    return _Host(answer), host, raw


def _moonraker(answers: _Host, monkeypatch: pytest.MonkeyPatch, *, host: str, name: str) -> Any:
    from kiln.printers.moonraker import MoonrakerAdapter

    adapter = MoonrakerAdapter(host=host)
    adapter._history_backfilled = True
    monkeypatch.setattr(adapter, "_get_json", answers)
    name_printer_for_outcomes(adapter, name)
    return adapter


def test_klipper_records_the_layer_it_has_read_to_and_clears_on_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers, host, _raw = _klipper(tmp_path)
    adapter = _moonraker(answers, monkeypatch, host="http://klipper.stand-in", name="voron")

    _poll(adapter)
    assert _where(adapter) == (2, 0.4)

    host["state"] = "complete"
    _poll(adapter)
    assert last(adapter) is None


def test_a_creality_printer_records_under_its_own_name_not_its_klipper_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kiln.printers.creality import CrealityAdapter

    answers, host, raw = _klipper(tmp_path)
    ready = mock.MagicMock(status_code=200)
    ready.json.return_value = {"result": {"klippy_state": "ready"}}
    with mock.patch("kiln.printers.creality.requests.get", return_value=ready):
        adapter = CrealityAdapter("k2.stand-in", timeout=5, retries=1)
    adapter._backend._history_backfilled = True
    monkeypatch.setattr(adapter._backend, "_get_json", answers)
    name_printer_for_outcomes(adapter, "k2")

    _poll(adapter)
    assert _where(adapter) == (2, 0.4)
    assert last(adapter).printer == "k2"
    assert last(adapter._backend) is None  # the Klipper backend it drives keeps nothing of its own

    host["pos"] = _into(raw, 0.6)
    _poll(adapter)
    assert _where(adapter) == (3, 0.6)


# ---------------------------------------------------------------------------
# Several printers at once
# ---------------------------------------------------------------------------


def test_three_printers_printing_at_once_each_keep_their_own_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kiln.printers import engagement

    # A plan that runs several printers at once: two of one model and a
    # third, all printing the same file name at the same time.
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
    left, left_host, raw = _octoprint(tmp_path, monkeypatch, host="http://ender-left.stand-in", name="ender-left")
    right, right_host, _ = _octoprint(tmp_path, monkeypatch, host="http://ender-right.stand-in", name="ender-right")
    for one in (left, right):
        one.declare_printer_model("ender3_v2")
    answers, klipper_host, _ = _klipper(tmp_path)
    voron = _moonraker(answers, monkeypatch, host="http://voron.stand-in", name="voron")
    registry = get_printer_registry()
    for name, adapter in (("ender-left", left), ("ender-right", right), ("voron", voron)):
        registry.register(name, adapter)
    registry.register("default", left)

    def run(host: dict[str, Any], key: str, heights: tuple[float, ...], adapter: Any) -> None:
        for z in heights:
            host[key] = _into(raw, z)
            for _ in range(3):
                _poll(adapter)

    threads = [
        threading.Thread(target=run, args=(left_host, "pos", (0.2, 0.4), left)),
        threading.Thread(target=run, args=(right_host, "pos", (0.2, 0.4, 0.6, 0.8), right)),
        threading.Thread(target=run, args=(klipper_host, "pos", (0.2, 0.4, 0.6), voron)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert [(last(name).printer, _where(name)) for name in ("ender-left", "ender-right", "voron")] == [
        ("ender-left", (2, 0.4)), ("ender-right", (4, 0.8)), ("voron", (3, 0.6)),
    ]
    assert last("default") == last("ender-left")
    assert len(list((tmp_path / "kiln_home" / "print_progress").glob("*.json"))) == 3


def test_on_a_one_printer_plan_only_the_printer_kiln_drives_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kiln.printers import engagement
    from kiln.printers.base import PrinterEngagementError

    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: False)
    driven, driven_host, raw = _octoprint(tmp_path, monkeypatch, host="http://ender-a.stand-in", name="ender-a")
    other, other_host, _ = _octoprint(tmp_path, monkeypatch, host="http://ender-b.stand-in", name="ender-b")
    registry = get_printer_registry()
    registry.register("ender-a", driven)
    registry.register("ender-b", other)
    engagement.engage(driven, None, reason="started")
    driven_host["pos"], other_host["pos"] = _into(raw, 0.4), _into(raw, 0.8)

    _poll(driven)
    with engagement.internal_read():
        other.get_state()  # Kiln's own look at the machine it does not drive
    with pytest.raises(PrinterEngagementError):
        other.get_job()  # the plan's one-printer rule: Kiln is not watching this one

    assert (last("ender-a").printer, _where("ender-a")) == ("ender-a", (2, 0.4))
    assert last("ender-b") is None  # nothing recorded for a print Kiln is not watching


# ---------------------------------------------------------------------------
# A printer that reports its layer: Bambu
# ---------------------------------------------------------------------------


def _bambu(monkeypatch: pytest.MonkeyPatch) -> Any:
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", "/nonexistent/pins.json")
    adapter = BambuAdapter(host="192.168.1.100", access_code="12345678", serial="01P00A000000001", timeout=2)
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    adapter._last_state_time = float("inf")
    name_printer_for_outcomes(adapter, "p1s")
    return adapter


def test_a_printer_reporting_its_layer_records_that_layers_height(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sliced(tmp_path, "cube.gcode", _layers_text(5, bambu=True))
    adapter = _bambu(monkeypatch)
    status = {"gcode_state": "RUNNING", "gcode_file": "cube.gcode", "layer_num": 3, "total_layer_num": 5, "mc_percent": 50}
    adapter._last_status = status

    _poll(adapter)
    assert _where(adapter) == (3, 0.6)

    adapter._last_status = {**status, "total_layer_num": 9, "layer_num": 4}  # its count is not this file's
    _poll(adapter)
    assert _where(adapter) == (3, 0.6)

    adapter._last_status = {**status, "gcode_state": "FINISH", "layer_num": 5, "mc_percent": 100}
    _poll(adapter)
    assert last(adapter) is None


def test_kilns_shared_servers_record_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, host, raw = _octoprint(tmp_path, monkeypatch)
    host["pos"] = _into(raw, 0.4)

    with hosted_multitenant():
        _poll(adapter)
        assert last(adapter) is None
    assert last(adapter) is None

    _poll(adapter)  # the same reading on a person's own computer
    assert _where(adapter) == (2, 0.4)
