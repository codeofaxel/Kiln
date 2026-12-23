"""A part built from primitives is centered on the plate every centering door uses.

``compose_part_from_primitives`` and ``center_model_on_bed`` center a part on
one plate, picked by :func:`kiln.assumed_bed.plate_for_door`: the printer
named, else the person's own printer on record, else the size the caller
typed, else a 256 mm plate that the reply says nobody chose.  These tests
call the registered tools with a printer on record whose bed is 180 mm, with
none, and with a typed size, and read which plate each reply centered on.
"""

from __future__ import annotations

import shutil
import struct
from pathlib import Path
from typing import Any

import pytest

from kiln.printer_model_resolver import invalidate_cache
from tests import _real_exports as rx

pytestmark = pytest.mark.skipif(shutil.which("openscad") is None, reason="OpenSCAD is not installed here")

#: A printer in the bundled catalog with a 180 mm bed.
ON_RECORD_MODEL = "bambu_a1_mini"
ON_RECORD_NAME = "bench"
CUBE = [{"type": "primitive", "shape": "cube", "params": {"size": 20}}]


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    cfg = tmp_path / "config.yaml"
    if text is not None:
        cfg.write_text(text)
    monkeypatch.setattr("kiln.printer_model_resolver._CONFIG_PATH", cfg)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: cfg)
    # No printer registered in this process: the setup file is the record.
    monkeypatch.setattr("kiln.which_printer.known_machines", lambda: [])
    invalidate_cache()


@pytest.fixture()
def printer_on_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An install whose one printer is a 180 mm machine."""
    _install(
        tmp_path, monkeypatch,
        f"active_printer: {ON_RECORD_NAME}\nprinters:\n  {ON_RECORD_NAME}:\n    type: octoprint\n"
        f"    host: http://127.0.0.1:9\n    api_key: k\n    printer_model: {ON_RECORD_MODEL}\n",
    )
    yield
    invalidate_cache()


@pytest.fixture()
def no_printer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _install(tmp_path, monkeypatch, None)
    yield
    invalidate_cache()


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    from kiln import server

    with rx.without_kiln_pro():
        return rx.call(server.mcp, name, args)


def _compose(tmp_path: Path, **args: Any) -> dict[str, Any]:
    reply = _call("compose_part_from_primitives", {
        "operations": CUBE, "output_path": str(tmp_path / "cube.stl"), **args,
    })
    assert reply.get("success") is True, reply
    assert reply.get("bed_centered") is True, reply
    return reply


def _center_of(path: str) -> tuple[float, float]:
    """The middle of the part's footprint, read back from the written file."""
    data = Path(path).read_bytes()
    count = struct.unpack_from("<I", data, 80)[0]
    xs: list[float] = []
    ys: list[float] = []
    for i in range(count):
        base = 84 + i * 50 + 12
        for corner in range(3):
            x, y, _z = struct.unpack_from("<3f", data, base + corner * 12)
            xs.append(x)
            ys.append(y)
    return (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0


def test_with_a_printer_on_record_the_part_is_centered_on_its_bed(tmp_path: Path, printer_on_record: None) -> None:
    reply = _compose(tmp_path)
    assert reply["bed_dims_mm"] == [180.0, 180.0]
    assert reply["bed_used"]["source"] == "printer"
    cx, cy = _center_of(reply["path"])
    assert cx == pytest.approx(90.0, abs=0.01) and cy == pytest.approx(90.0, abs=0.01)


def test_with_no_printer_and_no_size_the_plate_is_said_as_nobodys_choice(tmp_path: Path, no_printer: None) -> None:
    reply = _compose(tmp_path)
    assert reply["bed_dims_mm"] == [256.0, 256.0]
    assert reply["bed_used"]["source"] == "default"
    cx, cy = _center_of(reply["path"])
    assert cx == pytest.approx(128.0, abs=0.01) and cy == pytest.approx(128.0, abs=0.01)


def test_a_typed_size_is_the_plate_when_no_printer_is_on_record(tmp_path: Path, no_printer: None) -> None:
    reply = _compose(tmp_path, bed_x_mm=200.0, bed_y_mm=150.0)
    assert reply["bed_dims_mm"] == [200.0, 150.0]
    assert reply["bed_used"]["source"] == "stated"


def test_compose_and_center_model_on_bed_use_one_plate(tmp_path: Path, printer_on_record: None) -> None:
    composed = _compose(tmp_path)
    loose = _call("compose_part_from_primitives", {
        "operations": CUBE, "output_path": str(tmp_path / "loose.stl"), "center_on_bed": False,
    })
    assert loose.get("success") is True, loose
    centered = _call("center_model_on_bed", {"file_path": loose["path"], "output_path": str(tmp_path / "moved.stl")})
    assert centered.get("success") is True, centered
    assert centered["bed_used"]["source"] == composed["bed_used"]["source"] == "printer"
    assert _center_of(centered["path"]) == pytest.approx(_center_of(composed["path"]), abs=0.01)
