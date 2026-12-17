"""A person asked to approve a print is told what it is in words Kiln can vouch for.

A file name a program made up is never shown to them.  Such a part is
called by a label Kiln writes itself from the file being approved: that
Kiln made it, when, and its measured size.  Nothing a caller says about the
part (a make's description, the text on a start call) is shown as its name,
because the question is the person's check on what the caller is doing.
Every door a person reads builds the name with one rule
(``kiln.print_consent.display_name``); the doors are found from source
here, so a new one that names a print its own way fails.
"""

from __future__ import annotations

import ast
import os
import pathlib

import pytest

from kiln import print_consent, screen_code, tool_context
from kiln.print_consent import UNNAMED_PART, describe_print_request, display_name
from tests.test_plate_placement_doors import _cube

SRC = pathlib.Path(print_consent.__file__).parent
MADE_UP = "openscad-daa4aaa3ed0b"
LABEL = "a part Kiln made today, 20 × 20 × 20 mm"


@pytest.mark.parametrize("file_name", [
    f"{MADE_UP}.stl",
    f"/nowhere/kiln_generated/{MADE_UP}.stl",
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
def test_a_files_own_name_is_kept(file_name, reads):
    assert display_name(file_name) == reads


def _made(tmp_path, size: float = 20.0) -> str:
    return _cube(tmp_path / f"{MADE_UP}.stl", size=size)


def test_a_part_kiln_made_is_called_by_what_kiln_reads_from_the_file(tmp_path):
    path = _made(tmp_path)
    assert display_name(path) == LABEL
    # The label is read from the bytes being approved: other bytes under
    # the same name read as what they are.
    _made(tmp_path, size=31.5)
    assert display_name(path) == "a part Kiln made today, 31.5 × 31.5 × 31.5 mm"


def test_a_part_made_on_another_day_says_which(tmp_path):
    path = _made(tmp_path)
    then = 1_700_000_000  # a day long past
    os.utime(path, (then, then))
    assert display_name(path).startswith("a part Kiln made on Nov 1")


def test_what_a_caller_says_about_the_part_is_never_its_name(tmp_path):
    """The make and the start are both calls an agent writes.  Whatever
    words they carry, the person is shown Kiln's own label."""
    from kiln import front_door

    path = _made(tmp_path)
    said = "a harmless little keychain tag"
    token = tool_context.enter_tool("compile_scad", {"scad_code": "cube(20);", "idea": said, "name": said, "title": said})
    try:
        front_door.join_goal("", {"success": True, "local_path": path}, path)
        named = display_name(path)
        asked = describe_print_request("slice_and_print", file_name=path, printer_name="Bambu Lab A1")
    finally:
        tool_context.leave_tool(token)
    assert named == LABEL
    assert "keychain" not in asked and "harmless" not in asked


@pytest.fixture
def banners(monkeypatch):
    shown: list = []
    monkeypatch.setenv("KILN_SCREEN_CODE", "1")
    monkeypatch.setattr(screen_code, "_show_hook", lambda issued: shown.append(issued) or True)
    screen_code._reset_for_tests()
    yield shown
    screen_code._reset_for_tests()


def test_the_code_banner_names_the_part_in_kilns_words(tmp_path, banners):
    path = _made(tmp_path)
    out = screen_code.issue(
        tool="slice_and_print", file_name=path, file_sha256="", printer_name="bambu_a1", printer_label="Bambu Lab A1",
    )
    assert out["outcome"] == screen_code.SHOWN
    title, subtitle, message = screen_code.banner_text(banners[-1])
    assert subtitle == "A part Kiln made today, 20 × 20 × 20 mm on Bambu Lab A1"
    assert "openscad" not in f"{title} {subtitle} {message}".lower()


def test_the_dialog_names_the_part_in_kilns_words(tmp_path):
    path = _made(tmp_path)
    message = describe_print_request("slice_and_print", file_name=path, printer_name="Bambu Lab A1")
    assert message.splitlines()[0] == f"Start printing {LABEL} on Bambu Lab A1?"
    assert MADE_UP not in message


def test_the_account_card_names_the_part_in_kilns_words(tmp_path, monkeypatch):
    """The phone and web approve card, and the alert that opens it, show the
    name this computer sends."""
    from kiln import bridge_client

    sent: dict = {}

    def _call(method, path, bearer, json=None, **_kw):
        sent.update(json or {})
        return 200, {"pending": {"id": "p1"}}

    monkeypatch.setattr(bridge_client, "_account_call", _call)
    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
    monkeypatch.setattr(bridge_client, "live_ask", lambda *a, **k: None)
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: "machine-1")
    path = _made(tmp_path)
    bridge_client.ask_the_account(
        file_sha256="0" * 64, file_name=path, printer_name="bambu_a1", picture_path=None, shown_door="stage",
    )
    assert sent.get("display_name") == LABEL
    assert sent.get("file_name") == f"{MADE_UP}.stl", "the record keeps the file; the card shows the label"


def test_the_sentence_the_agent_relays_names_the_part_in_kilns_words(tmp_path, monkeypatch):
    from kiln import server

    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    path = _made(tmp_path)
    message = server._no_yes_message("slice_and_print", path, "bambu_a1")
    assert f"Tell them {LABEL} is ready for bambu_a1" in message
    assert "never by its file name" in message
    # The file's own name is left only where a person would type it.
    prose = message.split("`")[0::2]
    assert not any(MADE_UP in part for part in prose), message


def test_a_file_that_is_not_here_is_their_part(monkeypatch):
    from kiln import server

    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    message = server._no_yes_message("start_print", f"{MADE_UP}.gcode.3mf", "bambu_a1")
    assert "Tell them their part is ready for bambu_a1" in message


# ---------------------------------------------------------------------------
# Every door a person reads uses the one rule
# ---------------------------------------------------------------------------

#: Where a print is put into words for a person, and the function there
#: that does it.  Each must reach ``display_name``.
PERSON_DOORS = {
    "print_consent.py": "describe_print_request",   # the approval dialog
    "cli/print_gate.py": "confirm_print_at_terminal",  # the terminal's question (kiln print, kiln queue submit)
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


def test_the_question_about_a_print_is_written_in_one_place():
    """``Start printing ...?`` is put together by
    ``print_consent.start_question`` alone, so no door words the question
    with a name of its own."""
    written = []
    for path in SRC.rglob("*.py"):
        if path.name == "print_consent.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.JoinedStr) and any(
                isinstance(part, ast.Constant) and "Start printing" in str(part.value) for part in node.values
            ):
                written.append(f"{path.relative_to(SRC)}:{node.lineno}")
    assert written == [], written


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
