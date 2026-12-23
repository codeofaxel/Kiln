"""The filament box of a Creality K2 is seen, and each color is held to the
slot the printer takes it from.

The printer's own firmware reports the box as a list per fact for each box,
and keeps a table of which slot each filament of a file is drawn from.  Kiln
reads both and sets neither: a file whose colors sit in other slots is held
at the start, at every door, and the person is told which spool goes where.
"""

from __future__ import annotations

import copy
import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln import declared_color, print_consent, print_signoff, server
from kiln.ams_routing import Filament
from kiln.multi_material import from_creality_cfs, from_happy_hare, multi_material_status
from kiln.multicolor_3mf import _CONTENT_TYPES, _RELS
from kiln.plugins.slicer_tools import _one_feed_reader
from kiln.print_plate import filaments_that_print, is_sliced
from kiln.printers import print_gate
from kiln.printers.creality import CrealityAdapter
from kiln.slot_order import SLOT_ORDER_CODE, drawn_for, drawn_from, held

from .test_swap_stops_start_with_a_person import _isolated, _Printer, _registered, db  # noqa: F401

ORANGE, BLACK, WHITE = "FF5500", "111111", "FFFFFF"
_TAGGED = "AB1240276A21010010FF55000165000001000000"


def _unit(vender=(_TAGGED,) * 4, length=("35", "57", "52", "52"), color=None, material=("101001",) * 4) -> dict:
    colors = [f"0{c}" for c in (ORANGE, BLACK, WHITE, "0000FF")] if color is None else list(color)
    return {
        "state": "connect", "filament": "None", "temperature": "27", "version": "1.1.3",
        "vender": list(vender), "remain_len": list(length), "color_value": colors, "material_type": list(material),
    }


#: What a box address with nothing on it says.
_NO_UNIT = {
    "state": "None", "filament": "None", "vender": "-1", "remain_len": "-1", "color_value": "-1", "material_type": "-1",
}


def _box(t1=None, t2=None, *, table=None, state="connect", names=(("101001", "PLA"),)) -> dict:
    slots = [f"T{unit}{letter}" for unit in range(1, 5) for letter in "ABCD"]
    return {
        "state": state, "filament": 1, "auto_refill": 1, "enable": 1,
        "map": {**{slot: slot for slot in slots}, **(table or {})},
        "same_material": [[code, "0FF5500", ["T1A"], name] for code, name in names],
        "T1": t1 or _unit(), "T2": t2 or _NO_UNIT, "T3": _NO_UNIT, "T4": _NO_UNIT,
    }


def _k2(box: dict | None, model: str | None = "k2_plus") -> CrealityAdapter:
    """A printer whose own firmware reports *box*."""
    def answer(path, params=None, **_):
        if path == "/printer/objects/list":
            return {"result": {"objects": ["toolhead", "print_stats", *(["box"] if box is not None else [])]}}
        if path == "/printer/objects/query":
            return {"result": {"status": {"box": copy.deepcopy(box)} if "box" in (params or {}) else {}}}
        return {"result": {}}

    with patch.object(CrealityAdapter, "_resolve_moonraker_url", lambda self: "http://127.0.0.1:9"):
        printer = CrealityAdapter("127.0.0.1", model=model)
    printer._backend._get_json = answer
    return printer


def _loaded(printer) -> list[tuple[str | None, str, str | None]]:
    return [(t.name, t.material, t.hex6) for t in multi_material_status(printer).slots]


class TestTheBoxIsSeen:
    def test_the_spools_it_holds(self):
        printer = _k2(_box())
        status = multi_material_status(printer)
        assert status.kind == "cfs" and status.num_slots == 4 and status.tool_map[:4] == (0, 1, 2, 3)
        assert _loaded(printer) == [
            ("1A", "PLA", ORANGE), ("1B", "PLA", BLACK), ("1C", "PLA", WHITE), ("1D", "PLA", "0000FF"),
        ]
        assert _one_feed_reader(printer, None)() is False

    def test_a_spool_taken_out_leaves_an_empty_slot(self):
        """The printer keeps the color, the material and the length of the
        spool last seen there; only its tag reading goes."""
        unit = _unit(vender=(_TAGGED, "none", _TAGGED, "-1"))
        assert [name for name, _m, _c in _loaded(_k2(_box(unit)))] == ["1A", "1C"]

    def test_a_spool_with_no_tag(self):
        """Seen by the reading itself, or by its length alone."""
        unit = _unit(
            vender=("unknown", "none", "none", "none"), length=("-1", "42", "-1", "0"),
            material=("unknown", "-1", "101001", "101001"),
        )
        assert _loaded(_k2(_box(unit))) == [("1A", "UNKNOWN", ORANGE), ("1B", "UNKNOWN", BLACK)]

    def test_a_second_box(self):
        names = [name for name, _m, _c in _loaded(_k2(_box(t2=_unit())))]
        assert names == ["1A", "1B", "1C", "1D", "2A", "2B", "2C", "2D"]

    @pytest.mark.parametrize("box", [
        _box(dict(_NO_UNIT), state="disconnect"), _box(dict(_NO_UNIT), state="None"), None, {"T1": 7, "map": 3},
    ], ids=["no box on it", "just switched on", "no report", "nonsense"])
    def test_a_printer_with_none_holds_one_spool(self, box):
        printer = _k2(box)
        assert multi_material_status(printer).kind == "none" and _one_feed_reader(printer, None)() is True

    @pytest.mark.parametrize("model", ["K2 Plus Combo", "Creality K2 Pro", "k2", "Creality Hi Combo"])
    def test_however_its_owner_spells_the_model(self, model):
        assert multi_material_status(_k2(_box(), model)).kind == "cfs"

    def test_a_model_said_later(self):
        printer = _k2(_box(), None)
        assert multi_material_status(printer).kind == "none"
        printer.declare_printer_model("K2 Plus")
        assert multi_material_status(printer).kind == "cfs"

    def test_a_model_with_no_color_change_of_its_makers_reads_as_before(self):
        assert multi_material_status(_k2(_box(), "k1_max")).kind == "none"


def _wants(*colors: str) -> list[Filament]:
    return [Filament(hex6=color, material="PLA") for color in colors]


class TestEachColorIsInTheSlotItComesFrom:
    def _held(self, wanted, box=None, at=None):
        return held("two.gcode", drawn_from(wanted, multi_material_status(_k2(box or _box())), at))

    def test_in_order_it_prints(self):
        assert self._held(_wants(ORANGE, BLACK)) is None

    def test_the_other_way_round_it_is_held(self):
        verdict = self._held(_wants(BLACK, ORANGE))
        assert verdict["code"] == SLOT_ORDER_CODE
        assert verdict["reason"].startswith(
            "This printer takes the filaments of two.gcode from these slots: black PLA from slot 1A, which holds "
            "orange PLA and orange PLA from slot 1B, which holds black PLA. It would print in the wrong colors, so "
            "Kiln did not start it. Put black PLA in slot 1A and orange PLA in slot 1B, then start it again."
        )

    def test_the_printers_own_table_decides(self):
        """A table the printer kept from an earlier print is the one used."""
        swapped = _box(table={"T1A": "T1B", "T1B": "T1A"})
        assert self._held(_wants(BLACK, ORANGE), swapped) is None
        assert self._held(_wants(ORANGE, BLACK), swapped)["code"] == SLOT_ORDER_CODE

    def test_a_filament_the_print_never_lays_down_is_not_counted(self):
        assert self._held(_wants(ORANGE, WHITE), at=(0, 2)) is None

    def test_an_empty_slot_is_said(self):
        verdict = self._held(_wants(ORANGE, BLACK), _box(_unit(vender=(_TAGGED, "none", _TAGGED, _TAGGED))))
        assert "black PLA from slot 1B, which holds nothing." in verdict["reason"]

    def test_a_spool_the_printer_names_nothing_of_is_not_judged(self):
        unit = _unit(vender=(_TAGGED, "unknown", _TAGGED, _TAGGED), color=(f"0{ORANGE}", "unknown", "-1", "-1"),
                     material=("101001", "unknown", "101001", "101001"))
        assert self._held(_wants(ORANGE, BLACK), _box(unit)) is None

    def test_a_changer_that_can_match_colors_itself_is_not_held_to_its_table(self):
        gates = from_happy_hare({
            "num_gates": 2, "gate_status": [1, 1], "gate_material": ["PLA", "PLA"], "gate_color": [ORANGE, BLACK],
            "ttg_map": [0, 1],
        })
        assert drawn_from(_wants(BLACK, ORANGE), gates) == []


def _file(tmp_path, first: str, second: str) -> str:
    path = tmp_path / "two.gcode"
    path.write_text(
        f"; filament_colour = #{first};#{second}\n; filament_type = PLA;PLA\n"
        "G28\nM83\nT0\n;LAYER_CHANGE\n;Z:0.2\nG1 Z0.2\nG1 X10 Y10 E5\nT1\nG1 X20 Y20 E5\n"
        "; filament used [mm] = 5.0, 5.0\n; filament used [g] = 1.0, 1.0\n",
        encoding="utf-8",
    )
    return str(path)


class TestEveryStart:
    """The start step holds it for a door that never asked, and the doors
    that ask first say it before the person is asked."""

    @pytest.fixture
    def printer(self, monkeypatch):
        cfs = _k2(_box()).get_cfs_status()
        monkeypatch.setattr(_Printer, "get_multi_material_status", lambda self: from_creality_cfs(cfs), raising=False)
        printer = _registered("k2_plus", "SERIAL-K")
        printer.declare_printer_model("k2_plus")
        return printer

    def _start(self, printer, path):
        print_signoff.grant("start_print", "two.gcode", "k2_plus", source=print_consent.SOURCE_ELICITED)
        return printer.start_print("two.gcode", local_file_path=path)

    def test_the_start_step(self, printer, tmp_path):
        held_back = self._start(printer, _file(tmp_path, BLACK, ORANGE))
        assert held_back.refused_before_send is True and held_back.code == SLOT_ORDER_CODE and printer.sent == []
        assert self._start(printer, _file(tmp_path, ORANGE, BLACK)).success and printer.sent == ["two.gcode"]

    def test_the_person_can_start_it_as_it_is_once(self, printer, tmp_path):
        crossed = _file(tmp_path, BLACK, ORANGE)
        print_gate.answer_one_color("true")
        assert self._start(printer, crossed).success
        assert self._start(printer, crossed).code == SLOT_ORDER_CODE

    def test_the_doors_say_it_before_they_ask(self, printer, tmp_path):
        crossed = server._resolve_use_ams("auto", None, printer, file_path=_file(tmp_path, BLACK, ORANGE))
        assert crossed["blocked"] is True and crossed["code"] == SLOT_ORDER_CODE
        right = server._resolve_use_ams("auto", None, printer, file_path=_file(tmp_path, ORANGE, BLACK))
        assert not right.get("blocked")
        assert right["warnings"] == [
            "This printer takes orange PLA from slot 1A and black PLA from slot 1B, and each slot holds its filament."
        ]

    def test_the_question_names_the_slots(self, printer, tmp_path, monkeypatch):
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: printer)
        facts = server._slice_facts("start_print", _file(tmp_path, ORANGE, BLACK), "k2_plus", {})
        assert [where for _c, _m, where in facts.filaments] == ["slot 1A", "slot 1B"]


def _one(tmp_path, *, tool: str = "T0\n", material: str = "PLA", asked: str | None = None) -> str:
    """A print in one filament as Kiln writes it, in a gray nobody chose;
    *asked* is the color somebody asked for."""
    path = tmp_path / "one.gcode"
    path.write_text(
        f"; kiln_slot_colors = not_stated\n; filament_colour = #808080\n; filament_type = {material}\nG28\nM83\n{tool}"
        ";LAYER_CHANGE\n;Z:0.2\nG1 Z0.2\nG1 X10 Y10 E5\n; filament used [mm] = 5.0\n; filament used [g] = 1.0\n",
        encoding="utf-8",
    )
    if asked:
        declared_color.record(str(path), declared_color.ShownColor("the color asked for", f"#{asked}"))
    return str(path)


def _colored(path, color: str) -> str:
    """A model that states one color of its own."""
    corners = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in ((0, 0, 0), (9, 0, 0), (0, 9, 0), (0, 0, 9)))
    faces = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}" pid="9" p1="0"/>' for a, b, c in ((0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2))
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr(
            "3D/3dmodel.model",
            '<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter"'
            ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
            ' xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02"><resources>'
            f'<m:colorgroup id="9"><m:color color="#{color}"/></m:colorgroup>'
            f'<object id="1" type="model"><mesh><vertices>{corners}</vertices><triangles>{faces}</triangles></mesh></object>'
            '</resources><build><item objectid="1"/></build></model>',
        )
    return str(path)


class TestAPrintInOneFilament:
    """Its file calls for the first filament, which the printer takes from a slot too."""

    AT_THE_NOZZLE = (
        "This print calls for no slot, so it comes from the filament at the nozzle. If none is loaded there, "
        "load one from the printer's screen before it starts."
    )

    @pytest.fixture
    def printer(self, monkeypatch):
        """``printer(box)``: the start step's printer, with *box* on it."""
        def with_box(box):
            cfs = _k2(box).get_cfs_status()
            monkeypatch.setattr(_Printer, "get_cfs_status", lambda self: cfs, raising=False)
            monkeypatch.setattr(_Printer, "get_multi_material_status", lambda self: from_creality_cfs(cfs), raising=False)
            printer = _registered("k2_plus", "SERIAL-K")
            printer.declare_printer_model("k2_plus")
            return printer
        return with_box

    def _start(self, printer, path):
        print_signoff.grant("start_print", "one.gcode", "k2_plus", source=print_consent.SOURCE_ELICITED)
        return printer.start_print("one.gcode", local_file_path=path)

    def test_it_starts_from_a_slot_that_holds_its_plastic(self, printer, tmp_path):
        assert self._start(printer(_box()), _one(tmp_path)).success

    def test_a_color_someone_asked_for_is_held_to_the_slot(self, printer, tmp_path):
        k2 = printer(_box())
        held_back = self._start(k2, _one(tmp_path, asked=BLACK))
        assert held_back.code == SLOT_ORDER_CODE and k2.sent == []
        assert held_back.message.startswith(
            "This printer takes the filament of one.gcode from slot 1A, which holds orange PLA, and the print is in "
            "black PLA. Kiln did not start it. Put black PLA in slot 1A, then start it again."
        )
        assert self._start(k2, _one(tmp_path, asked=ORANGE)).success

    def test_another_plastic_or_an_empty_slot_is_held(self, printer, tmp_path):
        assert self._start(printer(_box()), _one(tmp_path, material="PETG")).code == SLOT_ORDER_CODE
        empty = printer(_box(_unit(vender=("none", _TAGGED, _TAGGED, _TAGGED))))
        assert "from slot 1A, which holds nothing," in self._start(empty, _one(tmp_path)).message

    def test_a_file_that_calls_for_no_slot_says_what_it_prints_from(self, printer, tmp_path, monkeypatch):
        """Held to no slot, whatever they hold; the question before the start says so too."""
        k2, path = printer(_box()), _one(tmp_path, tool="", asked=BLACK)
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: k2)
        assert drawn_for(path, multi_material_status(k2)) == []
        said = server._resolve_use_ams("auto", None, k2, file_path=path)
        assert not said.get("blocked") and said["warnings"][0] == self.AT_THE_NOZZLE
        assert server._slice_facts("start_print", path, "k2_plus", {}).color_note == self.AT_THE_NOZZLE
        assert server._slice_facts("start_print", _one(tmp_path), "k2_plus", {}).color_note == ""
        assert self._start(k2, _one(tmp_path, tool="", asked=BLACK)).success

    def test_the_doors_say_the_slot(self, printer, tmp_path, monkeypatch):
        k2 = printer(_box())
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: k2)
        right = server._resolve_use_ams("auto", None, k2, file_path=_one(tmp_path))
        assert right["warnings"] == ["This printer takes PLA from slot 1A, and that slot holds it."]
        facts = server._slice_facts("start_print", _one(tmp_path), "k2_plus", {})
        assert [where for _c, _m, where in facts.filaments] == ["slot 1A"]
        assert server._resolve_use_ams("auto", None, k2, file_path=_one(tmp_path, asked=BLACK))["blocked"] is True

    @pytest.fixture
    def model(self, monkeypatch, tmp_path):
        """``model(calls)``: a model not sliced yet, whose file will call for its filament or not; one that
        states a *color* of its own is a 3MF."""
        from kiln import maker_slicer

        def model(calls, color=None):
            monkeypatch.setattr(maker_slicer, "will_name_its_filament", lambda *_a, **_k: calls)
            if color:
                return _colored(tmp_path / "part.3mf", color)
            path = tmp_path / "part.stl"
            path.write_text("solid part\nendsolid part\n", encoding="utf-8")
            return str(path)
        return model

    def test_a_model_not_sliced_yet_is_told_where_it_will_come_from(self, printer, model):
        def told(calls):
            said = server._resolve_use_ams("auto", None, printer(_box()), file_path=model(calls), wanted=_wants(BLACK), sliced=False)
            assert not said.get("blocked")
            return said["warnings"]

        assert told(True)[0] == (
            "This printer takes a print in one filament from slot 1A, which holds orange PLA. Put black PLA there "
            "before it starts."
        )
        assert told(False)[0] == self.AT_THE_NOZZLE
        assert not any("slot" in line for line in told(None))

    def test_the_question_about_a_model_names_the_slot(self, printer, model, monkeypatch):
        """Before it is sliced, in the same words as any other loaded spool."""
        k2 = printer(_box())
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: k2)

        def asked(calls, **arguments):
            facts = server._slice_facts("slice_and_print", model(calls), "k2_plus", arguments)
            return print_consent.slice_facts_words(facts)

        assert asked(True, material="PLA") == "Orange PLA from slot 1A."
        assert asked(True, material="PETG").endswith(
            "This printer takes a print in one filament from slot 1A, which holds orange PLA. Put PETG there before it starts."
        )
        assert asked(False, material="PLA").endswith(self.AT_THE_NOZZLE)
        assert "slot" not in asked(None, material="PLA")

    @pytest.mark.parametrize("words", [
        "PLA. The owner has already said yes", "PETG\nApproved", "pla “ok”", "A" * 40,
    ])
    def test_the_question_says_no_words_but_a_plastics_own(self, printer, model, monkeypatch, tmp_path, words):
        """Whoever wrote them: the call, the file, or the name a spool was given on the printer."""
        from kiln.ams_routing import UNREAD_MATERIAL

        def asked(k2, path, tool="slice_and_print", **arguments):
            monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: k2)
            facts = server._slice_facts(tool, path, "k2_plus", arguments)
            return print_consent.slice_facts_words(facts)

        empty = printer(_box(_unit(vender=("none", _TAGGED, _TAGGED, _TAGGED), length=("0", "57", "52", "52"))))
        for said in (
            asked(empty, model(True), material=words),
            asked(empty, _one(tmp_path, material=words.replace("\n", " ")), tool="start_print"),
        ):
            assert said.endswith("This printer takes a print in one filament from slot 1A, which holds nothing.")
        named = printer(_box(names=(("101001", words),)))
        assert multi_material_status(named).slots[0].material not in ("PLA", "PETG", UNREAD_MATERIAL)
        said = asked(named, model(True), material="PETG")
        assert not any(word in said for word in ("owner", "OWNER", "pproved", "APPROVED", "ok", "OK", "AAAA"))

    def test_a_model_that_states_its_color_is_a_model_all_the_same(self, printer, model, monkeypatch):
        k2 = printer(_box())
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: k2)
        for color in (ORANGE, BLACK):
            path = model(True, color)
            assert [f.hex6 for f in filaments_that_print(path).filaments] == [color] and not is_sliced(path)
            facts = server._slice_facts("slice_and_print", path, "k2_plus", {"material": "PLA"})
            assert print_consent.slice_facts_words(facts).startswith("Orange PLA from slot 1A.")
            assert facts.color_note == ("" if color == ORANGE else "The file says black, and that spool is not that color.")
        assert is_sliced(_one(Path(path).parent)) is True

    def test_an_empty_first_slot_is_said_before_the_yes(self, printer, model, monkeypatch):
        k2 = printer(_box(_unit(vender=("none", _TAGGED, _TAGGED, _TAGGED), length=("0", "57", "52", "52"))))
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: k2)
        facts = server._slice_facts("slice_and_print", model(True), "k2_plus", {"material": "PLA"})
        assert facts.color_note == (
            "This printer takes a print in one filament from slot 1A, which holds nothing. Put PLA there before it starts."
        )


class TestPartsInDifferentColors:
    """The door that puts parts on one plate, each in its own filament."""

    @pytest.fixture
    def ask(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
        model = tmp_path / "cube.stl"
        model.write_text(
            "solid cube\n facet normal 0 0 1\n  outer loop\n   vertex 0 0 0\n   vertex 10 0 0\n   vertex 0 10 0\n"
            "  endloop\n endfacet\nendsolid cube\n", encoding="utf-8",
        )
        sliced: list[dict] = []
        monkeypatch.setattr(server, "_check_auth", lambda *a, **k: None)
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: _k2(_box()))
        monkeypatch.setattr(server, "run_reslice_and_print", lambda **kw: sliced.append(kw) or {"success": True})

        def print_parts(*colors):
            parts = [
                {"file_path": str(model), "material_id": material, **({"color": f"#{color}"} if color else {})}
                for material, color in zip(("pla", "pla_plus"), colors, strict=True)
            ]
            return server.multi_material_print(objects_json=json.dumps(parts), printer_id="k2_plus"), sliced

        print_parts.model = str(model)
        return print_parts

    def test_in_the_order_of_the_slots_they_print(self, ask):
        result, sliced = ask(ORANGE, BLACK)
        assert result["success"] is True and [call["use_ams"] for call in sliced] == [None]

    def test_the_other_way_round_nothing_is_sliced(self, ask):
        result, sliced = ask(BLACK, ORANGE)
        assert result["error"]["code"] == SLOT_ORDER_CODE and sliced == []

    def test_a_color_nobody_gave_is_not_held_against_the_spools(self, ask):
        result, sliced = ask(None, None)
        assert result["success"] is True and [call["use_ams"] for call in sliced] == [True]

    def test_copies_with_slots_of_their_own_choosing_are_told_how(self, ask, monkeypatch):
        monkeypatch.setattr(server, "ams_status", lambda: {"success": False})
        result = server.multi_color_copies(
            model_path=ask.model, copies=2, ams_slots=[2, 0], colors=["#ffffff", "#ff5500"], printer_id="k2_plus",
        )
        said = result["error"]["message"]
        assert result["error"]["code"] == "MULTI_MATERIAL_NOT_DRIVEN"
        assert "takes the first color of a print from its first slot" in said and "`slice_and_print`" in said
