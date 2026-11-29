"""A bed size an agent types never replaces the bed of the person's printer.

Each tool with a fit verdict takes its bed from
:func:`kiln.assumed_bed.assumed_bed`: a printer on record for this person,
else a printer model named, else a size the caller typed, else nothing.
These tests call the registered tools: a printer on record with a 256 mm
bed, a 336 mm part, and a typed 350 mm bed.  No door may call that part a
fit, and each names the real printer's bed.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

import pytest

from kiln.printer_model_resolver import invalidate_cache
from tests import _real_exports as rx

#: A printer in the bundled catalogue with a 256 mm bed.
ON_RECORD_MODEL = "bambu_a1"
ON_RECORD_NAME = "bench"
#: A catalogue model with a 350 mm wide bed, for the named-other-model case.
BIG_MODEL = "voron_2_4_350"
TYPED = 350.0


def _big_bed() -> tuple[float, float, float]:
    """The catalogue's own bed for ``BIG_MODEL``."""
    from kiln.printers.bed_fit import get_build_volume

    bed = get_build_volume(BIG_MODEL)
    assert bed is not None and bed[0] == bed[1] == 350.0
    return tuple(float(v) for v in bed)


def _box_stl(path: Path, x: float, y: float, z: float) -> str:
    v = [(0, 0, 0), (x, 0, 0), (x, y, 0), (0, y, 0), (0, 0, z), (x, 0, z), (x, y, z), (0, y, z)]
    f = [(0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80)
        fh.write(struct.pack("<I", len(f)))
        for tri in f:
            fh.write(struct.pack("<3f", 0.0, 0.0, 0.0))
            for idx in tri:
                fh.write(struct.pack("<3f", *v[idx]))
            fh.write(b"\0\0")
    return str(path)


def _install(tmp_path, monkeypatch, text: str | None) -> None:
    cfg = tmp_path / "config.yaml"
    if text is not None:
        cfg.write_text(text)
    monkeypatch.setattr("kiln.printer_model_resolver._CONFIG_PATH", cfg)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: cfg)
    # No printer registered in this process: the setup file is the record.
    monkeypatch.setattr("kiln.which_printer.known_machines", lambda: [])
    invalidate_cache()


@pytest.fixture()
def printer_on_record(tmp_path, monkeypatch):
    """An install whose one printer is a 256 mm machine."""
    _install(
        tmp_path, monkeypatch,
        f"active_printer: {ON_RECORD_NAME}\nprinters:\n  {ON_RECORD_NAME}:\n    type: octoprint\n"
        f"    host: http://127.0.0.1:9\n    api_key: k\n    printer_model: {ON_RECORD_MODEL}\n",
    )
    yield
    invalidate_cache()


@pytest.fixture()
def no_printer(tmp_path, monkeypatch):
    _install(tmp_path, monkeypatch, None)
    yield
    invalidate_cache()


@pytest.fixture()
def big_part(tmp_path) -> str:
    """336 x 100 x 50 mm: too big for 256, small enough for 350."""
    return _box_stl(tmp_path / "big.stl", 336.0, 100.0, 50.0)


@pytest.fixture()
def small_part(tmp_path) -> str:
    """100 x 100 x 50 mm: fits 256."""
    return _box_stl(tmp_path / "small.stl", 100.0, 100.0, 50.0)


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    from kiln import server

    with rx.without_kiln_pro():
        return rx.call(server.mcp, name, args)


# Each door that returns a fit verdict: how to call it with a typed 350 mm
# bed, and how to read "the part fits" from its reply.
def _printability(part: str) -> dict:
    return _call("analyze_printability", {
        "file_path": part, "build_volume_x": TYPED, "build_volume_y": TYPED, "build_volume_z": TYPED,
    })


def _readiness(part: str) -> dict:
    return _call("check_print_readiness", {
        "file_path": part, "bed_x_mm": TYPED, "bed_y_mm": TYPED, "bed_z_mm": TYPED,
    })


def _prepare(part: str) -> dict:
    return _call("validate_and_prepare_mesh", {
        "file_path": part, "build_volume_x": TYPED, "build_volume_y": TYPED, "build_volume_z": TYPED,
    })


def _audit(part: str) -> dict:
    return _call("audit_original_design", {
        "file_path": part, "requirements": "a long bar",
        "build_volume_x": TYPED, "build_volume_y": TYPED, "build_volume_z": TYPED,
    })


def _scale(part: str) -> dict:
    return _call("scale_mesh_to_fit", {
        "file_path": part, "max_x_mm": TYPED, "max_y_mm": TYPED, "max_z_mm": TYPED,
        "output_path": part + ".scaled.stl",
    })


def _arrange(part: str) -> dict:
    return _call("arrange_parts_on_plate", {
        "file_paths": json.dumps([part]), "plate_width_mm": TYPED, "plate_depth_mm": TYPED,
    })


def _auto_arrange(part: str) -> dict:
    return _call("auto_arrange_parts_on_plate", {
        "part_specs": [{"stl_path": part, "extruder": 1}], "plate_width": TYPED, "plate_depth": TYPED,
    })


def _compose(part: str) -> dict:
    return _call("compose_multicolor_3mf", {
        "parts": [{"stl_path": part, "extruder": 1}], "plate_width": TYPED, "plate_depth": TYPED,
        "output_path": part + ".3mf",
    })


DOORS = {
    # door: (call, does the reply say the part fits?)
    "analyze_printability": (_printability, lambda r: r["report"]["printable"] is True),
    "check_print_readiness": (_readiness, lambda r: r["can_print"] is True),
    "validate_and_prepare_mesh": (_prepare, lambda r: r["passed"] is True),
    "audit_original_design": (_audit, lambda r: r["ready_for_print"] is True),
    "scale_mesh_to_fit": (_scale, lambda r: r.get("already_fits") is True),
    "arrange_parts_on_plate": (_arrange, lambda r: not r.get("overflow_parts")),
    "auto_arrange_parts_on_plate": (_auto_arrange, lambda r: r.get("fits_bed") is True),
    "compose_multicolor_3mf": (_compose, lambda r: r.get("fits_bed") is True),
}


@pytest.mark.parametrize("door", sorted(DOORS))
def test_a_typed_bed_never_makes_a_part_too_big_for_the_printer_fit(door, printer_on_record, big_part):
    call, fits = DOORS[door]
    reply = call(big_part)

    assert "_raised" not in reply, reply
    assert fits(reply) is False, (door, reply)
    used = reply["bed_used"]
    assert used["source"] == "printer" and used["printer"] == ON_RECORD_NAME, used
    assert used["bed_mm"][:2] == [256.0, 256.0], used
    assert "256" in used["note"] and ON_RECORD_NAME in used["note"]


@pytest.mark.parametrize("door", sorted(DOORS))
def test_with_no_printer_on_record_a_typed_bed_is_honoured_and_said_as_typed(door, no_printer, big_part):
    call, fits = DOORS[door]
    reply = call(big_part)

    assert "_raised" not in reply, reply
    assert fits(reply) is True, (door, reply)
    used = reply["bed_used"]
    assert used["source"] == "stated" and used["bed_mm"][:2] == [TYPED, TYPED], used
    assert "not a printer Kiln read" in used["note"]


@pytest.mark.parametrize("door", sorted(DOORS))
def test_a_part_that_fits_the_printer_on_record_still_fits(door, printer_on_record, small_part):
    call, fits = DOORS[door]
    reply = call(small_part)

    assert "_raised" not in reply, reply
    assert fits(reply) is True, (door, reply)
    assert reply["bed_used"]["source"] == "printer"


def test_the_printability_message_names_the_real_bed_and_the_typed_size(printer_on_record, big_part):
    reply = _printability(big_part)

    assert "your printer bench" in reply["message"] and "256 x 256 x 256 mm" in reply["message"]
    assert "The size you gave, 350 x 350 x 350 mm, is not the bed of your printer bench" in reply["message"]


def test_a_named_other_model_is_answered_for_and_the_printer_on_record_is_said_first(printer_on_record, big_part):
    reply = _call("analyze_printability", {"file_path": big_part, "printer_id": BIG_MODEL})

    assert reply["bed_used"]["source"] == "named_model"
    assert reply["bed_used"]["bed_mm"] == list(_big_bed())
    assert reply["bed_used"]["your_printer"] == {"printer": ON_RECORD_NAME, "bed_mm": [256.0, 256.0, 256.0], "fits": False}
    assert reply["message"].startswith("This part does not fit your printer bench")
    assert "not a printer Kiln has on record for you" in reply["message"]


# The ladder itself, rung by rung.


def test_rung_a_the_printer_on_record(printer_on_record):
    from kiln.assumed_bed import assumed_bed

    bed = assumed_bed(None, stated=(TYPED, TYPED, TYPED))
    assert (bed.source, bed.printer, bed.volume) == ("printer", ON_RECORD_NAME, (256.0, 256.0, 256.0))
    named = assumed_bed(ON_RECORD_NAME, stated=(TYPED, TYPED, TYPED))
    assert (named.source, named.volume) == ("printer", (256.0, 256.0, 256.0))


def test_rung_b_a_model_named_is_never_called_the_persons_printer(no_printer):
    from kiln.assumed_bed import assumed_bed

    bed = assumed_bed(BIG_MODEL, stated=(100.0, 100.0, 100.0))
    assert (bed.source, bed.volume, bed.own) == ("named_model", _big_bed(), None)
    assert "your printer" not in bed.sentence()


def test_rung_c_a_typed_size_with_no_printer(no_printer):
    from kiln.assumed_bed import assumed_bed

    bed = assumed_bed(None, stated=(TYPED, TYPED, TYPED))
    assert (bed.source, bed.volume) == ("stated", (TYPED, TYPED, TYPED))
    assert "not a printer Kiln read" in bed.sentence()


def test_rung_d_nothing_is_not_checked_and_never_256(no_printer):
    from kiln.assumed_bed import assumed_bed

    bed = assumed_bed(None)
    assert (bed.checked, bed.source) == (False, "none")
    assert "256" not in bed.sentence() and "no printer" in bed.sentence()
    laid_out = assumed_bed(None, default=(256.0, 256.0))
    assert laid_out.source == "default" and "nobody chose" in laid_out.sentence()


def test_a_layout_tool_may_aim_smaller_than_the_printer_but_never_bigger(printer_on_record):
    from kiln.assumed_bed import assumed_bed

    smaller = assumed_bed(None, stated=(100.0, 300.0, 50.0), typed_may_shrink=True)
    assert smaller.volume == (100.0, 256.0, 50.0) and smaller.source == "printer"
    bigger = assumed_bed(None, stated=(TYPED, TYPED, TYPED), typed_may_shrink=True)
    assert bigger.volume == (256.0, 256.0, 256.0)


def test_on_kilns_servers_the_callers_printer_is_the_bed(tmp_path, monkeypatch):
    monkeypatch.setattr("kiln.printer_model_resolver._CONFIG_PATH", tmp_path / "config.yaml")
    invalidate_cache()
    from kiln import callers_printers
    from kiln.assumed_bed import assumed_bed
    from kiln.runtime_env import hosted_multitenant

    facts = {"printers": [{"name": "shop", "model": ON_RECORD_MODEL, "is_default": True}]}
    with hosted_multitenant(True), callers_printers.serving(facts):
        bed = assumed_bed(None, stated=(TYPED, TYPED, TYPED))
    assert (bed.source, bed.printer, bed.volume) == ("printer", "shop", (256.0, 256.0, 256.0))


def test_on_kilns_servers_with_no_printer_sent_a_typed_size_is_said_as_typed(tmp_path, monkeypatch):
    from kiln.assumed_bed import assumed_bed
    from kiln.runtime_env import hosted_multitenant

    # The server's own setup file names a printer; on the server it is nobody's.
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"active_printer: x\nprinters:\n  x:\n    type: octoprint\n    printer_model: {ON_RECORD_MODEL}\n")
    monkeypatch.setattr("kiln.printer_model_resolver._CONFIG_PATH", cfg)
    invalidate_cache()
    with hosted_multitenant(True):
        bed = assumed_bed(None, stated=(TYPED, TYPED, TYPED))
    invalidate_cache()
    assert bed.source == "stated"


# Centring on the bed.


def _center(part: str, **bed: float) -> dict:
    return _call("center_model_on_bed", {"file_path": part, "output_path": part + ".centred.stl", **bed})


def test_centring_uses_the_printer_on_record_not_a_typed_bed(printer_on_record, small_part):
    reply = _center(small_part, bed_x_mm=TYPED, bed_y_mm=TYPED)

    assert reply["success"] is True, reply
    assert reply["new_center_mm"] == {"x": 128.0, "y": 128.0}, reply
    used = reply["bed_used"]
    assert used["source"] == "printer" and used["printer"] == ON_RECORD_NAME, used


def test_centring_with_no_printer_takes_the_typed_bed_said_as_typed(no_printer, small_part):
    reply = _center(small_part, bed_x_mm=300.0, bed_y_mm=200.0)

    assert reply["new_center_mm"] == {"x": 150.0, "y": 100.0}, reply
    assert reply["bed_used"]["source"] == "stated", reply["bed_used"]


def test_centring_with_nothing_given_says_nobody_chose_the_plate(no_printer, small_part):
    reply = _center(small_part)

    assert reply["new_center_mm"] == {"x": 128.0, "y": 128.0}, reply
    assert reply["bed_used"]["source"] == "default" and "nobody chose" in reply["bed_used"]["note"]


# Compiling a design.

needs_openscad = pytest.mark.skipif(
    __import__("shutil").which("openscad") is None, reason="OpenSCAD not installed"
)


@needs_openscad
def test_a_compile_says_the_bed_it_was_held_to_and_leads_with_a_misfit(printer_on_record):
    reply = _call("compile_scad", {"scad_code": "cube([336, 40, 12]);"})

    assert reply["success"] is True, reply
    used = reply["bed_used"]
    assert used["source"] == "printer" and used["printer"] == ON_RECORD_NAME, used
    assert reply["message"].startswith("This part does not fit the bed of your printer bench"), reply["message"]
    assert "256 x 256 x 256 mm" in reply["message"]


@needs_openscad
def test_a_compile_that_fits_names_the_bed_and_says_no_misfit(printer_on_record):
    reply = _call("compile_scad", {"scad_code": "cube([40, 40, 12]);"})

    assert reply["bed_used"]["source"] == "printer", reply["bed_used"]
    assert "does not fit" not in reply["message"], reply["message"]


@needs_openscad
def test_a_compile_with_no_printer_says_the_bed_was_not_checked(no_printer):
    reply = _call("compile_scad", {"scad_code": "cube([336, 40, 12]);"})

    assert reply["bed_used"]["checked"] is False and reply["bed_used"]["source"] == "none", reply["bed_used"]
    assert "does not fit" not in reply["message"], reply["message"]
