"""The fonts a word can be carved in, and the doors that take one."""

from __future__ import annotations

import shutil

import pytest

from kiln.text_fonts import (
    DEFAULT_TEXT_FONT,
    TEXT_FONTS,
    UnknownTextFontError,
    lent_font,
    list_text_fonts,
    resolve_text_font,
)

needs_openscad = pytest.mark.skipif(
    shutil.which("openscad") is None, reason="drawing text needs OpenSCAD"
)


class TestTheList:
    def test_no_font_named_is_the_default(self):
        assert resolve_text_font("").id == DEFAULT_TEXT_FONT
        assert resolve_text_font(None).id == DEFAULT_TEXT_FONT

    def test_an_id_is_read_whatever_its_case(self):
        assert resolve_text_font(" Mono ").id == "mono"

    def test_an_unknown_font_names_the_choices(self):
        with pytest.raises(UnknownTextFontError) as refused:
            resolve_text_font("comic")
        assert refused.value.choices == [font.id for font in TEXT_FONTS]
        assert "sans" in str(refused.value)

    def test_the_list_a_caller_sees_leads_with_the_default(self):
        listed = list_text_fonts()
        assert listed[0]["id"] == DEFAULT_TEXT_FONT
        assert all(set(row) == {"id", "label", "note"} for row in listed)

    def test_ids_are_unique(self):
        assert len({font.id for font in TEXT_FONTS}) == len(TEXT_FONTS)


class TestEveryShippedFontHasItsLicense:
    def test_each_font_file_sits_beside_a_license(self):
        from pathlib import Path

        from kiln.openscad_runner import bundled_font_path

        folder = Path(bundled_font_path())
        fonts = sorted(folder.glob("*.ttf"))
        assert len(fonts) == 4, fonts
        licenses = [p.read_text() for p in folder.glob("*-OFL.txt")]
        assert len(licenses) == len(fonts)
        assert all("SIL Open Font License, Version 1.1" in text for text in licenses)

    def test_the_wheel_carries_fonts_and_licenses(self):
        from pathlib import Path

        packaged = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
        assert '"data/fonts/*.ttf"' in packaged and '"data/fonts/*.txt"' in packaged


@needs_openscad
class TestEveryFontIsReallyDrawn:
    """A font the engine cannot find is drawn in the default face with no
    error, so each one is measured against what it is recorded to draw."""

    def test_every_font_draws_as_recorded(self):
        from kiln.text_fonts import fonts_not_drawn

        assert fonts_not_drawn() == []

    def test_every_letter_of_every_font_draws_as_a_closed_shape(self, tmp_path):
        """A letter the engine draws as an open shape carves nothing: the
        part comes out blank, and nothing says so."""
        import string

        from kiln.emboss_generator import _find_openscad
        from kiln.mesh_frame import load_mesh
        from kiln.openscad_runner import run_openscad

        letters = "".join(c for c in string.printable if c.strip() and c not in '"\\')
        for font in TEXT_FONTS:
            scad = tmp_path / f"{font.id}.scad"
            stl = tmp_path / f"{font.id}.stl"
            scad.write_text(
                f'linear_extrude(1) text("{letters}", size=10, font="{font.spec}");\n',
                encoding="utf-8",
            )
            done = run_openscad([_find_openscad(), "-o", str(stl), str(scad)], timeout=120, output_path=str(stl))
            assert done.returncode == 0 and stl.exists(), font.id
            assert load_mesh(str(stl)).is_watertight, font.id

    def test_no_two_fonts_could_pass_for_each_other(self):
        from kiln.text_fonts import _INK_TOLERANCE

        for a in TEXT_FONTS:
            for b in TEXT_FONTS:
                if a.id == b.id:
                    continue
                ink_apart = abs(a.ink_mm2 - b.ink_mm2) > _INK_TOLERANCE * a.ink_mm2
                width_apart = abs(a.ink_width_mm - b.ink_width_mm) > _INK_TOLERANCE * a.ink_width_mm
                assert ink_apart or width_apart, (a.id, b.id)

    def test_a_font_that_is_not_there_is_named(self, monkeypatch, tmp_path):
        import kiln.openscad_runner as runner
        from kiln.text_fonts import fonts_not_drawn

        monkeypatch.setattr(runner, "bundled_font_path", lambda: str(tmp_path))
        assert fonts_not_drawn() == ["fredoka", "zilla-slab", "oswald", "saira-stencil"]


@pytest.fixture
def plate(tmp_path):
    import trimesh

    # A name of its own: the carve writes beside a shared folder by the
    # model's name, and parallel workers carving "plate.stl" collide.
    path = tmp_path / f"plate_{tmp_path.name}.stl"
    trimesh.creation.box(extents=(80.0, 40.0, 6.0)).export(str(path))
    return str(path)


@needs_openscad
class TestCarvingAWord:
    def test_the_reply_names_the_font_and_the_carve_differs_by_font(self, plate):
        import trimesh

        from kiln.decoration.apply import apply_decoration_spec

        volume = {}
        for font in ("", "mono"):
            carved = apply_decoration_spec(
                host_mesh_path=plate, pattern_family="text_deboss",
                content="text:Kiln 12", font=font, face="top",
            )
            assert carved.get("success") is True, carved
            assert carved["font"] == (font or DEFAULT_TEXT_FONT)
            volume[font] = trimesh.load(carved["decorated_model_path"]).volume
        assert abs(volume[""] - volume["mono"]) > 1.0, volume

    def test_a_raised_word_adds_material(self, plate):
        import trimesh

        from kiln.decoration.apply import apply_decoration_spec

        raised = apply_decoration_spec(
            host_mesh_path=plate, pattern_family="text_emboss",
            content="text:Kiln", font="sans", face="top",
        )
        assert raised.get("success") is True, raised
        assert trimesh.load(raised["decorated_model_path"]).volume > trimesh.load(plate).volume

    def test_an_unknown_font_is_refused_and_nothing_is_carved(self, plate):
        from kiln.decoration.apply import apply_decoration_spec

        refused = apply_decoration_spec(
            host_mesh_path=plate, pattern_family="text_deboss",
            content="text:Kiln", font="comic", face="top",
        )
        assert refused.get("success") is False
        assert refused["error"]["code"] == "UNKNOWN_FONT"
        assert refused["fonts"] == list_text_fonts()

    def test_a_text_family_with_no_words_is_refused(self, plate):
        from kiln.decoration.apply import apply_decoration_spec

        refused = apply_decoration_spec(
            host_mesh_path=plate, pattern_family="text_deboss", content="text:  ",
        )
        assert refused == {
            "success": False,
            "error": "text pattern 'text_deboss' requires content='text:YOUR TEXT'",
            "code": "INVALID_CONTENT",
        }


class TestALentFont:
    def test_it_is_answered_inside_the_block_only(self):
        with lent_font("own:abc", "Shop Face", label="Shop") as lent:
            found = resolve_text_font(" OWN:ABC ")
            assert found is lent
            assert (found.id, found.spec, found.label) == ("own:abc", "Shop Face", "Shop")
        with pytest.raises(UnknownTextFontError):
            resolve_text_font("own:abc")

    def test_it_is_never_listed_and_the_list_still_answers(self):
        with lent_font("own:abc", "Shop Face"):
            assert "own:abc" not in [row["id"] for row in list_text_fonts()]
            assert resolve_text_font("mono").id == "mono"
            assert resolve_text_font("").id == DEFAULT_TEXT_FONT

    @pytest.mark.parametrize("asked", ["", "  ", "mono", "SANS"])
    def test_a_font_on_the_list_or_no_id_cannot_be_lent(self, asked):
        with pytest.raises(ValueError):
            with lent_font(asked, "Shop Face"):
                pass

    def test_two_loans_nest_and_unwind_in_order(self):
        with lent_font("own:a", "Face A"):
            with lent_font("own:b", "Face B"):
                assert resolve_text_font("own:a").spec == "Face A"
                assert resolve_text_font("own:b").spec == "Face B"
            assert resolve_text_font("own:a").spec == "Face A"
            with pytest.raises(UnknownTextFontError):
                resolve_text_font("own:b")

    def test_a_loan_stays_in_its_own_thread(self):
        import threading

        seen = []
        with lent_font("own:abc", "Shop Face"):
            def other():
                try:
                    resolve_text_font("own:abc")
                    seen.append("found")
                except UnknownTextFontError:
                    seen.append("unknown")

            worker = threading.Thread(target=other)
            worker.start()
            worker.join()
        assert seen == ["unknown"]


class TestALentFontsFolder:
    def test_reaches_the_launches_inside_the_loan_and_no_others(self, tmp_path):
        import os
        import threading

        from kiln import text_fonts
        from kiln.openscad_runner import openscad_env

        own = "own:" + "cd" * 32
        folder = str(tmp_path)
        seen_elsewhere: list[str] = []
        with text_fonts.lent_font(own, "Kiln Own Font", label="Shop", folder=folder):
            assert folder in openscad_env()["OPENSCAD_FONT_PATH"].split(os.pathsep)
            assert text_fonts.is_lent(own) and text_fonts.resolve_text_font(own).label == "Shop"
            # Another thread is another caller on a shared server: it starts
            # with nothing lent.
            other = threading.Thread(
                target=lambda: seen_elsewhere.append(openscad_env().get("OPENSCAD_FONT_PATH", "")),
            )
            other.start()
            other.join()
        assert folder not in seen_elsewhere[0].split(os.pathsep)
        assert folder not in openscad_env().get("OPENSCAD_FONT_PATH", "").split(os.pathsep)
        assert not text_fonts.is_lent(own)

    def test_knows_a_persons_own_font_by_its_id_alone(self):
        from kiln.text_fonts import is_own_font_id

        assert is_own_font_id("own:" + "0f" * 32)
        assert not is_own_font_id("own:abc")
        assert not is_own_font_id("sans")
        assert not is_own_font_id(None)
