"""Several filament changes in one print file.

A note may carry up to eight changes, each checked by the same rules as
one, at heights that rise from one change to the next.  Each is written into
the G-code once, at the first layer above its own height, and either every
change is written or none is.  A note of one change reads, writes and says
exactly what it always did.  These checks read hand-written layered G-code
and need no slicer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from kiln import filament_change as fc

STOP = ["M600"]


def _layers(count: int, height: float = 0.2) -> str:
    out = ["; generated for a test", "G28", "G90", "M83"]
    for n in range(1, count + 1):
        z = round(n * height, 2)
        out += [";LAYER_CHANGE", f";Z:{z:g}", f";HEIGHT:{height:g}", f"G1 Z{z:g} F600", "G1 X10 Y10 E0.5"]
    out += ["M84", ""]
    return "\n".join(out)


def _gcode(tmp_path: Path, count: int = 20, name: str = "part.gcode") -> Path:
    path = tmp_path / name
    path.write_text(_layers(count), encoding="utf-8")
    return path


def _stops(text: str) -> list[tuple[int, float]]:
    """Each written stop as (layer, Z of that layer), read back from the lines
    above the stop: the Z the layer prints at and the layer's count."""
    lines = text.split("\n")
    found = []
    for index, line in enumerate(lines):
        if line.startswith("; kiln filament change:"):
            layer = sum(1 for above in lines[:index] if above == ";LAYER_CHANGE")
            z = next(float(above[3:]) for above in reversed(lines[:index]) if above.startswith(";Z:"))
            found.append((layer, z))
    return found


def _change(after: float, color: str = "", words: str = "") -> dict:
    return {"after_mm": after, "lines": STOP, "color": color, "color_words": words}


# ---------------------------------------------------------------------------
# The note
# ---------------------------------------------------------------------------


def test_several_changes_are_each_checked_and_kept_in_order() -> None:
    note = fc.make_notes([_change(1.0, "#FF0000", "red"), _change(2.0, "#00FF00", "green")])
    assert note == {"v": 2, "changes": [
        {"after_mm": 1.0, "lines": STOP, "color": "#FF0000", "color_words": "red"},
        {"after_mm": 2.0, "lines": STOP, "color": "#00FF00", "color_words": "green"},
    ]}
    assert [c["after_mm"] for c in fc.changes_of(note)] == [1.0, 2.0]


@pytest.mark.parametrize("changes", [
    [_change(2.0), _change(1.0)],                       # heights fall
    [_change(1.0), _change(1.0)],                       # heights do not rise
    [_change(1.0), {"after_mm": 2.0, "lines": ["G28"]}],  # a line outside the short list
    [_change(1.0), {"after_mm": 2.0, "lines": ["M117 swap", "M104 S300"]}],
    [_change(float(n)) for n in range(1, fc.MAX_CHANGES + 2)],  # too many
    [],
    [_change(1.0), "not a change"],
])
def test_a_note_with_any_bad_change_is_refused_whole(changes) -> None:
    assert fc.make_notes(changes) is None


def test_one_change_makes_the_single_change_note() -> None:
    assert fc.make_notes([_change(1.0, "#FF0000", "red")]) == fc.make_note(
        after_mm=1.0, lines=STOP, color="#FF0000", color_words="red",
    )


# ---------------------------------------------------------------------------
# Writing it
# ---------------------------------------------------------------------------


def test_each_change_is_written_once_at_the_first_layer_above_its_height(tmp_path: Path) -> None:
    path = _gcode(tmp_path)
    note = fc.make_notes([_change(0.9, words="blue"), _change(1.3, words="white"), _change(2.5, words="red")])
    where = fc.apply_note(note, str(path))
    text = path.read_text(encoding="utf-8")
    # 0.2 mm layers: above 0.9 is layer 5 at Z 1.0, above 1.3 is layer 7 at
    # Z 1.4, above 2.5 is layer 13 at Z 2.6.
    assert _stops(text) == [(5, 1.0), (7, 1.4), (13, 2.6)]
    assert where == {"layer": 5, "z_mm": 1.0, "stops": [
        {"layer": 5, "z_mm": 1.0, "color": "", "color_words": "blue"},
        {"layer": 7, "z_mm": 1.4, "color": "", "color_words": "white"},
        {"layer": 13, "z_mm": 2.6, "color": "", "color_words": "red"},
    ]}
    assert text.count("\nM600\n") == 3
    # Each stop comes right after its layer's own comment lines, before the
    # layer's first move.
    for match in re.finditer(r"; kiln filament change: before layer (\d+)", text):
        tail = text[match.end():].split("\n")
        assert tail[1:3] == ["M600", "; kiln filament change end"]
        assert tail[3].startswith("G1 Z")
    assert not fc.note_not_written(note, str(path))
    # Written once: a second pass writes nothing more.
    assert fc.apply_note(note, str(path)) is None
    assert path.read_text(encoding="utf-8") == text


def test_two_changes_in_one_layer_wait_for_the_next_layer(tmp_path: Path) -> None:
    path = _gcode(tmp_path)
    note = fc.make_notes([_change(0.85), _change(0.95)])
    fc.apply_note(note, str(path))
    assert _stops(path.read_text(encoding="utf-8")) == [(5, 1.0), (6, 1.2)]


def test_a_change_with_no_layer_above_it_writes_none(tmp_path: Path) -> None:
    path = _gcode(tmp_path, count=10)  # the top layer is at Z 2.0
    before = path.read_text(encoding="utf-8")
    note = fc.make_notes([_change(0.9), _change(2.5)])
    assert fc.apply_note(note, str(path)) is None
    assert path.read_text(encoding="utf-8") == before
    assert fc.note_not_written(note, str(path)) is True


def test_binary_gcode_is_never_written_into(tmp_path: Path) -> None:
    from kiln.binary_gcode import _MAGIC

    path = tmp_path / "part.bgcode"
    body = _MAGIC + b"\x00" * 64 + _layers(10).encode()
    path.write_bytes(body)
    note = fc.make_notes([_change(0.9), _change(1.3)])
    assert fc.apply_note(note, str(path)) is None
    assert path.read_bytes() == body
    assert fc.note_not_written(note, str(path)) is True
    # Named like plain G-code, binary by its own header: the same.
    named_plain = tmp_path / "part.gcode"
    named_plain.write_bytes(body)
    assert fc.apply_note(note, str(named_plain)) is None
    assert fc.note_not_written(note, str(named_plain)) is True


def test_the_count_of_stops_a_file_holds(tmp_path: Path) -> None:
    path = _gcode(tmp_path)
    assert fc.stops_in_file(str(path)) == 0
    fc.apply_note(fc.make_notes([_change(0.9), _change(1.3)]), str(path))
    assert fc.stops_in_file(str(path)) == 2


# ---------------------------------------------------------------------------
# One change: exactly as before
# ---------------------------------------------------------------------------


def _single_change_3mf(tmp_path: Path, note: dict) -> Path:
    import zipfile

    path = tmp_path / "logo.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr(fc.MEMBER, json.dumps(note, sort_keys=True))
    return path


GOLDEN_AFTER_ONE_CHANGE = "\n".join([
    "; generated for a test", "G28", "G90", "M83",
    ";LAYER_CHANGE", ";Z:0.2", ";HEIGHT:0.2", "G1 Z0.2 F600", "G1 X10 Y10 E0.5",
    ";LAYER_CHANGE", ";Z:0.4", ";HEIGHT:0.2", "G1 Z0.4 F600", "G1 X10 Y10 E0.5",
    ";LAYER_CHANGE", ";Z:0.6", ";HEIGHT:0.2",
    "; kiln filament change: before layer 3 (Z 0.60) to the second color",
    "M400 U1",
    "; kiln filament change end",
    "G1 Z0.6 F600", "G1 X10 Y10 E0.5",
    ";LAYER_CHANGE", ";Z:0.8", ";HEIGHT:0.2", "G1 Z0.8 F600", "G1 X10 Y10 E0.5",
    "M84", "",
])


def test_a_single_change_is_written_exactly_as_before(tmp_path: Path) -> None:
    note = fc.make_note(after_mm=0.5, lines=["M400 U1"])
    model = _single_change_3mf(tmp_path, note)
    path = _gcode(tmp_path, count=4)
    assert fc.apply_to_gcode(str(model), str(path)) == {"layer": 3, "z_mm": 0.6}
    assert path.read_text(encoding="utf-8") == GOLDEN_AFTER_ONE_CHANGE
    assert fc.not_written(str(model), str(path)) is False


def test_the_single_change_note_a_logo_file_carries_is_unchanged(tmp_path: Path) -> None:
    """The member :func:`part_with_change` writes, byte for byte."""
    note = fc.make_note(after_mm=3.25, lines=["M600", "M117 Swap to red"], color="#ff0000", color_words="red")
    assert json.dumps(note, sort_keys=True) == (
        '{"after_mm": 3.25, "color": "#ff0000", "color_words": "red", '
        '"lines": ["M600", "M117 Swap to red"], "v": 1}'
    )
    model = _single_change_3mf(tmp_path, note)
    assert fc.read_note(str(model)) == note


def test_the_logo_door_still_calls_the_single_change_writer() -> None:
    import inspect

    import kiln.server as srv

    source = inspect.getsource(srv._color_print_file)
    assert "from kiln.filament_change import part_with_change" in source
    assert "part_with_changes" not in source
