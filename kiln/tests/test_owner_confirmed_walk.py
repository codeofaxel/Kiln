"""A walk on a printer that does not say which model it is.

Such a printer can be walked only on its owner's word, and only when:

* the person answered Kiln's own question in a dialog the assistant cannot
  answer (the server asks it before the tool runs; no tool argument can
  stand in for it);
* the bed size the printer's own settings state, read live, is the
  catalogue's for the model it is set up as;
* every line of the step is one of the maker's own whole named commands.

And a step that needs the printer to know where its head is is sent only
when the printer, read right before the step, says X and Y are homed.
Kiln never homes for it.

A printer that proves its model itself (the existing stand-in) asks exactly
as before: no owner's word rides on its requests.
"""

from __future__ import annotations

import asyncio

import pytest

from kiln import plate_state
from kiln.printers import motion_walk as walk
from kiln.printers import owner_model
from kiln.printers.base import PrinterState, PrinterStatus
from kiln.printers.command_verdict import CommandVerdict

MAKER_LINE = "BOX_MOVE_TO_SAFE_POS"
K2_BED = (260.0, 260.0, 260.0)
FIRMWARE = "v1.1.2.6"


class _Klipper:
    """A stand-in for a printer that reports no model: Klipper, set up as a K2."""

    _MODEL_REPORT_HOLDS_MOVES = False

    def __init__(self) -> None:
        self._printer_model = "k2"
        self.serial = self._serial = "K2HOSTBOARD0001"
        self.name = "workshop"
        self.host = "10.0.0.77"
        self.sent: list[list[str]] = []
        self.state = PrinterState(
            connected=True, state=PrinterStatus.IDLE,
            tool_temp_actual=24.0, tool_temp_target=0.0, bed_temp_actual=23.0, bed_temp_target=0.0,
        )
        self.bed: tuple[float, float, float] | None = K2_BED
        self.homed: set[str] | None = {"x", "y"}
        self.homed_reads = 0

    def declared_printer_model(self) -> str:
        return self._printer_model

    def get_printer_info(self):
        return None

    def get_identity_channels(self) -> dict[str, str]:
        return {}

    def get_state(self) -> PrinterState:
        return self.state

    def reported_firmware_version(self) -> str | None:
        return FIRMWARE

    def factory_bed_size_mm(self):
        return self.bed

    def homed_axes_now(self):
        self.homed_reads += 1
        return None if self.homed is None else set(self.homed)

    def _snapshot_faults(self) -> set:
        return set()

    def send_gcode(self, lines: list[str]) -> CommandVerdict:
        self.sent.append(list(lines))
        return CommandVerdict.coerce(True, what="walk")


class _Servers:
    def __init__(self) -> None:
        self.asks: list[dict] = []
        self.lines = [MAKER_LINE]
        self.requires: object = ["homed_xy"]
        self.report_stop = False
        self.arrived: dict = {"arrived": True, "checked": True, "where_expected": True,
                              "message": "The head stopped where this printer's own settings put it."}

    def __call__(self, tool: str, *, _asked_by_user: bool = True, **request):
        self.asks.append(request["walk"])
        asked = request["walk"]
        if asked["op"] == "report":
            return {"walk": {"reported": True}}
        if asked["op"] == "offer":
            return {"walk": {"offered": True, "steps_total": 1}}
        if asked["op"] == "arrived":
            return {"walk": dict(self.arrived)}
        return {"walk": {
            "schema": walk.SCHEMA, "printer_id": request["printer_id"], "verb": request["verb"],
            "steps_total": 1, "review": "reviewed", "sequence": "0" * 32,
            "step": {"number": 1, "label": "to the resting spot", "you_will_see": "the head moves",
                     "stops_when": "it stops", "gcode": list(self.lines), "confirm": "Did it?",
                     "if_not": "Stop.", "requires": self.requires},
            "stop": "The printer's own stop always works.", "next": None, "report_stop": self.report_stop,
            **({"stop_token": "1700000000.abc"} if self.report_stop else {}),
        }}


@pytest.fixture
def printer(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setattr(walk, "STEP_WATCH_S", 0.0)
    monkeypatch.setattr("kiln.outbound_guard._own_printer_values", lambda: [
        ("the printer's serial number", "K2HOSTBOARD0001"), ("the printer's network address", "10.0.0.77"),
    ])
    walk._progress.clear()
    machine = _Klipper()
    plate_state.mark_clear(machine, "human")
    return machine


@pytest.fixture
def servers(monkeypatch):
    fake = _Servers()
    import kiln.server as srv

    monkeypatch.setattr(srv, "_pro_api_call", fake)
    return fake


def _confirm(printer) -> None:
    assert owner_model.record_confirmation(printer, how=owner_model.SOURCE_DIALOG)


def _refused(code: str, printer, servers) -> walk.WalkRefused:
    with pytest.raises(walk.WalkRefused) as caught:
        walk.walk_step(printer, "park", 1, plate_clear=True)
    assert caught.value.code == code, str(caught.value)
    assert printer.sent == [], "a refused step sent something"
    assert "Nothing was sent" in str(caught.value)
    return caught.value


class TestTheOwnersWord:
    def test_a_confirmed_k2_with_its_own_bed_walks_the_makers_command(self, printer, servers):
        _confirm(printer)
        out = walk.walk_step(printer, "park", 1, plate_clear=True)
        assert out["success"] and printer.sent == [[MAKER_LINE]]
        proof = servers.asks[-1]["model_proof"]
        assert proof["kind"] == owner_model.KIND_CONFIRMED and proof["bed_mm"] == list(K2_BED)
        assert servers.asks[-1]["machine_reports"] == "k2"

    def test_a_wrong_bed_size_is_refused_naming_what_the_printer_says(self, printer, servers):
        _confirm(printer)
        printer.bed = (350.0, 350.0, 350.0)
        refused = _refused("PRINTER_MODEL_UNPROVEN", printer, servers)
        assert "350 x 350 x 350 mm" in str(refused) and "K2 Plus" in str(refused)
        assert servers.asks == [], "nothing is asked of Kiln's servers for a printer that disagrees"

    def test_a_bed_several_models_share_names_every_one_by_the_same_maker(self, printer, servers):
        _confirm(printer)
        printer.bed = (300.0, 300.0, 300.0)
        said = str(_refused("PRINTER_MODEL_UNPROVEN", printer, servers))
        assert "the bed of a Creality K1 Max or Creality K2 Pro" in said
        assert "Voron" not in said and "RatRig" not in said

    def test_each_k2_sibling_is_named_by_its_own_bed(self):
        assert owner_model._others_with_bed((300.0, 300.0, 300.0), "k2_plus") == "Creality K1 Max or Creality K2 Pro"
        assert owner_model._others_with_bed((260.0, 260.0, 260.0), "k2_pro") == "Creality K2"
        assert owner_model._others_with_bed((350.0, 350.0, 350.0), "k2_pro") == "Creality K2 Plus"
        assert owner_model._others_with_bed((123.0, 456.0, 789.0), "k2") is None

    def test_no_bed_reading_is_refused(self, printer, servers):
        _confirm(printer)
        printer.bed = None
        refused = _refused("PRINTER_MODEL_UNPROVEN", printer, servers)
        assert "bed size" in str(refused)

    def test_a_confirmation_kept_for_another_bed_no_longer_counts(self, printer, servers):
        printer.bed = (260.0, 260.0, 260.0)
        _confirm(printer)
        printer._printer_model = "k2_pro"
        printer.bed = (300.0, 300.0, 300.0)
        _refused("PRINTER_MODEL_UNPROVEN", printer, servers)

    def test_nobody_asked_is_no_word(self, printer, servers):
        refused = _refused("PRINTER_MODEL_UNPROVEN", printer, servers)
        assert "question your assistant cannot answer" in str(refused)

    @pytest.mark.parametrize("how", ["agent", "user_terminal", "", "tool_argument"])
    def test_only_kilns_own_dialog_can_keep_a_confirmation(self, printer, servers, how):
        assert owner_model.record_confirmation(printer, how=how) is False
        _refused("PRINTER_MODEL_UNPROVEN", printer, servers)

    def test_the_walk_takes_no_argument_that_could_stand_for_the_answer(self):
        import inspect

        assert set(inspect.signature(walk.walk_step).parameters) == {
            "adapter", "verb", "step", "plate_clear", "saw_previous"}

    def test_a_step_with_any_other_line_never_rides_on_the_owners_word(self, printer, servers):
        _confirm(printer)
        servers.lines = ["G0 X1 F100"]
        refused = _refused("PRINTER_MODEL_UNPROVEN", printer, servers)
        assert "maker's own named moves" in str(refused)
        servers.lines = [MAKER_LINE, "G1 Y5"]
        _refused("PRINTER_MODEL_UNPROVEN", printer, servers)

    def test_an_offer_to_an_owner_not_yet_asked_says_so_and_moves_nothing(self, printer, servers):
        offered = walk.walk_offer(printer, "park")
        assert offered["offered"] is True and offered["owner_to_confirm"] is True
        assert servers.asks[-1]["model_proof"]["kind"] == owner_model.KIND_TO_CONFIRM
        assert printer.sent == []


class TestHomedFirst:
    def test_an_unhomed_printer_is_refused_and_nothing_is_sent(self, printer, servers):
        _confirm(printer)
        printer.homed = {"z"}
        refused = _refused("PRINTER_NOT_HOMED", printer, servers)
        assert "does not home it" in str(refused)
        assert printer.homed_reads == 1

    def test_a_homed_reading_that_cannot_be_made_refuses(self, printer, servers):
        _confirm(printer)
        printer.homed = None
        _refused("HOMED_UNKNOWN", printer, servers)

    def test_homed_is_read_right_before_the_step_goes(self, printer, servers):
        _confirm(printer)
        reads: list[int] = []
        printer.send_gcode = lambda lines: (reads.append(printer.homed_reads), CommandVerdict.coerce(True, what="w"))[1]
        walk.walk_step(printer, "park", 1, plate_clear=True)
        assert reads == [1]

    @pytest.mark.parametrize("requires", [["homed_z"], ["anything"], "homed_xy", [1]])
    def test_a_step_needing_a_check_this_install_cannot_make_is_not_sent(self, printer, servers, requires):
        _confirm(printer)
        servers.requires = requires
        _refused("STEP_NEEDS_UNKNOWN", printer, servers)


class TestTheAllowList:
    def test_the_makers_line_is_taken_whole_and_nothing_like_it(self):
        assert walk._line_is_allowed(MAKER_LINE)
        for line in (f"{MAKER_LINE} X1", MAKER_LINE.lower(), f"{MAKER_LINE} ", f" {MAKER_LINE}",
                     "BOX_GO_TO_EXTRUDE_POS", "BOX_NOZZLE_CLEAN", "PAUSE", f"{MAKER_LINE}\nM104 S200"):
            assert not walk._line_is_allowed(line), line

    def test_the_makers_lines_are_kept_apart_from_the_words(self):
        assert frozenset({MAKER_LINE}) == walk.WALK_MAKER_LINES
        assert not set(walk.WALK_MAKER_LINES) & set(walk.WALK_WORDS)


class TestTheQuestion:
    def test_the_question_names_the_model_from_the_catalogue(self):
        asked = owner_model.question("k2")
        assert asked["message"] == (
            "Creality printers don't tell Kiln which model they are. Is this printer a Creality K2? "
            "A move meant for a K2 could go wrong on a different printer.")
        assert (asked["yes"], asked["no"], asked["unsure"]) == ("Yes, it's a K2", "No", "Not sure")

    def test_not_sure_is_its_own_answer(self):
        from kiln import mcp_compat

        class _Ctx:
            async def elicit(self, message, schema):
                class _R:
                    action, data = "accept", {"answer": mcp_compat.ASKED_UNSURE}
                return _R()

        got = asyncio.run(mcp_compat.ask_user_yes_or_no(_Ctx(), "?", title="T", yes="y", no="n", unsure="u"))
        assert got == mcp_compat.ASKED_UNSURE
        without = asyncio.run(mcp_compat.ask_user_yes_or_no(_Ctx(), "?", title="T", yes="y", no="n"))
        assert without == mcp_compat.ASKED_UNAVAILABLE


class TestTheServersQuestion:
    """The answer comes only from the app's dialog, asked by the server."""

    def _run(self, monkeypatch, printer, *, can_ask: bool, picked: str | None, seconds: float = 0.0):
        import kiln.server as srv
        from kiln import mcp_compat

        monkeypatch.setenv("KILN_DIALOG_MIN_READ_S", "0")
        monkeypatch.setattr(srv, "_hosted_now", lambda: False)
        monkeypatch.setattr(srv, "_resolve_control_target", lambda name: (printer, "workshop"))
        monkeypatch.setattr(srv, "host_can_ask_the_user", lambda mcp, ctx: can_ask)
        monkeypatch.setattr(srv.screen_code, "host_dialog_hook", lambda name: None)
        monkeypatch.setattr(srv, "_audit", lambda *a, **k: None)
        asked: list[str] = []

        class _Ctx:
            async def elicit(self, message, schema):
                asked.append(message)

                class _R:
                    action, data = "accept", {"answer": picked}
                return _R()

        assert mcp_compat  # the server's own helper draws the dialog

        async def _call() -> str:
            # The answer is noted for the call being served: read it inside it.
            await srv._ask_the_person_about_the_model("printer_bench", {"lesson": "walk", "move": "park"}, _Ctx())
            return owner_model.answer_noted()

        self.noted = asyncio.run(_call())
        return asked

    def test_a_yes_in_the_dialog_is_kept(self, printer, servers, monkeypatch):
        asked = self._run(monkeypatch, printer, can_ask=True, picked="yes")
        assert asked and "Creality K2" in asked[0]
        assert owner_model.state_of(printer).kind == owner_model.KIND_CONFIRMED
        assert self.noted == owner_model.ANSWER_YES

    @pytest.mark.parametrize("picked", ["no", "unsure"])
    def test_a_no_or_not_sure_keeps_nothing(self, printer, servers, monkeypatch, picked):
        self._run(monkeypatch, printer, can_ask=True, picked=picked)
        assert owner_model.state_of(printer).kind == owner_model.KIND_TO_CONFIRM
        assert self.noted == (owner_model.ANSWER_NO if picked == "no" else owner_model.ANSWER_UNSURE)

    def test_where_no_dialog_can_be_drawn_nothing_is_kept(self, printer, servers, monkeypatch):
        asked = self._run(monkeypatch, printer, can_ask=False, picked="yes")
        assert asked == []
        assert owner_model.state_of(printer).kind == owner_model.KIND_TO_CONFIRM
        assert self.noted == owner_model.ANSWER_UNAVAILABLE

    def test_a_printer_that_proves_its_model_is_never_asked(self, printer, servers, monkeypatch):
        printer.factory_bed_size_mm = None  # no factory reading: not a printer the owner's word is for
        asked = self._run(monkeypatch, printer, can_ask=True, picked="yes")
        assert asked == []


class TestWhereTheHeadStopped:
    """After the last step, when Kiln's servers ask, the install reads where
    the printer says the head is and asks whether that is where the move
    should have ended."""

    def test_it_reads_the_head_and_says_it_stopped_where_expected(self, printer, servers):
        _confirm(printer)
        servers.report_stop = True
        printer.get_tool_position = lambda: {"x": 205.04, "y": 255.96, "z": 3.0}
        out = walk.walk_step(printer, "park", 1, plate_clear=True)
        assert out["success"] and out["stop_check"]["where_expected"] is True
        arrived = servers.asks[-1]
        assert arrived["op"] == "arrived" and arrived["stopped_at"] == {"x": 205.0, "y": 256.0}
        assert arrived["stop_token"] == "1700000000.abc", "the token the step carried goes back with the stop"
        assert arrived["firmware"] == FIRMWARE and arrived["model_proof"]["kind"] == owner_model.KIND_CONFIRMED
        assert "where this printer's own settings put it" in out["message"]

    def test_a_stop_elsewhere_ends_the_walk_as_a_fault(self, printer, servers, monkeypatch):
        from kiln.printers import motion_plan

        seen: list = []
        monkeypatch.setattr(motion_plan, "note_motion_outcome",
                            lambda adapter, verb, kind, detail=None: seen.append((kind, detail)))
        _confirm(printer)
        servers.report_stop = True
        servers.arrived = {"arrived": True, "checked": True, "where_expected": False, "withdrawn": True,
                           "message": "The head stopped somewhere other than where this printer's own settings put it."}
        printer.get_tool_position = lambda: {"x": 10.0, "y": 10.0}
        out = walk.walk_step(printer, "park", 1, plate_clear=True)
        assert out["success"] is False and out["error_code"] == "stopped_elsewhere" and out["reported"] is True
        assert ("fault", "stopped_elsewhere") in seen and ("step_sent", (1, 1)) not in seen

    def test_a_head_it_cannot_read_is_said_and_the_step_still_stands(self, printer, servers):
        _confirm(printer)
        servers.report_stop = True
        printer.get_tool_position = lambda: None
        out = walk.walk_step(printer, "park", 1, plate_clear=True)
        assert out["success"] and out["stop_check"]["checked"] is False
        assert "could not read where the head stopped" in out["message"]
        assert [a["op"] for a in servers.asks] == ["step"], "nothing is reported when nothing was read"

    def test_nothing_is_read_or_sent_unless_the_servers_ask(self, printer, servers):
        _confirm(printer)
        printer.get_tool_position = lambda: (_ for _ in ()).throw(AssertionError("read without being asked"))
        out = walk.walk_step(printer, "park", 1, plate_clear=True)
        assert out["success"] and out["stop_check"] is None
        assert [a["op"] for a in servers.asks] == ["step"]

    def test_a_stop_elsewhere_the_servers_keep_on_goes_to_the_persons_answer(self, printer, servers):
        _confirm(printer)
        servers.report_stop = True
        servers.arrived = {"arrived": True, "checked": True, "where_expected": False, "withdrawn": False,
                           "learning": True, "message": "Answer the question below."}
        printer.get_tool_position = lambda: {"x": 10.0, "y": 10.0}
        out = walk.walk_step(printer, "park", 1, plate_clear=True)
        assert out["success"] is True and out["stop_check"]["learning"] is True
        assert "Answer the question below." in out["message"] and out["confirm"]
