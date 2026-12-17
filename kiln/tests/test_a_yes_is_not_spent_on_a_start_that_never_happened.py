"""A person's yes starts the print it was given for, once.

Two things held here, through the real tool wrapper, the real gate and the
real start step (the slicer and the printer are stood in):

* a part Kiln only moves onto the bed is the part the person was shown, so
  their yes and its preview start it with no second question;
* a start refused before the printer is told to start leaves a typed code
  good for the next start of that same print on that same printer.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from kiln import server
from tests.test_plate_placement_doors import _cube
from tests.test_the_user_is_actually_asked import TestARetryBesideTheFailedPart as _Bench


def _centered_on_the_origin(path) -> str:
    """A 20 mm cube as a CAD export leaves it: centered on the origin, so
    half of it hangs off the corner of the bed."""
    return _cube(path, off=(-10.0, -10.0, 0.0))


class TestAPartMovedOntoTheBed:
    _bench = _Bench._bench
    _slicer = _Bench._slicer
    _asked_then = _Bench._asked_then
    _token = staticmethod(_Bench._token)

    @pytest.fixture(autouse=True)
    def _a_machine_with_a_screen(self, _bench, monkeypatch):
        from kiln import screen_code

        self.shown: list = []
        monkeypatch.setattr(screen_code, "_show_hook", lambda issued: self.shown.append(issued) or True)
        monkeypatch.setattr(screen_code, "MIN_READ_S", 0.0)
        monkeypatch.setenv("KILN_SCREEN_CODE", "1")
        monkeypatch.setattr(server, "_terms_gate_blocks", lambda *_a, **_k: False)
        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)

        async def _no_account(*_a, **_k):
            return None

        monkeypatch.setattr(server, "_consent_from_account", _no_account)
        monkeypatch.setattr(server, "_offer_account_ask", _no_account, raising=False)
        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})

    def _call(self, model: str, token: str | None) -> dict:
        """One ``slice_and_print`` through the wrapper every tool call passes."""
        args = {
            "input_path": model, "printer_name": "workshop", "printer_id": "bambu_a1",
            "skip_validation": True, **({"preview_token": token} if token else {}),
        }
        return asyncio.run(
            server.mcp._tool_manager.call_tool("slice_and_print", args, context=object(), convert_result=False)
        )

    def _type_the_code(self) -> None:
        from kiln import screen_code

        said = screen_code.answer(self.shown[-1].code, host="test")
        assert said["outcome"] == screen_code.ANSWERED, said

    def test_the_yes_for_the_design_starts_the_copy_moved_onto_the_bed(self, monkeypatch, tmp_path):
        from kiln import screen_code

        self._slicer(monkeypatch, tmp_path)
        model = _centered_on_the_origin(tmp_path / "tag.stl")
        first = self._call(model, self._token(model))
        assert first.get("success") is False and len(self.shown) == 1, first
        assert self.printer.uploaded == [], "nothing is sent before the person says go"
        self._type_the_code()

        out = self._call(model, self._token(model))

        assert out.get("success") is True, out
        assert [os.path.basename(p) for p in self.sliced][-1] == "tag_bedcentered.stl"
        assert self.printer.started == ["tag_bedcentered.gcode.3mf"]
        assert len(self.shown) == 1, "one code, one question"
        fit = out["slice"]["bed_fit"] if "bed_fit" in out.get("slice", {}) else out["bed_fit"]
        assert fit["auto_centered"] is True and fit["approval_carries"] is True
        assert "does not carry" not in fit["approval_note"]
        assert screen_code.status()["answered_waiting"] == [], "the start used the yes"

    def test_a_start_refused_before_the_printer_is_told_keeps_the_yes(self, monkeypatch, tmp_path):
        from kiln import screen_code

        self._slicer(monkeypatch, tmp_path)
        model = _cube(tmp_path / "tag.stl", off=(100.0, 100.0, 0.0))
        self._call(model, self._token(model))
        assert len(self.shown) == 1
        self._type_the_code()

        # The printer is not ready this time: the start is refused with
        # nothing sent to start it.
        monkeypatch.setattr(
            server, "preflight_check",
            lambda *a, **k: {"ready": False, "summary": "the nozzle is still cooling", "checks": []},
        )
        refused = self._call(model, self._token(model))
        assert refused.get("success") is False and self.printer.started == [], refused
        waiting = screen_code.status()["answered_waiting"]
        assert [w["file"] for w in waiting] == ["tag.stl"], "the yes is still there for the next start"

        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})
        out = self._call(model, self._token(model))

        assert out.get("success") is True, out
        assert self.printer.started == ["tag.gcode.3mf"]
        assert len(self.shown) == 1, "the person was not asked for a second code"
        assert screen_code.status()["answered_waiting"] == [], "and the start that happened used it"


def test_a_copy_moved_onto_the_bed_keeps_the_color_and_the_name_of_the_part(tmp_path):
    """The copy Kiln slices is the same part: asked for in orange and named
    by the person, it is still both after the move."""
    from kiln import arrival, declared_color
    from kiln.plugins.slicer_tools import _apply_bed_fit_gate

    model = _centered_on_the_origin(tmp_path / "openscad-daa4aaa3ed0b.stl")
    declared_color.record(model, declared_color.ShownColor(shown="orange", hex6=declared_color.hex_for("orange")))
    arrival.note_name(model, "KILN keychain tag")

    moved, refusal, fit = _apply_bed_fit_gate(model, "bambu_a1", True)

    assert refusal is None and fit["auto_centered"] is True and moved != model
    assert declared_color.read(moved).shown == "orange"
    assert arrival.noted_name(moved) == "KILN keychain tag"
