"""A file that numbers its filaments and states no colors takes the colors
the person stated for them, one for each filament in order.

From there the file is read as one that carries those colors: the slice is
handed them, and the start picks the loaded spool of each color, wherever
it sits.  A file with colors of its own keeps them, and a list that does
not give every filament one color is refused with nothing kept.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("trimesh")

from kiln import declared_color  # noqa: E402
from kiln.multicolor_3mf import FROM_FILE, detect_3mf_multicolor, slot_colors  # noqa: E402
from tests import _stated_files as files  # noqa: E402
from tests._tool_slot_prints import BLACK, GRAY, report  # noqa: E402
from tests.test_a_permission_for_a_while_covers_colors import Bench, bench  # noqa: E402, F401 -- fixture
from tests.test_bambu_one_color_start_by_slot import _own_state, port, tls  # noqa: E402, F401 -- fixtures

ORANGE, WHITE, GREEN = "#ffa500", "#ffffff", "#008000"


def _numbered(tmp_path: Path) -> str:
    """Two filaments, no color anywhere in the file."""
    return str(files.without_any_color(files.compose(tmp_path), tmp_path / "bare.3mf"))


def _read(path: str) -> list[tuple[str | None, str]]:
    evidence = detect_3mf_multicolor(path)
    assert evidence is not None
    return slot_colors(evidence, int(evidence["filament_slots_needed"]))


@pytest.mark.parametrize("said", ["orange, white", "1 orange, 2 white", "2 white, 1 orange", "1 #ffa500, 2 #ffffff"])
def test_stated_colors_are_read_as_the_files(tmp_path: Path, said: str) -> None:
    path = _numbered(tmp_path)
    assert [color for color, _ in _read(path)] == [None, None]
    assert declared_color.state_filaments(path, said) is True
    assert _read(path) == [(ORANGE, FROM_FILE), (WHITE, FROM_FILE)]


def test_a_file_with_its_own_colors_keeps_them(tmp_path: Path) -> None:
    path = str(files.compose(tmp_path))
    before = _read(path)
    assert declared_color.state_filaments(path, "orange, white") is True
    assert _read(path) == before and declared_color.read_several(path) == []


@pytest.mark.parametrize("said", ["orange, white, green", "orange, notacolor", "1 orange, 3 white", "1 orange, white"])
def test_a_list_that_does_not_fit_is_refused_and_nothing_is_kept(tmp_path: Path, said: str) -> None:
    path = _numbered(tmp_path)
    assert declared_color.state_filaments(path, said) is False
    assert [color for color, _ in _read(path)] == [None, None]


def test_one_color_is_not_a_list(tmp_path: Path) -> None:
    assert declared_color.state_filaments(_numbered(tmp_path), "orange") is None


def test_the_note_is_for_those_bytes_only(tmp_path: Path) -> None:
    path = _numbered(tmp_path)
    declared_color.state_filaments(path, "orange, white")
    with open(path, "ab") as fh:
        fh.write(b"\0")
    assert declared_color.read_several(path) == []


def test_the_print_door_refuses_a_list_that_does_not_fit(tmp_path: Path) -> None:
    from kiln import server

    door = server.mcp._tool_manager._tools["slice_and_print"].fn
    answer = door(input_path=_numbered(tmp_path), color="orange, white, green")
    assert answer.get("success") is False and answer["error"]["code"] == "UNKNOWN_COLOR", answer


def test_the_print_door_takes_a_list_that_fits(tmp_path: Path) -> None:
    from kiln import server

    path = _numbered(tmp_path)
    door = server.mcp._tool_manager._tools["slice_and_print"].fn
    answer = door(input_path=path, color="orange, white")
    assert (answer.get("error") or {}).get("code") != "UNKNOWN_COLOR", answer
    assert declared_color.read_several(path) == [ORANGE, WHITE]


def _plate_colors(tmp_path: Path, said: str) -> list[str]:
    """The colors a slice of the numbered file is handed, as a plate's."""
    path = _numbered(tmp_path)
    declared_color.state_filaments(path, said)
    colors = [color for color, source in _read(path) if source == FROM_FILE]
    assert len(colors) == 2, "the stated colors did not reach the slice"
    return [color.lstrip("#").upper() for color in colors]


def test_each_stated_color_prints_from_the_slot_that_holds_it(bench, tmp_path: Path) -> None:  # noqa: F811
    """Orange is loaded in slot 3 and white in slot 1; a permission for a
    while is open, so the print starts with nobody asked."""
    b = bench()
    b.window()
    loaded = report(
        s1={"tray_color": "FFFFFFFF"}, s2={"tray_color": GRAY + "FF"}, s3={"tray_color": "FFA500FF"},
        s4={"tray_color": BLACK + "FF"},
    )
    done = b.start(_plate_colors(tmp_path, "orange, white"), before=loaded)
    assert done.get("success") is True, (done, b.asked)
    assert b.asked == [] and b.sent == [[134, 132]]


def test_a_stated_color_that_is_not_loaded_asks(bench, tmp_path: Path) -> None:  # noqa: F811
    b = bench()
    b.window()
    done = b.start(_plate_colors(tmp_path, "green, white"))
    assert not done.get("success") and b.sent == [], done
