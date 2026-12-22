"""A stated lift, wipe and flat-top pattern reach every slicer of the Orca family.

The presets themselves; what each slicer then writes into its file is judged
in ``test_slicer_speed_coverage.py`` (``TestEverySlicerLiftsOverWhatItFinished``).
"""

from __future__ import annotations

import pytest

from kiln.slicer_orca import in_prusaslicer_spelling, ini_to_settings, settings_to_orca_presets
from kiln.slicer_profiles import resolve_slicer_profile

LIFTED = {"retract_lift": "0.4", "max_print_height": "256"}


def _machine(**settings: str) -> dict:
    return settings_to_orca_presets({**LIFTED, **settings}).machine


def _process(**settings: str) -> dict:
    return settings_to_orca_presets({**LIFTED, **settings}).process


class TestTheLiftHasACeiling:
    """``0`` is every layer in PrusaSlicer and no layer in Bambu Studio, so
    the presets never carry it."""

    @pytest.mark.parametrize("stated", [{}, {"retract_lift_below": "0"}, {"retract_lift_below": "0,0"}])
    def test_no_ceiling_is_every_layer_the_printer_reaches(self, stated: dict[str, str]) -> None:
        assert _machine(**stated)["retract_lift_below"] == ["255.6"]

    def test_a_stated_ceiling_stands(self) -> None:
        assert _machine(retract_lift_below="249")["retract_lift_below"] == ["249"]

    def test_a_lift_never_goes_past_the_printers_height(self) -> None:
        assert _machine(retract_lift_below="339")["retract_lift_below"] == ["255.6"]

    def test_lift_is_disabled_if_it_cannot_fit(self) -> None:
        assert _machine(max_print_height="0.4")["z_hop"] == ["0"]

    def test_with_no_height_stated_every_layer_still_lifts(self) -> None:
        machine = settings_to_orca_presets({"retract_lift": "0.4"}).machine
        assert float(machine["retract_lift_below"][0]) > 5000

    def test_a_lift_stated_in_orcas_spelling_has_one_too(self) -> None:
        machine = settings_to_orca_presets({"z_hop": "0.4", "max_print_height": "256"}).machine
        assert machine["z_hop"] == ["0.4"] and machine["retract_lift_below"] == ["255.6"]

    @pytest.mark.parametrize("none", [{}, {"retract_lift": "0"}])
    def test_settings_that_ask_for_no_lift_get_none(self, none: dict[str, str]) -> None:
        machine = settings_to_orca_presets({"max_print_height": "256", **none}).machine
        assert "retract_lift_below" not in machine and "retract_when_changing_layer" not in machine

    def test_the_generic_profile_lifts_and_has_a_ceiling(self) -> None:
        settings = ini_to_settings(resolve_slicer_profile("default"))
        assert float(settings["retract_lift"]) > 0
        assert float(settings_to_orca_presets(settings).machine["retract_lift_below"][0]) > 0


class TestBetweenLayersAndMoves:
    def test_a_lift_is_one_between_layers_too(self) -> None:
        assert _machine()["retract_when_changing_layer"] == ["1"]

    def test_unless_the_settings_say_otherwise(self) -> None:
        assert _machine(retract_layer_change="0")["retract_when_changing_layer"] == ["0"]

    def test_the_shortest_move_retracted_for_crosses(self) -> None:
        assert _machine(retract_before_travel="1")["retraction_minimum_travel"] == ["1"]
        assert "retraction_minimum_travel" not in _machine()

    def test_the_kind_of_lift_crosses_as_written(self) -> None:
        assert _machine(z_hop_types="Auto Lift")["z_hop_types"] == ["Auto Lift"]


class TestTheWipe:
    def test_a_wipe_length_is_a_wipe(self) -> None:
        machine = _machine(wipe_distance="2", retract_before_wipe="0%")
        assert machine["wipe"] == ["1"] and machine["wipe_distance"] == ["2"]
        assert machine["retract_before_wipe"] == ["0%"]

    def test_a_wipe_stated_off_stays_off(self) -> None:
        assert _machine(wipe_distance="2", wipe="0")["wipe"] == ["0"]

    def test_none_is_asked_for_by_itself(self) -> None:
        assert "wipe" not in _machine()


class TestTheFaces:
    def test_unstated_faces_are_laid_one_way(self) -> None:
        process = _process()
        assert process["top_surface_pattern"] == "monotonicline"
        assert process["bottom_surface_pattern"] == "monotonic"

    @pytest.mark.parametrize(
        ("stated", "written"),
        [
            ("monotoniclines", "monotonicline"), ("monotonic", "monotonic"),
            ("rectilinear", "zig-zag"), ("concentric", "concentric"),
        ],
    )
    def test_a_stated_pattern_is_written_as_orca_spells_it(self, stated: str, written: str) -> None:
        process = _process(top_fill_pattern=stated, bottom_fill_pattern=stated)
        assert process["top_surface_pattern"] == process["bottom_surface_pattern"] == written

    def test_orcas_spelling_reaches_prusaslicer_as_its_own(self) -> None:
        spelled = in_prusaslicer_spelling({"top_surface_pattern": "monotonicline", "bottom_surface_pattern": "zig-zag"})
        assert spelled == {"top_fill_pattern": "monotoniclines", "bottom_fill_pattern": "rectilinear"}


def test_two_nozzles_each_get_the_lift_and_the_wipe() -> None:
    machine = settings_to_orca_presets(
        {**LIFTED, "z_hop_types": "Auto Lift", "wipe_distance": "2", "retract_before_wipe": "0%"},
        nozzles={"sliced_as": 2, "positions": [{}, {}]},
    ).machine
    for key in ("z_hop", "z_hop_types", "retract_lift_below", "wipe", "wipe_distance", "retract_when_changing_layer"):
        assert len(machine[key]) == 2, key
