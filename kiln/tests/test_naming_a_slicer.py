"""A slicer named the way a person types it is found, or refused with what is true.

By its name with a version, by the app itself, by a path in quotes or from the
home folder; a default that moved, that Kiln does not run, or that sits in a
settings file Kiln cannot read; and the slicer ``KILN_SLICER_PATH`` names.
"""

from __future__ import annotations

import os
import plistlib
from pathlib import Path

import pytest

from kiln import slicer as sl
from kiln import slicer_choice
from kiln.cli import config
from kiln.slicer import SlicerNotFoundError, find_slicer

ALL_FOUR = ("PrusaSlicer", "OrcaSlicer", "BambuStudio", "CrealityPrint")


@pytest.fixture(autouse=True)
def person(monkeypatch, tmp_path):
    """A person with a home and a Kiln folder of their own, and nothing set."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "home" / ".kiln" / "config.yaml")
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)


def _program(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


def _mac_app(folder: Path, program: str) -> str:
    """A Mac app at *folder* whose program is *program*, which it returns."""
    made = _program(folder / "Contents" / "MacOS" / program)
    (folder / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": program}))
    return made


@pytest.fixture
def computer(monkeypatch, tmp_path):
    """Puts slicers on this computer, in the order Kiln finds them: names, or
    programs already there with the version each says it is."""
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_on", lambda _platform: False)
    monkeypatch.setattr(sl, "_get_version", lambda _path: None)

    def install(*names: str, versions: dict[str, str] | None = None) -> dict[str, str]:
        paths = {name: _program(tmp_path / "apps" / name) for name in names}
        here = {**{path: None for path in paths.values()}, **(versions or {})}
        monkeypatch.setattr(sl, "_MACOS_PATHS", list(here))
        monkeypatch.setattr(sl, "_get_version", lambda path: here.get(path))
        return paths

    return install


def _settings(text: str) -> Path:
    path = config.get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestByName:
    @pytest.mark.parametrize("said", ["OrcaSlicer 2.3", "Orca v2.3.2", "OrcaSlicer-2.3.2", "\"Orca Slicer 2\""])
    def test_a_version_beside_the_name_picks_the_copy_that_has_it(self, computer, tmp_path, said):
        old, new = _program(tmp_path / "old" / "OrcaSlicer"), _program(tmp_path / "new" / "OrcaSlicer")
        computer(versions={old: "OrcaSlicer 1.9.1", new: "OrcaSlicer 2.3.2"})
        assert find_slicer(said).path == new
        assert find_slicer("OrcaSlicer").path == old, "with no version, the first one found"

    def test_a_version_that_is_not_here_is_refused_and_the_one_that_is_is_said(self, computer, tmp_path):
        computer(versions={_program(tmp_path / "a" / "BambuStudio"): "BambuStudio-02.04.00.70"})
        with pytest.raises(SlicerNotFoundError) as refused:
            find_slicer("Bambu Studio 2.5")
        assert "Bambu Studio 2.5 isn't on this computer, so nothing was sliced" in str(refused.value)
        assert "The Bambu Studio here is 02.04.00.70" in str(refused.value)
        assert find_slicer("Bambu Studio 2.4").version == "BambuStudio-02.04.00.70"

    @pytest.mark.parametrize("said", ["default", "my default slicer", "auto", "any slicer"])
    def test_a_word_for_whichever_one_names_none(self, computer, said):
        paths = computer(*ALL_FOUR)
        slicer_choice.set_default("Bambu Studio")
        choice = slicer_choice.choose(said)
        assert choice.info.path == paths["BambuStudio"] and choice.why == slicer_choice.DEFAULT

    def test_a_file_in_the_folder_kiln_runs_in_is_not_the_slicer_of_that_name(self, computer, tmp_path, monkeypatch):
        paths = computer("PrusaSlicer", "OrcaSlicer")
        _program(tmp_path / "work" / "orca")
        monkeypatch.chdir(tmp_path / "work")
        assert find_slicer("orca").path == paths["OrcaSlicer"]

    @pytest.mark.parametrize(("said", "at"), [
        ("com.bambulab.BambuStudio", "flatpak/com.bambulab.BambuStudio"),
        ("OrcaSlicer_Linux_V2.3.0.AppImage", "Applications/OrcaSlicer_Linux_V2.3.0.AppImage"),
    ])
    def test_the_name_linux_knows_it_by(self, computer, tmp_path, said, at):
        program = _program(tmp_path / at)
        computer("PrusaSlicer", versions={program: None})
        assert find_slicer(said).path == program

    def test_a_linux_app_that_is_not_installed_is_said_by_its_slicers_name(self, computer):
        computer("PrusaSlicer")
        with pytest.raises(SlicerNotFoundError, match="^Bambu Studio isn't installed where Kiln can find it"):
            find_slicer("com.bambulab.BambuStudio")


class TestByPlace:
    @pytest.mark.parametrize("typed", [
        "{app}", "{app}/", "'{app}'", "\"{program}\"", "~/Applications/Creality Print.app",
        "~/Applications/Creality\\ Print.app/Contents/MacOS/CrealityPrint",
    ])
    def test_the_app_itself_quotes_the_home_folder_and_escaped_spaces(self, computer, tmp_path, typed):
        computer("PrusaSlicer")
        app = tmp_path / "home" / "Applications" / "Creality Print.app"
        program = _mac_app(app, "CrealityPrint")
        choice = slicer_choice.choose(slicer_choice.typed(typed.format(app=app, program=program)))
        assert choice.info.path == program and slicer_choice.said_name(choice.info) == "Creality Print"

    def test_windows_prusaslicer_is_driven_through_the_program_that_answers(self, computer, tmp_path):
        computer("OrcaSlicer")
        window = _program(tmp_path / "Prusa3D" / "PrusaSlicer" / "prusa-slicer.exe")
        console = _program(tmp_path / "Prusa3D" / "PrusaSlicer" / "prusa-slicer-console.exe")
        assert find_slicer(window).path == console

    def test_a_place_near_the_folder_kiln_runs_in_is_kept_as_the_whole_path(self, computer, tmp_path, monkeypatch):
        computer("PrusaSlicer")
        program = _program(tmp_path / "work" / "OrcaSlicer")
        monkeypatch.chdir(tmp_path / "work")
        slicer_choice.set_default(slicer_choice.typed("./OrcaSlicer"))
        monkeypatch.chdir(tmp_path)
        assert os.path.realpath(find_slicer().path) == os.path.realpath(program)

    def test_nobody_points_the_shared_server_at_a_program(self, computer, tmp_path, monkeypatch):
        computer("PrusaSlicer")
        theirs = _program(tmp_path / "uploads" / "OrcaSlicer")
        asks = (theirs, slicer_choice.typed(theirs), slicer_choice.asked_for(None, theirs))
        assert [find_slicer(asked).path for asked in asks] == [theirs] * 3, "on their own computer it is theirs to start"
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        for asked in asks:
            with pytest.raises(SlicerNotFoundError, match="^Kiln slices with a slicer it finds on this computer"):
                find_slicer(asked)


class TestTheDefault:
    @pytest.mark.parametrize("typed", ["none", "auto", "'off'"])
    def test_no_default_typed_into_the_settings_file_is_no_default(self, computer, typed):
        paths = computer(*ALL_FOUR)
        _settings(f"settings: {{slicer: {typed}}}\n")
        choice = slicer_choice.choose()
        assert choice.info.path == paths["PrusaSlicer"] and choice.why == slicer_choice.PICKED

    def test_a_name_typed_into_the_settings_file_is_said_by_its_proper_name_when_it_is_gone(self, computer):
        computer("PrusaSlicer")
        _settings("settings: {slicer: bambu studio}\n")
        with pytest.raises(SlicerNotFoundError, match="^Bambu Studio is your default slicer, and it isn't on this"):
            find_slicer()

    def test_a_default_kiln_does_not_run_is_said_as_that(self, computer):
        computer("PrusaSlicer")
        _settings("settings: {slicer: Cura}\n")
        with pytest.raises(SlicerNotFoundError) as refused:
            find_slicer()
        assert "Your default slicer is set to `Cura`. Kiln doesn't slice with Cura" in str(refused.value)
        assert "any more" not in str(refused.value)

    def test_a_default_set_by_its_place_is_found_again_where_it_moved_to(self, computer, tmp_path):
        computer("PrusaSlicer")
        first = _program(tmp_path / "Applications" / "OrcaSlicer_V2.3.0.AppImage")
        slicer_choice.set_default(slicer_choice.typed(first))
        os.remove(first)
        second = _program(tmp_path / "Applications" / "OrcaSlicer_V2.3.2.AppImage")
        computer("PrusaSlicer", versions={second: None})
        choice = slicer_choice.choose()
        assert choice.info.path == second and choice.why == slicer_choice.DEFAULT
        assert f"isn't at `{first}` any more, so Kiln uses the one at `{second}`" in choice.said
        assert slicer_choice.why(None, choice.info).said == choice.said, "said the same once the slice is made"

    def test_a_default_set_by_its_place_and_gone_is_refused_by_name(self, computer, tmp_path):
        computer("PrusaSlicer")
        program = _program(tmp_path / "elsewhere" / "OrcaSlicer")
        slicer_choice.set_default(slicer_choice.typed(program))
        os.remove(program)
        with pytest.raises(SlicerNotFoundError, match="^OrcaSlicer is your default slicer, and it isn't on this"):
            find_slicer()

    def test_a_default_set_with_a_version_stays_that_copy(self, computer, tmp_path):
        old, new = _program(tmp_path / "old" / "OrcaSlicer"), _program(tmp_path / "new" / "OrcaSlicer")
        computer(versions={old: "OrcaSlicer 1.9.1", new: "OrcaSlicer 2.3.2"})
        slicer_choice.set_default("OrcaSlicer 2.3")
        assert find_slicer().path == new
        slicer_choice.set_default("OrcaSlicer 1.9")
        assert slicer_choice.default() == "orcaslicer", "the name alone finds it, so it is kept through an update"

    def test_going_back_does_not_say_kiln_picks_while_the_computer_names_one(self, computer, monkeypatch):
        paths = computer(*ALL_FOUR)
        monkeypatch.setenv("KILN_SLICER_PATH", paths["OrcaSlicer"])
        slicer_choice.set_default("Bambu Studio")
        said = slicer_choice.set_default("none")["said"]
        assert said == "Kiln slices with OrcaSlicer, which `KILN_SLICER_PATH` names, unless you name another."


UNREADABLE = "printers:\n  shop: {type: bambu, host: 10.0.0.2\n active_printer: [\n"


class TestASettingsFileKilnCannotRead:
    def test_the_slice_is_made_and_says_a_default_there_was_not_used(self, computer):
        computer(*ALL_FOUR)
        _settings(UNREADABLE)
        choice = slicer_choice.choose()
        assert choice.why == slicer_choice.PICKED
        assert "Kiln can't read its settings file (`~/.kiln/config.yaml`)" in choice.said

    @pytest.mark.parametrize("content", [UNREADABLE.encode(), b"printers: \xff\xfe\n", b"just words\n"])
    @pytest.mark.parametrize("choice", ["OrcaSlicer", "none"])
    def test_setting_a_default_says_why_nothing_was_saved_and_loses_no_printer(self, computer, content, choice):
        computer(*ALL_FOUR)
        path = _settings("")
        path.write_bytes(content)
        with pytest.raises(ValueError, match="can't read its settings file .* so it saved nothing there"):
            slicer_choice.set_default(choice)
        assert path.read_bytes() == content

    def test_a_settings_file_of_nothing_but_comments_holds_nothing_to_lose(self, computer):
        paths = computer(*ALL_FOUR)
        _settings("# my printers go here\n")
        slicer_choice.set_default("OrcaSlicer")
        assert find_slicer().path == paths["OrcaSlicer"]


class TestTheSlicerTheComputerNames:
    @pytest.mark.parametrize("typed", ["~/Applications/OrcaSlicer.app", "{app}/", "'{program}'"])
    def test_it_is_read_as_a_person_types_it(self, computer, tmp_path, monkeypatch, typed):
        computer("PrusaSlicer")
        app = tmp_path / "home" / "Applications" / "OrcaSlicer.app"
        program = _mac_app(app, "OrcaSlicer")
        monkeypatch.setenv("KILN_SLICER_PATH", typed.format(app=app, program=program))
        assert find_slicer().path == program
        assert sl.installed_slicer_paths()[0] == program, "and it is the first of the slicers every door reads"

    def test_a_plain_name_there_is_that_slicer(self, computer, monkeypatch):
        paths = computer(*ALL_FOUR)
        monkeypatch.setenv("KILN_SLICER_PATH", "Bambu Studio")
        choice = slicer_choice.choose()
        assert choice.info.path == paths["BambuStudio"] and choice.by_env
        assert sl.installed_slicer_paths()[0] == paths["BambuStudio"]

    def test_a_program_that_is_gone_is_said_by_what_was_named(self, computer, monkeypatch):
        computer(*ALL_FOUR)
        monkeypatch.setenv("KILN_SLICER_PATH", "/opt/gone/OrcaSlicer")
        assert "`KILN_SLICER_PATH` names `/opt/gone/OrcaSlicer`, which isn't on this computer" in slicer_choice.choose().said

    def test_a_default_that_gives_way_is_said_as_what_named_it(self, computer, monkeypatch):
        paths = computer(*ALL_FOUR)
        monkeypatch.setenv("KILN_SLICER_PATH", paths["OrcaSlicer"])
        other = sl.SlicerInfo(path=paths["BambuStudio"], name="bambustudio")
        said = slicer_choice.made_with(slicer_choice.choose(), other).said
        assert "can't make this print with OrcaSlicer, which `KILN_SLICER_PATH` names" in said
        assert "your default" not in said

    def test_on_the_shared_server_it_is_nobodys_default(self, computer, monkeypatch):
        paths = computer(*ALL_FOUR)
        monkeypatch.setenv("KILN_SLICER_PATH", paths["OrcaSlicer"])
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        choice = slicer_choice.choose()
        assert choice.info.path == paths["OrcaSlicer"]
        assert choice.said == "Sliced with OrcaSlicer, which Kiln picked."
