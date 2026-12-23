"""A slice for a printer with two nozzles is handed the filament and printer
settings its record names, as the maker's slicer states them.

Covers :mod:`kiln.maker_slicer` (each value read for the kind of nozzle at
each side, and the sides a filament may be printed from),
:func:`kiln.slicer_orca.settings_to_orca_presets` (what the caller stated
stands, each filament has its own maker's values), and the refusal before
slicing of a filament on a nozzle its maker rules out.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import trimesh

from kiln import maker_slicer as ms
from kiln import slicer, slicer_profiles
from kiln.slicer_orca import settings_to_orca_presets

PRINTER, NAME = "bambu_x2d", "Bambu Lab X2D"
ONE_NOZZLE = "Bambu Lab P1S"
PRESET = f"{NAME} 0.4 nozzle"
BIG, SMALL = "Big Drive", "Small Drive"
#: An example record: the second nozzle is another kind than the first.
RECORD = {
    "kind": "fixed_pair", "stock": 2, "max": 2, "sliced_as": 2,
    "maker_slicer": {
        "name": "bambu_studio",
        "routines": {
            "vendor": "BBL", "preset": NAME + " {nozzle} nozzle", "min_profile_version": "02.00.00.01",
            "keys": ["machine_start_gcode"],
            "several_nozzles": {
                "filament_keys": ["temperature_vitrification", "fan_note", "flow_note", "filament_printable"],
                "machine_keys": ["auxiliary_fan", "park_note", "retraction_length"],
                "filament_variants": ["flow_kind"], "machine_variants": ["drive_side", "drive_kind"],
            },
        },
    },
    "preset_extras": {
        "machine": {
            "drive_side": ["1", "2"], "drive_kind": [BIG, SMALL],
            "retraction_length": ["0.8", "2"],
        },
        "filament": {
            "flow_kind": [BIG, SMALL], "filament_retraction_length": ["nil", "nil"],
        },
        "process": {},
    },
}


def _write(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


@pytest.fixture
def studio(tmp_path, monkeypatch):
    """A slicer laid out the way Bambu Studio keeps its makers' settings."""
    app = tmp_path / "BambuStudio.app" / "Contents"
    binary, profiles = app / "MacOS" / "BambuStudio", app / "Resources" / "profiles"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    machines = {
        PRESET: {
            "printer_model": NAME, "nozzle_diameter": ["0.4", "0.4"],
            "drive_side": ["1", "1", "2"], "drive_kind": [BIG, SMALL, SMALL],
            "machine_start_gcode": "G28", "auxiliary_fan": "1", "park_note": ["5", "6", "7"], "retraction_length": ["9", "9", "9"],
        },
        f"{ONE_NOZZLE} 0.4 nozzle": {"printer_model": ONE_NOZZLE, "nozzle_diameter": ["0.4"]},
    }
    everywhere = [PRESET, f"{ONE_NOZZLE} 0.4 nozzle"]
    each = {"flow_kind": [BIG, "Other Drive", SMALL]}
    filaments = {
        "Generic PLA": {"filament_type": ["PLA"], "temperature_vitrification": ["45"],
                        "fan_note": ["10", "20", "30"], "filament_printable": ["3"], **each},
        "Generic TPU": {"filament_type": ["TPU"], "temperature_vitrification": ["30"],
                        "flow_note": ["1", "2", "3"], "filament_printable": ["1"], **each},
        "Bambu TPU 95A HF": {"filament_type": ["TPU"], "filament_printable": ["3"], **each},
    }
    for kind, bodies in (("machine", machines), ("filament", filaments)):
        for name, body in bodies.items():
            extra = {"compatible_printers": everywhere, "textured_plate_temp": ["60"]} if kind == "filament" else {}
            _write(profiles / "BBL" / kind / f"{name}.json", {
                "name": name, "instantiation": "true", "printer_variant": "0.4", **extra, **body,
            })
    for name in (NAME, ONE_NOZZLE):
        _write(profiles / "BBL" / "machine" / f"{name}.json", {"name": name, "default_bed_type": "Textured PEI Plate"})
    _write(profiles / "BBL.json", {
        "name": "Bambu Lab", "version": "02.00.00.01",
        "machine_model_list": [{"name": n, "sub_path": f"machine/{n}.json"} for n in (NAME, ONE_NOZZLE)],
        "machine_list": [{"name": n, "sub_path": f"machine/{n}.json"} for n in machines],
        "filament_list": [{"name": n, "sub_path": f"filament/{n}.json"} for n in filaments],
    })
    info = slicer.SlicerInfo(path=str(binary), name="bambustudio", version="02.09.02.65")
    monkeypatch.setattr(ms, "_find", lambda slicer_id: info if slicer_id == "bambu_studio" else None)
    monkeypatch.setattr(slicer, "find_slicer", lambda *a, **k: info)
    return info


@pytest.fixture
def profile(tmp_path):
    """The settings file of a slice for the printer above."""
    path = tmp_path / "p.ini"
    path.write_text(slicer_profiles._with_nozzles(
        f"{slicer_profiles._KILN_HEADER}{PRINTER}\n{slicer_profiles._PRINTER_LINE}{PRINTER}\n"
        "nozzle_diameter = 0.4\nbed_shape = 0x0,256x0,256x256,0x256\nmax_print_height = 256\n", RECORD,
    ))
    return str(path)


def _maker(kind: str) -> ms.MakerFilament:
    return ms.maker_filament(kind, NAME, keys=ms.several_nozzle_filament_keys(RECORD, "bambu_studio"))


class TestWhatIsRead:
    def test_each_side_gets_the_value_for_its_kind_of_nozzle(self, studio):
        facts = ms.at_nozzles(_maker("PLA").facts, RECORD)
        assert facts == {"temperature_vitrification": ["45"], "fan_note": ["10", "30"], "filament_printable": ["3"]}

    def test_a_setting_with_no_value_for_a_side_is_left_out(self, studio):
        other = {**RECORD, "preset_extras": {"filament": {"flow_kind": [BIG, "Unknown"]}}}
        assert "fan_note" not in ms.at_nozzles(_maker("PLA").facts, other)

    def test_the_printers_settings_are_read_by_side_and_kind(self, studio, profile):
        facts = ms.several_nozzle_machine_facts(RECORD, studio, profile=profile)
        assert (facts["auxiliary_fan"], facts["park_note"]) == ("1", ["5", "7"])

    @pytest.mark.parametrize("routines", [{}, {"several_nozzles": None}, {"keys": ["machine_start_gcode"]}])
    def test_a_record_that_names_nothing_asks_for_nothing(self, studio, profile, routines):
        bare = {**RECORD, "maker_slicer": {"name": "bambu_studio", "routines": routines}}
        assert ms.several_nozzle_filament_keys(bare, "bambu_studio") == ()
        assert ms.several_nozzle_machine_facts(bare, studio, profile=profile) == {}

    @pytest.mark.parametrize("missing", ["filament_variants", "machine_variants"])
    def test_a_record_that_does_not_say_what_values_are_kept_for_asks_for_nothing(self, studio, profile, missing):
        named = RECORD["maker_slicer"]["routines"]["several_nozzles"]
        routines = {**RECORD["maker_slicer"]["routines"],
                    "several_nozzles": {key: value for key, value in named.items() if key != missing}}
        bare = {**RECORD, "maker_slicer": {"name": "bambu_studio", "routines": routines}}
        assert ms.several_nozzle_filament_keys(bare, "bambu_studio") == ()
        assert ms.several_nozzle_machine_facts(bare, studio, profile=profile) == {}

    def test_another_slicer_is_asked_for_nothing(self, studio):
        assert ms.several_nozzle_filament_keys(RECORD, "orcaslicer") == ()


class TestTheSidesThatPrintAFilament:
    @pytest.mark.parametrize(("filament", "sides"), [
        ("PLA", ("left", "right")), ("TPU", ("left",)), ("Bambu TPU 95A HF", ("left", "right")), ("PEEK", ()), ("", ()),
    ])
    def test_are_the_makers_own(self, studio, filament, sides):
        assert ms.sides_that_print(filament, PRINTER) == sides

    def test_a_printer_with_one_nozzle_has_none(self, studio):
        assert ms.maker_filament("PLA", ONE_NOZZLE, keys=(ms.PRINTED_FROM,)).facts
        assert ms.sides_that_print("PLA", "bambu_p1s") == ()

    def test_with_no_such_slicer_nothing_is_known(self, monkeypatch):
        monkeypatch.setattr(ms, "_find", lambda slicer_id: None)
        assert ms.sides_that_print("TPU", PRINTER) == ()


def _presets(settings: dict | None = None, *, kinds=("PLA",), stated=(), **kw):
    makers = [SimpleNamespace(plates={}, facts=ms.at_nozzles(_maker(kind).facts, RECORD)) for kind in kinds]
    colors = ["#FF0000", "#00FF00"][: len(kinds)] if len(kinds) > 1 else None
    return settings_to_orca_presets(
        {"nozzle_diameter": "0.4", "temperature": "220", **(settings or {})}, name="t", nozzles=RECORD, makers=makers,
        filament_colors=colors, stated=stated, **kw,
    )


class TestWhatTheSlicerIsHanded:
    def test_the_makers_values(self, studio):
        handed = _presets().filament
        assert handed["temperature_vitrification"] == ["45"]
        assert handed["fan_note"] == ["10", "30"]

    def test_each_filament_has_its_own_makers_and_none_of_anothers(self, studio):
        pla, tpu = _presets(kinds=("PLA", "TPU")).filaments
        assert (pla["temperature_vitrification"], tpu["temperature_vitrification"]) == (["45"], ["30"])
        assert ("fan_note" in pla, "fan_note" in tpu) == (True, False)
        assert ("flow_note" in pla, "flow_note" in tpu) == (False, True)

    def test_what_the_caller_states_stands(self, studio):
        for one in (_presets({"temperature_vitrification": "50"}).filament,
                    *_presets({"temperature_vitrification": "50"}, kinds=("PLA", "TPU")).filaments):
            assert one["temperature_vitrification"] == ["50"]

    def test_the_records_own_value_stands_over_the_makers_for_the_printer(self, studio, profile):
        facts = ms.several_nozzle_machine_facts(RECORD, studio, profile=profile)
        machine = _presets(machine_facts=facts).machine
        assert machine["retraction_length"] == ["0.8", "2"]
        assert machine["park_note"] == ["5", "7"]

    def test_a_pull_back_the_caller_states_is_used_at_both_nozzles(self, studio):
        machine = _presets({"retract_length": "1.5"}, stated=("retract_length",)).machine
        assert set(machine["retraction_length"]) == {"1.5"}


class TestTheRefusal:
    @pytest.fixture
    def cut(self, studio, profile, monkeypatch, tmp_path):
        monkeypatch.setattr(slicer_profiles, "printer_nozzles", lambda *a, **k: RECORD)
        model = tmp_path / "part.stl"
        part = trimesh.creation.box((20, 20, 10))
        part.apply_translation((128, 128, 5))
        part.export(model)

        class Reached(Exception):
            """The slicer would have run."""

        def ran(*_a, **_k):
            raise Reached

        monkeypatch.setattr(slicer, "_slice_with_orca", ran)

        def cut(material, nozzle):
            slicer.slice_file(str(model), output_dir=str(tmp_path), profile=profile, material=material,
                              filament_map=[nozzle])

        cut.reached = Reached
        return cut

    def test_a_filament_its_maker_rules_out_there_is_not_sliced(self, cut):
        with pytest.raises(slicer.FilamentNotForNozzleError) as refused:
            cut("TPU", 2)
        assert refused.value.code == "FILAMENT_NOT_FOR_NOZZLE"
        said = str(refused.value)
        assert "says TPU can't be printed from the Bambu Lab X2D's right nozzle, so nothing was sliced" in said
        assert "Put it in a slot that feeds the left one" in said

    @pytest.mark.parametrize(("material", "nozzle"), [("TPU", 1), ("PLA", 2)])
    def test_one_it_allows_goes_on_to_the_slicer(self, cut, material, nozzle):
        with pytest.raises(cut.reached):
            cut(material, nozzle)


class TestAHeatPastThePrinter:
    def test_is_not_handed_over(self):
        facts = {"filament_flush_temp": ["900"], "nozzle_temperature_range_high": ["900"], "fan_note": ["900"]}
        assert slicer._within_limits(PRINTER, facts) == {"fan_note": ["900"]}
        fine = {"filament_flush_temp": ["230"], "nozzle_temperature_range_high": ["240"]}
        assert slicer._within_limits(PRINTER, fine) == fine


_REAL = Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")


@pytest.mark.skipif(not _REAL.exists() and not shutil.which("BambuStudio"), reason="Bambu Studio is not installed")
def test_the_installed_slicer_says_which_sides_print_a_soft_filament():
    assert ms.sides_that_print("TPU", PRINTER) == ("left",)
    assert ms.sides_that_print("PLA", PRINTER) == ("left", "right")
