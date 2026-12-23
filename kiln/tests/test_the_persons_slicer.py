"""The slicer the person named, or set as their default, is the one Kiln uses.

One place decides which slicer makes a slice (``kiln.slicer_choice``): the one
named for it, else the person's default, else Kiln's pick.  The reply says
which it was and why, a slicer that is not on this computer is said and never
swapped for another, and a default gives way only to make a print it cannot.
"""

from __future__ import annotations

import pytest

from kiln import slicer as sl
from kiln import slicer_choice
from kiln.cli import config
from kiln.slicer import SlicerInfo, SlicerNotFoundError, find_slicer


@pytest.fixture(autouse=True)
def person(monkeypatch, tmp_path):
    """A person with a Kiln folder of their own and nothing set."""
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "kiln" / "config.yaml")
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)


@pytest.fixture
def computer(monkeypatch, tmp_path):
    """Puts slicers on this computer, in the order Kiln finds them."""
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_get_version", lambda _path: None)
    monkeypatch.setattr(sl, "_on", lambda _platform: False)

    def install(*names: str) -> dict[str, str]:
        paths = {}
        for name in names:
            program = tmp_path / "apps" / name
            program.parent.mkdir(exist_ok=True)
            program.write_text("#!/bin/sh\nexit 0\n")
            program.chmod(0o755)
            paths[name] = str(program)
        monkeypatch.setattr(sl, "_MACOS_PATHS", list(paths.values()))
        return paths

    return install


ALL_FOUR = ("PrusaSlicer", "OrcaSlicer", "BambuStudio", "CrealityPrint")


@pytest.mark.parametrize(("said", "program"), [
    ("Bambu Studio", "BambuStudio"), ("bambu studio", "BambuStudio"), ("bambu", "BambuStudio"),
    ("Orca", "OrcaSlicer"), ("the Orca slicer app", "OrcaSlicer"), ("orca-slicer", "OrcaSlicer"),
    ("Prusa Slicer", "PrusaSlicer"), ("Creality Print", "CrealityPrint"),
])
def test_a_slicer_named_in_plain_words_is_the_one_used(computer, said, program):
    paths = computer(*ALL_FOUR)
    assert find_slicer(said).path == paths[program]
    assert slicer_choice.choose(said).why == slicer_choice.NAMED


def test_a_default_is_used_from_then_on_and_a_named_one_still_wins(computer):
    paths = computer(*ALL_FOUR)
    assert find_slicer().path == paths["PrusaSlicer"]
    done = slicer_choice.set_default("Orca")
    assert done["name"] == "OrcaSlicer" and "default" in done["said"]
    assert find_slicer().path == paths["OrcaSlicer"]
    assert find_slicer("Bambu Studio").path == paths["BambuStudio"]
    slicer_choice.set_default("none")
    assert find_slicer().path == paths["PrusaSlicer"]


def test_a_default_keeps_everything_else_in_the_config_file(computer):
    computer(*ALL_FOUR)
    path = config.get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("active_printer: shop\nprinters:\n  shop: {type: octoprint, host: http://p}\nsettings: {timeout: 9}\n")
    slicer_choice.set_default("OrcaSlicer")
    raw = config._read_config_file(path)
    assert raw["settings"] == {"timeout": 9, "slicer": "orcaslicer"}
    assert raw["printers"]["shop"]["host"] == "http://p" and raw["active_printer"] == "shop"
    slicer_choice.set_default("none")
    assert config._read_config_file(path)["settings"] == {"timeout": 9}


def test_the_program_kiln_slicer_path_names_is_the_default(computer, monkeypatch, tmp_path):
    paths = computer(*ALL_FOUR)
    monkeypatch.setenv("KILN_SLICER_PATH", paths["OrcaSlicer"])
    choice = slicer_choice.choose()
    assert choice.info.path == paths["OrcaSlicer"] and choice.why == slicer_choice.DEFAULT
    # What they asked Kiln for by name says more than a setting on the computer.
    slicer_choice.set_default("Bambu Studio")
    assert find_slicer().path == paths["BambuStudio"]
    # A setting that names nothing never stops a slice, and is said.
    slicer_choice.set_default("none")
    monkeypatch.setenv("KILN_SLICER_PATH", str(tmp_path / "gone"))
    choice = slicer_choice.choose()
    assert choice.info.path == paths["PrusaSlicer"] and "KILN_SLICER_PATH" in choice.said


@pytest.mark.parametrize("asked", ["Bambu Studio", "Cura", "/Applications/Nope.app/nope"])
def test_a_slicer_that_is_not_here_is_said_with_what_is_and_never_swapped(computer, asked):
    computer("PrusaSlicer", "OrcaSlicer")
    with pytest.raises(SlicerNotFoundError) as refused:
        find_slicer(asked)
    said = str(refused.value)
    assert asked in said and "PrusaSlicer and OrcaSlicer" in said


def test_a_default_that_is_gone_is_said_and_never_swapped(computer):
    computer(*ALL_FOUR)
    slicer_choice.set_default("Bambu Studio")
    computer("PrusaSlicer")
    with pytest.raises(SlicerNotFoundError, match="Bambu Studio is your default slicer, and it isn't on this computer"):
        find_slicer()
    with pytest.raises(SlicerNotFoundError):
        slicer_choice.set_default("OrcaSlicer")


def test_the_reply_says_which_slicer_and_why():
    orca = SlicerInfo(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer 2.3.2")
    bambu = SlicerInfo(path="/x/BambuStudio", name="bambustudio")
    assert slicer_choice.Choice(orca, slicer_choice.NAMED).said == "Sliced with OrcaSlicer, as asked."
    assert slicer_choice.Choice(orca, slicer_choice.DEFAULT).said == "Sliced with OrcaSlicer, your default."
    assert slicer_choice.Choice(orca, slicer_choice.PICKED).said == "Sliced with OrcaSlicer, which Kiln picked."
    stand_in = slicer_choice.made_with(slicer_choice.Choice(orca, slicer_choice.DEFAULT), bambu)
    assert stand_in.said == "Sliced with Bambu Studio, because Kiln can't make this print with OrcaSlicer, your default."
    assert stand_in.to_dict()["default"] == "OrcaSlicer"
    assert slicer_choice.Choice(orca, slicer_choice.NAMED).to_dict() == {
        "slicer": "orcaslicer", "name": "OrcaSlicer", "version": "OrcaSlicer 2.3.2", "why": "named",
        "said": "Sliced with OrcaSlicer, as asked.",
    }


@pytest.mark.parametrize(("message", "after"), [
    ("Sliced a.stl -> a.gcode", "Sliced a.stl -> a.gcode with OrcaSlicer, your default"),
    ("Sliced a.stl -> a.gcode This file is gray.", "Sliced a.stl -> a.gcode with OrcaSlicer, your default. This file is gray."),
    ("Said first. Sliced a.stl -> a.gcode. Then this.", "Said first. Sliced a.stl -> a.gcode with OrcaSlicer, your default. Then this."),
    ("Sliced a.stl -> a.gcode (kept).", "Sliced a.stl -> a.gcode with OrcaSlicer, your default (kept)."),
    ("Done.", "Done. Sliced with OrcaSlicer, your default."),
])
def test_the_slice_says_it_in_the_sentence_that_names_the_file(message, after):
    made = sl.SliceResult(success=True, output_path="/out/a.gcode", message=message)
    orca = SlicerInfo(path="/x/OrcaSlicer", name="orcaslicer")
    sl._say_slicer(made, slicer_choice.Choice(orca, slicer_choice.DEFAULT))
    assert made.message == after
    assert made.to_dict()["slicer_choice"]["why"] == "default"


def test_nothing_is_read_or_saved_on_the_shared_server(computer, monkeypatch):
    computer(*ALL_FOUR)
    slicer_choice.set_default("OrcaSlicer")
    monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
    assert slicer_choice.default() is None
    with pytest.raises(ValueError, match="couldn't save"):
        slicer_choice.set_default("Bambu Studio")
