"""Every leveling door says leveled only on Kiln's servers' verdict.

The servers' answer is a stand-in (``Served``); the printer is a real
OctoPrint adapter whose HTTP calls are recorded.  Without an answer the
door sends the plain command and says it could not confirm.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from kiln.level_bed import MAX_SENDS, MAX_STEPS
from kiln.printers.base import PrinterState, PrinterStatus
from kiln.served_answer import Miss

VERDICTS = ("leveled", "not_leveled", "unconfirmed")
EXITS = {"leveled": 0, "not_leveled": 1, "unconfirmed": 2}
LOST = "Stand-in words for a run that stops here."
#: The words a person this install never signed in for reads, as approved.
APPROVED_SIGNED_OUT = (
    "I sent your printer the leveling command, but I couldn't check that it worked. "
    "Some printers say \"ok\" and don't level at all.\n\n"
    "Sign in to Kiln and I can check for you, and use the right commands for your printer. "
    "A free account is enough.\n\n"
    "Until then, watch the printer: if the head doesn't travel across the bed, "
    "level it from the printer's own screen."
)


class Served:
    """A stand-in for Kiln's servers: a fixed list of steps, then a verdict or a miss."""

    def __init__(self, verdict: str = "leveled", *, script: list[dict] | None = None, miss: Miss | None = None,
                 miss_after: int | None = None, endless: dict | None = None):
        self.verdict = verdict
        self.script = script if script is not None else [{"do": "ask", "command": "M420"}, {"do": "send", "command": "G29"}]
        self.miss = miss
        self.miss_after = miss_after
        self.endless = endless
        self.asked: list[list[dict]] = []

    def __call__(self, *, adapter_kind: str, owner_command: str, home_first: bool, steps: list[dict]):
        self.asked.append([dict(step) for step in steps])
        if self.miss is not None and (self.miss_after is None or len(steps) >= self.miss_after):
            return None, self.miss
        if self.endless is not None:
            return {"next": dict(self.endless), "if_lost": LOST}, None
        if len(steps) < len(self.script):
            return {"next": dict(self.script[len(steps)]), "if_lost": LOST}, None
        return {
            "verdict": self.verdict,
            "message": f"Stand-in verdict: {self.verdict}.",
            "mesh_data": {"points": [[0.1]]} if self.verdict == "leveled" else None,
            "probed_points": 1 if self.verdict == "leveled" else None,
            "estimated_points": None,
        }, None


@pytest.fixture
def printer():
    """A real OctoPrint adapter; every command it would post is recorded."""
    from kiln.printers.octoprint import OctoPrintAdapter

    adapter = OctoPrintAdapter(host="http://octo.test", api_key="k")
    adapter.posted = []  # type: ignore[attr-defined]
    adapter.asked = []  # type: ignore[attr-defined]

    def post(path: str, *, json: dict | None = None, **_kw: Any):
        assert path == "/api/printer/command", path
        adapter.posted.extend(json["commands"])  # type: ignore[attr-defined]
        return MagicMock()

    def ask(command: str) -> str:
        adapter.asked.append(command)  # type: ignore[attr-defined]
        return "stand-in reply"

    patches = [
        patch.object(adapter, "_post", side_effect=post),
        patch.object(adapter, "ask_printer", side_effect=ask),
        patch.object(adapter, "get_state", return_value=PrinterState(connected=True, state=PrinterStatus.IDLE)),
        patch.object(adapter, "get_bed_mesh", return_value={"points": [[0.1]]}),
    ]
    for started in patches:
        started.start()
    yield adapter
    for started in patches:
        started.stop()


@pytest.fixture
def manager(tmp_path):
    from kiln.bed_leveling import BedLevelManager
    from kiln.persistence import KilnDB

    return BedLevelManager(db=KilnDB(db_path=str(tmp_path / "level.db")), event_bus=MagicMock())


def _published(manager) -> list[str]:
    return [call.args[0].value for call in manager._bus.publish.call_args_list]


def _serve(served: Served):
    return patch("kiln._pro_leveling_bridge.next_step", side_effect=served)


# ---------------------------------------------------------------------------
# The five doors, each with each verdict
# ---------------------------------------------------------------------------


def _trigger_bed_level(adapter, manager) -> dict:
    from kiln.server import trigger_bed_level

    with patch("kiln.server._get_adapter", return_value=adapter), \
         patch("kiln.server._get_bed_level_mgr", return_value=manager), \
         patch("kiln.server._check_auth", return_value=None):
        return trigger_bed_level()


def _calibrate_direct(adapter, _manager) -> dict:
    from kiln.server import run_calibration

    with patch("kiln.server._get_adapter", return_value=adapter), \
         patch("kiln.server._check_auth", return_value=None), \
         patch("kiln.server._check_rate_limit", return_value=None):
        return run_calibration()


def _run_calibrate(adapter, _manager) -> dict:
    from kiln.server import run_calibrate

    with patch("kiln.pipelines._resolve_pipeline_adapter", return_value=adapter), \
         patch("kiln.server._check_auth", return_value=None):
        return run_calibrate(printer_name="p")


def _cli(args: list[str], adapter, manager) -> dict:
    from click.testing import CliRunner

    from kiln.cli.main import cli

    with patch("kiln.cli.main._get_adapter_from_ctx", return_value=adapter), \
         patch("kiln.bed_leveling.BedLevelManager", return_value=manager), \
         patch("kiln.persistence.get_db"):
        result = CliRunner().invoke(cli, [*args, "--json"])
    body = json.loads(result.output)
    data = body["data"]
    return {"exit": result.exit_code, "status": body["status"], **data}


def _kiln_level(adapter, manager) -> dict:
    return _cli(["level", "--trigger"], adapter, manager)


def _kiln_calibrate(adapter, manager) -> dict:
    return _cli(["calibrate"], adapter, manager)


DOORS = {
    "trigger_bed_level": _trigger_bed_level,
    "calibrate_direct": _calibrate_direct,
    "run_calibrate": _run_calibrate,
    "kiln level --trigger": _kiln_level,
    "kiln calibrate": _kiln_calibrate,
}


class TestEveryDoorCarriesTheServersVerdict:
    @pytest.mark.parametrize("verdict", VERDICTS)
    @pytest.mark.parametrize("door", DOORS)
    def test_the_door_says_what_the_servers_said(self, door, verdict, printer, manager):
        served = Served(verdict)
        with _serve(served):
            reply = DOORS[door](printer, manager)

        assert reply["verdict"] == verdict
        assert reply["success"] is (verdict == "leveled")
        if "exit" in reply:
            assert reply["exit"] == EXITS[verdict]
        assert "G29" in printer.posted, "the served command was not sent"
        assert printer.asked == ["M420"], "the served question was not put to the printer"
        assert served.asked[-1][0] == {"do": "ask", "command": "M420", "reply": "stand-in reply"}

    def test_the_level_command_names_an_unconfirmed_run(self, printer, manager):
        with _serve(Served("unconfirmed")):
            assert _kiln_level(printer, manager)["status"] == "unconfirmed"
        with _serve(Served("not_leveled")):
            assert _kiln_level(printer, manager)["status"] == "error"


class TestWhatIsKeptFollowsTheVerdict:
    @pytest.mark.parametrize("verdict", VERDICTS)
    def test_counter_history_and_events(self, verdict, printer, manager):
        manager._prints_since["p1"] = 7
        with _serve(Served(verdict)):
            manager.trigger_level("p1", printer)

        leveled = verdict == "leveled"
        assert manager._prints_since["p1"] == (0 if leveled else 7)
        assert (manager.check_needed("p1").last_leveled_at is not None) is leveled
        assert ("leveling.completed" in _published(manager)) is leveled
        assert ("leveling.failed" in _published(manager)) is (verdict == "not_leveled")


# ---------------------------------------------------------------------------
# No answer from Kiln's servers: the plain command, never "leveled"
# ---------------------------------------------------------------------------


class TestTheFreeFloor:
    def test_signed_out_with_no_stand_in_sends_the_plain_command(self, printer, manager):
        """The real courier and the real served door, on an install that never signed in."""
        reply = _trigger_bed_level(printer, manager)

        assert printer.posted == ["G29"]
        assert reply["verdict"] == "unconfirmed" and reply["success"] is False
        assert reply["message"] == APPROVED_SIGNED_OUT
        assert "leveling.completed" not in _published(manager)

    @pytest.mark.parametrize("door", DOORS)
    def test_offline_every_door_levels_and_says_it_could_not_confirm(self, door, printer, manager):
        with _serve(Served(miss=Miss("offline"))):
            reply = DOORS[door](printer, manager)

        assert reply["verdict"] == "unconfirmed" and reply["success"] is False
        assert printer.posted.count("G29") == 1
        assert printer.asked == []
        if "exit" in reply:
            assert reply["exit"] == 2

    def test_the_owners_own_command_is_the_one_sent(self, printer, manager):
        from kiln.bed_leveling import LevelingPolicy

        manager.set_policy("p1", LevelingPolicy(gcode_command="G29 T"))
        with _serve(Served(miss=Miss("offline"))):
            manager.trigger_level("p1", printer)

        assert printer.posted == ["G29 T"]

    def test_a_run_that_loses_the_servers_halfway_sends_nothing_more(self, printer, manager):
        script = [{"do": "send", "command": "G29"}, {"do": "ask", "command": "M420"}]
        with _serve(Served(script=script, miss=Miss("unanswered"), miss_after=2)):
            reply = manager.trigger_level("p1", printer)

        assert printer.posted == ["G29"]
        assert reply["verdict"] == "unconfirmed"
        assert LOST in reply["message"]


class TestWhatASignedOutPersonIsTold:
    """The sign-in paragraph goes to someone this install never signed in for, and only to them."""

    def _plain_cli(self, args: list[str], adapter, manager):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        with patch("kiln.cli.main._get_adapter_from_ctx", return_value=adapter), \
             patch("kiln.bed_leveling.BedLevelManager", return_value=manager), \
             patch("kiln.persistence.get_db"):
            return CliRunner().invoke(cli, args)

    @pytest.mark.parametrize("door", ["trigger_bed_level", "calibrate_direct", "run_calibrate"])
    def test_every_chat_door_says_it_and_offers_the_sign_in(self, door, printer, manager):
        reply = DOORS[door](printer, manager)

        said = reply["message"] if door != "run_calibrate" else next(
            s["message"] for s in reply["steps"] if s["name"] == "bed_level"
        )
        assert said == APPROVED_SIGNED_OUT
        assert reply["agent_hint"] and reply["setup_hint"]

    def test_the_level_command_prints_it_and_ends_with_2(self, printer, manager):
        result = self._plain_cli(["level", "--trigger"], printer, manager)

        assert result.exit_code == 2
        assert result.output.strip() == APPROVED_SIGNED_OUT

    def test_the_calibrate_command_prints_it_and_ends_with_2(self, printer, manager):
        result = self._plain_cli(["calibrate", "--json"], printer, manager)

        assert result.exit_code == 2
        assert json.loads(result.output)["data"]["message"] == APPROVED_SIGNED_OUT

    @pytest.mark.parametrize("miss", [
        Miss("signed_out", code="KILN_SESSION_EXPIRED"),
        Miss("signed_out", code="KILN_AUTH_REJECTED"),
        Miss("offline"),
        Miss("unanswered"),
    ], ids=["session_expired", "sign_in_rejected", "offline", "unanswered"])
    def test_anyone_else_gets_their_own_cause_and_never_the_sign_in(self, miss, printer, manager):
        with _serve(Served(miss=miss)):
            reply = _trigger_bed_level(printer, manager)

        first, why, last = reply["message"].split("\n\n")
        assert first == APPROVED_SIGNED_OUT.split("\n\n")[0]
        assert last == APPROVED_SIGNED_OUT.split("\n\n")[2]
        assert "Sign in to Kiln" not in reply["message"] and "free account" not in reply["message"]
        assert "agent_hint" not in reply
        assert why.startswith("Kiln can't check whether the bed was leveled")


# ---------------------------------------------------------------------------
# What holds whatever the servers say
# ---------------------------------------------------------------------------


class TestWhatTheServersCannotOverride:
    @pytest.mark.parametrize("command", [
        "M24", "M23 part.gcode", "M500", "G29 S1", "G29 S", "g29 s1", "G29 P1S1", "G29 T S0", "SAVE_CONFIG", "G1 Z-5",
    ])
    @pytest.mark.parametrize("do", ["send", "ask"])
    def test_a_command_kiln_refuses_is_never_sent(self, do, command, printer, manager):
        with _serve(Served(script=[{"do": do, "command": command}])):
            reply = manager.trigger_level("p1", printer)

        assert printer.posted == [] and printer.asked == []
        assert reply["verdict"] == "not_leveled"
        assert "Nothing was sent" in reply["message"]

    @pytest.mark.parametrize("command", ["G28", "G29", "G80"])
    def test_a_question_never_moves_the_printer(self, command, printer, manager):
        with _serve(Served(script=[{"do": "ask", "command": command}])):
            reply = manager.trigger_level("p1", printer)

        assert printer.posted == [] and printer.asked == []
        assert reply["verdict"] == "not_leveled"

    def test_endless_sends_stop_at_the_cap(self, printer, manager):
        with _serve(Served(endless={"do": "send", "command": "G29"})):
            reply = manager.trigger_level("p1", printer)

        assert len(printer.posted) == MAX_SENDS
        assert reply["verdict"] == "unconfirmed"

    def test_endless_questions_stop_at_the_cap(self, printer, manager):
        served = Served(endless={"do": "ask", "command": "M420"})
        with _serve(served):
            reply = manager.trigger_level("p1", printer)

        assert len(served.asked) == MAX_STEPS
        assert printer.posted == []
        assert reply["verdict"] == "not_leveled"

    def test_nothing_is_sent_while_the_plate_carries_a_print(self, printer):
        served = Served()
        printer.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PRINTING)
        with _serve(served):
            result = printer.run_calibration()

        assert printer.posted == [] and printer.asked == []
        assert served.asked == []
        assert result.verdict == "not_leveled"

    def test_the_print_start_walk_sees_every_leveling_send_as_checked(self):
        from kiln import print_doors

        doors = [d for d in print_doors.enumerate_print_doors() if d.module == "level_bed.py"]
        assert {d.function for d in doors} == {"_carry_out", "_floor"}
        assert {d.kind for d in doors} == {"raw"}
        assert all(d.gated_by == "leveling_command_refusal" for d in doors)
        assert not any(module == "level_bed.py" for module, _fn in print_doors.EXEMPT)


class TestThePipelineStep:
    def test_the_step_fails_when_the_command_cannot_be_sent(self):
        from kiln.pipelines import calibrate
        from kiln.printers.base import PrinterError

        adapter = MagicMock()
        adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
        adapter.send_gcode.side_effect = PrinterError("the printer went offline")
        with patch("kiln.pipelines._resolve_pipeline_adapter", return_value=adapter):
            result = calibrate(printer_name="p1")

        step = next(s for s in result.steps if s.name == "bed_level")
        assert step.success is False
        assert result.success is False


# ---------------------------------------------------------------------------
# The courier
# ---------------------------------------------------------------------------


class TestTheCourier:
    def _asked(self, answer: Any) -> tuple[dict, Any]:
        from kiln import _pro_leveling_bridge

        sent: dict = {}

        def served(tool, **kwargs):
            sent.update(tool=tool, **kwargs)
            return answer

        with patch("kiln.server._pro_api_call", side_effect=served):
            out = _pro_leveling_bridge.next_step(
                adapter_kind="octoprint", owner_command="", home_first=True,
                steps=[{"do": "ask", "command": "M420", "reply": "x"}],
            )
        return sent, out

    def test_what_goes_up(self):
        sent, _ = self._asked({"success": True, "next": {"do": "mesh"}, "if_lost": ""})
        assert sent["tool"] == "bed_leveling_step"
        assert sent["_asked_by_user"] is False
        assert sent["printer_reading"] == [{"do": "ask", "command": "M420", "reply": "x"}]
        assert sent["adapter_kind"] == "octoprint" and sent["home_first"] is True

    @pytest.mark.parametrize("answer", [
        {"success": True},
        {"success": True, "verdict": "leveled"},
        {"success": True, "verdict": "great", "message": "x"},
        {"success": True, "next": {"do": "delete"}},
        {"success": True, "next": {"do": "send"}},
        "not an answer",
    ])
    def test_an_answer_with_no_step_or_verdict_is_a_miss(self, answer):
        _, (out, miss) = self._asked(answer)
        assert out is None and miss.cause == "unanswered"

    def test_the_servers_refusal_is_a_refused_miss(self):
        _, (out, miss) = self._asked({"success": False, "code": "INVALID_LEVELING_REQUEST", "error": "Start again."})
        assert out is None and miss.cause == "refused" and miss.detail == "Start again."

    def test_what_the_printer_said_is_scrubbed_before_it_leaves(self):
        from kiln.server import _guarded_for_the_wire

        out = _guarded_for_the_wire(
            {"printer_reading": [{"do": "ask", "command": "M420", "reply": "host 192.168.1.20 ok"}]},
            asked_by_user=False,
        )
        assert "192.168.1.20" not in json.dumps(out)


# ---------------------------------------------------------------------------
# Asking a printer behind OctoPrint one question
# ---------------------------------------------------------------------------


class TestAskingOneQuestionThroughOctoPrint:
    def test_only_the_answer_to_this_question_is_read(self):
        from kiln.printers.octoprint_terminal import _collect_reply

        feed = MagicMock()
        feed.recv.side_effect = [
            json.dumps({"current": {"logs": ["Send: M105", "Recv: ok T:21.0 /0.0", "Recv: stray line"]}}),
            json.dumps({"current": {"logs": ["Send: N4 M115*20", "Recv: FIRMWARE_NAME:Test"]}}),
            json.dumps({"current": {"logs": ["Recv: Cap:EXAMPLE:1", "Recv: ok", "Recv: later"]}}),
        ]
        assert _collect_reply(feed, "M115", iter(range(1000)).__next__) == "FIRMWARE_NAME:Test\nCap:EXAMPLE:1"

    def test_a_printer_that_never_answers_is_given_up_on(self):
        from kiln.printers.octoprint_terminal import QUEUE_QUIET_S, _collect_reply

        feed = MagicMock()
        feed.recv.side_effect = TimeoutError
        ticks = iter(range(0, 100000, 5))

        assert _collect_reply(feed, "M115", lambda: float(next(ticks))) is None
        assert feed.recv.call_count < QUEUE_QUIET_S

    def test_no_sign_in_means_no_answer(self):
        from kiln.printers.octoprint_terminal import ask_printer

        post = MagicMock()
        post.return_value.json.return_value = {}
        opened = MagicMock()

        assert ask_printer(host="http://octo.test", post=post, command="M115", open_feed=opened) is None
        opened.assert_not_called()

    def test_the_answer_crosses_a_real_websocket(self):
        """A local server speaking OctoPrint's message shapes, the real client library."""
        import threading

        from websockets.sync.server import serve

        from kiln.printers.octoprint_terminal import ask_printer

        queued = threading.Event()
        seen: dict[str, object] = {}

        def octoprint(connection):
            seen["path"] = connection.request.path
            connection.send(json.dumps({"connected": {"version": "1.10.3"}}))
            seen["auth"] = json.loads(connection.recv())
            connection.send(json.dumps({"history": {"logs": []}}))
            assert queued.wait(5)
            connection.send(json.dumps({"current": {"logs": ["Send: M115", "Recv: FIRMWARE_NAME:Test"]}}))
            connection.send(json.dumps({"current": {"logs": ["Recv: Cap:EXAMPLE:1", "Recv: ok"]}}))

        def post(path, *, json=None, **_kw):
            reply = MagicMock()
            reply.json.return_value = {"name": "kiln", "session": "abc"}
            if path == "/api/printer/command":
                seen["commands"] = json["commands"]
                queued.set()
            return reply

        with serve(octoprint, "127.0.0.1", 0) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.socket.getsockname()[1]
            answer = ask_printer(host=f"http://127.0.0.1:{port}", post=post, command="M115")
            server.shutdown()

        assert answer == "FIRMWARE_NAME:Test\nCap:EXAMPLE:1"
        assert seen == {"path": "/sockjs/websocket", "auth": {"auth": "kiln:abc"}, "commands": ["M115"]}
