"""A print file Kiln packages names the printer it is for, and lists the nozzles that printer has.

The plate's record in the file carries the id Bambu Studio gives the model,
for every model Kiln packages a file for.  For a model with a nozzle on each
side the record lists both nozzles and says the print comes out of the left
one.  A model with one nozzle lists one, as before.

Driven through the packager and through the printer connection's own door.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

from kiln.printers import bambu_3mf
from kiln.printers.bambu import _BAMBU_MODEL_FAMILIES
from kiln.printers.bambu_nozzle_plan import LEFT, sides_by_filament, sides_of_file
from tests._approval_bench import gcode as sliced
from tests.test_bambu_one_color_start_by_slot import _adapter

RECORD = "Metadata/slice_info.config"
#: Every model Kiln keeps a start routine for, so packages a file for itself.
PACKAGED = sorted({model for model, _nozzle in bambu_3mf._MODEL_START_GCODE_FILES})
TWO_NOZZLES = {"bambu_x2d": "0 1", "bambu_h2d": "0 0", "bambu_h2d_pro": "0 0", "bambu_h2c": "0 0"}
SERIALS = {"bambu_x2d": "20P00A000000001", "bambu_p2s": "22E00A000000001", "bambu_a1": "03900A000000001"}


def _packaged(tmp_path: Path, model: str, **settings: Any) -> Path:
    out = tmp_path / f"{model}.gcode.3mf"
    bambu_3mf.build_bambu_3mf(
        sliced(), str(out), printer_model=model,
        settings=bambu_3mf.BambuPrintSettings(**settings) if settings else None,
    )
    return out


def _record(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        return zf.read(RECORD).decode("utf-8")


def _said(record: str, key: str) -> str | None:
    found = re.search(rf'<metadata key="{key}" value="([^"]*)"/>', record)
    return found.group(1) if found else None


@pytest.mark.parametrize("model", PACKAGED)
def test_the_file_carries_the_id_of_the_model_it_is_for(tmp_path, model):
    model_id = _said(_record(_packaged(tmp_path, model)), "printer_model_id")

    assert model_id, model
    assert _BAMBU_MODEL_FAMILIES.get(model_id) == model.removeprefix("bambu_"), (model, model_id)


def test_every_model_kiln_packages_a_file_for_has_its_id():
    assert set(PACKAGED) <= set(bambu_3mf._MODEL_IDS), sorted(set(PACKAGED) - set(bambu_3mf._MODEL_IDS))


@pytest.mark.parametrize("model", sorted(TWO_NOZZLES))
def test_a_model_with_a_nozzle_on_each_side_lists_both_and_prints_from_the_left(tmp_path, model):
    path = _packaged(tmp_path, model)
    record = _record(path)

    assert _said(record, "extruder_type") == TWO_NOZZLES[model]
    assert _said(record, "nozzle_volume_type") == "0 0"
    assert _said(record, "nozzle_diameters") == "0.4,0.4"
    assert _said(record, "filament_maps") == "1"
    assert re.findall(r"<nozzle [^>]*>", record) == [
        '<nozzle id="0" extruder_id="1" nozzle_diameter="0.4" volume_type="Standard"/>'
    ]
    assert sides_of_file(str(path), 1) == frozenset({LEFT})
    assert sides_by_filament(str(path), 1) == {0: LEFT}


def test_a_file_in_two_filaments_gives_each_of_them_the_left_nozzle(tmp_path):
    record = _record(_packaged(
        tmp_path, "bambu_x2d", num_filaments=2, filament_colors=["#FFFFFF", "#000000"], filament_types=["PLA", "PLA"],
    ))

    assert _said(record, "filament_maps") == "1 1"


@pytest.mark.parametrize("model", sorted(set(PACKAGED) - set(TWO_NOZZLES)))
def test_a_model_with_one_nozzle_lists_one(tmp_path, model):
    record = _record(_packaged(tmp_path, model))

    assert _said(record, "extruder_type") == "0"
    assert _said(record, "nozzle_volume_type") == "0"
    assert _said(record, "nozzle_diameters") == "0.4"
    assert "<nozzle " not in record


@pytest.mark.parametrize("model, model_id", [("bambu_x2d", "N6"), ("bambu_p2s", "N7"), ("bambu_a1", "N2S")])
def test_the_printer_connection_packages_a_file_for_its_own_model(tmp_path, model, model_id):
    adapter = _adapter({"gcode_state": "IDLE", "print_error": 0}, model=model, serial=SERIALS[model])
    bare = tmp_path / "part.gcode"
    bare.write_text(sliced() + "; nozzle_diameter = 0.4\n")

    record = _record(Path(adapter.wrap_gcode_as_3mf(str(bare))))

    assert _said(record, "printer_model_id") == model_id
