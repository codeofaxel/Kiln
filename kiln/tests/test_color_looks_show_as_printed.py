"""A look made only of color shows only where it is really printed in color.

Four halves, each through the door a person meets:

* what is LOADED on a printer is read, never "a unit is attached"
  (:func:`kiln._pro_decorate_bridge.printers_colors` and its summary);
* a file whose look is made only of color says so in itself, and keeps
  saying so through Kiln's slice (:mod:`kiln.color_only`);
* every print door's spool decision holds a print that would put that look
  in the same filament as the rest of the part (``_resolve_use_ams``);
* one filament change is written into a slice at the first layer above its
  height, with only a stop word and a message (:mod:`kiln.filament_change`).
"""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from kiln import _pro_decorate_bridge as bridge
from kiln import color_only, filament_change
from kiln.ams_routing import Tray
from kiln.multi_material import MultiMaterialStatus, none_status

GREEN, ORANGE = "#00A000", "#FF8000"


# ---------------------------------------------------------------------------
# What is loaded
# ---------------------------------------------------------------------------


class _Printer:
    """A printer whose unit reports *slots* (hex colors, or None)."""

    def __init__(self, kind: str = "ams", slots: tuple = ()) -> None:
        self._status = (
            none_status("t") if kind == "none"
            else MultiMaterialStatus(
                kind=kind, driven_by_kiln=kind in ("ams", "ams_lite"), source="t",
                slots=tuple(
                    Tray(slot=i, material="PLA", hex6=(c.lstrip("#") if c else None), name=f"A{i + 1}")
                    for i, c in enumerate(slots)
                ),
            )
        )

    def get_multi_material_status(self) -> MultiMaterialStatus:
        return self._status


@pytest.fixture
def one_printer(monkeypatch):
    """This computer's one printer, as *kind* with *slots* loaded."""
    import kiln.server as server

    def use(kind: str = "ams", slots: tuple = ()):
        adapter = _Printer(kind, slots)
        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "A1": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5", "access_code": "1234"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "A1")
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: adapter)
        monkeypatch.setattr(server, "_get_registry", lambda: type("R", (), {"get": lambda self, n: adapter})())
        return adapter

    return use


class TestWhatIsLoaded:
    @pytest.mark.parametrize(
        ("kind", "slots", "two"),
        [
            # A unit with one spool in it prints one color.
            ("ams_lite", (GREEN,), "no"),
            # Two spools of one color are one color.
            ("ams", ("#FFFFFF", "#FAFAFA"), "no"),
            ("ams", (GREEN, ORANGE), "yes"),
            ("none", (), "no"),
            # A loaded slot that did not say its color: not known.
            ("cfs", (GREEN, None), "unknown"),
        ],
    )
    def test_two_colors_means_two_colors_loaded(self, one_printer, kind, slots, two):
        one_printer(kind, slots)
        assert bridge.this_printers_two_colour() == two

    def test_each_loaded_slot_is_read_with_its_color_and_nothing_that_finds_the_printer(self, one_printer):
        one_printer("ams", (GREEN, ORANGE))
        (printer,) = bridge.printers_colors([ORANGE])
        assert printer["read"] and printer["unit"] == "ams" and printer["driven"]
        assert [s["color"] for s in printer["loaded"]] == [GREEN, ORANGE]
        assert [s["slot"] for s in printer["loaded"]] == ["slot A1", "slot A2"]
        assert "10.0.0.5" not in json.dumps(printer) and "1234" not in json.dumps(printer)

    def test_on_kilns_servers_the_callers_own_reading_is_read(self, monkeypatch):
        """There the servers have no printer: the reading the caller's
        install sent with the call is the one read.  Before, a call with
        the caller's printers answered "unknown" whatever they held."""
        from kiln import callers_printers

        status = _Printer("ams", (GREEN, ORANGE)).get_multi_material_status().to_dict()
        facts = {"printers": [{"name": "A1", "model": "bambu_a1", "is_default": True, "loaded_spools": status}]}
        with callers_printers.serving(facts):
            assert bridge.this_printers_two_colour() == "yes"
            assert bridge.printers_colors()[0]["model"] == "bambu_a1"

    def test_a_spool_read_is_asked_about_every_color_the_call_names(self, one_printer):
        from kiln import served_steps

        one_printer("ams", (GREEN,))
        done, refused = served_steps.read_first(
            "decorate_surface",
            [{"kind": "printer_facts", "want": ["every_loaded_spools"], "colours_from": ["mark_color", "part_color"]}],
            printer_name="", call={"mark_color": "orange", "part_color": GREEN},
        )
        assert refused is None
        fact = done["printer_facts"]["data"]["printers"][0]
        asked = [c["colour"] for c in fact["colour_availability"]["colours"]]
        assert asked == ["#FFA500", GREEN]


# ---------------------------------------------------------------------------
# The file says so in itself
# ---------------------------------------------------------------------------


def _box(path: Path, size: tuple, at: tuple) -> str:
    import trimesh

    box = trimesh.creation.box(extents=size)
    box.apply_translation(at)
    box.export(str(path))
    return str(path)


@pytest.fixture
def flush_file(tmp_path):
    """A part and a mark set flush into its bed face, as one print file in
    green and orange, carrying the note that its mark is color only."""
    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

    body = _box(tmp_path / "body.stl", (40, 40, 4), (0, 0, 2))
    mark = _box(tmp_path / "mark.stl", (10, 10, 0.2), (0, 0, 0.1))
    made = compose_multicolor_3mf(
        [ColorPart(stl_path=body, extruder=1, name="Lid", color=GREEN),
         ColorPart(stl_path=mark, extruder=2, name="KILN", color=ORANGE)],
        output_path=str(tmp_path / "lid.3mf"),
    )
    assert made["success"], made
    note = color_only.make_note([{"name": "KILN", "filament": 2}], what=color_only.MARK)
    assert color_only.write_into_3mf(made["output_path"], note)
    return made["output_path"]


class TestTheFileSaysSo:
    def test_a_3mf_keeps_the_note_and_the_model(self, flush_file):
        assert color_only.read_note(flush_file) == {
            "v": 1, "base": 1, "look": [{"name": "KILN", "filament": 2}], "what": "mark",
        }
        with zipfile.ZipFile(flush_file) as zf:
            assert "3D/3dmodel.model" in zf.namelist()

    def test_a_slice_of_it_keeps_the_note(self, flush_file, tmp_path):
        gcode = tmp_path / "lid.gcode"
        gcode.write_text(";LAYER_CHANGE\n;Z:0.2\nG1 X1\n")
        assert color_only.carry_into_gcode(flush_file, str(gcode))
        assert color_only.read_note(str(gcode))["look"][0]["name"] == "KILN"
        assert color_only.carry_into_gcode(flush_file, str(gcode))
        assert gcode.read_text().count(color_only.LINE_PREFIX) == 1

    @pytest.mark.parametrize(
        "note",
        [{"v": 1, "base": 1, "look": [{"name": "x", "filament": 1}]},
         {"v": 2, "base": 1, "look": [{"name": "x", "filament": 2}]},
         {"v": 1, "base": 0, "look": [{"name": "x", "filament": 2}]},
         {"v": 1, "base": 1, "look": "KILN"}],
    )
    def test_a_note_that_names_no_other_filament_is_no_note(self, note):
        assert color_only._validated(note) is None


# ---------------------------------------------------------------------------
# Every print door holds it
# ---------------------------------------------------------------------------


class _Ams:
    """A Bambu AMS with *colors* loaded, one per tray."""

    def __init__(self, *colors: str) -> None:
        self.colors = colors

    def get_ams_status(self) -> dict:
        trays = [
            {"slot": i, "tray_id": i, "name": f"A{i + 1}", "tray_type": "PLA", "tray_color": c.lstrip("#") + "FF"}
            for i, c in enumerate(self.colors)
        ]
        return {"units": [{"unit_id": 0, "name": "A", "module_name": "n3f/0", "trays": trays}],
                "ams_exist_bits": "1", "tray_exist_bits": "f"}


class _OneFeed:
    def get_multi_material_status(self):
        return none_status("t")


class _Unread:
    def get_multi_material_status(self):
        from kiln.multi_material import unknown_status

        return unknown_status("t", "it did not answer")


def _decide(adapter, path, use_ams="auto"):
    from kiln.server import _resolve_use_ams

    return _resolve_use_ams(use_ams, None, adapter, file_path=path)


class TestThePrintDoorHoldsIt:
    def test_a_one_feed_printer_is_held_with_the_two_ways_on(self, flush_file):
        decision = _decide(_OneFeed(), flush_file)
        assert decision.get("blocked") is True and decision["code"] == "COLOR_LOOK_WOULD_NOT_SHOW"
        (said,) = decision["warnings"]
        assert said.startswith("KILN on this part is made only of color")
        assert "Print it on a printer that holds every color" in said and "raised or cut-in shape" in said
        assert "Load a" not in said  # one feed: nothing to load beside it

    def test_both_colors_loaded_prints(self, flush_file):
        decision = _decide(_Ams(GREEN, ORANGE), flush_file)
        assert not decision.get("blocked"), decision
        assert len(set(decision["ams_mapping"])) == 2

    def test_two_colors_put_on_one_spool_are_held(self, flush_file):
        """The person's own slot map naming the part's spool for the mark too."""
        from kiln.server import _resolve_use_ams

        decision = _resolve_use_ams("auto", [0, 0], _Ams(GREEN, ORANGE), file_path=flush_file)
        assert decision.get("blocked") is True and decision["code"] == "COLOR_LOOK_WOULD_NOT_SHOW", decision

    def test_a_mark_color_no_spool_holds_is_never_printed_in_the_parts(self, tmp_path):
        """A shade near the part's: the gate offers another spool for it,
        never the part's own, and the print waits for the person."""
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

        body = _box(tmp_path / "b.stl", (40, 40, 4), (0, 0, 2))
        mark = _box(tmp_path / "m.stl", (10, 10, 0.2), (0, 0, 0.1))
        made = compose_multicolor_3mf(
            [ColorPart(stl_path=body, extruder=1, color=GREEN), ColorPart(stl_path=mark, extruder=2, color="#10B010")],
            output_path=str(tmp_path / "near.3mf"),
        )
        color_only.write_into_3mf(
            made["output_path"], color_only.make_note([{"name": "KILN", "filament": 2}], what=color_only.MARK),
        )
        decision = _decide(_Ams(GREEN, ORANGE), made["output_path"])
        assert decision.get("blocked") is True
        for option in decision.get("options") or []:
            if option.get("mapping"):
                assert len(set(option["mapping"])) == 2, option

    def test_a_slice_made_in_one_color_is_held_even_on_a_unit(self, flush_file, tmp_path):
        gcode = tmp_path / "flat.gcode"
        gcode.write_text("; filament_color = #00A000\n;LAYER_CHANGE\n;Z:0.2\nG1 X1\n")
        color_only.carry_into_gcode(flush_file, str(gcode))
        decision = _decide(_Ams(GREEN, ORANGE), str(gcode))
        assert decision.get("blocked") is True and decision["code"] == "COLOR_LOOK_WOULD_NOT_SHOW"

    def test_a_unit_with_nothing_loaded_yet_is_held_and_told_to_load_both(self, flush_file):
        """A brand-new unit: the print would run from the one spool on the
        holder, mark and part alike."""
        decision = _decide(_Ams(), flush_file)
        assert decision.get("blocked") is True and decision["code"] == "COLOR_LOOK_WOULD_NOT_SHOW"
        assert "Nothing is loaded in the printer's unit yet" in decision["warnings"][0]

    def test_a_brand_new_one_feed_printer_is_held_the_same_way(self, flush_file):
        from kiln.multi_material import MultiMaterialStatus

        class _EmptyMmu:
            def get_multi_material_status(self):
                return MultiMaterialStatus(kind="happy_hare", driven_by_kiln=False, source="t", slots=())

        decision = _decide(_EmptyMmu(), flush_file)
        assert decision.get("blocked") is True
        assert "Nothing is loaded in the printer's unit yet" in decision["warnings"][0]

    def test_no_printer_set_up_is_no_hold_here(self, flush_file, monkeypatch):
        """No printer: the print step answers on its own terms; nothing is
        judged against a printer that is not there."""
        import kiln.server as server

        def _none(name=None):
            raise RuntimeError("no printer is set up")

        monkeypatch.setattr(server, "_resolve_adapter", _none)
        decision, refusal = server._door_spools(None, file_path=flush_file)
        assert (decision, refusal) == ({}, None)

    def test_a_printer_that_could_not_be_read_is_told_not_held(self, flush_file):
        decision = _decide(_Unread(), flush_file)
        assert not decision.get("blocked")
        assert any("only when printed in its own filament" in w for w in decision["warnings"])

    def test_a_feed_the_caller_chose_is_their_choice_and_is_said(self, flush_file):
        """Their choice of one feed prints, and never unsaid: the one line
        says the mark will not show."""
        decision = _decide(_OneFeed(), flush_file, use_ams="false")
        assert not decision.get("blocked")
        assert sum("would not show" in w for w in decision.get("warnings") or []) == 1

    def test_a_chosen_feed_says_nothing_of_an_ordinary_file(self, tmp_path):
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

        body = _box(tmp_path / "b.stl", (40, 40, 4), (0, 0, 2))
        made = compose_multicolor_3mf([ColorPart(stl_path=body, extruder=1, color=GREEN)], output_path=str(tmp_path / "p.3mf"))
        decision = _decide(_OneFeed(), made["output_path"], use_ams="false")
        assert not any("would not show" in w for w in decision.get("warnings") or [])

    def test_an_ordinary_two_color_file_is_not_held(self, flush_file, tmp_path):
        plain = tmp_path / "plain.3mf"
        with zipfile.ZipFile(flush_file) as src, zipfile.ZipFile(plain, "w") as dst:
            for item in src.infolist():
                if item.filename != color_only.MEMBER:
                    dst.writestr(item, src.read(item.filename))
        assert not _decide(_OneFeed(), str(plain)).get("blocked")

    def test_the_hold_is_what_holds(self, flush_file, monkeypatch):
        """Mutation pin: without the check the one-feed print goes ahead."""
        import kiln.server as server

        monkeypatch.setattr(server, "_color_only_hold", lambda decision, *_: decision)
        assert not _decide(_OneFeed(), flush_file).get("blocked")


class TestEveryColorLookIsHeld:
    """A color picture or color zones vanish in one filament just as a
    flush mark does: the color doors' files say so too, and are held."""

    @pytest.mark.parametrize("method", ["normal", "z_height"])
    def test_a_colored_part_is_held_at_a_one_feed_printer(self, method, tmp_path):
        from kiln.server import mcp

        part = _box(tmp_path / f"cube_{method}.stl", (30, 30, 30), (0, 0, 15))
        made = mcp._tool_manager._tools["auto_color_by_region"].fn(
            input_path=part, num_colors=2, method=method,
        )
        assert made.get("success") is True, made
        assert color_only.read_note(made["multicolor_3mf"]) is not None
        decision = _decide(_OneFeed(), made["multicolor_3mf"])
        assert decision.get("blocked") is True and decision["code"] == "COLOR_LOOK_WOULD_NOT_SHOW"
        assert "The colors on this part are its whole look" in decision["warnings"][0]

    def test_a_carved_marks_painted_faces_are_not_held(self, tmp_path):
        """Painted onto a cut-in or raised mark's faces, the color sits on
        a shape that shows in one color: nothing to hold."""
        from kiln.multicolor_3mf import compose_painted_3mf

        tris = [((0, 0, 0), (10, 0, 0), (0, 10, 0)), ((0, 0, 1), (10, 0, 1), (0, 10, 1))]
        made = compose_painted_3mf(tris, [GREEN, ORANGE], output_path=str(tmp_path / "p.3mf"), color_only=False)
        assert color_only.read_note(made["output_path"]) is None


# ---------------------------------------------------------------------------
# One filament change
# ---------------------------------------------------------------------------


_SLICE = "\n".join(
    ["; header", "G28"]
    + [line for n in range(1, 21) for line in (";LAYER_CHANGE", f";Z:{n * 0.2:.1f}", ";HEIGHT:0.2", f"G1 Z{n * 0.2:.1f}", "G1 X1 E1")]
)


class TestOneFilamentChange:
    @pytest.fixture
    def changed(self, tmp_path):
        part = _box(tmp_path / "tag.stl", (30, 30, 3), (0, 0, 1.5))
        made = filament_change.part_with_change(
            part, after_mm=3.0, first=GREEN, then=ORANGE, lines=["M117 Swap to orange", "M400 U1"],
            color_words="orange",
        )
        assert made.get("output_3mf"), made
        return made["output_3mf"]

    def test_the_stop_goes_before_the_first_layer_above_its_height(self, changed, tmp_path):
        gcode = tmp_path / "tag.gcode"
        gcode.write_text(_SLICE)
        assert filament_change.apply_to_gcode(changed, str(gcode)) == {"layer": 16, "z_mm": 3.2}
        lines = gcode.read_text().split("\n")
        stop = lines.index("M400 U1")
        before = [line for line in lines[:stop] if line.startswith(";Z:")]
        assert before[-1] == ";Z:3.2" and lines.count("M400 U1") == 1
        assert filament_change.apply_to_gcode(changed, str(gcode)) is None
        assert gcode.read_text().split("\n").count("M400 U1") == 1

    def test_a_change_no_layer_reaches_is_said_not_dropped(self, changed, tmp_path):
        """A part sliced shorter than the change height: nothing is written,
        and the file is known to be missing its change."""
        gcode = tmp_path / "short.gcode"
        gcode.write_text(";LAYER_CHANGE\n;Z:0.2\nG1 X1\n;LAYER_CHANGE\n;Z:0.4\nG1 X2\n")
        assert filament_change.apply_to_gcode(changed, str(gcode)) is None
        assert filament_change.not_written(changed, str(gcode)) is True
        full = tmp_path / "full.gcode"
        full.write_text(_SLICE)
        assert filament_change.apply_to_gcode(changed, str(full))
        assert filament_change.not_written(changed, str(full)) is False
        assert filament_change.not_written(None, str(full)) is False

    def test_bambu_spelling_of_a_layer_is_read_too(self, changed, tmp_path):
        gcode = tmp_path / "tag.gcode"
        gcode.write_text(_SLICE.replace(";LAYER_CHANGE", "; CHANGE_LAYER").replace(";Z:", "; Z_HEIGHT: "))
        assert filament_change.apply_to_gcode(changed, str(gcode))["layer"] == 16

    @pytest.mark.parametrize(
        "lines",
        [["G28"], ["M117 hi", "G1 Z0"], ["M104 S0"], ["M117 hi"], ["M400 U1"] * 7, ["M117 a;M104 S0", "M600"]],
    )
    def test_only_a_stop_and_a_message_are_ever_written(self, lines):
        assert filament_change.make_note(after_mm=3.0, lines=lines) is None

    @pytest.mark.parametrize(("seconds", "kept"), [(3600, True), (600, True), (3601, False), (99999, False), (5, False)])
    def test_a_klipper_wait_is_kept_only_within_the_hour(self, seconds, kept):
        """A file from anywhere must not keep a paused printer hot for a day."""
        lines = [f"SET_IDLE_TIMEOUT TIMEOUT={seconds}", "PAUSE"]
        assert (filament_change.make_note(after_mm=3.0, lines=lines) is not None) is kept

    @pytest.mark.skipif(
        not Path("/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer").exists(), reason="needs PrusaSlicer",
    )
    def test_a_real_slice_stops_once_at_the_right_layer(self, tmp_path):
        """Through Kiln's own slice, with the slicer's own layer markers."""
        import trimesh

        from kiln.gcode import LAYER_CHANGE_LINE, LAYER_Z_LINE
        from kiln.slicer import slice_file
        from kiln.slicer_profiles import resolve_slicer_profile

        body = trimesh.creation.box(extents=(30, 30, 3))
        body.apply_translation((0, 0, 1.5))
        mark = trimesh.creation.box(extents=(10, 10, 1))
        mark.apply_translation((0, 0, 3.5))
        stl = tmp_path / "tag.stl"
        trimesh.util.concatenate([body, mark]).export(str(stl))
        made = filament_change.part_with_change(
            str(stl), after_mm=3.0, first=GREEN, then=ORANGE, lines=["M117 Swap to orange", "M600"],
        )
        result = slice_file(
            made["output_3mf"], output_dir=str(tmp_path), output_name="tag.gcode",
            profile=resolve_slicer_profile("prusa_mk4"),
            slicer_path="/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer",
        )
        assert result.success, result.message
        text = Path(result.output_path).read_text(errors="replace").split("\n")
        stops = [i for i, line in enumerate(text) if line.strip() == "M600"]
        assert len(stops) == 1
        # The stop opens the first layer printed above the change height,
        # whatever layer heights the printer's profile slices at.
        layers = [float(m.group(1)) for line in text[: stops[0]] if (m := LAYER_Z_LINE.match(line))]
        assert layers[-1] > 3.0 >= layers[-2]
        assert sum(1 for line in text[: stops[0]] if LAYER_CHANGE_LINE.match(line)) == len(layers)
        assert f"before layer {len(layers)} (Z {layers[-1]:g} mm), for the filament change" in result.message


@pytest.mark.skipif(shutil.which("openscad") is None, reason="carving needs OpenSCAD")
class TestTheDoorCarriesThePlan:
    """``decorate_surface`` carries out the color plan Kiln's servers hand
    it: the line, and the print file that keeps the colors."""

    @pytest.fixture
    def here(self, monkeypatch):
        import kiln.decoration_quota as allowance

        monkeypatch.setattr(bridge, "before_carve", lambda **_: None)
        monkeypatch.setattr(bridge, "sketch_face", lambda *_: None)
        monkeypatch.setattr(bridge, "plan_includes_recess", lambda: False)
        monkeypatch.setattr(allowance, "check_decoration_quota", lambda *a, **k: (True, None))
        seen: dict = {}

        def use(plan: dict, mode: str = "deboss"):
            def pick(**facts):
                seen.update(facts)
                return {"mode": mode, "said": ["The mark is cut in."], "colors": plan}

            monkeypatch.setattr(bridge, "style_for", pick)
            return seen

        return use

    @pytest.fixture
    def plate(self, tmp_path):
        return _box(tmp_path / f"plate_{tmp_path.name}.stl", (60, 40, 4), (0, 0, 2))

    def _decorate(self, **kw):
        from kiln.server import decorate_surface

        return decorate_surface(**kw)

    def test_two_colors_loaded_make_one_print_file_with_the_mark_in_its_color(self, here, plate):
        from kiln.threemf_parser import parse_colored_3mf

        seen = here({"say": "The mark prints in orange.", "mark": ORANGE, "part": GREEN, "file": "two_color"})
        made = self._decorate(model_path=plate, content="text:KILN", face="top", mark_color="orange", part_color="green")
        assert made["success"] is True, made
        assert made["mark_colors"] == {"say": "The mark prints in orange.", "mark": ORANGE, "part": GREEN}
        colors = {"#{:02X}{:02X}{:02X}".format(*t.color) for t in parse_colored_3mf(made["output_3mf"]).triangles if t.color}
        assert colors == {ORANGE, GREEN}
        assert seen["mark_color"] == "orange" and seen["part_color"] == "green" and seen["printed_by"] == "auto"

    def test_one_feed_makes_the_file_with_the_change(self, here, plate):
        here({"say": "One filament change.", "mark": ORANGE, "part": GREEN, "file": "change",
              "first": GREEN, "then": ORANGE, "then_words": "orange", "change_above": "face",
              "change_margin_mm": 0.1, "change_lines": ["M117 Swap to orange", "M600"]}, mode="emboss")
        made = self._decorate(model_path=plate, content="text:KILN", face="top", mark_color="orange")
        assert made["success"] is True, made
        # The plate's top face is at 4 mm: the change is half a layer above it.
        assert filament_change.read_note(made["output_3mf"])["after_mm"] == pytest.approx(4.1)

    def test_a_named_style_with_a_named_color_still_gets_its_colors(self, here, plate):
        seen = here({"say": "The mark prints in orange.", "mark": ORANGE, "part": GREEN, "file": "two_color"})
        made = self._decorate(model_path=plate, content="text:KILN", face="top", mode="emboss", mark_color="orange")
        assert made["decoration"]["mode"] == "emboss" and "style_picked" not in made
        assert seen["asked_style"] == "emboss" and made["mark_colors"]["mark"] == ORANGE

    def test_an_unknown_way_of_printing_is_refused_naming_the_ways(self, here, plate):
        here({})
        made = self._decorate(model_path=plate, content="text:KILN", printed_by="my friend")
        said = made["error"]["message"]
        assert made["success"] is False and "print_service" in said and "shared_file" in said

    def test_on_a_plain_install_named_colors_ask_the_servers(self, monkeypatch, plate):
        import kiln.decoration_quota as allowance
        from kiln.served_answer import Miss

        asked: list = []
        monkeypatch.setattr(bridge, "style_for", lambda **_: None)
        monkeypatch.setattr(bridge, "before_carve", lambda **_: None)
        monkeypatch.setattr(bridge, "sketch_face", lambda *_: None)
        monkeypatch.setattr(allowance, "check_decoration_quota", lambda *a, **k: (True, None))
        monkeypatch.setattr(bridge, "on_servers", lambda a: asked.append(dict(a)) or (None, Miss("offline")))
        made = self._decorate(model_path=plate, content="text:KILN", face="top", mode="emboss", mark_color="orange")
        assert made["success"] is True and made["decoration"]["mode"] == "emboss"
        assert asked and asked[0]["mark_color"] == "orange" and asked[0]["two_colour"] == "auto"
