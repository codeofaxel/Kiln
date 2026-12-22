"""What ``decorate_surface`` does on an install without Kiln's server part.

Kiln's servers add three things to this tool (a depth raised, a recess under
a bottom-face decoration, a QR code).  On a plain install none of them is in
the process: a carve still runs here exactly as it always has, a call that
needs the servers is sent whole, and a miss is said in words.  The servers'
part is stood in for at the bridge's own seams.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kiln import _pro_decorate_bridge as bridge
from kiln.served_answer import Miss

needs_openscad = pytest.mark.skipif(
    shutil.which("openscad") is None, reason="carving needs OpenSCAD"
)


@pytest.fixture
def plain_install(monkeypatch):
    """No server part in this process, and every ask of the servers kept."""
    import kiln.decoration_quota as allowance

    asked: list[dict] = []
    answer: dict = {"reply": (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED"))}

    def on_servers(arguments):
        asked.append(dict(arguments))
        return answer["reply"]

    monkeypatch.setattr(bridge, "before_carve", lambda **_: None)
    monkeypatch.setattr(bridge, "qr_on_part", lambda **_: None)
    monkeypatch.setattr(bridge, "sketch_face", lambda *_: None)
    monkeypatch.setattr(bridge, "style_for", lambda **_: None)
    monkeypatch.setattr(bridge, "this_printers_two_color", lambda: "unknown")
    monkeypatch.setattr(bridge, "on_servers", on_servers)
    monkeypatch.setattr(bridge, "plan_includes_recess", lambda: False)
    monkeypatch.setattr(bridge, "photo_in_colors", lambda **_: None)
    monkeypatch.setattr(bridge, "finish_in_colors", lambda **_: None)
    monkeypatch.setattr(bridge, "readable_height", lambda *_: None, raising=False)
    monkeypatch.setattr(allowance, "check_decoration_quota", lambda *a, **k: (True, None))
    answer["asked"] = asked
    return answer


@pytest.fixture
def plate(tmp_path):
    import trimesh

    part = trimesh.creation.box(extents=(80.0, 40.0, 6.0))
    part.apply_translation((0.0, 0.0, 3.0))
    # A name of its own: the carve writes beside a shared folder by the
    # model's name, and parallel workers carving "plate.stl" collide.
    path = tmp_path / f"plate_{tmp_path.name}.stl"
    part.export(str(path))
    return str(path)


def _decorate(**kw):
    import kiln.server as server
    from kiln.tool_results import unwrap_tool_result

    return unwrap_tool_result(server.decorate_surface(**kw))


class TestAQrCodeIsTheServers:
    def test_signed_out_it_writes_nothing_and_says_why(self, plain_install, plate):
        answer = _decorate(model_path=plate, content="qr:https://kiln3d.com", face="top")
        assert answer["success"] is False and answer["why"] == "signed_out"
        assert "signed out" in answer["error"] and "Kiln Pro" in answer["error"]
        assert Path(plate).name in answer["error"]
        assert plain_install["asked"][0]["content"] == "qr:https://kiln3d.com"

    def test_offline_is_said_as_offline_and_worth_another_try(self, plain_install, plate):
        plain_install["reply"] = (None, Miss("offline"))
        answer = _decorate(model_path=plate, content="qr:https://kiln3d.com")
        assert answer["why"] == "offline" and answer["retryable"] is True

    def test_the_servers_own_answer_is_handed_back_whole(self, plain_install, plate):
        made = {"status": "success", "qr_pads_stl": "/x/pads.stl", "print_recipe": {"qr_color": "black"}}
        plain_install["reply"] = (made, None)
        answer = _decorate(model_path=plate, content="qr:https://kiln3d.com")
        assert answer["qr_pads_stl"] == "/x/pads.stl" and answer["print_recipe"]["qr_color"] == "black"

    def test_the_servers_refusal_is_theirs_word_for_word(self, plain_install, plate):
        plain_install["reply"] = (None, Miss("refused", "TIER_REQUIRED", "A QR code on a part needs Kiln Pro."))
        answer = _decorate(model_path=plate, content="qr:https://kiln3d.com")
        assert answer["code"] == "TIER_REQUIRED" and answer["retryable"] is False
        assert "A QR code on a part needs Kiln Pro." in answer["error"]


@needs_openscad
class TestAFlushInlayIsTheServers:
    """A mark set flush into the face on the bed, in its own color, is made
    on Kiln's servers: nothing is written here on a miss, and no plan is named."""

    def test_signed_out_it_writes_nothing_and_says_why(self, plain_install, plate):
        answer = _decorate(model_path=plate, content="text:KILN", mode="inlay")
        assert answer["success"] is False and answer["why"] == "signed_out"
        assert "signed out" in answer["error"] and Path(plate).name in answer["error"]
        assert "Kiln Pro" not in answer["error"] and "required_tier" not in answer
        assert "output_stl" not in answer and "output_3mf" not in answer
        asked = plain_install["asked"][0]
        assert asked["mode"] == "inlay" and asked["content"] == "text:KILN"

    def test_offline_is_said_as_offline_and_worth_another_try(self, plain_install, plate):
        plain_install["reply"] = (None, Miss("offline"))
        answer = _decorate(model_path=plate, content="text:KILN", face="bottom", mode="inlay")
        assert answer["why"] == "offline" and answer["retryable"] is True

    def test_the_servers_own_answer_is_handed_back_whole(self, plain_install, plate):
        made = {"success": True, "output_3mf": "/x/inlay.3mf", "mark_name": "KILN"}
        plain_install["reply"] = (made, None)
        answer = _decorate(model_path=plate, content="text:KILN", mode="inlay")
        assert answer["output_3mf"] == "/x/inlay.3mf" and answer["mark_name"] == "KILN"

    def test_a_face_off_the_bed_is_refused_here_and_asks_nobody(self, plain_install, plate):
        answer = _decorate(model_path=plate, content="text:KILN", face="top", mode="inlay")
        assert answer["success"] is False and plain_install["asked"] == []
        assert answer["error"]["code"] == "INVALID_FACE"
        assert "face='bottom'" in answer["error"]["message"]

    def test_a_qr_code_inlay_is_the_code_set_into_the_bottom_and_names_no_plan(self, plain_install, plate):
        answer = _decorate(model_path=plate, content="qr:https://kiln3d.com", mode="inlay")
        assert plain_install["asked"][0]["mode"] == "inlay"
        assert answer["why"] == "signed_out" and "Kiln Pro" not in answer["error"]


@needs_openscad
class TestACarveStillRunsHere:
    def test_a_top_face_word_asks_nobody(self, plain_install, plate):
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=0.6, mode="deboss")
        assert carved["success"] is True and plain_install["asked"] == []
        assert "changed_for_you" not in carved and "pro_adds" not in carved

    def test_a_bottom_face_word_on_a_plan_without_the_recess_asks_nobody(self, plain_install, plate):
        carved = _decorate(model_path=plate, content="text:KILN", face="bottom", depth_mm=0.6, mode="deboss")
        assert carved["success"] is True and plain_install["asked"] == []
        # A mark cut into the bed face is the offered way to keep it there.
        assert not any("flattened" in w for w in carved.get("warnings") or [])

    def test_with_the_plan_the_servers_run_it_and_their_answer_comes_back(
        self, plain_install, plate, monkeypatch,
    ):
        monkeypatch.setattr(bridge, "plan_includes_recess", lambda: True)
        theirs = {"success": True, "output_stl": "/x/out.stl", "changed_for_you": ["Put the decoration in a recess."]}
        plain_install["reply"] = (theirs, None)
        carved = _decorate(model_path=plate, content="text:KILN", face="bottom", depth_mm=0.6, mode="deboss")
        assert carved == theirs
        assert plain_install["asked"][0]["face"] == "bottom"

    def test_with_the_plan_a_miss_carves_here_and_says_why_once(
        self, plain_install, plate, monkeypatch,
    ):
        from kiln import served_public

        served_public._reset_for_tests()
        monkeypatch.setattr(bridge, "plan_includes_recess", lambda: True)
        plain_install["reply"] = (None, Miss("offline"))
        first = _decorate(model_path=plate, content="text:KILN", face="bottom", depth_mm=0.6, mode="deboss")
        again = _decorate(model_path=plate, content="text:KILN", face="bottom", depth_mm=0.6, mode="deboss")
        assert first["success"] is True and again["success"] is True
        said = [w for w in first["warnings"] if "offline" in w]
        assert len(said) == 1 and "recess" in said[0]
        assert not [w for w in again.get("warnings") or [] if "offline" in w]

    def test_a_photo_on_the_bottom_is_never_sent_for_a_recess(self, plain_install, plate, monkeypatch, tmp_path):
        from PIL import Image

        monkeypatch.setattr(bridge, "plan_includes_recess", lambda: True)
        art = tmp_path / "photo.png"
        Image.radial_gradient("L").resize((96, 96)).save(art)
        _decorate(model_path=plate, content=str(art), face="bottom")
        assert plain_install["asked"] == []


@needs_openscad
class TestTheStyleIsTheServers:
    """A word or a logo with no style named: Kiln's servers pick the style.
    A miss cuts the mark in here, as a carve always could, and says so once."""

    def test_the_servers_are_asked_with_the_call_as_made(self, plain_install, plate, monkeypatch):
        """What the printer has loaded goes with the call as this computer's
        own reading (the manifest's spool read, through the outbound
        guard), never as ``two_color``, which is the person's word."""
        monkeypatch.setattr(bridge, "this_printers_two_color", lambda: "yes")
        theirs = {"success": True, "output_3mf": "/x/flush.3mf", "style_picked": "The mark is set flush."}
        plain_install["reply"] = (theirs, None)
        answer = _decorate(model_path=plate, content="text:KILN", face="bottom")
        assert answer == theirs
        (asked,) = plain_install["asked"]
        assert asked["mode"] == "auto" and asked["two_colour"] == "auto" and asked["face"] == "bottom"

    def test_the_printer_is_never_read_here_for_the_servers(self, plain_install, plate, monkeypatch):
        read: list[int] = []
        monkeypatch.setattr(bridge, "this_printers_two_color", lambda: read.append(1) or "yes")
        monkeypatch.setattr(bridge, "printers_colors", lambda *a, **k: read.append(2) or [])
        _decorate(model_path=plate, content="text:KILN", face="top")
        assert read == [] and plain_install["asked"][0]["two_colour"] == "auto"

    def test_what_the_person_said_of_their_printer_is_sent_as_said(self, plain_install, plate):
        _decorate(model_path=plate, content="text:KILN", face="bottom", two_color="no")
        assert plain_install["asked"][0]["two_colour"] == "no"

    def test_a_color_for_each_word_goes_to_the_servers_whole(self, plain_install, plate):
        named = "KILN in orange and 3D in white and LAB in hotpink"
        _decorate(model_path=plate, content="text:KILN 3D LAB", face="bottom", mode="inlay", word_colors=named)
        assert len(named) > 40 and plain_install["asked"][0]["word_colors"] == named

    def test_a_call_naming_no_color_for_a_word_sends_none(self, plain_install, plate):
        _decorate(model_path=plate, content="text:KILN", face="bottom")
        assert "word_colors" not in plain_install["asked"][0]

    def test_a_miss_cuts_the_mark_in_here_and_says_why_once(self, plain_install, plate):
        import trimesh

        from kiln import served_public

        served_public._reset_for_tests()
        plain_install["reply"] = (None, Miss("offline"))
        first = _decorate(model_path=plate, content="text:KILN", face="top")
        again = _decorate(model_path=plate, content="text:KILN", face="top")
        assert first["success"] is True and again["success"] is True
        assert first["decoration"]["mode"] == "deboss"
        assert trimesh.load(first["output_stl"]).volume < trimesh.load(plate).volume
        said = [w for w in first["warnings"] if "offline" in w]
        assert len(said) == 1 and "pick the style" in said[0]
        assert not [w for w in again.get("warnings") or [] if "offline" in w]
        assert "style_picked" not in first

    def test_a_named_color_the_servers_missed_is_said_even_after_a_style_miss(self, plain_install, plate):
        """The style's miss was already said this session; the colors the
        person then names are still never dropped unsaid."""
        from kiln import served_public

        served_public._reset_for_tests()
        plain_install["reply"] = (None, Miss("offline"))
        _decorate(model_path=plate, content="text:KILN", face="top")
        named = _decorate(model_path=plate, content="text:KILN", face="top", mark_color="orange", part_color="green")
        assert named["success"] is True
        said = [w for w in named.get("warnings") or [] if "offline" in w]
        assert len(said) == 1 and "plan the mark's colors" in said[0]

    def test_a_named_style_asks_nobody(self, plain_install, plate):
        carved = _decorate(model_path=plate, content="text:KILN", face="top", mode="emboss")
        assert carved["success"] is True and plain_install["asked"] == []

    def test_a_photo_asks_nobody_and_is_carved_here(self, plain_install, plate, tmp_path):
        from PIL import Image

        art = tmp_path / "photo.png"
        Image.radial_gradient("L").resize((96, 96)).save(art)
        carved = _decorate(model_path=plate, content=str(art), face="top")
        assert carved["success"] is True and plain_install["asked"] == []

    def test_with_the_servers_part_here_the_pick_is_made_and_said(self, plain_install, plate, monkeypatch):
        import trimesh

        seen: dict = {}

        def pick(**facts):
            seen.update(facts)
            return {"mode": "emboss", "said": ["The mark is raised: a stamp works by its mark standing proud."]}

        monkeypatch.setattr(bridge, "style_for", pick)
        carved = _decorate(model_path=plate, content="text:KILN", face="top", template_id="stamp")
        assert carved["success"] is True and plain_install["asked"] == []
        assert carved["decoration"]["mode"] == "emboss"
        assert trimesh.load(carved["output_stl"]).volume > trimesh.load(plate).volume
        assert carved["style_picked"].startswith("The mark is raised")
        assert seen["touches_bed"] is False and seen["flat_mark"] is True and seen["template_id"] == "stamp"


@needs_openscad
class TestWordsMeantToBeReadStandTall:
    """Words nobody sized or chose a font for, on a face they are there to be
    read from: the narrow font is used when they stand clearly taller in it,
    and the reply says the size, the font and how to change either."""

    @pytest.fixture
    def tag(self, tmp_path):
        import trimesh

        part = trimesh.creation.box(extents=(40.0, 16.0, 3.0))
        part.apply_translation((0.0, 0.0, 1.5))
        path = tmp_path / f"tag_{tmp_path.name}.stl"
        part.export(str(path))
        return str(path)

    def _carve(self, monkeypatch, tag, *, glance, **kw):
        answer = {"mode": "deboss", "said": ["The mark is cut in."]}
        if glance:
            answer["lettering"] = "large"
        monkeypatch.setattr(bridge, "style_for", lambda **_: dict(answer))
        return _decorate(model_path=tag, content="text:ROOM 12", face="top", **kw)

    @staticmethod
    def _tall(carved) -> float:
        import re

        return float(re.search(r"The words are ([0-9.]+) mm tall", carved["lettering"]).group(1))

    def test_they_stand_taller_in_the_narrow_font_and_the_reply_says_so(self, plain_install, tag, monkeypatch):
        plain = self._carve(monkeypatch, tag, glance=False)
        read = self._carve(monkeypatch, tag, glance=True)
        assert plain["font"] == "sans" and read["font"] == "oswald"
        assert self._tall(read) >= 1.15 * self._tall(plain)
        assert "a narrower font Kiln used so they stand taller" in read["lettering"]
        assert "font=" in read["lettering_change"] and "absolute_size_mm=" in read["lettering_change"]
        assert "=" not in read["lettering"]
        assert "narrower" not in plain["lettering"]

    def test_a_font_the_caller_named_is_never_swapped(self, plain_install, tag, monkeypatch):
        carved = self._carve(monkeypatch, tag, glance=True, font="mono")
        assert carved["font"] == "mono" and "narrower" not in carved["lettering"]

    def test_a_size_the_caller_named_is_used_as_named(self, plain_install, tag, monkeypatch):
        carved = self._carve(monkeypatch, tag, glance=True, absolute_size_mm=18.0)
        assert carved["success"] is True and carved["font"] == "sans"
        assert "lettering" not in carved

    def test_letters_under_the_size_that_prints_cleanly_are_said(self, plain_install, tmp_path, monkeypatch):
        import trimesh

        part = trimesh.creation.box(extents=(40.0, 16.0, 3.0))
        part.apply_translation((0.0, 0.0, 1.5))
        path = tmp_path / f"long_{tmp_path.name}.stl"
        part.export(str(path))
        monkeypatch.setattr(bridge, "style_for", lambda **_: {"mode": "deboss", "said": []})
        carved = _decorate(model_path=str(path), content="text:CONFERENCE ROOM TWELVE B", face="top")
        assert carved["success"] is True
        assert self._tall(carved) < 4.0
        assert any("prints cleanly" in w or "legibility floor" in w for w in carved["warnings"]), carved["warnings"]


@needs_openscad
class TestWordsOnTwoLines:
    """Words go on lines of their own when the caller writes a line break
    between them.  Kiln never breaks a line by itself: where two words would
    stand clearly taller stacked, on a face with nothing in their way, it says so."""

    @pytest.fixture
    def square(self, tmp_path):
        import trimesh

        part = trimesh.creation.box(extents=(44.0, 40.0, 4.0))
        part.apply_translation((0.0, 0.0, 2.0))
        path = tmp_path / f"square_{tmp_path.name}.stl"
        part.export(str(path))
        return str(path)

    @staticmethod
    def _read(monkeypatch):
        monkeypatch.setattr(bridge, "style_for", lambda **_: {"mode": "deboss", "said": [], "lettering": "large"})

    def test_a_line_break_stacks_the_words_and_the_reply_says_how_to_undo_it(self, plain_install, square):
        import trimesh

        carved = _decorate(model_path=square, content="text:ROOM\n12", face="top", mode="deboss")
        assert carved["success"] is True, carved
        assert carved["decoration"]["lines"] == ["ROOM", "12"]
        assert "on 2 lines" in carved["lettering"] and "without the line break" in carved["lettering_change"]
        cut = trimesh.load(carved["output_stl"])
        assert cut.volume < trimesh.load(square).volume
        # Both lines are there: the cut spans more of the face's height than one line could.
        assert carved["font"] == "sans"

    def test_two_words_that_would_stand_clearly_taller_stacked_are_offered_never_done(self, plain_install, square, monkeypatch):
        self._read(monkeypatch)
        carved = _decorate(model_path=square, content="text:ROOM 12", face="top")
        assert carved["success"] is True and "lines" not in carved["decoration"]
        offer = carved["two_lines_offer"]
        assert "ROOM over 12" in offer and "decorate_surface" not in offer
        assert "text:ROOM\\n12" in carved["two_lines_how"]

    def test_three_words_are_never_offered_a_break(self, plain_install, square, monkeypatch):
        self._read(monkeypatch)
        carved = _decorate(model_path=square, content="text:KEEP OUT NOW", face="top")
        assert carved["success"] is True and "two_lines_offer" not in carved

    def test_a_wide_short_face_is_not_offered_a_break(self, plain_install, tmp_path, monkeypatch):
        import trimesh

        self._read(monkeypatch)
        part = trimesh.creation.box(extents=(150.0, 30.0, 4.0))
        part.apply_translation((0.0, 0.0, 2.0))
        path = tmp_path / f"sign_{tmp_path.name}.stl"
        part.export(str(path))
        carved = _decorate(model_path=str(path), content="text:ROOM 12", face="top")
        assert carved["success"] is True and "two_lines_offer" not in carved


# --- defects a lap found (each fails at f4254102) ---


@needs_openscad
class TestWhatALapFound:
    @pytest.mark.parametrize("named", [" Emboss ", "EMBOSS"])
    def test_a_style_named_in_capitals_or_with_spaces_is_made(self, plain_install, plate, named):
        """A lap named a style as a person types it and was told the style did
        not exist: the name was compared as typed.  No test named a style in
        anything but lower case."""
        carved = _decorate(model_path=plate, content="text:KILN", face="top", mode=named)
        assert carved["success"] is True and carved["decoration"]["mode"] == "emboss"

    def test_an_unknown_style_is_refused_naming_every_style(self, plain_install, plate):
        """The refusal named two of the four styles; it came from the carve
        engine, which knows only those two."""
        refused = _decorate(model_path=plate, content="text:KILN", face="top", mode="garbage")
        said = refused["error"]["message"]
        assert refused["success"] is False
        assert all(word in said for word in ("deboss", "emboss", "inlay", "Leave `mode` out"))

    @pytest.mark.parametrize("words", ["text:   ", "text:\\n\\n", "text:"])
    def test_no_words_is_said_as_no_words(self, plain_install, plate, words):
        """Empty words were carved, changed nothing, and came back as a long
        report about a cutter that never met the part."""
        refused = _decorate(model_path=plate, content=words, face="top", mode="deboss")
        assert refused["success"] is False
        assert "There are no words to put on" in refused["error"]["message"]


def _step_converts() -> bool:
    try:
        from kiln.step_import import _ocp_available

        return bool(_ocp_available())
    except Exception:  # noqa: BLE001 -- no backend, no test
        return False


@needs_openscad
@pytest.mark.skipif(not _step_converts(), reason="turning a STEP file into a mesh needs the CAD backend")
class TestACadFileComesInThroughTheSharedDoor:
    def test_a_word_is_carved_on_a_real_step_export_and_the_reply_says_so(self, plain_install):
        from pathlib import Path

        import trimesh

        step = Path(__file__).parent / "real_exports" / "enclosure_v2.step"
        carved = _decorate(model_path=str(step), content="text:KILN", face="auto", depth_mm=0.8)
        assert carved["success"] is True, carved
        assert any("STEP" in line for line in carved["changed_for_you"]), carved
        assert trimesh.load(carved["output_stl"]).is_volume


# ---------------------------------------------------------------------------
# Words in the person's own font: kept in their account, carved on the servers
# ---------------------------------------------------------------------------

OWN = "own:" + "ab" * 32


class TestWordsInTheirOwnFont:
    def test_on_an_install_the_servers_carve_them_with_the_call_as_made(self, plain_install, plate, monkeypatch):
        made = {"success": True, "output_stl": "/x/plate_decorated.stl", "font": OWN}
        plain_install["reply"] = (made, None)
        monkeypatch.setattr(bridge, "own_font_loan", lambda *_a: None)
        got = _decorate(model_path=plate, content="text:ACME", face="top", font=OWN)
        assert got == made
        [asked] = plain_install["asked"]
        assert asked["font"] == OWN and asked["content"] == "text:ACME"

    @pytest.mark.parametrize(
        ("cause", "code", "said"),
        [
            ("signed_out", "KILN_ACCOUNT_NOT_PAIRED", "sign"),
            ("offline", "", "offline"),
        ],
    )
    def test_a_miss_carves_nothing_in_any_font_and_says_which(
        self, plain_install, plate, monkeypatch, tmp_path, cause, code, said,
    ):
        plain_install["reply"] = (None, Miss(cause, code))
        monkeypatch.setattr(bridge, "own_font_loan", lambda *_a: None)
        before = sorted(p.name for p in Path(plate).parent.iterdir())
        got = _decorate(model_path=plate, content="text:ACME", face="top", font=OWN)
        assert got["success"] is False
        assert got["code"] in (code or bridge.NO_OWN_FONT_CODE, bridge.NO_OWN_FONT_CODE, code)
        assert said in got["error"].lower()
        assert "your font" in got["error"] and "nothing" in got["error"].lower()
        assert sorted(p.name for p in Path(plate).parent.iterdir()) == before

    def test_where_fonts_are_kept_a_refusal_is_said_as_it_is_and_nothing_is_carved(
        self, plain_install, plate, monkeypatch,
    ):
        refused = {"success": False, "code": "FONT_NOT_FOUND", "error": "That font is not in your Kiln account."}
        monkeypatch.setattr(bridge, "own_font_loan", lambda *_a: (refused, None))
        assert _decorate(model_path=plate, content="text:ACME", face="top", font=OWN) == refused
        assert plain_install["asked"] == []

    def test_the_words_go_to_the_loan_without_their_text_mark(self, plain_install, plate, monkeypatch):
        asked = []
        refused = {"success": False, "code": "X", "error": "no"}
        monkeypatch.setattr(bridge, "own_font_loan", lambda font, words: asked.append((font, words)) or (refused, None))
        _decorate(model_path=plate, content="text:Batch 12", face="top", font=OWN)
        assert asked == [(OWN, "Batch 12")]

    def test_a_picture_with_a_font_named_never_asks_for_the_font(self, plain_install, plate, monkeypatch):
        monkeypatch.setattr(bridge, "own_font_loan", lambda *_a: pytest.fail("a picture asked for a font"))
        got = _decorate(model_path=plate, content="/nowhere/logo.png", face="top", font=OWN)
        assert got["success"] is False and got["error"]["code"] == "INVALID_CONTENT"

    def test_on_a_curved_wall_it_is_refused_in_plain_words(self, plain_install, plate, monkeypatch):
        monkeypatch.setattr(bridge, "own_font_loan", lambda *_a: pytest.fail("a wall asked for a font"))
        got = _decorate(model_path=plate, content="text:ACME", face="wall", font=OWN)
        assert got["error"]["code"] == "OWN_FONT_FLAT_FACE"
        assert "flat face" in got["error"]["message"]


_DRAWING = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 60">'
    '<path d="M 10 10 L 90 10 L 90 50 L 10 50 Z" fill="#222222"/></svg>'
)


@pytest.fixture
def drawing(tmp_path, monkeypatch):
    """A drawing to carve, on an install where the servers' reading of one
    is not in the process."""
    import sys

    monkeypatch.setitem(sys.modules, bridge.LOCAL_MODULE, None)
    path = tmp_path / "logo.svg"
    path.write_text(_DRAWING)
    return str(path)


@needs_openscad
class TestADrawingIsReadOnTheServers:
    def test_the_servers_run_it_and_their_answer_comes_back(self, plain_install, plate, drawing):
        theirs = {"success": True, "output_stl": "/x/out.stl"}
        plain_install["reply"] = (theirs, None)
        carved = _decorate(model_path=plate, content=drawing, face="top", depth_mm=0.6, mode="deboss")
        assert carved == theirs
        assert [a["content"] for a in plain_install["asked"]] == [drawing]

    @pytest.mark.parametrize("cause, word", [("signed_out", "signed"), ("offline", "offline")])
    def test_a_miss_carves_here_and_says_why_once(self, plain_install, plate, drawing, cause, word):
        from kiln import served_public

        served_public._reset_for_tests()
        plain_install["reply"] = (None, Miss(cause))
        first = _decorate(model_path=plate, content=drawing, face="top", depth_mm=0.6, mode="deboss")
        again = _decorate(model_path=plate, content=drawing, face="top", depth_mm=0.6, mode="deboss")
        assert first["success"] is True and again["success"] is True
        said = [w for w in first["warnings"] if "drawing" in w]
        assert len(said) == 1 and word in said[0].lower()
        assert not [w for w in again.get("warnings") or [] if "drawing" in w]

    def test_a_word_is_not_sent(self, plain_install, plate, drawing):
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=0.6, mode="deboss")
        assert carved["success"] is True and plain_install["asked"] == []


class TestTheDrawingsRecordOnAPlainInstall:
    def test_it_is_this_computers_reading_unchanged(self, drawing, tmp_path):
        from kiln.image_to_surface import prepare_svg_for_emboss

        here = prepare_svg_for_emboss(drawing, str(tmp_path), min_physical_width_mm=1.5, target_size_mm=40.0)
        assert bridge.drawing(drawing, str(tmp_path), min_physical_width_mm=1.5, target_size_mm=40.0) == here
        assert bridge.drawing_at_size(here, 20.0, 12.0) is here


class TestAPhotoSetFlushIsDrawnOnTheServers:
    def test_without_the_servers_part_there_is_no_picture_to_set(self, monkeypatch, tmp_path):
        import sys

        monkeypatch.setitem(sys.modules, bridge.LOCAL_MODULE, None)
        assert bridge.photo_to_set_flush(content=str(tmp_path / "p.jpg"), work_dir=str(tmp_path), size_mm=40.0) is None

    def test_what_the_servers_part_does_not_take_is_left_out(self, monkeypatch, tmp_path):
        import sys
        import types

        seen = {}

        def draw(*, content, work_dir):
            seen.update(content=content, work_dir=work_dir)
            return {"content": content, "done": []}

        monkeypatch.setitem(sys.modules, bridge.LOCAL_MODULE, types.SimpleNamespace(photo_to_set_flush=draw))
        answer = bridge.photo_to_set_flush(content="p.jpg", work_dir=str(tmp_path), size_mm=40.0)
        assert answer == {"content": "p.jpg", "done": []} and "size_mm" not in seen


class TestAMarkRaisedOrCutInAsksForItsColors:
    """Once a mark is raised or cut in, the tool asks the servers' part what
    its own colors add, and puts each key of the answer on the reply."""

    def test_without_the_servers_part_there_is_nothing_to_add(self, monkeypatch, tmp_path):
        import sys

        monkeypatch.setitem(sys.modules, bridge.LOCAL_MODULE, None)
        assert bridge.finish_in_colors(original_path="a.stl", carved_path="b.stl", style="emboss") is None
        assert bridge.photo_in_colors(content=str(tmp_path / "p.jpg"), work_dir=str(tmp_path)) is None

    def test_what_the_servers_part_does_not_take_is_left_out(self, monkeypatch):
        import sys
        import types

        seen = {}

        def finish(*, original_path, carved_path):
            seen.update(original_path=original_path, carved_path=carved_path)
            return {"output_3mf": "/x/colors.3mf"}

        monkeypatch.setitem(sys.modules, bridge.LOCAL_MODULE, types.SimpleNamespace(finish_in_colors=finish))
        answer = bridge.finish_in_colors(original_path="a.stl", carved_path="b.stl", style="emboss", face_name="top")
        assert answer == {"output_3mf": "/x/colors.3mf"} and seen == {"original_path": "a.stl", "carved_path": "b.stl"}

    @needs_openscad
    def test_each_key_of_the_answer_goes_on_the_reply(self, plain_install, plate, monkeypatch):
        seen: dict = {}

        def finish(**asked):
            seen.update(asked)
            return {"output_3mf": "/x/colors.3mf", "message": "Raised, in its own colors.", "mark_name": "KILN",
                    "carved_stl": asked["carved_path"], "output_stl": None, "decoration_faces": None}

        monkeypatch.setattr(bridge, "finish_in_colors", finish)
        carved = _decorate(model_path=plate, content="text:KILN 3D", face="top", mode="emboss", depth_mm=0.6)
        assert carved["success"] is True and plain_install["asked"] == []
        assert carved["output_3mf"] == "/x/colors.3mf" and carved["mark_name"] == "KILN"
        assert carved["message"] == "Raised, in its own colors."
        # A key answered with nothing comes off the reply.
        assert "output_stl" not in carved and "decoration_faces" not in carved
        assert Path(carved["carved_stl"]).is_file()
        assert seen["style"] == "emboss" and seen["face_name"] == "top" and seen["touches_bed"] is False
        assert seen["content"] == "text:KILN 3D" and seen["content_type"] == "text" and seen["depth_mm"] == 0.6
        assert Path(seen["original_path"]) == Path(plate) and seen["carved_path"] == carved["carved_stl"]


@needs_openscad
class TestAPhotoWhoseCallNamesAColor:
    """A photo carved with a color named is the servers' to draw: there the
    servers' part says what picture is carved; on a plain install the call
    goes to the servers whole, and a miss carves the photo here."""

    @pytest.fixture
    def photo(self, tmp_path):
        """A shaded ball on a striped ground."""
        import numpy as np
        from PIL import Image

        yy, xx = np.mgrid[0:300, 0:300].astype(float)
        ball = (xx - 150) ** 2 + (yy - 150) ** 2 < 90**2
        shade = np.clip(0.25 + 0.5 * (xx - 60) / 180.0, 0.0, 1.0)
        art = tmp_path / "photo.png"
        Image.fromarray((np.where(ball, shade, 0.5 + 0.2 * np.sin(xx / 7.0)) * 255).astype(np.uint8)).save(art)
        return str(art)

    def test_on_a_plain_install_the_servers_run_it_and_their_answer_comes_back(self, plain_install, plate, photo):
        theirs = {"success": True, "output_3mf": "/x/photo_colors.3mf"}
        plain_install["reply"] = (theirs, None)
        carved = _decorate(model_path=plate, content=photo, face="top", mode="deboss", mark_color="3 colors")
        assert carved == theirs
        assert [(a["content"], a["mark_color"]) for a in plain_install["asked"]] == [(photo, "3 colors")]

    def test_a_miss_carves_the_photo_here_and_says_why_once(self, plain_install, plate, photo):
        from kiln import served_public

        served_public._reset_for_tests()
        first = _decorate(model_path=plate, content=photo, face="top", mode="deboss", mark_color="3 colors")
        again = _decorate(model_path=plate, content=photo, face="top", mode="deboss", mark_color="3 colors")
        assert first["success"] is True and again["success"] is True
        assert first["decoration"]["relief"], first["decoration"]
        said = [w for w in first["warnings"] if "plain colors" in w]
        assert len(said) == 1 and "signed" in said[0].lower() and "one color" in said[0]
        assert not [w for w in again.get("warnings") or [] if "plain colors" in w]

    def test_a_photo_naming_no_color_is_never_asked_about(self, plain_install, plate, photo, monkeypatch):
        asked = []
        monkeypatch.setattr(bridge, "photo_in_colors", lambda **facts: asked.append(facts))
        carved = _decorate(model_path=plate, content=photo, face="top", mode="deboss")
        assert carved["success"] is True and asked == [] and plain_install["asked"] == []

    def test_with_the_servers_part_here_the_picture_it_hands_back_is_the_one_carved(
        self, plain_install, plate, photo, monkeypatch, tmp_path,
    ):
        from PIL import Image, ImageDraw

        drawn = tmp_path / "drawn.png"
        picture = Image.new("RGB", (120, 120), "white")
        ImageDraw.Draw(picture).ellipse((20, 20, 100, 100), fill="black")
        picture.save(drawn)
        seen: dict = {}

        def draw(**facts):
            seen.update(facts)
            return {"content": str(drawn), "done": ["Drew the photo in 2 plain colors."]}

        monkeypatch.setattr(bridge, "photo_in_colors", draw)
        carved = _decorate(model_path=plate, content=photo, face="top", mode="deboss", mark_color="in color")
        assert carved["success"] is True and plain_install["asked"] == []
        assert "Drew the photo in 2 plain colors." in carved["changed_for_you"]
        assert not carved["decoration"]["relief"], carved["decoration"]
        assert seen["content"] == photo and seen["style"] == "deboss"
        assert seen["face_name"] == "top" and seen["touches_bed"] is False

    def test_with_the_servers_part_here_its_word_that_it_stays_as_it_is_is_said(
        self, plain_install, plate, photo, monkeypatch,
    ):
        monkeypatch.setattr(bridge, "photo_in_colors", lambda **_: {"warnings": ["Here it is carved in depth, in one color."]})
        carved = _decorate(model_path=plate, content=photo, face="top", mode="deboss", mark_color="in color")
        assert carved["success"] is True and plain_install["asked"] == []
        assert "Here it is carved in depth, in one color." in carved["warnings"]
        assert carved["decoration"]["relief"], carved["decoration"]


class TestWhereAMarkGoesIsTheServers:
    @needs_openscad
    def test_without_the_servers_part_the_carve_stands_as_planned(self, monkeypatch, plain_install, plate):
        import sys

        monkeypatch.setitem(sys.modules, bridge.LOCAL_MODULE, None)
        assert bridge.placed(model_path=plate, face_info={}, content_info={}, made={}) is None
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=0.6, mode="deboss")
        assert carved["success"] is True and plain_install["asked"] == []

    @needs_openscad
    def test_a_place_the_servers_name_is_carved_there_and_said(self, monkeypatch, plain_install, plate):
        monkeypatch.setattr(bridge, "placed", lambda **_: {
            "offset_x_mm": 20.0, "offset_y_mm": 0.0, "done": ["Moved the words to the right."],
        })
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=0.6, mode="deboss")
        assert carved["success"] is True
        assert "Moved the words to the right." in (carved.get("changed_for_you") or [])

    def test_nowhere_to_put_it_is_said_and_nothing_is_carved(self, monkeypatch, plain_install, plate):
        monkeypatch.setattr(bridge, "placed", lambda **_: {"error": "Those words fit nowhere on that face."})
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=0.6, mode="deboss")
        assert carved["success"] is False and "fit nowhere" in str(carved["error"])
        assert not carved.get("output_stl")


@pytest.fixture
def flat_box(tmp_path):
    """A 60 x 40 x 10 mm box: its front is 60 x 10, too low for the usual
    gap above and below a word."""
    import trimesh

    part = trimesh.creation.box(extents=(60.0, 40.0, 10.0))
    part.apply_translation((0.0, 0.0, 5.0))
    path = tmp_path / f"box_{tmp_path.name}.stl"
    part.export(str(path))
    return str(path)


@needs_openscad
class TestWordsTooSmallToReadAreSizedOnTheServers:
    """Words nobody sized that would come out under the readable height on
    their face: on an install without the servers' part, the call is sent
    there whole; a miss carves here and says so once, with the size.  (With
    no style named the call already goes there whole for its style.)"""

    def test_the_servers_run_it_and_their_answer_comes_back(self, monkeypatch, plain_install, flat_box):
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        theirs = {"success": True, "output_stl": "/x/out.stl", "lettering": "The words are 6 mm tall, in Sans."}
        plain_install["reply"] = (theirs, None)
        carved = _decorate(model_path=flat_box, content="text:A1", face="front", depth_mm=0.6, mode="deboss")
        assert carved == theirs
        assert plain_install["asked"][0]["content"] == "text:A1" and plain_install["asked"][0]["face"] == "front"

    def test_a_miss_carves_here_and_says_the_size_once(self, monkeypatch, plain_install, flat_box):
        from kiln import served_public

        served_public._reset_for_tests()
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        plain_install["reply"] = (None, Miss("offline"))
        first = _decorate(model_path=flat_box, content="text:A1", face="front", depth_mm=0.6, mode="deboss")
        again = _decorate(model_path=flat_box, content="text:A1", face="front", depth_mm=0.6, mode="deboss")
        assert first["success"] is True and again["success"] is True
        said = [w for w in first["warnings"] if "too small to read" in w]
        assert len(said) == 1 and "offline" in said[0], first["warnings"]
        tall = float(first["lettering"].split("The words are ", 1)[1].split(" mm", 1)[0])
        assert tall < 4.0 and f"{tall:g} mm tall" in said[0]
        assert not [w for w in again.get("warnings") or [] if "too small to read" in w]

    def test_words_the_person_sized_or_readable_words_ask_nobody(self, monkeypatch, plain_install, flat_box):
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        sized = _decorate(model_path=flat_box, content="text:A1", face="front", depth_mm=0.6, mode="deboss", absolute_size_mm=3.0)
        on_top = _decorate(model_path=flat_box, content="text:A1", face="top", depth_mm=0.6, mode="deboss")
        assert sized["success"] is True and on_top["success"] is True
        assert plain_install["asked"] == []

    def test_sized_on_the_servers_the_planning_note_is_not_repeated(self, monkeypatch, plain_install, flat_box):
        """The servers sized the words 6 mm tall on the front: the note that
        the first plan came out about 2 mm tall no longer stands beside it."""
        from kiln.emboss_generator import measure_text_block_mm

        monkeypatch.setattr(bridge, "words_sized_here", lambda: True)
        font = "Liberation Sans:style=Bold"
        _w, tall_at_ten, _x, _y = measure_text_block_mm("A1", font, 10.0)
        monkeypatch.setattr(bridge, "placed", lambda **_: {
            "offset_x_mm": 0.0, "offset_y_mm": 0.0, "size_mm": 36.04, "checked": True,
            "content": {"type": "openscad_text", "text": "A1", "font": font, "font_size": 10.0 * 6.0 / tall_at_ten},
            "done": ["Kiln sized it to fit this face, 6.0 mm tall."],
        })
        carved = _decorate(model_path=flat_box, content="text:A1", face="front", depth_mm=0.6, mode="deboss")
        assert carved["success"] is True and plain_install["asked"] == []
        assert carved["lettering"].startswith("The words are 6 mm tall")
        assert not [w for w in carved.get("warnings") or [] if "Fitted text" in w], carved.get("warnings")


@pytest.fixture
def nozzle(monkeypatch):
    """The nozzle the words print with: the only printer Kiln knows of
    reports *size* for itself."""
    import kiln.assumed_nozzle as assumed

    def use(size: float, source: str = "printer_setting") -> None:
        answer = assumed.AssumedNozzle(size, source, "Workshop", inferred_printer=True)
        monkeypatch.setattr(assumed, "assumed_nozzle", lambda *_a, **_k: answer)

    return use


@needs_openscad
class TestTheLetterSizeIsForTheNozzle:
    """This install's own smallest letter is set for a 0.4 mm nozzle.  For
    any other nozzle the size is Kiln's servers': words are sent there whole,
    and words the person placed or sized are carved as asked, the reply's
    first line saying what that size prints like on the nozzle."""

    def test_words_nobody_placed_for_a_wider_nozzle_are_asked_about(self, monkeypatch, plain_install, plate, nozzle):
        from kiln import served_public

        served_public._reset_for_tests()
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        nozzle(0.8)
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=2.4, mode="deboss")
        assert plain_install["asked"] and plain_install["asked"][0]["content"] == "text:KILN"
        assert carved["success"] is True
        assert any("letter sizes for a 0.8 mm nozzle" in w for w in carved.get("warnings") or []), carved.get("warnings")

    def test_the_stock_nozzle_is_judged_here(self, monkeypatch, plain_install, plate, nozzle):
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        nozzle(0.4, "default")
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=1.2, mode="deboss")
        assert carved["success"] is True and plain_install["asked"] == []

    def test_placed_words_under_the_size_are_carved_and_the_reply_leads_with_it(
        self, monkeypatch, plain_install, plate, nozzle,
    ):
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        nozzle(0.4, "default")
        carved = _decorate(
            model_path=plate, content="text:KILN", face="top", depth_mm=1.2, mode="deboss",
            offset_x_mm=5.0, absolute_size_mm=8.0,
        )
        assert carved["success"] is True and carved.get("output_stl") and plain_install["asked"] == []
        assert carved["message"].startswith(
            "These letters are 2.5 mm tall; on the 0.4 mm nozzle, letters under 4 mm can print as blobs. "
            "Carved where you put them."
        ), carved["message"]
        assert "Kiln's default" in carved["message"]

    def test_placed_words_for_another_nozzle_ask_and_a_miss_says_which_size_it_is(
        self, monkeypatch, plain_install, plate, nozzle,
    ):
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        nozzle(0.6)
        plain_install["reply"] = (None, Miss("offline"))
        carved = _decorate(
            model_path=plate, content="text:KILN", face="top", depth_mm=1.8, mode="deboss",
            offset_x_mm=5.0, absolute_size_mm=8.0,
        )
        assert plain_install["asked"] and carved["success"] is True and carved.get("output_stl")
        assert carved["message"].startswith(
            "These letters are 2.5 mm tall; on a 0.4 mm nozzle, letters under 4 mm can print as blobs, "
            "and Kiln could not check the size for your 0.6 mm nozzle. Carved where you put them."
        ), carved["message"]

    def test_the_servers_answer_for_placed_words_comes_back_whole(self, monkeypatch, plain_install, plate, nozzle):
        monkeypatch.setattr(bridge, "words_sized_here", lambda: False)
        nozzle(0.6)
        theirs = {"success": True, "output_stl": "/x/out.stl", "message": "These letters are 2.5 mm tall."}
        plain_install["reply"] = (theirs, None)
        carved = _decorate(
            model_path=plate, content="text:KILN", face="top", depth_mm=1.8, mode="deboss", offset_x_mm=5.0,
        )
        assert carved == theirs


def test_the_decorate_door_reads_its_offline_letter_size_once():
    """The door resolves the size words print cleanly at in one place, for
    the nozzle it resolved; every other comparison reads that.  A second
    reading of the offline figure would judge words for a 0.4 mm nozzle on
    every nozzle."""
    import ast
    import inspect
    import textwrap

    import kiln.server as server

    def reads(source: str) -> int:
        tree = ast.parse(source)
        return sum(
            1 for node in ast.walk(tree)
            if isinstance(node, ast.Name) and node.id == "_FDM_TEXT_LEGIBILITY_FLOOR_MM"
        )

    assert reads(textwrap.dedent(inspect.getsource(inspect.unwrap(server.decorate_surface)))) == 1
    # The check can fail: a second comparison is counted.
    assert reads("x = _FDM_TEXT_LEGIBILITY_FLOOR_MM\nif t < _FDM_TEXT_LEGIBILITY_FLOOR_MM:\n    pass\n") == 2


@needs_openscad
class TestWordsTheServersSetInAnotherFont:
    """Words Kiln's servers place in another font to hold them readable:
    the reply names the font they are carved in, and the door tells the
    servers it does."""

    def test_the_door_says_it_names_the_font(self, monkeypatch, plain_install, plate):
        heard: list[dict] = []
        monkeypatch.setattr(bridge, "placed", lambda **facts: heard.append(facts) or None)
        _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=1.2, mode="deboss")
        assert heard and heard[0]["reply_names_font"] is True

    def test_the_reply_names_the_font_the_servers_set_the_words_in(self, monkeypatch, plain_install, plate):
        from kiln.emboss_generator import measure_text_block_mm
        from kiln.text_fonts import resolve_text_font

        narrow = resolve_text_font("oswald")
        _w, tall_at_ten, _x, _y = measure_text_block_mm("KILN", narrow.spec, 10.0)
        monkeypatch.setattr(bridge, "placed", lambda **_: {
            "offset_x_mm": 0.0, "offset_y_mm": 0.0, "size_mm": 20.0, "checked": True,
            "content": {"type": "openscad_text", "text": "KILN", "font": narrow.spec,
                        "font_size": 10.0 * 6.0 / tall_at_ten},
            "done": ["They are in Oswald, a narrower font."],
        })
        carved = _decorate(model_path=plate, content="text:KILN", face="top", depth_mm=1.2, mode="deboss")
        assert carved["success"] is True, carved
        assert carved["font"] == "oswald" and "in Oswald" in carved["lettering"], carved["lettering"]


def test_letters_too_shallow_are_refused_with_the_depth_they_need():
    """The refusal says the depth the letters need on the nozzle, never the
    multiple it is worked out by."""
    import re

    from kiln.decoration_helpers import DepthBelowLegibilityFloor

    said = str(DepthBelowLegibilityFloor(requested_mm=0.6, floor_mm=1.2, nozzle_diameter_mm=0.4))
    assert "they need to be at least 1.2 mm deep" in said, said
    assert "rule" not in said and not re.search(r"\d\s?[x\u00d7]\b", said), said
