"""A person asked to approve a print is told what it is in their words.

A file Kiln or another program named is never shown to them: the part is
called by the words they used when it was made, and with none on record,
"your part".  Every door a person reads builds that name with one rule
(``kiln.print_consent.display_name``); the doors are found from source
here, so a new one that names a print its own way fails.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from kiln import arrival, print_consent, screen_code, tool_context
from kiln.print_consent import UNNAMED_PART, describe_print_request, display_name
from tests.test_plate_placement_doors import _cube

SRC = pathlib.Path(print_consent.__file__).parent
MADE_UP = "openscad-daa4aaa3ed0b"


@pytest.mark.parametrize("file_name", [
    f"{MADE_UP}.stl",
    f"/tmp/kiln_generated/{MADE_UP}.stl",
    f"{MADE_UP}_bedcentered.3mf",
    f"{MADE_UP}_placed.gcode.3mf",
    "018a210d-8ba4-705c-b111-1f1776f7f578.glb",
])
def test_a_file_name_a_program_made_up_is_never_shown(file_name):
    assert display_name(file_name) == UNNAMED_PART


@pytest.mark.parametrize(("file_name", "reads"), [
    ("consent_test_cube.gcode.3mf", "consent test cube"),
    ("bracket_v2.stl", "bracket v2"),
    ("cafe2024.stl", "cafe2024"),
    ("plate_20261216093000.3mf", "plate 20261216093000"),
    ("bracket_bedcentered.stl", "bracket"),
])
def test_a_name_a_person_gave_is_kept(file_name, reads):
    assert display_name(file_name) == reads


def _made(tmp_path, words: str | None) -> str:
    path = _cube(tmp_path / f"{MADE_UP}.stl")
    if words:
        arrival.note_name(path, words)
    return path


def test_the_persons_own_words_name_the_part(tmp_path):
    path = _made(tmp_path, "a small KILN keychain tag")
    assert display_name(path) == "a small KILN keychain tag"
    # The words are about these bytes: another file saved under the name
    # is not called by them.
    _cube(tmp_path / f"{MADE_UP}.stl", size=31.0)
    assert display_name(path) == UNNAMED_PART


def test_long_words_are_cut_at_a_word(tmp_path):
    path = _made(tmp_path, "a small KILN keychain tag with a hole for the ring and rounded corners all around it")
    named = display_name(path)
    assert named.endswith("…") and len(named) <= 61 and named.startswith("a small KILN keychain tag")


@pytest.fixture
def banners(monkeypatch):
    shown: list = []
    monkeypatch.setenv("KILN_SCREEN_CODE", "1")
    monkeypatch.setattr(screen_code, "_show_hook", lambda issued: shown.append(issued) or True)
    screen_code._reset_for_tests()
    yield shown
    screen_code._reset_for_tests()


@pytest.mark.parametrize(("words", "subject"), [
    (None, "Your part on Bambu Lab A1"),
    ("KILN keychain tag", "KILN keychain tag on Bambu Lab A1"),
])
def test_the_code_banner_names_the_part_the_persons_way(tmp_path, banners, words, subject):
    path = _made(tmp_path, words)
    out = screen_code.issue(
        tool="slice_and_print", file_name=path, file_sha256="", printer_name="bambu_a1", printer_label="Bambu Lab A1",
    )
    assert out["outcome"] == screen_code.SHOWN
    title, subtitle, message = screen_code.banner_text(banners[-1])
    assert subtitle == subject
    assert "openscad" not in f"{title} {subtitle} {message}".lower()


@pytest.mark.parametrize(("words", "asks"), [
    (None, "Start printing your part on Bambu Lab A1?"),
    ("KILN keychain tag", "Start printing “KILN keychain tag” on Bambu Lab A1?"),
])
def test_the_dialog_names_the_part_the_persons_way(tmp_path, words, asks):
    path = _made(tmp_path, words)
    message = describe_print_request("slice_and_print", file_name=path, printer_name="Bambu Lab A1")
    assert message.splitlines()[0] == asks
    assert MADE_UP not in message


@pytest.mark.parametrize(("words", "told"), [(None, "their part"), ("KILN keychain tag", "“KILN keychain tag”")])
def test_the_sentence_the_agent_relays_names_the_part_the_persons_way(tmp_path, monkeypatch, words, told):
    from kiln import server

    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    path = _made(tmp_path, words)
    message = server._no_yes_message("slice_and_print", path, "bambu_a1")
    assert f"Tell them {told} is ready for bambu_a1" in message
    assert "never by its file name" in message
    # The file's own name is left only where a person would type it.
    prose = message.split("`")[0::2]
    assert not any(MADE_UP in part for part in prose), message


def test_a_make_keeps_the_persons_words_beside_the_part(tmp_path):
    from kiln import front_door

    path = _cube(tmp_path / f"{MADE_UP}.stl")
    token = tool_context.enter_tool("compile_scad", {"scad_code": "cube(20);", "idea": "a small KILN keychain tag"})
    try:
        front_door._note_what_it_is_called({"success": True, "local_path": path}, path)
    finally:
        tool_context.leave_tool(token)
    assert arrival.noted_name(path) == "a small KILN keychain tag"
    assert display_name(path) == "a small KILN keychain tag"


def test_openscad_handed_in_is_not_a_name(tmp_path):
    from kiln import front_door

    path = _cube(tmp_path / f"{MADE_UP}.stl")
    token = tool_context.enter_tool("compile_scad", {"description": "module tag() { cube([20, 10, 2]); } tag();"})
    try:
        front_door._note_what_it_is_called({"success": True, "local_path": path}, path)
    finally:
        tool_context.leave_tool(token)
    assert arrival.noted_name(path) == ""


# ---------------------------------------------------------------------------
# Every door a person reads uses the one rule
# ---------------------------------------------------------------------------

#: Where a print is put into words for a person, and the function there
#: that does it.  Each must reach ``display_name``.
PERSON_DOORS = {
    "print_consent.py": "describe_print_request",   # the approval dialog, the terminal's question
    "screen_code.py": "issue",                      # the code banner (named while the path is in hand)
    "bridge_client.py": "ask_the_account",                # the phone and web approve card and its alert
    "server.py": "_part_for_a_person",              # the sentence the agent relays
}


def _functions(tree: ast.AST) -> dict[str, ast.AST]:
    return {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _calls(node: ast.AST) -> set[str]:
    return {
        getattr(c.func, "id", None) or getattr(c.func, "attr", "")
        for c in ast.walk(node) if isinstance(c, ast.Call)
    }


def test_every_door_a_person_reads_names_the_print_with_the_one_rule():
    for module, door in PERSON_DOORS.items():
        functions = _functions(ast.parse((SRC / module).read_text()))
        assert door in functions, f"{module}: {door} is gone; name the door that took its place"
        assert "display_name" in _calls(functions[door]), f"{module}:{door} names a print its own way"


def test_no_other_module_puts_a_print_into_words_for_an_approval():
    """A module that asks a person about a print (it builds an approval
    question, a banner or an account card) and is not on the list is a new
    door: it joins the list and uses the rule."""
    askers = {"describe_print_request", "banner_text", "ask_the_account"}
    found = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        if askers & set(_functions(tree)):
            found.add(path.name)
    assert found <= set(PERSON_DOORS), found - set(PERSON_DOORS)
