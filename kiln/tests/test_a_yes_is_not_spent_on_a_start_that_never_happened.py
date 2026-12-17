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
        monkeypatch.setattr(screen_code, "screen_available", lambda: True)
        monkeypatch.setattr(screen_code, "MIN_READ_S", 0.0)
        monkeypatch.setenv("KILN_SCREEN_CODE", "1")
        monkeypatch.setattr(server, "_terms_gate_blocks", lambda *_a, **_k: False)
        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)

        async def _no_account(*_a, **_k):
            return None

        monkeypatch.setattr(server, "_consent_from_account", _no_account)
        monkeypatch.setattr(server, "_offer_account_ask", _no_account, raising=False)
        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})

    def _call(self, model: str, token: str | None, *, as_a_host_gets_it: bool = False) -> dict:
        """One ``slice_and_print`` through the wrapper every tool call passes.
        With *as_a_host_gets_it* the result is converted the way a connected
        app receives it, and read back from that."""
        import json

        args = {
            "input_path": model, "printer_name": "workshop", "printer_id": "bambu_a1",
            "skip_validation": True, **({"preview_token": token} if token else {}),
        }
        out = asyncio.run(
            server.mcp._tool_manager.call_tool(
                "slice_and_print", args, context=object(), convert_result=as_a_host_gets_it,
            )
        )
        if not as_a_host_gets_it:
            return out
        from kiln.mcp_compat import tool_result_blocks

        if isinstance(out, tuple) and len(out) == 2 and isinstance(out[1], dict):
            return out[1]
        return json.loads(next(b.text for b in tool_result_blocks(out) if isinstance(getattr(b, "text", None), str)))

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
        refused = self._call(model, self._token(model), as_a_host_gets_it=True)
        assert refused.get("success") is False and self.printer.started == [], refused
        waiting = screen_code.status()["answered_waiting"]
        assert [w["file"] for w in waiting] == ["tag.stl"], "the yes is still there for the next start"

        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})
        out = self._call(model, self._token(model))

        assert out.get("success") is True, out
        assert self.printer.started == ["tag.gcode.3mf"]
        assert len(self.shown) == 1, "the person was not asked for a second code"
        assert screen_code.status()["answered_waiting"] == [], "and the start that happened used it"
        # One yes, one print: the next start is asked about again.
        again = self._call(model, self._token(model))
        assert again.get("success") is False and self.printer.started == ["tag.gcode.3mf"], again
        assert len(self.shown) == 2, "a second print needs a second yes"


def test_a_copy_moved_onto_the_bed_keeps_the_color_and_the_source_of_the_part(tmp_path):
    """The copy Kiln slices is the same part: asked for in orange and
    downloaded from a listing, it is still both after the move."""
    from kiln import arrival, declared_color
    from kiln.plugins.slicer_tools import _apply_bed_fit_gate

    model = _centered_on_the_origin(tmp_path / "tag.stl")
    declared_color.record(model, declared_color.ShownColor(shown="orange", hex6=declared_color.hex_for("orange")))
    arrival.record(model, arrival.Arrival(kind=arrival.DOWNLOADED, by="Printables", name="Tag"))

    moved, refusal, fit = _apply_bed_fit_gate(model, "bambu_a1", True)

    assert refusal is None and fit["auto_centered"] is True and moved != model
    assert declared_color.read(moved).shown == "orange"
    assert arrival.read(moved).by == "Printables"


class TestAYesIsHandedBackOnlyWhenNothingWasStarted:
    """The yes comes back only from a call known to have started nothing.
    Anything else keeps it used, so one yes never starts two prints."""

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        from kiln import print_signoff, screen_code

        monkeypatch.setenv("KILN_SCREEN_CODE", "1")
        monkeypatch.setattr(screen_code, "_show_hook", lambda issued: True)
        monkeypatch.setattr(screen_code, "screen_available", lambda: True)
        monkeypatch.setattr(screen_code, "MIN_READ_S", 0.0)
        monkeypatch.setattr(server, "_audit", lambda *a, **k: None)
        screen_code._reset_for_tests()
        print_signoff._reset_for_tests()
        yield
        screen_code._reset_for_tests()
        print_signoff._reset_for_tests()

    def _a_typed_yes(self):
        """A code shown, typed, and taken by the call now being served."""
        from kiln import screen_code

        screen_code.issue(tool="slice_and_print", file_name="tag.stl", file_sha256="", printer_name="workshop")
        code = next(iter(screen_code._live.values())).code
        assert screen_code.answer(code)["outcome"] == screen_code.ANSWERED
        answered = screen_code.take_answer("tag.stl", "workshop")
        assert answered is not None
        server._code_yes_taken.set(answered)
        return answered

    def _ended(self, tool: str, result, *, returned: bool = True, marks=()) -> bool:
        """End a call of *tool* that made *marks* on the way, and say
        whether the yes is waiting again."""
        from kiln import print_signoff, screen_code

        watching = print_signoff.watch_for_a_start()
        self._a_typed_yes()
        for mark in marks:
            mark()
        server._keep_an_unused_code_yes(tool, result, returned=returned)
        print_signoff.stop_watching(watching)
        return bool(screen_code.status()["answered_waiting"])

    REFUSED = {"success": False, "error": "not ready"}

    def test_a_refusal_before_the_start_step_hands_it_back(self):
        assert self._ended("slice_and_print", self.REFUSED) is True

    def test_a_start_step_that_refused_before_sending_hands_it_back(self):
        from kiln import print_signoff

        marks = (print_signoff.note_start_step_entered, print_signoff.note_refused_before_send)
        assert self._ended("start_print", self.REFUSED, marks=marks) is True

    def test_a_start_that_was_sent_keeps_it_used(self):
        from kiln import print_signoff

        marks = (print_signoff.note_start_step_entered, print_signoff.note_start_sent)
        assert self._ended("slice_and_print", self.REFUSED, marks=marks) is False

    def test_a_start_step_that_ended_some_other_way_keeps_it_used(self):
        from kiln import print_signoff

        assert self._ended("slice_and_print", self.REFUSED, marks=(print_signoff.note_start_step_entered,)) is False

    def test_a_yes_written_down_for_a_later_start_keeps_it_used(self):
        from kiln import print_signoff

        def _queued():
            print_signoff.record_for(print_signoff.grant("submit_job", "tag.stl", "workshop", source="user_code"))

        assert self._ended("slice_and_print", self.REFUSED, marks=(_queued,)) is False

    @pytest.mark.parametrize("tool", ["submit_job", "plan_multi_copy_split", "fleet_submit_job", "retry_print_with_fix"])
    def test_a_tool_that_may_start_later_or_elsewhere_keeps_it_used(self, tool):
        assert self._ended(tool, self.REFUSED) is False

    def test_a_call_that_raised_keeps_it_used(self):
        assert self._ended("slice_and_print", None, returned=False) is False

    @pytest.mark.parametrize("result", [{"success": True}, {"status": "queued"}, "done", None, []])
    def test_an_answer_that_is_not_a_refusal_keeps_it_used(self, result):
        assert self._ended("slice_and_print", result) is False

    def test_a_call_nobody_is_watching_keeps_it_used(self):
        from kiln import screen_code

        self._a_typed_yes()
        server._keep_an_unused_code_yes("slice_and_print", self.REFUSED, returned=True)
        assert screen_code.status()["answered_waiting"] == []

    def test_one_answer_is_handed_back_once(self):
        from kiln import screen_code

        answered = self._a_typed_yes()
        assert screen_code.give_back(answered) is True
        assert screen_code.take_answer("tag.stl", "workshop") is answered
        assert screen_code.give_back(answered) is False
        assert screen_code.status()["answered_waiting"] == []

    def test_only_tools_that_start_inside_the_call_are_on_the_list(self):
        """Each tool on the list has no way to a queue or a pipeline: its
        own body names neither.  A tool that grows one comes off the list."""
        import ast
        import inspect

        from kiln.plugins import slicer_tools

        sources = {"slice_and_print": inspect.getsource(slicer_tools), "start_print": inspect.getsource(server)}
        assert set(sources) == set(server._CODE_YES_RETURNED_BY)
        for tool, source in sources.items():
            body = next(
                n for n in ast.walk(ast.parse(source))
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == tool
            )
            called = {
                getattr(c.func, "attr", None) or getattr(c.func, "id", "")
                for c in ast.walk(body) if isinstance(c, ast.Call)
            }
            assert not called & {"submit_job", "record_for", "grant_from_record", "run_pipeline", "enqueue"}, (tool, called)

    def test_every_adapter_starts_through_the_shared_step(self):
        """The marks are made in the one start step; an adapter with a start
        of its own would start a print the marks never saw."""
        import ast
        import pathlib

        import kiln.printers as printers

        for path in pathlib.Path(printers.__file__).parent.glob("*.py"):
            if path.name == "base.py":
                continue
            tree = ast.parse(path.read_text())
            own = [
                f"{path.name}:{c.name}" for c in ast.walk(tree) if isinstance(c, ast.ClassDef)
                for f in c.body if isinstance(f, ast.FunctionDef) and f.name == "start_print"
            ]
            assert own == [], own
