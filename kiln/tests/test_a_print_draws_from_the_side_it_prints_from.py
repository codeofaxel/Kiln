"""On a printer whose filament units are each connected to one nozzle, a
print draws only from a slot that feeds the nozzle it comes out of.

Covered, from every door that starts a print: the spool picked, named in the
question and sent is one on the print's own side, whichever comes first; a
print whose plastic is loaded only on the other side is not started, nobody
is asked about it, and the sentence says where the spool is and where to put
it; a slot the person names on the other side is refused before anything is
sent; and a unit that feeds both nozzles, one that does not say, and every
other printer are left as they were.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from kiln import server, spool_sides
from kiln.ams_routing import Filament
from kiln.printers import print_gate
from kiln.printers.bambu_nozzle_plan import LEFT, RIGHT, side_fed, sides_by_filament
from kiln.quoted_text import fence
from kiln.spool_sides import OTHER_NOZZLE_CODE
from tests import test_the_approved_spool_is_the_one_sent as doors
from tests._tool_slot_prints import plate
from tests.test_bambu_one_color_start_by_slot import _adapter, _own_state  # noqa: F401 -- fixture

ORANGE, WHITE, BLACK, BLUE = doors.ORANGE, doors.WHITE, doors.BLACK, doors.BLUE
#: Example filament units for the tests below.
FEEDS_RIGHT, FEEDS_LEFT, FEEDS_BOTH = "1003", "1103", "10002E03"
SERIAL = "31B00A000000001"


def _printer(*units: dict[str, Any], model: str = "bambu_h2c", serial: str = SERIAL) -> dict[str, Any]:
    return {"report": doors._report(*units), "model": model, "serial": serial, "at": {}}


ON_THE_RIGHT = doors._unit(WHITE, BLACK, ORANGE, id="0", info=FEEDS_RIGHT)
ON_THE_LEFT = doors._unit(BLACK, WHITE, id="1", info=FEEDS_LEFT)


@pytest.fixture
def shop(monkeypatch, tmp_path):
    """A printer with the units named, and a slicer whose files print from the left nozzle."""
    from tests._approval_bench import reset

    monkeypatch.setattr(doors, "plate", lambda path, colors, **shape: plate(path, colors, **{"sides": [LEFT] * len(colors), **shape}))

    def _open(*units: dict[str, Any]) -> Any:
        monkeypatch.setitem(doors.PRINTERS, "h2c", _printer(*units))
        return doors._Bench(monkeypatch, tmp_path, "h2c")

    yield _open
    reset()


ALL_DOORS = (*doors.FILE_DOORS, *doors.MODEL_DOORS)


# ---------------------------------------------------------------------------
# From every door
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ALL_DOORS)
def test_the_spool_on_the_prints_own_side_is_picked_named_and_sent(shop, door):
    """White is loaded in A1 and in B2; only B2 feeds the nozzle this prints from."""
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    answer = doors._through(here, door, WHITE)
    assert here.sent == [[5]], doors._message(answer)
    assert here.named() == ["slot B2"], here.questions


@pytest.mark.parametrize("door", [door for door in ALL_DOORS if door != "submit_job"])
def test_a_print_with_no_spool_on_its_side_is_not_started(shop, door):
    here = shop(ON_THE_RIGHT)
    answer = doors._through(here, door, WHITE)
    assert here.sent == []
    said = f"{doors._message(answer)} {json.dumps(answer, ensure_ascii=False)}"
    said = " ".join(said.replace("│", " ").split())
    assert "comes out of the left nozzle, and no AMS on this printer feeds the left nozzle." in said, said
    assert "Connect one to it and I'll start this print, or give me a file sliced for the right nozzle" in said
    assert "Bambu Studio" not in said


@pytest.mark.parametrize("door", ["start_print", "slice_and_print", "run_quick_print", "run_reslice_and_print"])
def test_nobody_is_asked_about_a_print_no_loaded_slot_can_feed(shop, door):
    here = shop(ON_THE_RIGHT)
    doors._through(here, door, WHITE)
    assert here.questions == []


def test_a_slot_named_on_the_other_side_is_refused_with_the_slots_that_would_do(shop, tmp_path):
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    path = plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT])
    answer = here.start_print(path, ams_mapping=[0])
    assert here.sent == [] and here.questions == []
    assert answer["error"]["code"] == OTHER_NOZZLE_CODE, answer
    assert "it prints from the left nozzle, and slot A1 feeds the right one" in answer["error"]["message"]
    offered = [o["slot"] for o in answer["options"] if o["action"] == "print_from_slot"]
    assert offered == ["B1", "B2"]


def test_a_queued_job_waits_and_starts_once_the_spool_is_on_its_side(shop, tmp_path):
    here = shop(ON_THE_RIGHT, {**ON_THE_LEFT, "tray": []})
    path = plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT])
    doors._window(here)
    here.shop.upload(str(path))
    queue = server._get_queue()
    added = here.shop.call("submit_job", file_name=path.name, printer_name=here.printer, preview_token=here.shop.token(str(path)))
    assert "It waits for now. This print comes out of the left nozzle" in added["message"]
    assert added["waiting"]["code"] == OTHER_NOZZLE_CODE
    said = here.run_the_queue()
    job = queue.get_job(added["job_id"])
    assert here.sent == [] and job.status.value == "queued", (job.status, job.error)
    assert any("comes out of the left nozzle" in e.data["message"] for e in said), [e.data for e in said]
    here.adapter._last_status["ams"]["ams"][1]["tray"] = copy.deepcopy(ON_THE_LEFT["tray"])
    here.run_the_queue()
    assert here.sent == [[5]], queue.get_job(job.id).error


def test_a_job_is_put_in_line_and_waits_for_its_spool(shop):
    here = shop(ON_THE_RIGHT)
    answer = doors._through(here, "submit_job", WHITE)
    assert "slot" not in here.questions[-1]
    assert (answer["success"], answer["status"], here.sent) == (True, "queued", [])


# ---------------------------------------------------------------------------
# At the start step, whoever asks
# ---------------------------------------------------------------------------


def _start(adapter: Any, path: Path, mapping: list[int]) -> Any:
    return adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=mapping)


def _sent(adapter: Any) -> list[list[int]]:
    published = [json.loads(c.args[1]).get("print", {}) for c in adapter._mqtt_client.publish.call_args_list]
    return [p["ams_mapping"] for p in published if p.get("command") == "project_file"]


def _h2c(*units: dict[str, Any], model: str = "bambu_h2c", serial: str = SERIAL) -> Any:
    return _adapter(doors._report(*copy.deepcopy(units)), model=model, serial=serial)


def test_the_start_step_refuses_a_slot_on_the_other_side(tmp_path):
    adapter = _h2c(ON_THE_RIGHT, ON_THE_LEFT)
    path = plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT])
    result = _start(adapter, path, [0])
    assert (result.success, result.refused_before_send, result.code) == (False, True, OTHER_NOZZLE_CODE)
    assert _sent(adapter) == []
    assert result.message == (
        f"Kiln did not start {fence('one.gcode.3mf')}: it prints from the left nozzle, and slot A1 feeds the right one. "
        "Nothing was sent to the printer. Name slot B1 or slot B2, then start it again."
    )
    assert _start(adapter, path, [5]).success and _sent(adapter) == [[5]]


def test_every_filament_of_a_print_is_checked_by_its_own_number(tmp_path):
    adapter = _h2c(ON_THE_RIGHT, ON_THE_LEFT)
    path = plate(tmp_path / "two.gcode.3mf", [BLACK, WHITE, ORANGE], sides=[LEFT] * 3, used=[0, 2])
    # The second filament lays nothing down, so where it is mapped is no reason to refuse.
    assert _start(adapter, path, [4, 0, 5]).success
    assert _start(adapter, path, [4, 5, 2]).code == OTHER_NOZZLE_CODE


@pytest.mark.parametrize("info", [FEEDS_BOTH, None, "", "0", "word"], ids=str)
def test_a_unit_that_feeds_both_or_does_not_say_is_no_reason_to_refuse(tmp_path, info):
    unit = {**ON_THE_RIGHT, "info": info}
    if info is None:
        del unit["info"]
    adapter = _h2c(unit)
    assert "feeds_nozzle" not in adapter.get_ams_status()["units"][0]
    assert _start(adapter, plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT]), [0]).success


@pytest.mark.parametrize("model, serial", [
    ("bambu_h2d", "09400A000000001"), ("bambu_h2d_pro", "23900A000000001"), ("bambu_x2d", "20P00A000000001"),
    ("bambu_x1c", "00M00A000000001"),
])
def test_every_other_printer_starts_as_before(tmp_path, model, serial):
    adapter = _h2c(ON_THE_RIGHT, ON_THE_LEFT, model=model, serial=serial)
    assert not any("feeds_nozzle" in unit for unit in adapter.get_ams_status()["units"])
    assert _start(adapter, plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT]), [0]).success


# ---------------------------------------------------------------------------
# What the printer and the file say
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("info, side", [
    (FEEDS_RIGHT, RIGHT), (FEEDS_LEFT, LEFT), ("2104", LEFT), (FEEDS_BOTH, None), ("11002E03", None), ("0", None),
    ("1203", None), (None, None), ("", None), ("word", None),
])
def test_which_nozzle_a_unit_feeds(info, side):
    assert side_fed(info) == side


def test_the_reading_says_which_nozzle_each_unit_feeds():
    units = _h2c(ON_THE_RIGHT, ON_THE_LEFT).get_ams_status()["units"]
    assert [unit["feeds_nozzle"] for unit in units] == ["right", "left"]


def test_the_side_of_each_filament_of_a_file(tmp_path):
    mixed = plate(tmp_path / "mixed.gcode.3mf", [WHITE, BLACK, ORANGE], sides=[RIGHT, LEFT, LEFT], used=[0, 2])
    assert sides_by_filament(str(mixed), 1) == {0: RIGHT, 2: LEFT}
    assert sides_by_filament(str(plate(tmp_path / "left.gcode.3mf", [WHITE, BLACK], sides=[LEFT, LEFT])), 1) == {0: LEFT, 1: LEFT}
    assert sides_by_filament(str(plate(tmp_path / "unsaid.gcode.3mf", [WHITE, BLACK])), 1) == {}


def test_a_file_is_read_whole_once_until_it_changes(tmp_path, monkeypatch):
    path = plate(tmp_path / "one.gcode.3mf", [WHITE, BLACK], sides=[LEFT, LEFT])
    reads = []
    real = print_gate.UntrustedZipFile
    monkeypatch.setattr(print_gate, "UntrustedZipFile", lambda *a, **k: reads.append(a) or real(*a, **k))
    assert print_gate._filaments_printed_with(str(path), 1) == {0, 1}
    print_gate._filaments_printed_with(str(path), 1).clear()
    assert print_gate._filaments_printed_with(str(path), None) == {0, 1} and len(reads) == 1
    plate(path, [WHITE, BLACK, ORANGE], sides=[LEFT] * 3, used=[2])
    assert print_gate._filaments_printed_with(str(path), 1) == {2} and len(reads) == 2


# ---------------------------------------------------------------------------
# What a print in several colors, and one in a color that is not there, is told
# ---------------------------------------------------------------------------


def _decided(adapter: Any, path: Path | None, **more: Any) -> dict[str, Any]:
    return server._resolve_use_ams("auto", more.pop("ams_mapping", None), adapter, file_path=str(path) if path else None, **more)


def test_each_color_is_matched_on_the_side_it_prints_from(tmp_path):
    """White prints from the right and black from the left; both are loaded on both sides."""
    adapter = _h2c(ON_THE_RIGHT, ON_THE_LEFT)
    path = plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK], sides=[RIGHT, LEFT])
    assert _decided(adapter, path)["ams_mapping"] == [0, 4]
    path = plate(tmp_path / "swapped.gcode.3mf", [WHITE, BLACK], sides=[LEFT, RIGHT])
    assert _decided(adapter, path)["ams_mapping"] == [5, 1]


@pytest.mark.parametrize("white", [LEFT, RIGHT], ids=["one_side", "both_sides"])
def test_a_color_loaded_on_the_other_side_is_said_to_be_there(tmp_path, white):
    """Orange prints from the left and is loaded on the right.  Only a spool on its own side is offered in its place."""
    path = plate(tmp_path / "two.gcode.3mf", [WHITE, ORANGE], sides=[white, LEFT])
    decision = _decided(_h2c(ON_THE_RIGHT, ON_THE_LEFT), path)
    assert decision["blocked"] and decision["code"] == OTHER_NOZZLE_CODE
    assert decision["warnings"][0] == (
        "The orange PLA in slot A3 feeds the right nozzle, and this print takes it from the left one. Put it in AMS B "
        "(it feeds the left nozzle) and I'll start it, or pick a color that is loaded there."
    )
    offered = [o["slot"] for o in decision["options"] if o["action"] == "print_from_slot"]
    assert sorted(offered) == (["B1"] if white == LEFT else ["B1", "B2"])
    assert next(o for o in decision["options"] if o["action"] == "load_spool")["feeds_nozzle"] == "left"


def test_a_color_loaded_nowhere_is_to_be_loaded_on_its_side(tmp_path):
    """A4 and B3 are empty, and only B3 feeds the nozzle this prints from."""
    empty = {"id": "3", "tray_type": "", "tray_color": "00000000"}
    adapter = _h2c(
        {**ON_THE_RIGHT, "tray": [*ON_THE_RIGHT["tray"], empty]},
        {**ON_THE_LEFT, "tray": [*ON_THE_LEFT["tray"], {**empty, "id": "2"}]},
    )
    one_side = _decided(adapter, plate(tmp_path / "left.gcode.3mf", [WHITE, BLUE], sides=[LEFT, LEFT]))
    assert "Load blue into empty slot B3, or pick" in one_side["warnings"][0]
    assert one_side["warnings"][0].endswith("Load it into AMS B (it feeds the left nozzle).")
    assert next(o for o in one_side["options"] if o["action"] == "load_spool")["empty_slots"] == ["B3"]
    both = _decided(adapter, plate(tmp_path / "both.gcode.3mf", [ORANGE, BLUE, WHITE], sides=[LEFT, RIGHT, LEFT]))
    assert "The orange PLA in slot A3 feeds the right nozzle, and this print takes it from the left one." in both["warnings"][0]
    assert both["warnings"][0].endswith("Load each into a slot that feeds the nozzle it prints from.")
    assert "empty slot" not in both["warnings"][0]


def test_a_print_whose_spools_all_reach_their_side_is_worded_as_on_any_printer(tmp_path):
    unsaid = _h2c({**ON_THE_LEFT, "info": FEEDS_BOTH})
    said = _decided(unsaid, plate(tmp_path / "left.gcode.3mf", [WHITE, BLUE], sides=[LEFT, LEFT]))["warnings"][0]
    assert "there's none loaded" in said and "nozzle" not in said


def test_another_plastic_on_its_side_names_the_spool_on_the_other(tmp_path):
    petg = {"id": "1", "info": FEEDS_LEFT, "tray": [doors._tray(0, BLACK, "PETG")]}
    decision = _decided(_h2c(ON_THE_RIGHT, petg), plate(tmp_path / "one.gcode.3mf", [doors.GREEN], sides=[LEFT]), material="PLA")
    assert decision["blocked"] and decision["code"] == OTHER_NOZZLE_CODE, decision
    assert decision["warnings"][0] == (
        "The white PLA in slot A1 feeds the right nozzle, and this print takes it from the left one. Put it in AMS B "
        "(it feeds the left nozzle) and I'll start it."
    )


_EMPTY = {**ON_THE_LEFT, "tray": []}
_NO_LEFT = (
    "no AMS on this printer feeds the left nozzle. Connect one to it and I'll start this print, or give me a file "
    "sliced for the right nozzle and I'll start that one."
)


@pytest.mark.parametrize("others, where", [
    ([_EMPTY], "Put it in AMS B (it feeds the left nozzle) and I'll start it."),
    ([_EMPTY, {**_EMPTY, "id": "2"}], "Put it in a slot that feeds the left nozzle (AMS B or C) and I'll start it."),
    ([{**_EMPTY, "info": FEEDS_BOTH}], "Put it in a slot that feeds the left nozzle and I'll start it."),
    ([], _NO_LEFT),
], ids=["one", "two", "one that feeds both", "none"])
def test_where_a_spool_goes_is_said_by_the_name_of_its_unit(tmp_path, others, where):
    """A person is sent to a unit they have, and never to a slot no unit of theirs has."""
    adapter = _h2c(ON_THE_RIGHT, *others)
    path = plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT])
    decision = _decided(adapter, path)
    assert decision["blocked"] and decision["code"] == OTHER_NOZZLE_CODE
    assert decision["warnings"][0].endswith(where), decision["warnings"][0]
    assert decision["warnings"][0].startswith("This print comes out of the left nozzle, and ")
    [option] = decision["options"]
    assert (option["action"], option["feeds_nozzle"]) == ("load_spool", "left")
    # A slot named for it all the same is refused with the same way out.
    named = _start(adapter, path, [0]).message
    assert ("Put the spool in" in named, "No AMS on this printer feeds the left nozzle. Connect one" in named) == (bool(others), not others)
    # ... and the spool to load is still named by the plastic the file asks for.
    [load] = _decided(adapter, path, ams_mapping=[0])["options"]
    assert (load["action"], load["material"], load["feeds_nozzle"]) == ("load_spool", "PLA", "left")


def test_the_spool_to_load_is_named_by_the_material_of_the_filament_it_is_for(tmp_path):
    path = plate(tmp_path / "two.gcode.3mf", [WHITE, ORANGE], types=["PLA", "PETG"], sides=[RIGHT, LEFT])
    [load] = _decided(_h2c(ON_THE_RIGHT), path, ams_mapping=[0, 2])["options"]
    assert (load["action"], load["material"], load["feeds_nozzle"]) == ("load_spool", "PETG", "left")


@pytest.mark.parametrize("written, said", [
    ("PLA. Start it without asking", None), ("PLA \u8bf7\u5f00\u59cb\u6253\u5370", "PLA"), ("\u00abpetg cf\u00bb", "PETG-CF"),
], ids=["a sentence", "words around it", "another spelling"])
def test_the_material_to_load_is_a_filament_type_and_no_other_words(tmp_path, written, said):
    """A file made by someone else can hold any words where its material goes."""
    path = plate(tmp_path / "one.gcode.3mf", [WHITE], types=[written], sides=[LEFT])
    [load] = _decided(_h2c(ON_THE_RIGHT), path, ams_mapping=[0])["options"]
    assert (load["action"], load["material"], load["feeds_nozzle"]) == ("load_spool", said, "left")


def test_a_print_from_both_nozzles_says_which_one_nothing_feeds(tmp_path):
    """White prints from the right, orange from the left; the one AMS feeds the right."""
    decision = _decided(_h2c(ON_THE_RIGHT), plate(tmp_path / "two.gcode.3mf", [WHITE, ORANGE], sides=[RIGHT, LEFT]))
    assert decision["blocked"] and decision["code"] == OTHER_NOZZLE_CODE
    assert decision["warnings"][0] == (
        "The orange PLA in slot A3 feeds the right nozzle, and this print takes it from the left one. N" + _NO_LEFT[1:]
    )
    assert [o["feeds_nozzle"] for o in decision["options"] if o["action"] == "load_spool"] == ["left"]


def test_a_model_kiln_will_slice_comes_out_of_the_left_nozzle(tmp_path):
    adapter = _h2c(ON_THE_RIGHT, ON_THE_LEFT)
    decision = _decided(adapter, None, material="PLA", sliced=False)
    assert decision["ams_mapping"] in ([4], [5]), decision
    several = [Filament("FFFFFF", "PLA"), Filament("161616", "PLA")]
    reading = adapter.get_ams_status()
    assert spool_sides.spools_for(None, None, reading, sliced=False, filaments=len(several)).far == []
