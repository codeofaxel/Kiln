"""The Bambu Lab H3C is cataloged, on every roster and by every identifier.

The H3C is a nine-tool changer.  Kiln reaches it through the existing Bambu
connection, and its maker's slicer writes its print files whole.  The printer
changes its own tools, so a tool changer never reads as one Kiln drives.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from kiln import _pro_catalog_bridge as records
from kiln.cli.printer_model_prompt import suggest_bambu_model
from kiln.motion_facts import motion_facts_for
from kiln.multi_material import KILN_DRIVEN_CHANGERS
from kiln.printer_profile_ids import map_printer_hint_to_profile_id
from kiln.printers import print_gate
from kiln.printers.bambu import _BAMBU_MODEL_FAMILIES
from kiln.printers.bambu_3mf import (
    KILN_COLOR_CHANGE_NOTE,
    OWN_START_FROM_MAKER_SLICER,
    NoOwnSequenceError,
    build_bambu_3mf,
    flush_station_for,
    holds_own_sequences,
)
from kiln.served_answer import Miss

DATA = Path(__file__).resolve().parents[1] / "src" / "kiln" / "data"

ROSTER_FILES = {
    "printer_profiles": DATA / "design_knowledge" / "printer_profiles.json",
    "safety_profiles": DATA / "safety_profiles.json",
    "printer_intelligence": DATA / "printer_intelligence.json",
    "slicer_profiles": DATA / "slicer_profiles.json",
}


def _body(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw.get("profiles", raw.get("printers", raw))


@pytest.mark.parametrize("roster", sorted(ROSTER_FILES))
def test_every_roster_file_carries_the_h3c(roster: str):
    assert "bambu_h3c" in _body(ROSTER_FILES[roster])
    assert _body(ROSTER_FILES[roster])["bambu_h3c"]["display_name"] == "Bambu Lab H3C"


@pytest.mark.parametrize(
    "hint",
    ["h3c", "H3C", "bambu h3c", "Bambu Lab H3C", "h3c combo"],
)
def test_the_h3c_names_resolve_to_its_row(hint: str):
    assert map_printer_hint_to_profile_id(hint) == "bambu_h3c"


def test_the_h3c_is_not_mistaken_for_its_siblings():
    assert map_printer_hint_to_profile_id("h2c") == "bambu_h2c"
    assert map_printer_hint_to_profile_id("a2l") == "bambu_a2l"


def test_the_h3c_is_found_by_serial_prefix_model_id_and_name():
    assert suggest_bambu_model("32X00A000000001") == "bambu_h3c"
    assert _BAMBU_MODEL_FAMILIES["32X"] == "h3c"
    assert _BAMBU_MODEL_FAMILIES["N10"] == "h3c"
    assert _BAMBU_MODEL_FAMILIES["Bambu Lab H3C"] == "h3c"


def test_the_h3c_motion_block_leaves_the_unstated_cells_unknown():
    facts = motion_facts_for("bambu_h3c")
    assert facts is not None
    assert facts.z_carrier == "bed" and facts.xy_layout == "corexy"
    assert facts.firmware_family == "bambu"
    assert facts.park_position_mm is None
    assert facts.purge_wipe_station is None
    assert facts.z_travel_limit_mm is None


def test_the_h3c_rated_bed_is_the_slicers_printable_area():
    row = _body(ROSTER_FILES["printer_intelligence"])["bambu_h3c"]
    assert row["rated_build_volume_mm"] == [330, 320, 325]


def test_kiln_does_not_drive_the_tool_changer():
    assert "tool_changer" not in KILN_DRIVEN_CHANGERS


class TestTheMakersSlicerWritesItsStartAndEnd:
    """Kiln holds no start or end of the H3C's own: its maker's slicer writes
    both into the file with the slice, and no sibling's is used in their place."""

    def test_kiln_holds_none_of_its_own(self):
        assert holds_own_sequences("bambu_h3c") is False
        assert "bambu_h3c" in OWN_START_FROM_MAKER_SLICER

    def test_a_package_of_kilns_own_is_refused(self, tmp_path):
        out = tmp_path / "o.3mf"
        with pytest.raises(NoOwnSequenceError) as refused:
            build_bambu_3mf(";LAYER_CHANGE\n;Z:0.2\nG1 Z0.2\nG1 X10 Y10 E1\n", str(out), printer_model="bambu_h3c")
        assert refused.value.code == "NO_OWN_START_SEQUENCE"
        assert not out.exists()


@pytest.mark.parametrize("printer_id", sorted(OWN_START_FROM_MAKER_SLICER))
class TestTheRefusalSaysWhatToDoFirst:
    """A print Kiln cannot package is refused with the step that gets one:
    this printer's record when Kiln has none, its maker's slicer otherwise."""

    @pytest.fixture(autouse=True)
    def _no_record_here(self, tmp_path, monkeypatch):
        monkeypatch.setattr(records, "available", lambda: False)
        monkeypatch.setattr(records, "KEEP_DIR", tmp_path / "kept")

    @staticmethod
    def _refusal(printer_id: str, out: Path) -> str:
        with pytest.raises(NoOwnSequenceError) as refused:
            build_bambu_3mf(";LAYER_CHANGE\n;Z:0.2\nG1 Z0.2\nG1 X10 Y10 E1\n", str(out), printer_model=printer_id)
        assert not out.exists()
        return str(refused.value)

    @pytest.mark.parametrize(
        ("cause", "first"),
        [
            ("signed_out", "sign in and slice the part again (a free account is enough)."),
            ("offline", "reconnect to the internet and slice the part again."),
            ("unanswered", "wait a minute and slice the part again."),
        ],
    )
    def test_a_record_kiln_could_not_get_comes_first(self, printer_id, cause, first, tmp_path, monkeypatch):
        monkeypatch.setattr(records, "_served", lambda _key: (None, Miss(cause)))
        assert records.printer_record(printer_id) is None
        said = self._refusal(printer_id, tmp_path / "o.3mf")
        assert "Kiln can't get this printer's record right now" in said and first in said
        assert said.index(first) < said.index("Bambu Studio installed and up to date")

    def test_a_record_kept_here_is_not_called_missing(self, printer_id, tmp_path, monkeypatch):
        records._keep(printer_id, {"printer_id": printer_id, **{block: {} for block in records.REQUIRED_BLOCKS}})
        monkeypatch.setitem(records._last_miss, printer_id, Miss("offline"))
        said = self._refusal(printer_id, tmp_path / "o.3mf")
        assert "record" not in said and "Slice the part again with Bambu Studio installed and up to date" in said


class _Declared:
    """A printer set up as one model."""

    def __init__(self, model: str) -> None:
        self._model = model

    def declared_printer_model(self) -> str:
        return self._model


@pytest.mark.parametrize("printer_id", sorted(OWN_START_FROM_MAKER_SLICER))
class TestNoOtherPrintersColorChange:
    """A printer whose maker's slicer writes its files has no waste chute on
    record: its head is never sent to another printer's."""

    def test_no_chute_is_on_record_for_it(self, printer_id):
        assert flush_station_for(printer_id) is None

    def test_a_file_that_purges_at_another_printers_chute_is_refused(self, printer_id, tmp_path):
        path = tmp_path / "two.gcode.3mf"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.gcode", f"G28\nM620 S1A {KILN_COLOR_CHANGE_NOTE} 1\nG1 X-48.2 F3000\nM621 S1A\n",
            )
        refused = print_gate._chute_verdict(_Declared(printer_id), str(path), path.name)
        assert refused is not None and refused["code"] == print_gate.CHUTE_MISMATCH_CODE
        assert print_gate._chute_verdict(_Declared("bambu_a1"), str(path), path.name) is None


class TestAnElsifChain:
    """At most one branch of an if / elsif / else chain is written."""

    @pytest.mark.parametrize(("z", "kept"), [(1, "A"), (5, "B"), (9, "C")])
    def test_one_branch_runs(self, z, kept):
        from kiln.printers.bambu_3mf import _expand_end_template

        template = "{if z < 3}\nA\n{elsif z < 7}\nB\n{else}\nC\n{endif}"
        lines = [line for line in _expand_end_template(template, {"z": z}).split("\n") if line]
        assert lines == [kept]

    def test_an_elsif_with_no_if_is_refused(self):
        from kiln.printers.bambu_3mf import _expand_end_template

        with pytest.raises(ValueError, match="elsif"):
            _expand_end_template("{elsif z < 7}\nB\n{endif}", {"z": 1})
