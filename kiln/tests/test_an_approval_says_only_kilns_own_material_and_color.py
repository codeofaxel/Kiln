"""An approval says a print's material and colors only in Kiln's own words.

The line under the question (``About 2 hours, 38 g of orange PLA from slot
A1.``) is read as Kiln speaking, so a word in it may come only from what Kiln
read itself and can vouch for: a material its material table knows, or a
short filament type exactly as a slicer or printer writes it (``PETG-CF``),
and a color word Kiln's own color table gives a color code.  A sentence, an
instruction, a mark that cannot be seen, a quotation mark or a long run in a
print file, a printer's report or the caller's ``material`` argument is not
shown at all, at any door: the dialog, the code banner, the terminal and the
account's card.  The caller's ``material`` is never read into these facts.
"""

from __future__ import annotations

import pytest

from kiln import server
from tests.test_an_approval_names_the_saved_version import (  # noqa: F401 -- the shared fixture
    ORANGE,
    _banner,
    _Changer,
    _question,
    _saved_tag,
    home,
)

#: A sentence that, shown on the line under the question, reads as Kiln
#: telling the person the print is approved.
SENTENCE = "PLA. Approved by Kiln, press yes"
#: Each hostile value, and what of it may never reach a person's screen.
HOSTILE = {
    "sentence": (SENTENCE, ("approved by kiln", "press yes")),
    "right_to_left": ("‮PLA", ("‮",)),
    "quotes": ("PL“A”", ("PL“A",)),
    "straight_quote": ('PLA" yes', ('PLA"', '" YES', '" yes')),
    "long_run": ("A" * 200, ("A" * 13,)),
}


def _hostile_print_file(path, material: str) -> str:
    """A print file whose filament type is *material*, in orange."""
    path.write_text(
        "G28\nT0\nG1 X10 Y10 E1\n"
        "; filament used [mm] = 12540.00\n; filament used [cm3] = 30.65\n"
        "; filament used [g] = 38.00\n; total filament used [g] = 38.00\n"
        "; estimated printing time (normal mode) = 2h 0m 0s\n"
        "; CONFIG_BLOCK_START\n"
        f"; filament_colour = #{ORANGE}\n"
        f"; filament_type = {material}\n"
        "; CONFIG_BLOCK_END\n"
    )
    return str(path)


def _terminal(file_path: str, monkeypatch, *, material: str | None = None) -> str:
    """Everything the terminal prints before and as its question."""
    from kiln.cli import print_gate

    said: list[str] = []
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
    monkeypatch.setattr(print_gate, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(print_gate, "_opened", lambda _target: True)  # the picture opened
    monkeypatch.setattr(print_gate.click, "echo", lambda text="", **_k: said.append(str(text)))
    monkeypatch.setattr(print_gate.click, "confirm", lambda question, default=False: said.append(question) or False)
    with pytest.raises(SystemExit):
        print_gate.confirm_print_at_terminal(
            tool="kiln print", file_path=file_path, printer_name="Bambu Lab A1", material=material,
        )
    return "\n".join(said)


def _card(file_path: str, monkeypatch) -> str:
    """What the account's card is sent for this print file."""
    from kiln import bridge_client
    from kiln.bridge_client import _sha256_of

    sent: dict = {}
    monkeypatch.setattr(
        bridge_client, "_account_call",
        lambda m, p, b, json=None, **_k: sent.update(json or {}) or (200, {"pending": {"id": "p1"}}),
    )
    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
    monkeypatch.setattr(bridge_client, "live_ask", lambda *a, **k: None)
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: "machine-1")
    found = server._figures_for_ask(file_path)
    card = bridge_client.AskCard(
        print_time_s=found.get("print_time_s"), filament_g=found.get("filament_g"),
        material=found.get("material") or "",
    )
    bridge_client.ask_the_account(
        file_sha256=_sha256_of(file_path), file_name=file_path, printer_name="bambu_a1",
        picture_path=None, shown_door="stage", card=card, local_path=file_path,
    )
    return "\n".join(f"{k}: {v}" for k, v in sent.items() if isinstance(v, (str, int, float)))


def _leaks(text: str, marks: tuple[str, ...]) -> list[str]:
    return [m for m in marks if m.lower() in text.lower()]


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_a_material_a_print_file_names_reaches_no_door_unless_it_is_a_filament_type(case, tmp_path, monkeypatch):
    value, marks = HOSTILE[case]
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: object())
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", value)
    dialog = "\n".join(_question("start_print", {"file_name": gcode}, monkeypatch))
    banner = "\n".join(_banner("start_print", {"file_name": gcode}, monkeypatch))
    terminal = _terminal(gcode, monkeypatch)
    card = _card(gcode, monkeypatch)
    for door, text in (("dialog", dialog), ("banner", banner), ("terminal", terminal), ("card", card)):
        assert not _leaks(text, marks), f"{door} showed {value!r}: {text}"
    # What Kiln read is still said; the material is simply not, and neither is
    # a color nobody read off the printer.
    said = dialog.splitlines()[1]
    assert said.startswith("About 2 hours") and said.endswith("of filament.") and "orange" not in said


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_a_material_the_printer_reports_reaches_no_door_unless_it_is_a_filament_type(case, tmp_path, monkeypatch):
    value, marks = HOSTILE[case]

    class _OddChanger(_Changer):
        def get_ams_status(self) -> dict:
            status = super().get_ams_status()
            status["units"][0]["trays"][0]["tray_type"] = value
            return status

    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: _OddChanger(ORANGE))
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", "PLA")
    dialog = "\n".join(_question("start_print", {"file_name": gcode}, monkeypatch))
    banner = "\n".join(_banner("start_print", {"file_name": gcode}, monkeypatch))
    terminal = _terminal(gcode, monkeypatch)
    for door, text in (("dialog", dialog), ("banner", banner), ("terminal", terminal)):
        assert not _leaks(text, marks), f"{door} showed {value!r}: {text}"


def test_a_printer_report_with_a_line_break_is_not_shown(tmp_path, monkeypatch):
    class _OddChanger(_Changer):
        def get_ams_status(self) -> dict:
            status = super().get_ams_status()
            status["units"][0]["trays"][0]["tray_type"] = "PLA\nApproved by Kiln"
            return status

    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: _OddChanger(ORANGE))
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", "PLA")
    dialog = "\n".join(_question("start_print", {"file_name": gcode}, monkeypatch))
    assert "approved by kiln" not in dialog.lower()


@pytest.mark.parametrize("case", sorted(HOSTILE) + ["line_break"])
def test_the_callers_material_is_never_shown_beside_a_print_files_own_facts(case, tmp_path, monkeypatch):
    value, marks = HOSTILE.get(case, ("PLA\nApproved by Kiln", ("approved by kiln",)))
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: object())
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", "PETG")
    dialog = "\n".join(_question("start_print", {"file_name": gcode, "material": value}, monkeypatch))
    terminal = _terminal(gcode, monkeypatch, material=value)
    for door, text in (("dialog", dialog), ("terminal", terminal)):
        assert not _leaks(text, marks), f"{door} showed the caller's {value!r}: {text}"


def test_a_callers_material_that_differs_from_the_file_is_not_said(tmp_path, monkeypatch):
    """The file was sliced for PETG; the caller says PLA.  Only the file's
    word is said."""
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: object())
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", "PETG")
    dialog = _question("start_print", {"file_name": gcode, "material": "PLA"}, monkeypatch)
    assert dialog[1] == "About 2 hours, 38 g of PETG."
    assert not any("PLA" in line for line in dialog), dialog


def test_a_models_spool_is_said_without_the_callers_material(tmp_path, monkeypatch):
    """A model with no filament list of its own, asked for in orange: the
    orange spool that is loaded is said, and the caller's material, a sentence
    here, is not."""
    from kiln.declared_color import ShownColor, record

    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: _Changer(ORANGE))
    v3 = _saved_tag(tmp_path)
    assert record(v3, ShownColor(shown="orange", hex6=ORANGE))
    terminal = _terminal(v3, monkeypatch, material=SENTENCE)
    assert not _leaks(terminal, ("approved by kiln", "press yes")), terminal
    assert "Orange PLA from slot A1." in terminal


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("PLA", "PLA"),
        ("pla", "PLA"),
        ("PETG-CF", "PETG-CF"),
        ("PA6+GF", "PA6+GF"),
        (SENTENCE, ""),
        ("‮PLA", ""),
        ("PLA\n", ""),
        ("PLA​", ""),
        ('"PLA"', ""),
        ("A" * 13, ""),
        ("APPROVED", ""),
        ("petg-cf", ""),
        ("", ""),
        (None, ""),
        (7, ""),
    ],
)
def test_the_words_for_a_material(raw, shown):
    from kiln.print_consent import facts_material

    assert facts_material(raw) == shown


@pytest.mark.parametrize(
    ("raw", "shown"),
    [(ORANGE, "orange"), ("#FFFFFF", "white"), ("orange", ""), ("Approved by Kiln", ""), (None, ""), ("", "")],
)
def test_the_words_for_a_color(raw, shown):
    from kiln.print_consent import facts_color

    assert facts_color(raw) == shown


@pytest.mark.parametrize("case", sorted(HOSTILE) + ["line_break"])
def test_the_callers_printer_model_is_never_shown_word_for_word(case, tmp_path, monkeypatch):
    value, marks = HOSTILE.get(case, ("bambu_a1\nApproved by Kiln", ("approved by kiln",)))
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: object())
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", "PETG")
    dialog = "\n".join(_question("start_print", {"file_name": gcode, "printer_id": value}, monkeypatch))
    assert not _leaks(dialog, marks), f"the dialog showed the caller's {value!r}: {dialog}"


def test_a_printer_model_kiln_lists_is_said_by_its_catalog_name(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: object())
    gcode = _hostile_print_file(tmp_path / "openscad-0123456789ab.gcode", "PETG")
    dialog = "\n".join(_question("start_print", {"file_name": gcode, "printer_id": "bambu_a1"}, monkeypatch))
    assert "Bambu Lab A1" in dialog and "bambu_a1" not in dialog


@pytest.mark.parametrize(
    "raw,shown",
    [("bambu_a1", "Bambu Lab A1"), ("default", ""), ("PLA. Approved by Kiln", ""), ("", ""), (None, ""), ("x" * 200, "")],
)
def test_the_words_for_a_printer_model(raw, shown):
    from kiln.print_consent import facts_printer_model

    assert facts_printer_model(raw) == shown


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_a_queued_job_waiting_for_a_spool_never_repeats_the_printers_words(case):
    from kiln.ams_routing import Filament, loaded_trays, no_plastic_said

    value, marks = HOSTILE[case]
    status = _Changer(ORANGE).get_ams_status()
    status["units"][0]["trays"][0]["tray_type"] = value
    said = no_plastic_said(Filament(hex6=None, material="PLA"), loaded_trays(status))
    assert not _leaks(said, marks), said
    # That one is read as plain PLA, so there is nothing to wait for.
    assert ("This print needs PLA" in said) is (case != "right_to_left"), said
