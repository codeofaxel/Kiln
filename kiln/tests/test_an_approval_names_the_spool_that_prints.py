"""An approval names the spool that will print, never the color in the file.

A slicer writes a color into every file it makes, whether anyone chose it or
not.  The person is told what the printer will really use: the color of the
loaded spool each filament is fed from, by the trays the start names or the
ones it would choose.  When Kiln cannot tell which spool that is, it names the
plastic and no color.  A color is something a print can be short of only when
a person or the design chose it.

The same words at every door: the approval dialog, the code on the screen,
the terminal, and the card on the account page.
"""

from __future__ import annotations

import re

import pytest

from kiln import server
from tests.test_an_approval_names_the_saved_version import (  # noqa: F401 -- the shared fixture
    BLACK,
    ORANGE,
    RED,
    WHITE,
    _banner,
    _Changer,
    _print_file,
    _question,
    _saved_tag,
    home,
)
from tests.test_an_approval_says_only_kilns_own_material_and_color import _card

#: The color a slicer writes when nobody picked one.
GREEN = "00AE42"


class _Plastics(_Changer):
    """A changer whose slots hold ``(plastic, color)``."""

    def __init__(self, *spools: tuple[str, str]) -> None:
        super().__init__(*(color for _plastic, color in spools))
        self.plastics = [plastic for plastic, _color in spools]

    def get_ams_status(self) -> dict:
        status = super().get_ams_status()
        for tray, plastic in zip(status["units"][0]["trays"], self.plastics, strict=True):
            tray["tray_type"] = plastic
        return status


class _SaysNothing:
    """A changer Kiln cannot read: it is there, and names no spool."""

    def get_ams_status(self) -> dict:
        return {"units": [], "ams_exist_bits": "1", "tray_exist_bits": "1"}


def _terminal(file_path: str, monkeypatch, *, spools: dict | None = None, tool: str = "kiln print") -> str:
    """Everything the terminal says before and in its question."""
    from kiln.cli import print_gate

    said: list[str] = []
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
    monkeypatch.setattr(print_gate, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(print_gate.click, "echo", lambda text="", **_k: said.append(str(text)))
    monkeypatch.setattr(print_gate.click, "confirm", lambda question, default=False: said.append(question) or False)
    with pytest.raises(SystemExit):
        print_gate.confirm_print_at_terminal(
            tool=tool, file_path=file_path, printer_name="Bambu Lab A1", spools=spools,
        )
    return "\n".join(said)


def _said(monkeypatch, file_path: str, *, tool: str = "start_print", spools: dict | None = None) -> dict[str, str]:
    """What every door that asks says about this print."""
    args = {"file_name": file_path, **(spools or {})}
    return {
        "dialog": "\n".join(_question(tool, args, monkeypatch)),
        "banner": " / ".join(_banner(tool, args, monkeypatch)),
        "terminal": _terminal(file_path, monkeypatch, spools=spools),
    }


def _loaded(monkeypatch, changer) -> None:
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: changer)


@pytest.fixture
def green_file(tmp_path) -> str:
    """One filament, in the slicer's own green, 2 g."""
    return _print_file(tmp_path / "tag.gcode", (GREEN,), took="0h 12m 0s", grams=2.0)


@pytest.mark.parametrize("mapping", [[0], None], ids=["the_tray_is_named", "kiln_chooses"])
def test_the_orange_spool_that_is_loaded_is_what_is_said(monkeypatch, green_file, mapping):
    _loaded(monkeypatch, _Changer(ORANGE))
    spools = {"use_ams": "true", "ams_mapping": mapping} if mapping else None
    for door, text in _said(monkeypatch, green_file, spools=spools).items():
        assert "2 g of orange PLA" in text, f"{door}: {text}"
        assert "green" not in text.lower() and "needs" not in text, f"{door}: {text}"


def test_the_tray_the_call_names_is_the_one_said(monkeypatch, green_file):
    _loaded(monkeypatch, _Changer(ORANGE, WHITE, BLACK))
    said = _said(monkeypatch, green_file, spools={"use_ams": "true", "ams_mapping": [2]})
    for door, text in said.items():
        assert "2 g of black PLA" in text and "green" not in text.lower(), f"{door}: {text}"
    assert "from slot A3" in said["dialog"] and "from slot A3" in said["terminal"]


@pytest.mark.parametrize("changer", [_SaysNothing(), object()], ids=["it_does_not_say", "no_changer"])
@pytest.mark.parametrize("spools", [None, {"use_ams": "true", "ams_mapping": [132]}], ids=["auto", "a_tray_named"])
def test_a_spool_kiln_cannot_see_is_named_by_its_plastic_alone(monkeypatch, green_file, changer, spools):
    _loaded(monkeypatch, changer)
    for door, text in _said(monkeypatch, green_file, spools=spools).items():
        assert "2 g of PLA" in text, f"{door}: {text}"
        assert "green" not in text.lower() and "needs" not in text, f"{door}: {text}"


def test_a_print_fed_from_outside_the_changer_says_no_color(monkeypatch, green_file):
    _loaded(monkeypatch, _Changer(ORANGE))
    for door, text in _said(monkeypatch, green_file, spools={"use_ams": "false"}).items():
        assert "2 g of PLA" in text and "orange" not in text and "green" not in text, f"{door}: {text}"


def test_a_plastic_nobody_loaded_is_still_said_and_without_the_files_color(monkeypatch, green_file):
    _loaded(monkeypatch, _Plastics(("PETG", ORANGE)))
    for door, text in _said(monkeypatch, green_file).items():
        assert "This print needs PLA, and no loaded slot holds it." in text, f"{door}: {text}"
        assert "green" not in text.lower(), f"{door}: {text}"


def test_several_filaments_are_each_named_by_their_own_spool(monkeypatch, tmp_path):
    path = _print_file(tmp_path / "sign.gcode", (GREEN, "FF00FF", "00FFFF"))
    _loaded(monkeypatch, _Changer(ORANGE, WHITE, BLACK))
    said = _said(monkeypatch, path, spools={"use_ams": "true", "ams_mapping": [2, 0, 1]})
    in_order = "black PLA from slot A3, orange PLA from slot A1, white PLA from slot A2"
    assert in_order in said["dialog"] and in_order in said["terminal"], said
    assert "black, orange and white PLA" in said["banner"], said


def test_several_filaments_kiln_cannot_see_are_counted(monkeypatch, tmp_path):
    path = _print_file(tmp_path / "sign.gcode", (GREEN, RED))
    _loaded(monkeypatch, _SaysNothing())
    for door, text in _said(monkeypatch, path).items():
        assert "2 PLA filaments" in text, f"{door}: {text}"
        assert not re.search(r"\b(green|red)\b", text.lower()), f"{door}: {text}"


def test_a_color_the_design_chose_and_nobody_loaded_is_missing(monkeypatch, tmp_path):
    """Two colors are the design; one of them is not on the printer."""
    path = _print_file(tmp_path / "sign.gcode", (ORANGE, WHITE))
    _loaded(monkeypatch, _Changer(ORANGE))
    assert _question("start_print", {"file_name": path}, monkeypatch)[0] == (
        "This print needs white PLA, and no loaded slot holds it."
    )


def test_a_color_the_person_asked_for_and_nobody_loaded_is_missing(monkeypatch, green_file):
    from kiln.declared_color import ShownColor, record

    assert record(green_file, ShownColor(shown="white", hex6=WHITE))
    _loaded(monkeypatch, _Changer(BLACK))
    lines = _question("start_print", {"file_name": green_file}, monkeypatch)
    assert lines[0] == "This print needs white PLA, and no loaded slot holds it."
    assert not any("2 g of white" in line for line in lines), "and it is not said as what will print"


def test_a_model_not_sliced_yet_names_the_one_spool_loaded(monkeypatch, tmp_path):
    model = _saved_tag(tmp_path)
    _loaded(monkeypatch, _Changer(ORANGE))
    lines = _question("slice_and_print", {"input_path": model}, monkeypatch)
    assert "Orange PLA from slot A1." in lines, lines


def test_a_model_not_sliced_yet_names_no_color_when_it_could_be_any(monkeypatch, tmp_path):
    model = _saved_tag(tmp_path)
    _loaded(monkeypatch, _Changer(ORANGE, WHITE))
    text = "\n".join(_question("slice_and_print", {"input_path": model}, monkeypatch))
    assert "orange" not in text.lower() and "white" not in text.lower(), text


def test_the_accounts_card_names_the_plastic_and_no_color(monkeypatch, green_file):
    _loaded(monkeypatch, _Changer(ORANGE))
    assert "green" not in _card(green_file, monkeypatch).lower()


@pytest.mark.parametrize("tool", ["start_monitored_print", "submit_job"])
@pytest.mark.parametrize(("loaded", "says"), [((WHITE, GREEN), "green"), ((WHITE, ORANGE), "white")], ids=["held", "first"])
def test_a_door_that_leaves_the_spools_to_kiln_says_the_one_it_is_sent_from(monkeypatch, green_file, tool, loaded, says):
    """The spool of the file's color when one is loaded, else the first."""
    _loaded(monkeypatch, _Changer(*loaded))
    text = " / ".join(_banner(tool, {"file_name": green_file}, monkeypatch))
    assert f"2 g of {says} PLA" in text, text


@pytest.mark.parametrize("trays", [["--ams-mapping", "0"], ["--use-ams"], []], ids=["slot_named", "ams_on", "auto"])

def test_kiln_print_at_the_terminal_names_the_loaded_spool_not_the_files_color(monkeypatch, green_file, trays):
    """The live sighting: ``kiln print`` with the orange slot chosen said
    "This print needs green PLA, and no loaded slot holds it."."""
    from click.testing import CliRunner

    from kiln.cli import print_gate
    from kiln.cli.main import cli
    from tests.test_cli_print_gate import _Printer

    _loaded(monkeypatch, _Changer(ORANGE))
    monkeypatch.setattr("kiln.cli.main._make_adapter", lambda cfg: _Printer())
    monkeypatch.setattr("kiln.printers.bambu.BambuAdapter", _Printer)  # the terminal reads its trays
    monkeypatch.setattr(
        "kiln.cli.main.load_printer_config",
        lambda *_a, **_k: {"type": "bambu", "host": "192.0.2.9", "timeout": 1, "retries": 0},
    )
    monkeypatch.setattr("kiln.cli.main.validate_printer_config", lambda cfg: (True, None))
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
    monkeypatch.setattr(print_gate, "_audit", lambda *a, **k: None)

    said = CliRunner().invoke(cli, ["print", green_file, *trays], input="n\n").output

    assert "2 g of orange PLA" in said, said
    assert "green" not in said.lower() and "needs" not in said, said
