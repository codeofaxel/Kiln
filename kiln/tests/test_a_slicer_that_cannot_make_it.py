"""A print the slicer in use cannot make at all.

A slicer the person named is never swapped for another: the slice is refused,
and asking again with the slicer the refusal names makes it, whatever their
default is.  Their default gives way for that one print, to a slicer on this
computer that can make it, and the reply says which, and what the default
cannot do.
"""

from __future__ import annotations

import json
import os
import re
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiln import maker_slicer, slicer_choice
from kiln import slicer as sl
from kiln.cli import config
from kiln.slicer import SlicerError, SliceResult, slice_file, slice_multicolor_copies
from kiln.slicer_profiles import resolve_slicer_profile

from . import test_makers_slicer_writes_the_whole_file as own_start
from . import test_slicer_multi_nozzle as several_nozzles
from . import test_whole_file_of_several_filaments as several_filaments
from .test_maker_slicer import _preset_bundle
from .test_slicer import ONE_PRINT
from .test_slicer_creality import _UNREADABLE_PARTS, _model_xml, _tetra, _write_3mf
from .test_slicer_orca_multicolor import _ORCA, _installed

VERSIONS = {
    "PrusaSlicer": "PrusaSlicer-2.9.4 based on Slic3r", "OrcaSlicer": "OrcaSlicer-2.3.2",
    "BambuStudio": "BambuStudio-02.09.02.65", "CrealityPrint": "CrealityPrint-7.3.3.6461",
}

#: What a slicer writes for a print in one filament, and in two.
ONE = "G28\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X1 Y1 E1\n"
TWO = (
    "G28\nM620 S0A\nT0\nM621 S0A\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X1 Y1 E1\n"
    "M620 S1A\nT1\nM621 S1A\nG1 X2 Y2 E1\n"
)


@pytest.fixture(autouse=True)
def person(monkeypatch, tmp_path):
    """A person with a Kiln folder of their own and nothing set."""
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "kiln" / "config.yaml")
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)


class Computer:
    """A computer with these slicers on it, whose runs write *body* and are
    noted in :attr:`ran` by the program that made them."""

    def __init__(self, monkeypatch, tmp_path: Path):
        self.ran: list[str] = []
        self.body = ONE
        self._monkeypatch, self._apps = monkeypatch, tmp_path / "apps"
        monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
        monkeypatch.setattr(sl, "_on", lambda _platform: False)
        monkeypatch.setattr(sl, "_get_version", lambda path: VERSIONS.get(Path(path).name))
        monkeypatch.setattr(sl, "_gcode_output_is_complete", lambda _path: True)
        monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", self._run)

    def has(self, *names: str) -> None:
        paths = []
        for name in names:
            program = self._apps / name
            program.parent.mkdir(exist_ok=True)
            program.write_text("#!/bin/sh\nexit 0\n")
            program.chmod(0o755)
            paths.append(str(program))
        self._monkeypatch.setattr(sl, "_MACOS_PATHS", paths)

    def _run(self, cmd, **more):
        self.ran.append(os.path.basename(cmd[0]))
        if "--load-settings" in cmd:
            return several_nozzles._slicer_that_writes("", {}, body=self.body)(cmd, **more)
        # PrusaSlicer prints every part in one filament.
        one = "".join(line for line in self.body.splitlines(keepends=True) if line.strip() not in ("T0", "T1"))
        Path(cmd[cmd.index("--output") + 1]).write_text(one)
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def computer(monkeypatch, tmp_path) -> Computer:
    return Computer(monkeypatch, tmp_path)


Slice = Callable[[str | None], SliceResult]


def _more_than_one_nozzle(computer: Computer, tmp_path: Path, monkeypatch) -> Slice:
    computer.has("PrusaSlicer", "BambuStudio")
    computer.body = TWO
    return lambda named: slice_file(
        several_nozzles._plate(tmp_path), output_dir=str(tmp_path / "out"),
        profile=several_nozzles._profile(tmp_path), slicer_path=named,
    )


def _with_the_makers_settings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(maker_slicer, "_vendor_files", lambda *_a, **_k: [_preset_bundle(tmp_path / "bundle")])


def _a_color_each_from_its_makers_slicer(computer: Computer, tmp_path: Path, monkeypatch) -> Slice:
    computer.has("PrusaSlicer", "BambuStudio")
    computer.body = TWO
    _with_the_makers_settings(tmp_path, monkeypatch)
    monkeypatch.setattr(maker_slicer, "_maker_printer_preset", several_filaments._preset_with_a_rack)
    monkeypatch.setattr(maker_slicer, "maker_filament", several_filaments._makers_filament)
    monkeypatch.setattr(maker_slicer, "_maker_bundles", lambda *_a, **_k: {"Invented": object()})
    monkeypatch.setattr(maker_slicer, "_resolve_in", several_filaments._makers_print_preset)
    return lambda named: slice_file(
        several_filaments._plate(tmp_path, 2), output_dir=str(tmp_path / "out"),
        profile=several_filaments._profile(tmp_path, several_filaments._RECORD, several_filaments._NO_START),
        slicer_path=named,
    )


def _a_printer_that_starts_on_its_makers_file(computer: Computer, tmp_path: Path, monkeypatch) -> Slice:
    computer.has("PrusaSlicer", "BambuStudio")
    _with_the_makers_settings(tmp_path, monkeypatch)
    return lambda named: slice_file(
        own_start._plate(tmp_path, 1), output_dir=str(tmp_path / "out"), profile=own_start._profile(tmp_path),
        slicer_path=named,
    )


def _a_project_creality_print_cannot_open(computer: Computer, tmp_path: Path, monkeypatch) -> Slice:
    computer.has("CrealityPrint", "OrcaSlicer")
    project = _write_3mf(
        tmp_path / "proj.3mf",
        _model_xml(
            "OrcaSlicer-2.3.2", _tetra(1, {}), '  <item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/>\n',
        ),
        _UNREADABLE_PARTS,
    )
    return lambda named: slice_file(
        project, output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("k1"), slicer_path=named,
        material="PLA",
    )


def _a_step_file_kiln_cannot_mesh(computer: Computer, tmp_path: Path, monkeypatch) -> Slice:
    computer.has("OrcaSlicer", "PrusaSlicer")
    monkeypatch.setattr(sl, "_drawn_mesh_for", lambda path: path)
    part = tmp_path / "part.step"
    part.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n")
    return lambda named: slice_file(
        str(part), output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("ender3"), slicer_path=named,
    )


#: Each print one slicer cannot make: how it is asked for, the slicer that
#: cannot, the one here that can, and what the first cannot do.
CASES: dict[str, tuple[Callable[..., Slice], str, str, str]] = {
    "more than one nozzle": (
        _more_than_one_nozzle, "PrusaSlicer", "BambuStudio",
        "only Bambu Studio slices for this printer's nozzles together",
    ),
    "a print its maker's slicer writes in color": (
        _a_color_each_from_its_makers_slicer, "PrusaSlicer", "BambuStudio",
        "only Bambu Studio writes this printer's print file in more than one color",
    ),
    "a printer that starts on its maker's file": (
        _a_printer_that_starts_on_its_makers_file, "PrusaSlicer", "BambuStudio",
        "this printer only starts a file Bambu Studio made",
    ),
    "a project Creality Print cannot open": (
        _a_project_creality_print_cannot_open, "CrealityPrint", "OrcaSlicer",
        "Creality Print slices a project file only with the settings saved in it",
    ),
    "a STEP file Kiln cannot mesh": (
        _a_step_file_kiln_cannot_mesh, "OrcaSlicer", "PrusaSlicer",
        "only PrusaSlicer opens a STEP file on this computer",
    ),
}
SAID = {
    "PrusaSlicer": "PrusaSlicer", "OrcaSlicer": "OrcaSlicer", "BambuStudio": "Bambu Studio",
    "CrealityPrint": "Creality Print",
}


@pytest.fixture(params=CASES, ids=[name.replace(" ", "_") for name in CASES])
def case(request, computer, tmp_path, monkeypatch) -> dict[str, Any]:
    asked, cannot, can, because = CASES[request.param]
    return {"slice": asked(computer, tmp_path, monkeypatch), "cannot": cannot, "can": can, "because": because}


def test_a_default_that_cannot_make_it_gives_way_and_the_reply_says_what_it_cannot_do(case, computer):
    slicer_choice.set_default(SAID[case["cannot"]])
    result = case["slice"](None)
    assert computer.ran == [case["can"]]
    assert result.slicer_choice["why"] == slicer_choice.STOOD_IN
    assert result.slicer_choice["default"] == SAID[case["cannot"]]
    assert (
        f"with {SAID[case['can']]}, because Kiln can't make this print with {SAID[case['cannot']]}, your default: "
        f"{case['because']}"
    ) in result.message
    assert "auto-selected" not in result.message, "their default gave way: Kiln did not pick among them"
    assert slicer_choice.said_default() == SAID[case["cannot"]], "for this print alone"


def test_a_named_slicer_that_cannot_make_it_is_refused_and_the_next_step_makes_it(case, computer):
    # The default is the slicer they named too, so leaving it unnamed would bring it back.
    slicer_choice.set_default(SAID[case["cannot"]])
    with pytest.raises(SlicerError) as refused:
        case["slice"](SAID[case["cannot"]])
    said = str(refused.value)
    assert computer.ran == [], "refused before anything is sliced"
    assert SAID[case["cannot"]] in said and "slice" in said
    assert "unnamed" not in said and "slicer_path" not in said
    again = re.search(r"ask for this slice again with (PrusaSlicer|OrcaSlicer|Bambu Studio|Creality Print)", said)
    assert again, said
    result = case["slice"](again.group(1))
    assert computer.ran == [case["can"]] and result.slicer_choice["why"] == slicer_choice.NAMED


def test_a_step_file_goes_to_the_slicer_here_that_opens_it_when_none_is_named(computer, tmp_path, monkeypatch):
    result = _a_step_file_kiln_cannot_mesh(computer, tmp_path, monkeypatch)(None)
    assert computer.ran == ["PrusaSlicer"]
    assert result.slicer_choice["why"] == slicer_choice.PICKED and "with PrusaSlicer, which Kiln picked" in result.message


class TestCopiesInTheirOwnColors:
    """Two copies, each in a filament of its own: PrusaSlicer prints every
    part of a plate in one."""

    @pytest.fixture
    def copies(self, computer, tmp_path, monkeypatch) -> Slice:
        computer.has("PrusaSlicer", "OrcaSlicer")
        computer.body = ONE_PRINT
        cube = several_nozzles._cube(tmp_path / "cube.stl", 0.0)
        return lambda named: slice_multicolor_copies(
            cube, 2, output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("ender3"), slicer_path=named,
        )

    def test_a_default_gives_way_to_one_that_gives_each_copy_its_own(self, copies, computer):
        slicer_choice.set_default("PrusaSlicer")
        result = copies(None)
        assert computer.ran == ["OrcaSlicer"]
        assert result.slicer_choice["why"] == slicer_choice.STOOD_IN
        assert (
            "with OrcaSlicer, because Kiln can't make this print with PrusaSlicer, your default: "
            "PrusaSlicer prints every part in one filament"
        ) in result.message

    def test_a_named_one_is_refused_with_the_one_here_that_can(self, copies, computer):
        slicer_choice.set_default("PrusaSlicer")
        with pytest.raises(SlicerError) as refused:
            copies("PrusaSlicer")
        said = str(refused.value)
        assert "with PrusaSlicer, but the file" in said
        assert "ask for this slice again with OrcaSlicer, which is on this computer" in said
        computer.ran.clear()
        assert copies("OrcaSlicer").slicer_choice["why"] == slicer_choice.NAMED
        assert computer.ran == ["OrcaSlicer"]

    def test_the_reply_says_which_slicer_made_them(self, copies):
        slicer_choice.set_default("OrcaSlicer")
        assert "OrcaSlicer, your default" in copies(None).message


class TestAProjectANewerSlicerSaved:
    """OrcaSlicer stops at a project a newer slicer saved, and at settings in
    it whose values it does not take.  It is handed the project so it opens."""

    #: What a project states: its presets and machine, one setting OrcaSlicer takes, and two it does not, saved by a
    #: newer slicer for the slicer to work out.
    SAVED = {
        "printer_settings_id": "a printer", "print_settings_id": "a process", "filament_settings_id": ["one", "two"],
        "nozzle_diameter": ["0.4"], "printable_height": "250", "seam_position": "random",
        "wall_filament": "0", "tree_support_wall_count": "-1",
    }

    @pytest.fixture
    def project(self, tmp_path) -> str:
        """Two parts, a filament each, as a newer Bambu Studio saves them."""
        path = tmp_path / "two parts.3mf"
        with zipfile.ZipFile(several_nozzles._plate(tmp_path)) as plate, zipfile.ZipFile(path, "w") as out:
            for name in plate.namelist():
                held = plate.read(name)
                out.writestr(name, held.replace(b">Kiln</metadata>", b">BambuStudio-99.00.00.00</metadata>"))
            out.writestr("Metadata/project_settings.config", json.dumps(self.SAVED))
        return str(path)

    @staticmethod
    def _slice(project: str, tmp_path: Path) -> SliceResult:
        return slice_file(project, output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("ender3"))

    @pytest.fixture
    def handed(self, computer, monkeypatch) -> list[dict[str, bytes]]:
        """What each run of an OrcaSlicer that answers as the real one does was handed: the files in the project."""
        computer.has("PrusaSlicer", "OrcaSlicer")
        seen: list[dict[str, bytes]] = []
        writes = computer._run

        def run(cmd, **more):
            with zipfile.ZipFile(cmd[-1]) as zf:
                seen.append({name: zf.read(name) for name in zf.namelist()})
            refused = {"wall_filament": "0 not in range [1,340]", "tree_support_wall_count": "-1 not in range [0,2]"}
            left = [f"{key}: {why}" for key, why in refused.items()
                    if key in json.loads(seen[-1]["Metadata/project_settings.config"])]
            if "--allow-newer-file" not in cmd:
                said = "[error]   Version Check: File Version 99.0.0.0 not supported by current cli version 2.3.2\n"
                return SimpleNamespace(returncode=232, stdout=f"{said}run found error, exit\n", stderr="")
            if left:
                said = "\n".join(["Param values in 3mf/config error: ", *left, ""])
                return SimpleNamespace(returncode=238, stdout="run found error, exit\n", stderr=said)
            return writes(cmd, **more)

        monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", run)
        return seen

    def test_the_default_makes_it_and_only_what_it_does_not_take_is_left_out(self, handed, computer, project, tmp_path):
        before = Path(project).read_bytes()
        slicer_choice.set_default("OrcaSlicer")
        result = self._slice(project, tmp_path)
        assert computer.ran == ["OrcaSlicer"] and result.slicer_choice["why"] == slicer_choice.DEFAULT
        first, last = handed[0], handed[-1]
        saved, taken = (json.loads(each.pop("Metadata/project_settings.config")) for each in (first, last))
        assert set(saved) - set(taken) == {"wall_filament", "tree_support_wall_count"}
        assert taken == {key: saved[key] for key in taken}
        assert last == first, "the parts and the pictures go as they were"
        assert Path(project).read_bytes() == before, "the person's file is theirs"

    def test_another_reason_to_stop_is_told_as_it_was(self, handed, computer, project, tmp_path, monkeypatch):
        runs: list[str] = []

        def stops(cmd, **_more):
            runs.append(cmd[-1])
            said = "Param values in 3mf/config error: \nlayer_height: 9 not in range [0,1]\n"
            return SimpleNamespace(returncode=238, stdout="", stderr=said)

        monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", stops)
        slicer_choice.set_default("OrcaSlicer")
        with pytest.raises(SlicerError, match="layer_height: 9 not in range"):
            self._slice(project, tmp_path)
        assert len(runs) == 1, "the project does not state it, so there is nothing to leave out"

    @pytest.mark.skipif(not _installed(_ORCA), reason="OrcaSlicer not installed")
    def test_the_real_orcaslicer_makes_it(self, monkeypatch, project, tmp_path):
        monkeypatch.setattr(slicer_choice, "default", lambda: "orcaslicer")
        result = self._slice(project, tmp_path)
        text = Path(result.output_path).read_text(errors="replace")
        assert "generated by OrcaSlicer" in text[:400]
        assert {"T0", "T1"} <= set(text.split("\n")), "each part in its own filament"
        assert "; seam_position = random" in text, "what the project says and OrcaSlicer takes still counts"
