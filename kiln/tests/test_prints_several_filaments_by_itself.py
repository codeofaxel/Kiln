"""A printer that prints several filaments by itself starts files that need
no more than that, and is held for files that need more.

The start check compares what a file lays plastic with against how many
filaments the printer prints in one job without anyone swapping a spool
(:func:`kiln.printer_feeds.printer_feeds`).  A filament changer the printer
reports is read apart and lets the file through, as before.

Each printer here is checked with its record in hand and without it (an
install that never got the record: offline, signed out), because the
number then comes from the bundled roster row.  The owner's own number is
read through the nozzle record door and kept on this computer, so it holds
while Kiln's servers cannot be asked.
"""

from __future__ import annotations

import contextvars
import json
from pathlib import Path
from typing import Any

import pytest

from kiln import _pro_nozzle_bridge, slicer_profiles
from kiln.multi_material import KIND_AMS, MultiMaterialStatus, none_status
from kiln.printers import print_gate
from tests._binary_gcode import write_binary_gcode


def _gcode(tools: list[int]) -> str:
    """A file that lays a line of plastic with each tool in *tools*."""
    lines = ["G90", "M83", "G1 Z0.2 F600"]
    for at, tool in enumerate(tools):
        lines += [f"T{tool}", f"G1 X{10 + at} Y10 F3000", f"G1 X{10 + at} Y20 E0.5"]
    return "\n".join(lines) + "\n"


class _Printer:
    """A printer of *model* with no filament changer, set up as *name*."""

    def __init__(self, model: str, name: str | None = None, status: MultiMaterialStatus | None = None) -> None:
        self.model = model
        self.name = "test printer"
        if name:
            self._kiln_registered_name = name
        self._status = status or none_status("test printer:reported")

    def get_multi_material_status(self) -> MultiMaterialStatus:
        return self._status


@pytest.fixture
def records(monkeypatch):
    """Kiln's record of each model, as this computer holds it: none at all
    (the default, an install that never got one), or the slicer blocks a
    test gives."""
    held: dict[str, dict[str, Any]] = {}

    def catalog_block(printer_id: str, block: str, *, exact: bool = False):
        key = printer_id.lower().replace("-", "_").strip()
        if block != "slicer" or key not in held:
            return None
        return key, held[key]

    import kiln.printer_intelligence as printer_intelligence

    monkeypatch.setattr(printer_intelligence, "catalog_block", catalog_block)
    monkeypatch.setattr(slicer_profiles, "_catalog_here", lambda: False)
    slicer_profiles._reset()
    yield held
    slicer_profiles._reset()


@pytest.fixture
def owner_says(monkeypatch):
    """The owner's number for each printer they named, as the nozzle record
    door answers it."""
    said: dict[str, int] = {}

    def consult(printer_id: str) -> dict[str, Any]:
        return {"diameter_mm": None, "material": None, "answered": True, "positions": None,
                "feeds": said.get(printer_id)}

    monkeypatch.setattr(_pro_nozzle_bridge, "consult_recorded_nozzle", consult)
    return said


def _block(feeds: int | None = None, most: int | None = None) -> dict[str, Any]:
    """A served slicer block stating *feeds* (and *most*), else none."""
    block: dict[str, Any] = {"display_name": "Test", "settings": {"layer_height": "0.2"}}
    if feeds is not None:
        block["feeds"] = feeds
    if most is not None:
        block["feeds_max"] = most
    return block


def _start(tmp_path: Path, printer: _Printer, tools: list[int]) -> dict | None:
    path = tmp_path / "part.gcode"
    path.write_text(_gcode(tools), encoding="utf-8")
    return contextvars.copy_context().run(print_gate._no_changer_verdict, printer, str(path), path.name)


# ---------------------------------------------------------------------------
# Printers that print several filaments as they ship
# ---------------------------------------------------------------------------

#: Each such model, and how many filaments it prints in one job by itself.
SEVERAL = {
    "snapmaker_u1": 4,
    "bambu_h2c": 2,
    "bambu_h2d": 2,
    "bambu_h2d_pro": 2,
    "bambu_x2d": 2,
    "visionminer_22idex_v4": 2,
    "aon_hylo": 2,
    "aon_m2_plus": 2,
    "intamsys_610ht": 2,
}


@pytest.mark.parametrize("model, feeds", sorted(SEVERAL.items()))
def test_with_no_record_in_hand_a_file_it_can_print_starts(tmp_path, records, model, feeds) -> None:
    assert _start(tmp_path, _Printer(model), list(range(feeds))) is None


@pytest.mark.parametrize("model, feeds", sorted(SEVERAL.items()))
def test_with_its_record_in_hand_a_file_it_can_print_starts(tmp_path, records, model, feeds) -> None:
    records[model] = _block(feeds)
    assert _start(tmp_path, _Printer(model), list(range(feeds))) is None


@pytest.mark.parametrize("model, feeds", sorted(SEVERAL.items()))
def test_a_file_that_needs_more_than_it_prints_is_held_and_says_so(tmp_path, records, model, feeds) -> None:
    held = _start(tmp_path, _Printer(model), list(range(feeds + 1)))
    assert held is not None and held["code"] == print_gate.FILAMENT_CHANGER_CODE
    assert held["filaments"] == feeds + 1
    assert f"this printer prints up to {feeds} filaments in one job by itself" in held["reason"]
    assert f"Slice it again with no more than {feeds} filaments." in held["suggestions"]


def test_a_record_kept_from_before_it_stated_the_number_falls_back_to_the_bundled_one(tmp_path, records) -> None:
    records["snapmaker_u1"] = _block()
    assert _start(tmp_path, _Printer("snapmaker_u1"), [0, 1, 2, 3]) is None


# ---------------------------------------------------------------------------
# One filament, and a model whose owners fit different numbers of heads
# ---------------------------------------------------------------------------


def test_a_one_filament_printer_with_its_record_is_said_to_print_one(tmp_path, records) -> None:
    records["bambu_p1s"] = _block(1)
    held = _start(tmp_path, _Printer("bambu_p1s"), [0, 1])
    assert held is not None
    assert "this printer prints one filament in one job by itself" in held["reason"]
    assert "Slice it again for this printer, and Kiln slices it in one color." in held["suggestions"]


def test_with_nothing_held_about_the_printer_kiln_says_it_cannot_tell(tmp_path, records) -> None:
    held = _start(tmp_path, _Printer("bambu_p1s"), [0, 1])
    assert held is not None
    assert "Kiln cannot tell how many filaments this printer prints in one job by itself" in held["reason"]


def test_a_model_sold_with_more_heads_says_what_it_can_be_fitted_with(tmp_path, records) -> None:
    records["prusa_xl"] = _block(1, most=5)
    held = _start(tmp_path, _Printer("prusa_xl"), [0, 1])
    assert held is not None
    assert "prints one filament in one job by itself as it ships, and it can be fitted with up to 5 heads" in (
        held["reason"]
    )


# ---------------------------------------------------------------------------
# The owner's word
# ---------------------------------------------------------------------------


def test_the_owners_number_lets_through_what_it_covers(tmp_path, records, owner_says) -> None:
    records["prusa_xl"] = _block(1, most=5)
    owner_says["workshop-xl"] = 2
    printer = _Printer("prusa_xl", name="workshop-xl")
    assert _start(tmp_path, printer, [0, 1]) is None
    held = _start(tmp_path, printer, [0, 1, 2])
    assert held is not None
    assert "you told Kiln this printer prints up to 2 filaments in one job" in held["reason"]


def test_the_owners_number_outranks_the_record(tmp_path, records, owner_says) -> None:
    records["bambu_h2d"] = _block(2)
    owner_says["left-nozzle-out"] = 1
    held = _start(tmp_path, _Printer("bambu_h2d", name="left-nozzle-out"), [0, 1])
    assert held is not None
    assert "you told Kiln this printer prints one filament in one job" in held["reason"]


def test_a_changer_the_printer_reports_still_lets_any_file_through(tmp_path, records) -> None:
    seen = MultiMaterialStatus(kind=KIND_AMS, driven_by_kiln=True, source="test", num_slots=4)
    assert _start(tmp_path, _Printer("bambu_h2d", status=seen), [0, 1, 2, 3]) is None


class TestTheOwnersNumberHoldsOffline:
    """The nozzle record door keeps the servers' answer on this computer."""

    @pytest.fixture
    def served(self, monkeypatch, tmp_path):
        answers: list[Any] = []
        kept = tmp_path / "home" / ".kiln" / "printer_feeds.json"
        monkeypatch.setattr(_pro_nozzle_bridge, "_feeds_keep_path", lambda: kept)

        def ask(tool: str, **_: Any) -> Any:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        import kiln.server as server

        monkeypatch.setattr(server, "_pro_api_call", ask)
        monkeypatch.setattr(_pro_nozzle_bridge, "available", lambda: False)
        import kiln.auth_session as auth_session

        self.signed_in = "account-a"
        monkeypatch.setattr(auth_session, "signed_in_account_id", lambda: self.signed_in)
        _pro_nozzle_bridge.forget_recorded_nozzle()
        monkeypatch.setattr(_pro_nozzle_bridge, "_service_down_until", 0.0)
        yield answers
        _pro_nozzle_bridge.forget_recorded_nozzle()

    def test_kept_then_read_when_the_servers_cannot_be_asked(self, served, monkeypatch) -> None:
        served.append({"success": True, "found": True, "trusted_for_verdicts": False,
                       "feeds": {"count": 2, "told_at": "2026-12-13T00:00:00Z"}})
        assert _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")["feeds"] == 2

        _pro_nozzle_bridge.forget_recorded_nozzle()
        served.append(OSError("no route to host"))
        offline = _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")
        assert offline["answered"] is False and offline["feeds"] == 2

    def test_a_number_taken_back_is_no_longer_kept(self, served) -> None:
        served.append({"success": True, "found": True, "feeds": {"count": 2}})
        _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")
        _pro_nozzle_bridge.forget_recorded_nozzle()
        served.append({"success": True, "found": True})
        assert _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")["feeds"] is None
        assert _pro_nozzle_bridge.kept_feeds("workshop-xl") is None

    def test_another_account_on_this_computer_never_reads_it(self, served) -> None:
        served.append({"success": True, "found": True, "feeds": {"count": 2}})
        _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")

        self.signed_in = "account-b"
        assert _pro_nozzle_bridge.kept_feeds("workshop-xl") is None
        _pro_nozzle_bridge.forget_recorded_nozzle()
        served.append({"success": True, "found": True, "feeds": {"count": 4}})
        _pro_nozzle_bridge.consult_recorded_nozzle("garage-u1")
        self.signed_in = "account-a"
        assert _pro_nozzle_bridge.kept_feeds("workshop-xl") is None
        assert _pro_nozzle_bridge.kept_feeds("garage-u1") is None

    def test_signed_out_the_last_accounts_number_still_holds(self, served) -> None:
        served.append({"success": True, "found": True, "feeds": {"count": 2}})
        _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")
        self.signed_in = None
        assert _pro_nozzle_bridge.kept_feeds("workshop-xl") == 2

    def test_a_start_is_never_held_on_a_remembered_answer(self, served, records, tmp_path) -> None:
        """An owner who told Kiln the number through another door since this
        Kiln last asked is not held: the check asks afresh before it holds."""
        printer = _Printer("home_built_idex", name="workshop-idex")
        served.append({"success": True, "found": True})
        assert _start(tmp_path, printer, [0, 1]) is not None

        asked, answer = _pro_nozzle_bridge._record_memo["workshop-idex"]
        _pro_nozzle_bridge._record_memo["workshop-idex"] = (asked - 30.0, answer)
        served.append({"success": True, "found": True, "feeds": {"count": 2}})
        assert _start(tmp_path, printer, [0, 1]) is None

    def test_an_answer_just_asked_for_is_not_asked_for_twice(self, served, records, tmp_path) -> None:
        served.append({"success": True, "found": True})
        assert _start(tmp_path, _Printer("home_built_idex", name="workshop-idex"), [0, 1]) is not None
        assert served == []

    def test_nothing_is_kept_on_kilns_shared_servers(self, served, monkeypatch) -> None:
        import kiln.runtime_env as runtime_env

        monkeypatch.setattr(runtime_env, "is_hosted_multitenant", lambda: True)
        served.append({"success": True, "found": True, "feeds": {"count": 2}})
        _pro_nozzle_bridge.consult_recorded_nozzle("workshop-xl")
        assert not _pro_nozzle_bridge._feeds_keep_path().exists()
        assert _pro_nozzle_bridge.kept_feeds("workshop-xl") is None


# ---------------------------------------------------------------------------
# What a file lays plastic with
# ---------------------------------------------------------------------------


def test_an_indented_tool_line_in_a_start_block_is_read(tmp_path) -> None:
    """A start block that selects its first filament on an indented line
    prints its purge with that filament, not with tool 0."""
    text = "\n".join([
        "M83", "M620 S1A", "    T1", "M621 S1A", "G1 X5 Y5 E2 F600",
        "T2", "G1 X20 Y20 E0.5", "T1", "G1 X30 Y20 E0.5", "",
    ])
    path = tmp_path / "plate.gcode"
    path.write_text(text, encoding="utf-8")
    assert print_gate._filaments_printed_with(str(path), None) == {1, 2}


def test_a_binary_gcode_file_is_read(tmp_path, records) -> None:
    path = write_binary_gcode(tmp_path / "part.bgcode", _gcode([0, 1]))
    assert print_gate._filaments_printed_with(path, None) == {0, 1}
    held = contextvars.copy_context().run(
        print_gate._no_changer_verdict, _Printer("prusa_mk4s"), path, "part.bgcode",
    )
    assert held is not None and held["filaments"] == 2


def test_a_tool_that_only_retracts_and_moves_lays_nothing(tmp_path) -> None:
    text = "\n".join(["M83", "T0", "G1 X10 Y10 E0.5", "T1", "G1 E-0.8", "G1 X12 Y12", "G1 E0.8", "T0", ""])
    path = tmp_path / "part.gcode"
    path.write_text(text, encoding="utf-8")
    assert print_gate._filaments_printed_with(str(path), None) == {0}


def test_the_bundled_numbers_are_the_ones_the_rows_state() -> None:
    """The roster rows this file pins are the bundled data, read as rows."""
    rows = json.loads((Path(slicer_profiles.__file__).parent / "data" / "slicer_profiles.json").read_text("utf-8"))
    stated = {key: row["feeds"] for key, row in rows.items() if isinstance(row, dict) and "feeds" in row}
    assert stated == SEVERAL


# ---------------------------------------------------------------------------
# Filament changers the printer itself reports
# ---------------------------------------------------------------------------


def _start_on(tmp_path: Path, adapter: Any, tools: list[int]) -> dict | None:
    path = tmp_path / "part.gcode"
    path.write_text(_gcode(tools), encoding="utf-8")
    return contextvars.copy_context().run(print_gate._no_changer_verdict, adapter, str(path), path.name)


class TestAPrusaWithItsMmuSwitchedOn:
    @pytest.fixture
    def prusa(self, monkeypatch):
        from kiln.printers.prusalink import PrusaLinkAdapter

        adapter = PrusaLinkAdapter(host="http://prusa.local", api_key="t", retries=1)
        info: dict[str, Any] = {}
        monkeypatch.setattr(adapter, "_get_json", lambda path, **_: info if path == "/api/v1/info" else {})
        monkeypatch.setattr(print_gate, "_resolve_printer_model", lambda a: "prusa_mk4s")
        return adapter, info

    def test_on_lets_a_multi_filament_file_through(self, tmp_path, records, prusa) -> None:
        adapter, info = prusa
        info.update({"mmu": True, "nozzle_diameter": 0.4})
        status = adapter.get_multi_material_status()
        assert status.detected and status.kind == "prusa_mmu"
        assert _start_on(tmp_path, adapter, [0, 1, 2]) is None

    def test_off_is_held_and_says_kiln_looked(self, tmp_path, records, prusa) -> None:
        adapter, info = prusa
        info.update({"mmu": False})
        held = _start_on(tmp_path, adapter, [0, 1])
        assert held is not None and "Kiln sees no filament changer on it" in held["reason"]

    def test_an_answer_without_the_setting_is_said_as_not_read(self, tmp_path, records, prusa) -> None:
        adapter, info = prusa
        info.update({"nozzle_diameter": 0.4})
        held = _start_on(tmp_path, adapter, [0, 1])
        assert held is not None
        assert "Kiln does not read a filament changer on this kind of printer connection" in held["reason"]


class TestAQidiWithABox:
    @pytest.fixture
    def qidi(self, monkeypatch):
        from kiln.printers.moonraker import MoonrakerAdapter

        adapter = MoonrakerAdapter(host="http://qidi.local:7125")
        objects: list[str] = ["extruder", "heater_bed", "print_stats"]
        monkeypatch.setattr(
            adapter, "_get_json",
            lambda path, **_: {"result": {"objects": objects}} if path == "/printer/objects/list" else {},
        )
        monkeypatch.setattr(print_gate, "_resolve_printer_model", lambda a: "qidi_plus4")
        return adapter, objects

    def test_a_box_it_is_set_up_for_lets_the_file_through(self, tmp_path, records, qidi) -> None:
        adapter, objects = qidi
        objects += [f"box_stepper slot{n}" for n in range(4)]
        status = adapter.get_multi_material_status()
        assert status.kind == "qidi_box" and status.num_slots == 4
        assert _start_on(tmp_path, adapter, [0, 1, 2, 3]) is None

    def test_with_no_box_the_file_is_held(self, tmp_path, records, qidi) -> None:
        adapter, _ = qidi
        assert adapter.get_multi_material_status().kind == "none"
        assert _start_on(tmp_path, adapter, [0, 1]) is not None


class TestACrealityWithNoCfs:
    """Stock Klipper registers commands named for extruders and filament
    sensors, and Creality's K2 and Hi configure a ``box`` object whether or
    not a CFS is plugged in: neither shows a CFS."""

    @pytest.fixture
    def creality(self, monkeypatch):
        from unittest.mock import patch

        from kiln.printers.creality import CrealityAdapter
        from kiln.printers.moonraker import MoonrakerAdapter

        with patch("kiln.printers.creality.requests.get") as mock_get:
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {"result": {"klippy_state": "ready"}}
            adapter = CrealityAdapter("k2.local", timeout=5, retries=1)
        answers = {
            "/printer/objects/list": {"result": {"objects": [
                "extruder", "heater_bed", "box", "filament_switch_sensor filament_sensor", "print_stats",
            ]}},
            "/printer/objects/query": {"result": {"status": {"box": {"state": "idle"}}}},
            "/printer/gcode/help": {"result": {
                "ACTIVATE_EXTRUDER": "Change the active extruder",
                "SET_EXTRUDER_ROTATION_DISTANCE": "Set extruder rotation distance",
                "SYNC_EXTRUDER_MOTION": "Set extruder stepper motion queue",
                "QUERY_FILAMENT_SENSOR": "Query the status of the Filament Sensor",
                "BOX_CHECK_MATERIAL": "",
                "G28": "home axes",
            }},
        }
        monkeypatch.setattr(MoonrakerAdapter, "_get_json", lambda self, path, **_: answers[path])
        monkeypatch.setattr(print_gate, "_resolve_printer_model", lambda a: "k2_plus")
        return adapter

    def test_it_is_not_read_as_a_cfs(self, creality) -> None:
        assert creality.get_cfs_status()["detected"] is False
        assert creality.get_multi_material_status().kind == "none"

    def test_a_multi_filament_file_is_held(self, tmp_path, records, creality) -> None:
        held = _start_on(tmp_path, creality, [0, 1])
        assert held is not None and held["code"] == print_gate.FILAMENT_CHANGER_CODE


def test_heads_the_owner_said_are_fitted_count_and_are_said_as_theirs(tmp_path, records, monkeypatch) -> None:
    """An owner who said two of an XL's heads are fitted is not quoted as
    having given a number of filaments."""
    records["prusa_xl"] = _block(1, most=5)
    fitted = {"kind": "toolchanger", "stock": 1, "max": 5, "sliced_as": 1}
    monkeypatch.setattr(slicer_profiles, "printer_nozzles", lambda model: fitted if model == "prusa_xl" else None)
    monkeypatch.setattr(slicer_profiles, "nozzle_positions", lambda record: 2 if record is fitted else 1)
    printer = _Printer("prusa_xl")
    assert _start(tmp_path, printer, [0, 1]) is None
    held = _start(tmp_path, printer, [0, 1, 2])
    assert held is not None
    assert "you told Kiln 2 of its heads are fitted, so it prints up to 2 filaments in one job" in held["reason"]
    assert "If it prints more than that" in held["reason"]


def test_with_no_count_the_way_on_names_more_than_one(tmp_path, records) -> None:
    held = _start(tmp_path, _Printer("bambu_p1s"), [0, 1])
    assert held is not None
    assert "If it prints more than one filament by itself" in held["reason"]
    assert "more than that" not in held["reason"]


def test_an_owner_is_asked_whether_their_number_has_changed(tmp_path, records, owner_says) -> None:
    owner_says["shop-u1"] = 2
    held = _start(tmp_path, _Printer("snapmaker_u1", name="shop-u1"), [0, 1, 2])
    assert held is not None
    assert "If that has changed, tell Kiln the new number once, through your AI assistant" in held["reason"]


# ---------------------------------------------------------------------------
# Each way on is one the person can take from where they are
# ---------------------------------------------------------------------------


def test_the_way_to_tell_kiln_the_number_says_who_can_record_it(tmp_path, records) -> None:
    """`set_nozzle_state` is a tool an AI assistant calls, so the hold says
    so: a person who started the print from the command line reads it too."""
    held = _start(tmp_path, _Printer("bambu_p1s"), [0, 1])
    assert held is not None
    assert "through your AI assistant (`set_nozzle_state` with `feeds`)" in held["reason"]
    assert "the queue's and the command line's too" in held["reason"]


def test_the_once_only_way_is_never_a_flag_the_command_line_refuses(tmp_path, records) -> None:
    """The command line refuses `--use-ams` on a printer that is not a
    Bambu, so the hold never names that flag there, and says who can."""
    held = _start(tmp_path, _Printer("snapmaker_u1"), [0, 1, 2, 3, 4])
    assert held is not None
    assert "--use-ams" not in held["reason"]
    assert "have your AI assistant start it again with `use_ams` set to true" in held["reason"]
    assert "the command line cannot do this on this printer" in held["reason"]
    assert held["suggestions"][-1] in held["reason"]


def test_on_a_bambu_the_once_only_way_names_the_command_line_flag(tmp_path, records) -> None:
    """Where the command line takes the flag, the hold names it, as the
    one-color hold names `--no-ams`."""
    from kiln.printers.bambu import BambuAdapter

    class _Bambu(BambuAdapter):
        def __init__(self) -> None:  # no connection: only what the check reads
            self.model = "bambu_p1s"

        name = "test bambu"

        def get_multi_material_status(self) -> MultiMaterialStatus:
            return none_status("test printer:reported")

    held = _start(tmp_path, _Bambu(), [0, 1])
    assert held is not None
    assert "`use_ams` set to true (`--use-ams` at the command line)" in held["reason"]


# ---------------------------------------------------------------------------
# The print monitor's cost line counts the same filaments
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("change, changes", [
    ("T1", 1),
    ("T1 S1 L0 D0", 1),
    ("  T1", 1),
    ("T255", 0),
])
def test_the_cost_line_counts_a_filament_however_its_tool_line_is_written(tmp_path, change, changes) -> None:
    from kiln.server import _filament_changes_in

    path = tmp_path / "part.gcode"
    path.write_text(f"M83\nT0\nG1 X10 Y10 E0.5\n{change}\nG1 X20 Y20 E0.5\n", encoding="utf-8")
    assert _filament_changes_in(str(path)) == changes


def test_the_cost_line_does_not_count_a_tool_that_lays_nothing(tmp_path) -> None:
    from kiln.server import _filament_changes_in

    path = tmp_path / "part.gcode"
    path.write_text("M83\nT0\nG1 X10 Y10 E0.5\nT1\nG1 X20 Y20\n", encoding="utf-8")
    assert _filament_changes_in(str(path)) == 0
    assert _filament_changes_in(str(tmp_path / "missing.gcode")) == 0
