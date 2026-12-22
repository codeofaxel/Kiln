"""What a report of a print says about its material, its cost and its time.

Two prints as their printer reported them, second by second: a sign in five
colors (:data:`FIVE_COLORS`) and a tag in one (:data:`ONE_COLOR`).  Each goes
through the real adapter, the real start and the registered tools; only the
wire to the printer is replaced.

Covered: the grams, the cost and the time in every report from the first
layer to after the end; a pause; a second Kiln process; a print that stopped;
a print whose parts were skipped; a print Kiln did not start, or of a file it
does not hold; a print not kept; what each kind of printer states its own
file takes; and every door that says these lines.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from kiln import monitor_twin, server
from kiln.mcp_compat import tool_result_blocks
from kiln.printers import progress_motion
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import PrinterError, PrintResult

#: ``(second since the start, state, percent, minutes left, layer)`` of 24
#: layers.  The door was opened at 727 s; the countdown goes up once, at 2921.
FIVE_COLORS = (
    (0, "PREPARE", 0, 0, 20), (3, "RUNNING", 0, 0, 0), (4, "RUNNING", 0, 63, 0), (727, "PAUSE", 0, 63, 0),
    (735, "RUNNING", 0, 63, 0), (1036, "RUNNING", 10, 56, 0), (1054, "RUNNING", 11, 56, 1),
    (1309, "RUNNING", 17, 40, 1), (1994, "RUNNING", 28, 36, 2), (2384, "RUNNING", 41, 28, 4),
    (2635, "RUNNING", 50, 24, 9), (2921, "RUNNING", 60, 25, 13), (3047, "RUNNING", 63, 17, 14),
    (3503, "RUNNING", 76, 11, 17), (3970, "RUNNING", 88, 4, 18), (4250, "RUNNING", 96, 0, 20),
    (4352, "RUNNING", 100, 0, 24), (4372, "FINISH", 100, 0, 24),
)
#: The same, of 20 layers.
ONE_COLOR = (
    (0, "RUNNING", 0, 0, 0), (2, "RUNNING", 0, 15, 0), (405, "RUNNING", 45, 8, 0), (499, "RUNNING", 55, 6, 2),
    (580, "RUNNING", 66, 4, 10), (720, "RUNNING", 86, 0, 17), (814, "RUNNING", 100, 0, 20), (834, "FINISH", 100, 0, 20),
)

SIGN_LINES = """\
; total estimated time: 1h 3m 12s
; total layer number: 24
; total filament length [mm] : 53.66,261.62,7861.95,50.31,73.79
; total filament weight [g] : 0.16,0.78,23.44,0.15,0.22
; filament_colour = #FFFFFF;#000000;#F99963;#FF0000;#808080
; filament_type = PLA;PLA;PLA;PLA;PLA
; kiln_filament_weight = general
"""
TAG_LINES = """\
; total estimated time: 15m 4s
; total layer number: 20
; total filament length [mm] : 1153.70
; total filament weight [g] : 3.44
; filament_type = PLA
; kiln_filament_weight = general
"""
#: Where this kind of printer says every print of a package is.
PLATE = "/data/Metadata/plate_1.gcode"
SIGN_GRAMS = "white 0.2 g, black 0.8 g, orange 23.4 g, red 0.2 g, gray 0.2 g"
WHOLE_SIGN = f"24.8 g for the whole print (PLA, estimated, purge included): {SIGN_GRAMS}"
NOT_HELD = "not known, because Kiln has no copy of this print's file and the printer does not say"


#: What a cost line with electricity says about it.
ELECTRICITY = " (electricity estimated for a 120 W printer at $0.12 per kWh)"


class _Clock:
    """The time every reader of a clock gets.  No two readings of the
    monotonic clock are the same, as on a real one."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.began = self.now = 1_800_000_000.0
        ticks = itertools.count()
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(time, "monotonic", lambda: self.now - self.began + 50_000.0 + next(ticks) * 1e-6)
        monkeypatch.setattr(
            monitor_twin, "_now_iso", lambda: time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(self.now)),
        )

    def at(self, second: float) -> None:
        self.now = self.began + second


class _Printer(BambuAdapter):
    """The real adapter with no wire: a start is taken, and answered as the
    printer answers it."""

    def __init__(self) -> None:
        super().__init__(
            host="192.0.2.7", access_code="12345678", serial="33100A000000001", printer_model="bambu_p3c",
        )
        self._mqtt_client = mock.MagicMock()
        self._mqtt_connected.set()
        self._connected = True
        self._fw_modules_requested = True

    def _ensure_connected(self, *_a: Any, **_kw: Any) -> None:
        return None

    def _ftp_connect(self) -> Any:
        raise PrinterError("no file server here")

    def _requires_tool_slot_approval(self, file_name: str, plate: int, kwargs: dict[str, Any]) -> bool:
        """A start here is not held for its tool slots: test_tool_slot_start_safety.py covers that."""
        return False

    def _start_print_impl(self, file_name: str, **_kw: Any) -> PrintResult:
        return PrintResult(success=True, message="Started.")

    def says(self, state: str, percent: int, left: int, layer: int, *, layers: int = 24, name: str = "sign.gcode", **more: Any) -> None:
        report = {
            "command": "push_status", "gcode_state": state, "mc_percent": percent, "mc_remaining_time": left,
            "layer_num": layer, "total_layer_num": layers, "gcode_file": PLATE, "subtask_name": name, **more,
        }
        self._on_message(None, None, SimpleNamespace(payload=json.dumps({"print": report}).encode()))


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Clock:
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    progress_motion.reset_progress_observations()
    with mock.patch.object(server, "_check_rate_limit", return_value=None):
        yield _Clock(monkeypatch)
    progress_motion.reset_progress_observations()


@pytest.fixture
def printer(clock: _Clock) -> _Printer:
    adapter = _Printer()
    adapter._pending_outcomes_reconciled = True  # nothing was left open before this test
    server._get_registry().register("shelf", adapter)
    adapter.says("IDLE", 0, 0, 0, layers=0, name="")
    return adapter


def _sliced(folder: Path, name: str, lines: str) -> Path:
    """The file Kiln sliced and wrapped as ``<name>.gcode.3mf``."""
    gcode, package = folder / f"{name}.gcode", folder / f"{name}.gcode.3mf"
    gcode.write_text(f"; HEADER_BLOCK_START\n{lines}; HEADER_BLOCK_END\nG28\nG1 X10 Y10 E1\n", encoding="utf-8")
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", gcode.read_text(encoding="utf-8"))
    began = time.time() - 600
    for path in (gcode, package):
        os.utime(path, (began, began))
    monitor_twin.note_sliced(str(folder / f"{name}.stl"), str(gcode))
    monitor_twin.note_wrapped(str(gcode), str(package))
    return package


def _tool(name: str, **arguments: Any) -> Any:
    """The registered tool's answer, as an agent gets it."""
    out = asyncio.run(server.mcp.call_tool(name, arguments))
    text = next(block.text for block in tool_result_blocks(out) if hasattr(block, "text"))
    try:
        return json.loads(text)
    except ValueError:
        return text


def _lines(report: str) -> dict[str, str]:
    """The three lines of a text report, by what each starts with."""
    wanted = ("Time elapsed", "Material used", "Material", "Cost")
    found: dict[str, str] = {}
    for line in report.splitlines():
        head, _, said = line.removeprefix("- ").partition(": ")
        if head in wanted:
            found[head] = said
    return found


def _report() -> dict[str, str]:
    return _lines(_tool("monitor_print", printer_name="shelf", include_snapshot=False))


def _started(printer: _Printer, folder: Path, name: str = "sign", lines: str = SIGN_LINES, **kwargs: Any) -> None:
    package = _sliced(folder, name, lines)
    started = printer.start_print(package.name, local_file_path=str(package), **kwargs)
    assert started.success, started.message


def _sliced_again(clock: _Clock, folder: Path) -> None:
    """Another part, sliced ten minutes into the print under the same name."""
    clock.at(600)
    package = _sliced(folder, "sign", TAG_LINES)
    for path in (package, folder / "sign.gcode"):
        os.utime(path, (clock.now, clock.now))


def _run(printer: _Printer, clock: _Clock, readings: tuple, *, layers: int = 24, name: str = "sign.gcode") -> list[dict[str, str]]:
    """A report after each of *readings*."""
    reports = []
    for second, state, percent, left, layer in readings:
        clock.at(second)
        printer.says(state, percent, left, layer, layers=layers, name=name)
        reports.append(_report())
    return reports


class TestAPrintFromItsFirstLayerToAfterItsEnd:
    def test_five_colors_take_the_same_grams_in_every_report(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        *running, ended = _run(printer, clock, FIVE_COLORS)
        assert [r.get("Material") for r in running] == [WHOLE_SIGN] * len(running)
        assert ended["Material used"] == f"24.8 g (PLA, estimated, purge included): {SIGN_GRAMS}"
        assert "Material" not in ended

    def test_five_colors_cost_the_same_in_every_report(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        *running, ended = _run(printer, clock, FIVE_COLORS)
        whole = "~$0.62 material + ~$0.02 electricity = ~$0.64 for the whole print" + ELECTRICITY
        assert [r.get("Cost") for r in running] == [whole] * len(running)
        assert ended["Cost"] == "~$0.62 material + ~$0.02 electricity = ~$0.64 total" + ELECTRICITY

    def test_the_time_goes_on_through_a_pause_and_the_end_says_how_long_it_took(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        said = [r["Time elapsed"] for r in _run(printer, clock, FIVE_COLORS)]
        assert said[0] == "~0s | Remaining: not known"
        assert said[2:5] == ["~4s | Remaining: ~1h 3min", "~12 min | Remaining: ~1h 3min", "~12 min | Remaining: ~1h 3min"]
        assert said[10] == "~43 min | Remaining: ~24 min"
        assert said[-2:] == ["~1h 12min | Remaining: under a minute", "it took ~1h 12min | Remaining: none"]

    def test_the_process_that_started_it_times_it_and_keeps_how_long_it_took(self, printer, clock, tmp_path) -> None:
        from kiln.persistence import get_db

        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS[:10])
        assert printer.get_job().print_time_seconds == 2384
        _run(printer, clock, FIVE_COLORS[10:])
        assert get_db().newest_print(["shelf"])["print_seconds"] == 4372

    def test_a_print_in_one_color(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path, "tag", TAG_LINES)
        *running, ended = _run(printer, clock, ONE_COLOR, layers=20, name="tag.gcode")
        assert {r.get("Material") for r in running} == {"3.4 g for the whole print (PLA, estimated)"}
        assert {r.get("Cost") for r in running} == {
            "~$0.09 material + under $0.01 electricity = ~$0.09 for the whole print" + ELECTRICITY,
        }
        assert ended == {
            "Material used": "3.4 g (PLA, estimated)",
            "Cost": "~$0.09 material + under $0.01 electricity = ~$0.09 total" + ELECTRICITY,
            "Time elapsed": "it took ~13 min | Remaining: none",
        }

    def test_the_next_print_has_figures_of_its_own(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS)
        clock.at(9000)
        _started(printer, tmp_path, "tag", TAG_LINES)
        clock.at(9405)
        printer.says("RUNNING", 45, 8, 0, layers=20, name="tag.gcode")
        progress_motion._job_starts.clear()
        assert _report() == {
            "Time elapsed": "~6 min | Remaining: ~8 min",
            "Material": "3.4 g for the whole print (PLA, estimated)",
            "Cost": "~$0.09 material + under $0.01 electricity = ~$0.09 for the whole print" + ELECTRICITY,
        }

    def test_another_printers_print_is_not_this_ones(self, printer, clock, tmp_path) -> None:
        """Two printers that were both called by one name, one after the other."""
        from kiln.persistence import get_db

        get_db().open_pending_outcome(
            "start:shelf:1", "shelf", "sign.gcode.3mf", identity={"machine_fingerprint": "bambu:serial:another"},
        )
        clock.at(2384)
        printer.says("RUNNING", 41, 28, 4)
        assert _report()["Time elapsed"] == "not known | Remaining: ~28 min"

    def test_the_report_reads_the_same_days_later(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS)
        clock.at(3 * 86_400)
        printer.says("FINISH", 100, 0, 24)
        assert _report() == {
            "Time elapsed": "it took ~1h 12min | Remaining: none",
            "Material used": f"24.8 g (PLA, estimated, purge included): {SIGN_GRAMS}",
            "Cost": "~$0.62 material + ~$0.02 electricity = ~$0.64 total" + ELECTRICITY,
        }

    def test_another_kiln_process_says_the_same(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        printer.says("PREPARE", 0, 0, 0)
        progress_motion.reset_progress_observations()
        progress_motion._job_starts.clear()
        other = _Printer()
        server._get_registry().register("shelf", other)
        clock.at(2384)
        other.says("RUNNING", 41, 28, 4)
        report = _report()
        assert report["Time elapsed"] == "~39 min | Remaining: ~28 min"
        assert report["Material"] == WHOLE_SIGN

    def test_slicing_the_same_name_again_changes_nothing(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _sliced_again(clock, tmp_path)
        clock.at(2384)
        printer.says("RUNNING", 41, 28, 4)
        assert _report()["Material"] == WHOLE_SIGN

    def test_a_later_slice_is_not_taken_for_the_file_that_prints(self, printer, clock, tmp_path) -> None:
        """A print with no record, whose own copy is gone."""
        _started(printer, tmp_path, keep_record=False)
        Path(monitor_twin.active_twin("shelf")["gcode"]).unlink()
        _sliced_again(clock, tmp_path)
        clock.at(2384)
        printer.says("RUNNING", 41, 28, 4)
        report = _report()
        assert report["Material"] == NOT_HELD
        assert report["Time elapsed"] == "~39 min | Remaining: ~28 min"

    def test_a_filament_no_color_tells_apart_is_named_by_its_number(self, printer, clock, tmp_path) -> None:
        lines = SIGN_LINES.replace("#FF0000", "#FFFFFF")
        _started(printer, tmp_path, "sign", lines)
        clock.at(4)
        printer.says("RUNNING", 0, 63, 0)
        assert _report()["Material"].endswith(
            ": white (filament 1) 0.2 g, black 0.8 g, orange 23.4 g, white (filament 4) 0.2 g, gray 0.2 g",
        )

    def test_filaments_of_two_materials_are_named_and_priced_as_theirs(self, printer, clock, tmp_path) -> None:
        lines = SIGN_LINES.replace("PLA;PLA;PLA;PLA;PLA", "PLA;PLA;PETG;PLA;PLA")
        _started(printer, tmp_path, "sign", lines)
        clock.at(4)
        printer.says("RUNNING", 0, 63, 0)
        report = _report()
        assert "white PLA 0.2 g, black PLA 0.8 g, orange PETG 23.4 g" in report["Material"]
        from kiln.cost_estimator import BUILTIN_MATERIALS

        dollars = 1.31 / 1000 * BUILTIN_MATERIALS["PLA"].cost_per_kg_usd + 23.44 / 1000 * BUILTIN_MATERIALS["PETG"].cost_per_kg_usd
        assert report["Cost"].startswith(f"~${dollars:.2f} material")


class TestAPrintThatDidNotUseItsFilesGrams:
    def test_a_stop_partway_is_an_estimate_from_the_layers(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS[1:11])
        clock.at(2700)
        printer.says("FAILED", 52, 23, 9)
        assert _report() == {
            "Material used": "about 8.8 g, an estimate: it stopped on layer 9 of 24 (the whole print takes 24.8 g)",
            "Cost": "~$0.22 material + ~$0.01 electricity = ~$0.23 for what it printed, an estimate" + ELECTRICITY,
            "Time elapsed": "it stopped after ~45 min | Remaining: none",
        }

    def test_a_stop_before_any_plastic_is_no_amount(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS[1:6])
        clock.at(1040)
        printer.says("FAILED", 10, 56, 0)
        report = _report()
        assert report["Material used"] == (
            "not known, because it stopped before its first layer (the whole print takes 24.8 g)"
        )
        assert report["Cost"] == "not known"

    def test_an_ending_the_printer_does_not_name_is_no_amount(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS[1:11])
        clock.at(2700)
        printer.says("IDLE", 52, 0, 9)
        report = _report()
        assert report["Material used"] == (
            "not known, because the printer did not say whether the print finished (the whole print takes 24.8 g)"
        )
        assert report["Cost"] == "not known"
        assert report["Time elapsed"] == "it stopped after ~45 min | Remaining: none"

    def test_skipped_parts_are_no_full_figure(self, printer, clock, tmp_path) -> None:
        from kiln import ran_as_sliced

        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS[1:8])
        assert ran_as_sliced.note(printer, ran_as_sliced.OBJECTS_SKIPPED)
        assert _report()["Material"] == (
            f"24.8 g for the whole print as it was sliced (PLA, estimated, purge included): {SIGN_GRAMS}; "
            "parts were skipped, so it will not use exactly that"
        )
        ended = _run(printer, clock, FIVE_COLORS[8:])[-1]
        assert ended["Material used"] == "not known, because parts were skipped (it was sliced for 24.8 g)"
        assert ended["Cost"] == "not known"

    def test_a_file_that_carries_on_a_print_has_no_grams_of_its_own(self, printer, clock, tmp_path) -> None:
        from kiln import ran_as_sliced

        _started(printer, tmp_path)
        from kiln.persistence import get_db

        db = get_db()
        row = db.newest_print(["shelf"])
        ran_as_sliced.note_on_job(row["job_id"], ran_as_sliced.START_FILE_EDITED)
        db._conn.execute("UPDATE print_outcomes SET material_grams = NULL, material_basis = 'unknown'")
        clock.at(60)
        printer.says("RUNNING", 0, 63, 0)
        report = _report()
        assert report["Material"] == "not known, because this print carries on one that had stopped"
        assert report["Cost"] == "not known"


class TestWhatIsNotKnownIsSaid:
    def test_a_print_kiln_did_not_start(self, printer, clock) -> None:
        running, ended = _run(printer, clock, (FIVE_COLORS[10], FIVE_COLORS[-1]))
        assert running == {
            "Time elapsed": "not known | Remaining: ~24 min", "Material": NOT_HELD, "Cost": "not known",
        }
        assert ended == {
            "Time elapsed": "not known | Remaining: none", "Material used": NOT_HELD, "Cost": "not known",
        }

    def test_the_last_prints_figures_are_not_another_prints(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS)
        clock.at(9000)
        printer.says("RUNNING", 5, 200, 1, name="somebody_elses.gcode")
        assert _report() == {
            "Time elapsed": "not known | Remaining: ~3h 20min", "Material": NOT_HELD, "Cost": "not known",
        }

    def test_the_same_file_started_again_at_the_printer_has_no_start_kiln_saw(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS)
        clock.at(9000)
        printer.says("RUNNING", 5, 60, 1)
        report = _report()
        assert report["Time elapsed"] == "not known | Remaining: ~1h 0min"
        assert report["Material"] == WHOLE_SIGN

    @pytest.mark.parametrize("first, second", [
        (("FINISH", 100, 0, 24), ("FAILED", 99, 0, 24)),
        (("FAILED", 52, 23, 9), ("FAILED", 5, 60, 2)),
    ])
    def test_a_second_run_with_another_ending_is_not_given_the_first_ones_time(
        self, printer, clock, tmp_path, first, second,
    ) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS[:11])
        clock.at(4352)
        printer.says("RUNNING", *first[1:])
        clock.at(4372)
        printer.says(*first)
        assert "~1h 12min" in _report()["Time elapsed"]
        printer.says("RUNNING", 5, 60, 1)
        clock.at(9000)
        printer.says(*second)
        assert _report()["Time elapsed"] == "not known | Remaining: none"

    def test_a_stopwatch_left_running_past_the_end_is_not_how_long_it_took(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        _run(printer, clock, FIVE_COLORS)
        progress_motion.note_job_start(printer, "sign.gcode.3mf", at=time.monotonic() - 4372)
        clock.at(9000)
        printer.says("FINISH", 100, 0, 24)
        assert _report()["Time elapsed"] == "it took ~1h 12min | Remaining: none"

    def test_an_idle_printer_with_no_print(self, printer) -> None:
        assert _report() == {
            "Time elapsed": "none, nothing is printing | Remaining: none",
            "Material": "none, nothing is printing", "Cost": "none",
        }

    def test_a_printer_that_cannot_be_read(self) -> None:
        from kiln import print_figures

        report = print_figures.report_of(mock.MagicMock(), mock.MagicMock(), mock.MagicMock())
        assert report.lines == ["Time elapsed: not known | Remaining: not known", "Material: not known", "Cost: not known"]

    def test_on_a_shared_server_no_record_and_no_file_is_read(self, printer, clock, tmp_path, monkeypatch) -> None:
        from kiln import print_figures

        _started(printer, tmp_path)
        clock.at(2384)
        printer.says("RUNNING", 41, 28, 4)
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        progress_motion._job_starts.clear()
        report = print_figures.report_of(printer, printer.get_state(), printer.get_job())
        assert report.lines == [
            "Time elapsed: not known | Remaining: ~28 min", f"Material: {NOT_HELD}", "Cost: not known",
        ]


def test_a_print_not_kept_is_reported_while_it_runs_and_leaves_no_row(printer, clock, tmp_path) -> None:
    from kiln.persistence import get_db

    _started(printer, tmp_path, keep_record=False)
    progress_motion._job_starts.clear()
    clock.at(2384)
    printer.says("RUNNING", 41, 28, 4)
    report = _report()
    assert report["Material"] == WHOLE_SIGN
    assert report["Time elapsed"] == "~39 min | Remaining: ~28 min"
    assert get_db().newest_print(["shelf"]) is None


# ---------------------------------------------------------------------------
# Every door that says these lines
# ---------------------------------------------------------------------------

RUNNING_SIGN = [
    "Time elapsed: ~39 min | Remaining: ~28 min",
    f"Material: {WHOLE_SIGN}",
    "Cost: ~$0.62 material + ~$0.02 electricity = ~$0.64 for the whole print" + ELECTRICITY,
]
FINISHED_SIGN = [
    "Time elapsed: it took ~1h 12min | Remaining: none",
    f"Material used: 24.8 g (PLA, estimated, purge included): {SIGN_GRAMS}",
    "Cost: ~$0.62 material + ~$0.02 electricity = ~$0.64 total" + ELECTRICITY,
]


@pytest.fixture
def running(printer: _Printer, clock: _Clock, tmp_path: Path) -> _Printer:
    """The sign, 39 minutes in."""
    _started(printer, tmp_path)
    _run(printer, clock, FIVE_COLORS[:10])
    return printer


def _finish(printer: _Printer, clock: _Clock) -> None:
    for second, state, percent, left, layer in FIVE_COLORS[10:]:
        clock.at(second)
        printer.says(state, percent, left, layer)


def _command(printer: _Printer, *words: str) -> str:
    """What a terminal prints for ``kiln <words>``."""
    from click.testing import CliRunner

    from kiln.cli.main import cli

    with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer):
        return CliRunner().invoke(cli, list(words)).output


class TestEveryDoorSaysTheSame:
    def test_the_camera_report(self, running, clock) -> None:
        said = _tool("monitor_print_vision", printer_name="shelf", include_snapshot=False)
        figures = said["print_figures"]
        assert figures["say"] == RUNNING_SIGN
        assert (figures["whole_print_grams"], figures["grams_are_estimated"], figures["time_elapsed_seconds"]) == (24.75, True, 2384)
        assert figures["material_cost_usd"] + figures["electricity_cost_usd"] == pytest.approx(figures["total_cost_usd"])
        assert [f["color"] for f in figures["filaments"]] == ["white", "black", "orange", "red", "gray"]
        assert "used_grams" not in figures and "ended" not in figures

    def test_a_watch_says_them_while_it_runs_and_keeps_them_once_it_is_over(self, running, clock) -> None:
        from kiln.plugins.monitoring_tools import _PrintWatcher

        watcher = _PrintWatcher("w1", running, "shelf")
        server._watchers["w1"] = watcher
        assert _tool("watch_print_status", watch_id="w1")["print_figures"]["say"] == RUNNING_SIGN
        _finish(running, clock)
        watcher._finish({"success": True, "watch_id": "w1", "outcome": "completed", "elapsed_seconds": 30.0})
        clock.at(9000)
        running.says("RUNNING", 5, 200, 1, name="next.gcode")
        said = _tool("watch_print_status", watch_id="w1")
        assert said["print_figures"]["say"] == said["result"]["print_figures"]["say"] == FINISHED_SIGN

    def test_a_wait_says_how_long_the_print_took_beside_how_long_it_waited(self, running, clock) -> None:
        with (
            mock.patch.object(server, "_get_adapter", return_value=running),
            mock.patch("kiln.mcp_tasks.wait", side_effect=lambda _s: bool(_finish(running, clock))),
            # A wait that runs to the end of the print: the app runs it in the
            # background, and the person asked to hear at the end only.
            mock.patch("kiln.mcp_tasks.host_runs_tasks", return_value=True),
        ):
            said = _tool("await_print_completion", poll_interval=1, report_every_minutes=0)
        assert said["outcome"] == "completed"
        assert said["print_figures"]["say"] == FINISHED_SIGN
        assert said["print_figures"]["used_grams"] == 24.75
        assert said["print_figures"]["time_elapsed_seconds"] == 4372
        assert said["elapsed_seconds"] == pytest.approx(4372 - 2384, abs=5)

    def test_a_status_read_carries_the_time_since_the_start(self, running) -> None:
        progress_motion._job_starts.clear()  # a process that did not start it
        job = _tool("printer_status", printer_name="shelf")["job"]
        assert (job["print_time_seconds"], job["print_time_from"]) == (2384, "kiln")
        running.says("RUNNING", 5, 200, 1, name="somebody_elses.gcode")
        job = _tool("printer_status", printer_name="shelf")["job"]
        assert job["print_time_seconds"] is None and "print_time_from" not in job

    def test_the_progress_estimate_has_the_time_since_the_start(self, running) -> None:
        progress_motion._job_starts.clear()
        said = _tool("estimate_print_progress", printer_name="shelf")
        assert said["success"], said

    def test_the_terminals_report(self, running, clock) -> None:
        said = _command(running, "report", "--no-snapshot")
        for line in RUNNING_SIGN:
            assert f"- {line}" in said
        told = json.loads(_command(running, "report", "--no-snapshot", "--json"))
        assert told["data"]["elapsed_seconds"] == 2384
        assert told["data"]["print_figures"]["say"] == RUNNING_SIGN

    def test_the_terminals_status_always_says_the_time(self, running) -> None:
        progress_motion._job_starts.clear()
        assert "39m" in _command(running, "status")
        running.says("RUNNING", 5, 200, 1, name="somebody_elses.gcode")
        said = _command(running, "status")
        assert "Elapsed" in said and "not known" in said

    def test_the_terminals_wait_ends_on_them(self, running, clock) -> None:
        with mock.patch.object(time, "sleep", lambda _s: _finish(running, clock)):
            said = _command(running, "wait")
        for line in FINISHED_SIGN:
            assert line in said.splitlines()
        assert "waited: ~33 min" in said and "elapsed_seconds" not in said

    def test_a_check_before_printing_prices_nothing_from_a_time(self, printer, tmp_path) -> None:
        path = tmp_path / "timed_only.gcode"
        path.write_text("; estimated printing time (normal mode) = 1h 3m 12s\nG28\n", encoding="utf-8")
        with mock.patch.object(server, "_get_adapter", return_value=printer):
            said = _tool("preflight_check", file_path=str(path), expected_material="PLA")
        assert "ready" in said, said
        assert "estimated_cost" not in said


# ---------------------------------------------------------------------------
# What a printer states its own file takes
# ---------------------------------------------------------------------------


def _answers(body: Any, status: int = 200) -> mock.MagicMock:
    reply = mock.MagicMock(status_code=status, ok=status < 400, text=json.dumps(body), headers={})
    reply.json.return_value = body
    return reply


class TestAPrinterThatStatesWhatItsFileTakes:
    def test_moonraker_lists_each_tools_grams(self) -> None:
        from kiln.printers.moonraker import MoonrakerAdapter

        adapter = MoonrakerAdapter(host="http://192.0.2.8", retries=1)
        body = {"result": {
            "filename": "sign.gcode", "filament_total": 4200.0, "filament_weight_total": 12.5,
            "filament_weights": [10.0, 2.5], "filament_type": "PLA;PETG",
        }}
        with mock.patch.object(adapter._session, "request", return_value=_answers(body)) as asked:
            stated = adapter.stated_filament("sign.gcode")
        assert (stated.grams, stated.materials) == ((10.0, 2.5), ("PLA", "PETG"))
        assert asked.call_args.kwargs["params"] == {"filename": "sign.gcode"}

    def test_moonraker_with_only_a_total(self) -> None:
        from kiln.printers.moonraker import MoonrakerAdapter

        adapter = MoonrakerAdapter(host="http://192.0.2.8", retries=1)
        with mock.patch.object(adapter._session, "request", return_value=_answers({"result": {"filament_weight_total": 12.5}})):
            assert adapter.stated_filament("sign.gcode").grams == (12.5,)

    def test_octoprint_gives_each_tools_length_for_the_file_it_has_selected(self) -> None:
        from kiln.printers.octoprint import OctoPrintAdapter

        adapter = OctoPrintAdapter(host="http://192.0.2.9", api_key="k", retries=1)
        body = {"job": {"file": {"name": "sign.gcode"}, "filament": {
            "tool0": {"length": 1000.0, "volume": 2.4}, "tool1": {"length": 500.0, "volume": 1.2},
        }}}
        with mock.patch.object(adapter._session, "request", return_value=_answers(body)):
            assert adapter.stated_filament("sign.gcode").mm == (1000.0, 500.0)
            assert adapter.stated_filament("another.gcode") is None

    def test_prusa_link_lists_its_current_jobs_file(self) -> None:
        from kiln.printers.prusalink import PrusaLinkAdapter

        adapter = PrusaLinkAdapter(host="http://192.0.2.10", api_key="k", retries=1)
        body = {"id": 3, "file": {"name": "SIGN~1.BGC", "meta": {
            "filament used [g]": 12.5, "filament used [mm]": 4200.0, "filament_type": "PETG",
        }}}
        with mock.patch.object(adapter._session, "request", return_value=_answers(body)):
            stated = adapter.stated_filament(None)
        assert (stated.grams, stated.mm, stated.materials) == ((12.5,), (4200.0,), ("PETG",))

    @pytest.mark.parametrize("generation", [2, 3])
    def test_duet_gives_the_length_per_extruder(self, generation) -> None:
        from kiln.printers.duet import DuetAdapter

        adapter = DuetAdapter(host="http://192.0.2.11")
        with (
            mock.patch.object(adapter, "_generation", return_value=generation),
            mock.patch.object(adapter, "_model", return_value={"file": {"filament": [1000.0, 500.0]}}),
            mock.patch.object(adapter, "_get_json", return_value={"err": 0, "filament": [1000.0, 500.0]}),
        ):
            assert adapter.stated_filament("sign.gcode").mm == (1000.0, 500.0)

    def test_creality_asks_its_moonraker(self) -> None:
        from kiln.printers.base import StatedFilament
        from kiln.printers.creality import CrealityAdapter

        with mock.patch.object(CrealityAdapter, "_resolve_moonraker_url", return_value="http://192.0.2.12:7125"):
            adapter = CrealityAdapter(host="http://192.0.2.12")
        with mock.patch.object(adapter._backend, "stated_filament", return_value=StatedFilament(grams=(3.0,))) as asked:
            assert adapter.stated_filament("sign.gcode").grams == (3.0,)
        asked.assert_called_once_with("sign.gcode")

    @pytest.mark.parametrize("nonsense", [None, 0, -4.0, float("nan"), "12", [], [3.0, -1.0], [3.0, None], True])
    def test_a_figure_that_is_no_amount_is_not_one(self, nonsense) -> None:
        from kiln.printers.base import StatedFilament

        assert StatedFilament.of(grams=nonsense, mm=nonsense) is None

    @staticmethod
    def _said_by(adapter: mock.MagicMock, *, name: str | None = "sign.gcode", state: str = "printing", **job: Any) -> list[str]:
        from kiln import print_figures
        from kiln.printers.base import JobProgress, JobResult, PrinterState, PrinterStatus

        read = PrinterState(
            connected=True, state=PrinterStatus(state), last_job_result=JobResult.COMPLETED if state == "idle" else None,
        )
        return print_figures.report_of(adapter, read, JobProgress(file_name=name, **job)).lines

    def test_the_printers_own_grams_and_time_are_said(self) -> None:
        from kiln.printers.base import StatedFilament

        adapter = mock.MagicMock(_DURATION_SEMANTICS="frozen")
        adapter.stated_filament.return_value = StatedFilament(grams=(12.5,), materials=("PETG",))
        running = self._said_by(adapter, completion=40.0, print_time_seconds=600, print_time_left_seconds=900)
        assert running[:2] == ["Time elapsed: ~10 min | Remaining: ~15 min", "Material: 12.5 g for the whole print (PETG)"]
        ended = self._said_by(adapter, state="idle", completion=100.0, print_time_seconds=1500)
        assert ended[:2] == ["Time elapsed: it took ~25 min | Remaining: none", "Material used: 12.5 g (PETG)"]

    def test_a_length_is_weighed_as_an_estimate(self) -> None:
        from kiln.cost_estimator import CostEstimator
        from kiln.printers.base import StatedFilament

        adapter = mock.MagicMock()
        adapter.stated_filament.return_value = StatedFilament(mm=(4200.0,), materials=("PETG",))
        grams = CostEstimator().estimate_from_length(4200.0, "PETG").filament_weight_grams
        [_time, material, _cost] = self._said_by(adapter, completion=40.0)
        assert material == f"Material: {grams:.1f} g for the whole print (PETG, estimated)"

    @staticmethod
    def _open_print(clock: _Clock) -> mock.MagicMock:
        """A printer that names no file, and the print Kiln last started on it."""
        from kiln.persistence import get_db

        db = get_db()
        db.open_pending_outcome("start:shelf:1", "shelf", "sign.gcode.3mf")
        db.set_outcome_material("start:shelf:1", {
            "material_grams": 24.75, "material_basis": "slicer", "material_label": "PLA", "material_grams_by_extruder": None,
        })
        adapter = mock.MagicMock()
        adapter.name = "shelf"
        return adapter

    def test_a_printer_that_names_no_file_is_believed_before_any_record(self, clock) -> None:
        from kiln.printers.base import StatedFilament

        adapter = self._open_print(clock)
        adapter.stated_filament.return_value = StatedFilament(grams=(7.0,), materials=("PLA",))
        clock.at(600)
        said = self._said_by(adapter, name=None, completion=40.0, print_time_seconds=600, print_time_left_seconds=900)
        assert said[:2] == ["Time elapsed: ~10 min | Remaining: ~15 min", "Material: 7 g for the whole print (PLA)"]

    @pytest.mark.parametrize("second, material", [
        (600, "24.8 g for the whole print (PLA)"),
        (86_400, NOT_HELD),
    ])
    def test_its_record_is_of_the_print_that_began_when_it_did(self, clock, second, material) -> None:
        adapter = self._open_print(clock)
        adapter.stated_filament.return_value = None
        clock.at(second)
        said = self._said_by(adapter, name=None, completion=40.0, print_time_seconds=600, print_time_left_seconds=900)
        assert said[1] == f"Material: {material}"


class TestTheProgressLine:
    """The printer's own counter is said as complete only while it follows
    the layers; when it does not, the layer leads."""

    def test_a_counter_well_ahead_of_the_layers(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        clock.at(300)
        printer.says("RUNNING", 56, 7, 7, layers=45)
        text = str(_tool("monitor_print", printer_name="shelf", include_snapshot=False))
        assert text.splitlines()[0] == "Print Status — layer 7 of 45, and the printer's own counter reads 56%"
        assert "56% complete" not in text
        assert _command(printer, "report", "--no-snapshot").splitlines()[0].endswith(
            "layer 7 of 45, and the printer's own counter reads 56%"
        )

    def test_a_counter_that_follows_the_layers(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        clock.at(300)
        printer.says("RUNNING", 50, 7, 12, layers=24)
        text = str(_tool("monitor_print", printer_name="shelf", include_snapshot=False))
        assert text.splitlines()[0] == "Print Status — 50% complete"

    def test_the_electricity_is_said_to_be_an_estimate(self, printer, clock, tmp_path) -> None:
        _started(printer, tmp_path)
        clock.at(300)
        printer.says("RUNNING", 50, 30, 12, layers=24)
        assert _report()["Cost"].endswith(ELECTRICITY)
