"""On a printer with two nozzles whose filament units each feed one of them,
a model Kiln slices comes out of the nozzle its spool feeds.

Covered, from every door that slices a model and starts it: a spool loaded
only where it feeds the right nozzle is named, sliced for and sent; one that
is loaded on both sides prints from the left, sliced as on any printer; a
slot the person names decides; and a slicer that can't make the slice is said
before anybody is asked and before anything is sliced or sent.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import trimesh

from kiln import maker_slicer, server, slicer, slicer_profiles, spool_sides
from kiln.ams_routing import Filament
from kiln.cli import main as cli_main
from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf
from kiln.printers.bambu_nozzle_plan import LEFT, RIGHT
from kiln.spool_sides import NEEDS_SLICER_CODE
from tests import test_the_approved_spool_is_the_one_sent as doors
from tests._tool_slot_prints import plate
from tests.test_a_print_draws_from_the_side_it_prints_from import FEEDS_BOTH, ON_THE_LEFT, ON_THE_RIGHT, _printer
from tests.test_bambu_one_color_start_by_slot import _own_state  # noqa: F401 -- fixture

ORANGE, WHITE, BLACK = doors.ORANGE, doors.WHITE, doors.BLACK
MODEL, SERIAL = "bambu_h2d", "09400A000000001"
#: An example nozzle record of a printer Kiln slices two nozzles for.
RECORD = {"kind": "fixed_pair", "sliced_as": 2, "maker_slicer": {"name": "bambu_studio"}}
STUDIO = SimpleNamespace(path="/fake/BambuStudio", name="bambustudio", version="02.09.02.65")


class _Shop(doors._Bench):
    """The printer above, and a slicer whose files print from the nozzle each filament was mapped to."""

    #: The filament-to-nozzle map of each slice, ``None`` for a slice given none.
    maps: list[Any]
    colors: list[str] | None = None

    def _slices_to(self, color: str | None) -> Path:
        model = super()._slices_to(color)
        # The name one of the terminal's commands gives its profile, in the folder it runs in.
        inner, profile = slicer.slice_file, self.tmp_path / "p.ini"
        self.monkeypatch.chdir(self.tmp_path)
        profile.write_text(slicer_profiles._with_nozzles(
            f"{slicer_profiles._KILN_HEADER}{MODEL}\n{slicer_profiles._PRINTER_LINE}{MODEL}\nnozzle_diameter = 0.4\n", RECORD,
        ))

        def _slice(path: str, **kw: Any) -> Any:
            made = inner(path, **kw)
            self.maps.append(kw.get("filament_map"))
            colors = self.colors or [doors.GREEN]
            plate(Path(made.output_path), colors, sides=list(kw.get("filament_map") or [LEFT] * len(colors)))
            return made

        self.monkeypatch.setattr("kiln.slicer.slice_file", _slice)
        self.monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: str(profile))
        self.monkeypatch.setattr(server, "resolve_slicer_profile", lambda *a, **k: str(profile))
        for where in (server, cli_main):
            self.monkeypatch.setattr(where, "_map_printer_hint_to_profile_id", lambda *a, **k: MODEL)
        return model


@pytest.fixture
def shop(monkeypatch, tmp_path):
    from tests._approval_bench import reset

    monkeypatch.setattr(slicer_profiles, "printer_nozzles", lambda model, **_: RECORD if model == MODEL else None)
    monkeypatch.setattr(maker_slicer, "_find", lambda name: STUDIO)
    monkeypatch.setattr(slicer, "find_slicer", lambda *a, **k: STUDIO)

    def _open(*units: dict[str, Any]) -> _Shop:
        monkeypatch.setitem(doors.PRINTERS, MODEL, _printer(*units, model=MODEL, serial=SERIAL))
        here = _Shop(monkeypatch, tmp_path, MODEL)
        here.maps = []
        return here

    yield _open
    reset()


def _said(answer: Any) -> str:
    return " ".join(f"{doors._message(answer)} {json.dumps(answer, ensure_ascii=False)}".replace("│", " ").split())


# ---------------------------------------------------------------------------
# From every door that slices a model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", doors.MODEL_DOORS)
def test_a_spool_that_feeds_the_right_nozzle_is_named_sliced_for_and_sent(shop, door):
    here = shop(ON_THE_RIGHT)
    answer = doors._through(here, door, WHITE)
    assert here.maps == [[RIGHT]], _said(answer)
    assert here.sent == [[0]], _said(answer)
    assert here.named() == ["slot A1"], here.questions


@pytest.mark.parametrize("door", doors.MODEL_DOORS)
def test_a_spool_loaded_on_both_sides_prints_from_the_left_as_it_always_did(shop, door):
    """White is in A1 and in B2."""
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    answer = doors._through(here, door, WHITE)
    assert (here.maps, here.sent, here.named()) == ([None], [[5]], ["slot B2"]), _said(answer)


@pytest.mark.parametrize("door", doors.MODEL_DOORS)
def test_a_color_that_only_the_right_side_holds_prints_from_the_right(shop, door):
    """Orange is in A3 and nowhere else."""
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    answer = doors._through(here, door, ORANGE)
    assert (here.maps, here.sent, here.named()) == ([[RIGHT]], [[2]], ["slot A3"]), _said(answer)


@pytest.mark.parametrize("door", ["slice_and_print", "run_quick_print", "run_reslice_and_print"])
def test_the_reply_says_which_nozzle_it_was_sliced_for(shop, door):
    here = shop(ON_THE_RIGHT)
    assert "Sliced for the right nozzle, which slot A1 feeds." in _said(doors._through(here, door, WHITE))


def test_a_plate_from_a_run_of_copies_is_sliced_for_its_spool_too(shop):
    here = shop(ON_THE_RIGHT)
    job = here.queued_copies(WHITE)
    assert (here.maps, here.sent) == ([[RIGHT]], [[0]]), job.error


# ---------------------------------------------------------------------------
# A slot the person names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["run_quick_print", "run_reslice_and_print"])
@pytest.mark.parametrize(("tray", "nozzles"), [(0, [RIGHT]), (5, None)])
def test_a_slot_the_person_names_decides(shop, door, tray, nozzles):
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    answer = here._tool(door, here._slices_to(WHITE), "model_path", ams_mapping=json.dumps([tray]))
    assert (here.maps, here.sent) == ([nozzles], [[tray]]), _said(answer)


def test_a_slot_named_at_the_terminal_decides(shop):
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    answer = here._terminal("slice", str(here._slices_to(WHITE)), "--print-after", "--ams-mapping", "0")
    assert (here.maps, here.sent) == ([[RIGHT]], [[0]]), _said(answer)


@pytest.mark.parametrize("door", ["run_quick_print", "run_reslice_and_print"])
def test_a_print_fed_from_outside_the_units_is_sliced_as_on_any_printer(shop, door):
    here = shop(ON_THE_RIGHT)
    answer = here._tool(door, here._slices_to(WHITE), "model_path", use_ams="false")
    assert here.maps == [None], _said(answer)


# ---------------------------------------------------------------------------
# Several filaments
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("trays", "nozzles"), [
    ([0, 1], [RIGHT, RIGHT]), ([5, 0], [LEFT, RIGHT]), ([0, 4], [RIGHT, LEFT]), ([5, 4], [LEFT, LEFT]),
    ([0, -1, 5], [RIGHT, RIGHT, LEFT]),
])
def test_each_filament_is_sliced_for_the_nozzle_its_spool_feeds(shop, trays, nozzles):
    reading = shop(ON_THE_RIGHT, ON_THE_LEFT).adapter.get_ams_status()
    assert spool_sides.nozzles_to_slice_for(trays, reading, RECORD) == (nozzles, None)


@pytest.mark.parametrize(("colors", "units", "nozzles"), [
    # Both only on the right; one only on the right, and one on both sides.
    ([WHITE, ORANGE], [ON_THE_RIGHT], {0: "right", 1: "right"}),
    ([ORANGE, WHITE], [ON_THE_RIGHT, ON_THE_LEFT], {0: "right", 1: "left"}),
    # Each on both sides: the slicer shares them out.  One loaded nowhere: the start says so.
    ([WHITE, BLACK], [ON_THE_RIGHT, ON_THE_LEFT], {}),
    ([WHITE, doors.BLUE], [ON_THE_RIGHT, ON_THE_LEFT], {}),
])
def test_filaments_are_shared_out_by_where_their_spools_are(shop, colors, units, nozzles):
    reading = shop(*units).adapter.get_ams_status()
    wants = [Filament(color, "PLA") for color in colors]
    assert spool_sides.spools_for(None, None, reading, sliced=False, wants=wants, either=True).nozzles == nozzles


@pytest.mark.parametrize(("units", "colors", "nozzles", "trays"), [
    ([ON_THE_RIGHT], [WHITE, ORANGE], [RIGHT, RIGHT], [0, 2]),
    ([ON_THE_RIGHT, ON_THE_LEFT], [ORANGE, WHITE], [RIGHT, LEFT], [2, 5]),
    ([ON_THE_RIGHT, ON_THE_LEFT], [WHITE, BLACK], None, [5, 4]),
])
def test_a_print_in_two_colors_is_sliced_for_its_spools_and_sent_from_them(shop, tmp_path, units, colors, nozzles, trays):
    here = shop(*units)
    here._slices_to(None)
    here.colors = colors
    parts = []
    for i, color in enumerate(colors):
        cube = tmp_path / f"cube{i}.stl"
        trimesh.creation.box(extents=(20, 20, 4)).export(cube)
        parts.append(ColorPart(str(cube), extruder=i + 1, name=f"part{i}", color=f"#{color}", material="PLA", x=120 + 40 * i, y=150))
    made = compose_multicolor_3mf(parts, output_path=str(tmp_path / "two.3mf"))
    answer = here._tool("run_reslice_and_print", Path(made["output_path"]), "model_path")
    assert (here.maps, here.sent) == ([nozzles], [trays]), _said(answer)


@pytest.mark.parametrize(("fitted", "on_record", "sliced"), [
    ((0.6,), None, False), ((0.4,), None, True), ((0.6,), [{"id": 2, "fitted": True, "diameter_mm": 0.6}], True),
    ((0.4, 0.6), None, True), ((), None, True),
])
def test_a_right_nozzle_of_another_size_than_kiln_has_down_is_said_before_slicing(shop, monkeypatch, fitted, on_record, sliced):
    from kiln import nozzle_size_check

    here = shop(ON_THE_RIGHT)
    monkeypatch.setattr(nozzle_size_check, "_own_setting", lambda _adapter: (SimpleNamespace(by_side={RIGHT: fitted}), None))
    monkeypatch.setattr(slicer_profiles, "nozzle_fit_of", lambda _profile: {"diameter_mm": 0.4, "positions": on_record})
    answer = _said(doors._through(here, "run_quick_print", WHITE))
    assert (here.maps == [[RIGHT]]) is sliced, answer
    if not sliced:
        assert here.sent == [] and (
            "The printer reports a 0.6 mm nozzle on its right side, and Kiln has this printer down for 0.4 mm, so "
            "nothing was sliced. Tell Kiln the size of each nozzle fitted, then slice again."
        ) in answer


def test_a_map_the_person_gives_is_kept(shop):
    here = shop(ON_THE_RIGHT)
    here._tool("run_reslice_and_print", here._slices_to(WHITE), "model_path", filament_map=[LEFT])
    assert here.maps == [[LEFT]]


# ---------------------------------------------------------------------------
# Spools that decide nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("info", [FEEDS_BOTH, ""])
def test_a_unit_that_feeds_both_nozzles_or_does_not_say_changes_no_slice(shop, info):
    here = shop({**ON_THE_RIGHT, "info": info})
    doors._through(here, "run_quick_print", WHITE)
    assert here.maps == [None]


def test_the_spools_of_another_printer_decide_nothing(shop, monkeypatch):
    here = shop(ON_THE_RIGHT)
    model = here._slices_to(WHITE)
    monkeypatch.setattr(spool_sides, "is_for", lambda profile, adapter: False)
    here._tool("run_quick_print", model, "model_path")
    assert here.maps == [None]


def test_an_estimate_is_sliced_as_on_any_printer(shop):
    here = shop(ON_THE_RIGHT)
    answer = here.shop.call("slice_and_estimate", input_path=str(here._slices_to(WHITE)), printer_name=here.printer)
    assert here.maps == [None], _said(answer)


# ---------------------------------------------------------------------------
# A slicer that can't make it
# ---------------------------------------------------------------------------


def _miss(need: str) -> Any:
    return maker_slicer.Miss(slicer="bambu_studio", need=need, have="2.8.1", floor="2.9.0")


@pytest.mark.parametrize("door", ["slice_and_print", "run_quick_print", "run_reslice_and_print"])
@pytest.mark.parametrize(("need", "said"), [
    (maker_slicer.INSTALL, "Bambu Studio. It isn't on this computer, so nothing was sliced. Install it from bambulab.com/"),
    (maker_slicer.UPDATE, "Bambu Studio. The one on this computer is 2.8.1, and Kiln needs 2.9.0 or newer, so nothing was sliced. Update it from bambulab.com/"),
])
def test_a_missing_or_old_slicer_is_said_before_anybody_is_asked(shop, monkeypatch, door, need, said):
    here = shop(ON_THE_RIGHT)
    monkeypatch.setattr(maker_slicer, "ready_for", lambda record: _miss(need))
    answer = _said(doors._through(here, door, WHITE))
    assert (here.maps, here.sent, here.questions) == ([], [], []), answer
    assert f"Slot A1 feeds the right nozzle, and Kiln slices for that nozzle with {said}" in answer
    assert "or put the spool in a slot that feeds the left nozzle." in answer
    assert NEEDS_SLICER_CODE in answer


def test_a_missing_slicer_stops_no_print_the_left_nozzle_can_make(shop, monkeypatch):
    here = shop(ON_THE_RIGHT, ON_THE_LEFT)
    monkeypatch.setattr(maker_slicer, "ready_for", lambda record: _miss(maker_slicer.INSTALL))
    doors._through(here, "run_quick_print", WHITE)
    assert (here.maps, here.sent) == ([None], [[5]])


def test_another_slicer_the_person_named_is_not_swapped_in_silence(shop, monkeypatch):
    if slicer._find_prusaslicer() is None:
        pytest.skip("PrusaSlicer is named here, and it is not installed")
    here = shop(ON_THE_RIGHT)
    prusa = SimpleNamespace(path="/fake/PrusaSlicer", name="prusa-slicer", version="2.9.4")
    monkeypatch.setattr(slicer, "find_slicer", lambda *a, **k: prusa)
    monkeypatch.setattr(maker_slicer, "ready_for", lambda record: None)
    answer = _said(here._tool("run_quick_print", here._slices_to(WHITE), "model_path", slicer="PrusaSlicer"))
    assert (here.maps, here.sent) == ([], []), answer
    assert "This slice was asked for with PrusaSlicer, so nothing was sliced. Let Kiln use Bambu Studio for this one" in answer


# ---------------------------------------------------------------------------
# A sliced file whose nozzle no unit feeds
# ---------------------------------------------------------------------------


def test_a_file_for_the_other_nozzle_is_to_be_sliced_again_through_kiln(shop, tmp_path):
    here = shop(ON_THE_RIGHT)
    here._slices_to(WHITE)
    answer = _said(here.start_print(plate(tmp_path / "one.gcode.3mf", [WHITE], sides=[LEFT])))
    assert here.sent == [] and here.questions == []
    assert "no AMS on this printer feeds the left nozzle" in answer
    assert "or slice the model again through Kiln, which slices it for the right nozzle." in answer
