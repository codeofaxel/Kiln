"""Adding a printer, or starting a print, asks Kiln's servers what to offer.

Pinned here: what each door sends (the moment, the printer's name, what the
offers ledger holds for it, the status just read), that it shows exactly
the blocks the servers answered with and keeps the ledger lines they sent,
that it asks again as a print starts only when a kept line says to, that no
answer offers nothing and holds nothing up, and each door that adds a
printer, called the way a person meets it.  The servers' answer is a stand-in
with made-up sentences: what they decide is theirs, not pinned here.
"""

# ruff: noqa: F811 -- the bench tests' fixtures are shared by name

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from kiln import bench, printer_added
from tests.test_bench import _Adapter, _isolated, _step, _verdict, funnel, server  # noqa: F401 -- fixtures
from tests.test_cli_main import _patch_adapter, config_file, mock_adapter  # noqa: F401 -- fixtures

SAID = {"yes_here": "SERVED YES.", "later": "SERVED LATER.", "never": "SERVED NEVER."}
LEARN = {"tool": "printer_bench", "lesson": "motion", "sentence": "SERVED OFFER.", "ask": "SERVED ASK?",
         "options": ["yes", "later", "never"], "default": "later", "said": SAID, "note": "SERVED NOTE.",
         "answers": {"yes": "printer_bench()", "later": 'printer_bench(answer="later")',
                     "never": 'printer_bench(answer="never")'}}
CHECK = {"tool": "printer_bench", "lesson": "status", "reading": "SERVED READING.", "question": "SERVED QUESTION?",
         "options": ["yes", "no"], "said": {"yes": "SERVED MATCH.", "no": "SERVED DIFFERS."},
         "answers": {"yes": 'printer_bench(lesson="status", answer="yes")',
                     "no": 'printer_bench(lesson="status", answer="no")'}}
#: The stand-in servers ask to be asked again at a print start after "later".
KEEP = [{"lesson": "motion", "offered": "printer_added", "said": SAID, "call_back": {"later": "before_print"}}]
#: What they send for the person's AI app to say after a yes in a terminal.
AFTER_YES = {**{k: LEARN[k] for k in ("tool", "lesson", "ask", "options", "answers", "note")},
             "sentence": "SERVED AFTER A YES."}


class _Served:
    """Kiln's servers, as the placement bridge meets them: every request is
    kept, and the answer carries ``offer`` (``None`` answers with no offer;
    ``"offline"`` answers nothing at all)."""

    def __init__(self) -> None:
        self.offer: object = {"learn": dict(LEARN), "status_check": None, "keep": list(KEEP)}
        self.requests: list[dict] = []
        self.timeouts: list[float | None] = []

    def ask(self, request, *, timeout=None):
        self.requests.append(json.loads(json.dumps(request, default=str)))
        self.timeouts.append(timeout)
        if self.offer == "offline":
            return None, SimpleNamespace(cause="offline")
        verdict = _verdict(ok=True)
        if self.offer is not None:
            verdict["offer"] = json.loads(json.dumps(self.offer))
        return verdict, None


@pytest.fixture
def served(monkeypatch):
    from kiln import _pro_placement_bridge as bridge

    fake = _Served()
    monkeypatch.setattr(bridge, "ask", fake.ask)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    return fake


class _Duet(_Adapter):
    """A printer connected through Duet: it answers a status read."""

    name = "duet"
    serial = "DUET-BOARD-0001"

    def get_state(self):
        return SimpleNamespace(connected=True, state=SimpleNamespace(value="idle"), tool_temp_actual=24.4,
                               bed_temp_actual=23.0)


class _Printer(_Adapter):
    """A printer a terminal door has just reached."""

    def get_state(self):
        return SimpleNamespace(connected=True, state=SimpleNamespace(value="idle"), tool_temp_actual=None,
                               bed_temp_actual=None)


def _line(adapter, lesson="motion") -> dict:
    return bench.kept_for(bench.unit_of(adapter)).get(lesson, {})


# ---------------------------------------------------------------------------
# Adding a printer
# ---------------------------------------------------------------------------


class TestAddingAPrinter:
    def test_it_sends_the_moment_the_name_the_ledger_and_the_reading(self, served):
        machine = _Duet()
        bench.note_offer(bench._offer_key(bench.unit_of(machine), "limits"), answer="declined")
        printer_added.after_added(machine, "shop-duet")
        [request] = served.requests
        assert request["session"] is True and request["printer_id"] == "bambu_a1"
        assert request["offer"]["moment"] == "printer_added" and request["offer"]["printer_name"] == "shop-duet"
        assert request["offer"]["kept"]["limits"]["answer"] == "declined"
        assert set(request["offer"]["kept"]["limits"]) <= {"offered_at", "doors", "answer"}, "only what the servers read is sent"
        assert request["offer"]["reading"] == {"connection": "duet", "status": "idle", "hotend_c": 24.4, "bed_c": 23.0}

    def test_it_shows_what_the_servers_answered_and_keeps_their_lines(self, served, funnel):
        served.offer = {"learn": dict(LEARN), "status_check": dict(CHECK), "keep": list(KEEP)}
        machine = _Duet()
        out = printer_added.after_added(machine, "shop-duet")
        assert out == {"learn": LEARN, "status_check": CHECK}
        line = _line(machine)
        assert line["doors"].keys() == {"printer_added"}
        assert line["said"] == SAID and line["call_back"] == {"later": "before_print"}
        assert funnel() == {"offered|motion|printer_added": 1, "offered|status|printer_added": 1}

    @pytest.mark.parametrize("answer", [None, "offline"])
    def test_no_offer_in_the_answer_offers_nothing_and_keeps_nothing(self, served, funnel, answer):
        served.offer = answer
        machine = _Printer()
        assert printer_added.after_added(machine, "shop") == {}
        assert bench.kept_for(bench.unit_of(machine)) == {} and funnel() == {}

    def test_kilns_own_servers_and_a_printer_with_no_model_ask_nothing(self, served, monkeypatch):
        nameless = _Printer()
        nameless._printer_model = None
        assert printer_added.after_added(nameless, "shop") == {}
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        assert printer_added.after_added(_Printer(), "shop") == {}
        assert served.requests == []

    def test_a_door_that_takes_no_answers_sends_no_reading_and_shows_no_question(self, served):
        served.offer = {"learn": dict(LEARN), "status_check": dict(CHECK), "keep": []}
        out = printer_added.after_added(_Duet(), "shop-duet", ask_status=False)
        assert served.requests[0]["offer"]["reading"] is None
        assert printer_added.STATUS_KEY not in out


# ---------------------------------------------------------------------------
# As a print starts
# ---------------------------------------------------------------------------


def _wait_for(predicate, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.02)


class TestAsAPrintStarts:
    def test_a_printer_with_no_call_back_is_left_alone(self, served):
        machine = _Printer()
        bench.keep_served(bench.unit_of(machine), [{"lesson": "motion", "offered": "printer_added", "answer": "later"}])
        printer_added.print_started(machine, "part.gcode")
        time.sleep(0.2)
        assert served.requests == []

    def test_a_kept_call_back_asks_once_and_the_answer_rides_the_next_reply(self, served, funnel):
        from kiln import learned_notice

        machine = _Printer()
        unit = bench.unit_of(machine)
        bench.keep_served(unit, KEEP)
        bench.note_offer(unit, answer="later")
        reminder = {**LEARN, "sentence": "SERVED REMINDER."}
        served.offer = {"learn": reminder, "status_check": None,
                        "keep": [{"lesson": "motion", "offered": "before_print", "call_back": {}}]}
        printer_added.print_started(machine, "part.gcode")
        _wait_for(lambda: bool(bench._read_pending()))
        assert served.requests[0]["offer"]["moment"] == "before_print"
        assert bench.calls_back(unit, "before_print") is False
        reply = SimpleNamespace(structuredContent={"success": True}, isError=False, content=[])
        learned_notice._attach(reply, None, "start_print")
        assert reply.structuredContent[learned_notice.RESULT_KEY]["offers"] == [reminder]
        assert funnel() == {"offered|motion|before_print": 1}
        printer_added.print_started(machine, "part.gcode")
        time.sleep(0.2)
        assert len(served.requests) == 1, "the servers' lines said not to ask again"

    def test_no_answer_keeps_the_call_back_for_the_next_print(self, served):
        machine = _Printer()
        unit = bench.unit_of(machine)
        bench.keep_served(unit, KEEP)
        bench.note_offer(unit, answer="later")
        served.offer = "offline"
        printer_added.print_started(machine, "part.gcode")
        _wait_for(lambda: bool(served.requests))
        time.sleep(0.1)
        assert bench.calls_back(unit, "before_print") is True

    def test_the_server_registers_the_print_started_hook(self):
        import kiln.server as srv
        from kiln.printers import base

        srv._install_print_lifecycle_hooks()
        assert printer_added.print_started in base._PRINT_STARTED_HOOKS


# ---------------------------------------------------------------------------
# The person's answer, through the lesson tool
# ---------------------------------------------------------------------------


class TestTheAnswerThroughTheTool:
    def test_later_and_never_are_told_what_the_servers_said(self, served, server, monkeypatch):
        monkeypatch.setattr(bench, "blanks_for", lambda adapter, pid: (["pause"], _verdict(ok=True, blanks=["pause"])))
        bench.keep_served(bench.unit_of(server.machine), KEEP)
        assert _step(server, "later")["message"] == "SERVED LATER."
        assert _line(server.machine)["answer"] == "later"
        assert _step(server, "never")["message"] == "SERVED NEVER."
        assert _line(server.machine)["answer"] == "declined"

    def test_a_lesson_started_is_written_as_started(self, served, server, monkeypatch):
        monkeypatch.setattr(bench, "blanks_for", lambda adapter, pid: (["pause"], _verdict(ok=True, blanks=["pause"])))
        _step(server, "yes")
        assert _line(server.machine)["answer"] == "started"

    @pytest.mark.parametrize(("answer", "kept", "said"), [("yes", "matches", "SERVED MATCH."),
                                                          ("no", "differs", "SERVED DIFFERS.")])
    def test_the_status_answer_is_kept_and_told_what_the_servers_said(self, server, answer, kept, said):
        bench.keep_served(bench.unit_of(server.machine),
                          [{"lesson": "status", "offered": "printer_added", "said": CHECK["said"]}])
        out = _step(server, answer, lesson="status")
        assert out["message"] == said and _line(server.machine, "status")["answer"] == kept

    def test_a_status_answer_nobody_asked_for_is_refused(self, server):
        out = server.tool.printer_bench(printer_name="a1", answer="yes", lesson="status")
        assert out["success"] is False and _line(server.machine, "status") == {}


# ---------------------------------------------------------------------------
# Every door that adds a printer
# ---------------------------------------------------------------------------


def _register(monkeypatch, tmp_path, **kw):
    import requests

    from kiln import server as srv

    monkeypatch.setattr(srv, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.setattr(requests, "head", lambda *_a, **_k: object())
    monkeypatch.setattr(srv, "read_machine_identity_bounded", lambda _read: None)
    monkeypatch.setattr("kiln.camera_check.camera_setup_line", lambda *_a, **_k: (None, ""))
    return srv.register_printer(persist=False, verify_connection=False, printer_make="Elegoo",
                                printer_model="neptune4_plus", **kw)


def _auth(tmp_path, adapter, *extra):
    from kiln.cli.config import PrinterSaveResult
    from kiln.cli.main import cli

    config = tmp_path / "config.yaml"
    config.write_text("printers: {bench: {type: moonraker, host: 192.0.2.5}}\n")
    with (
        patch("kiln.cli.config.get_config_path", return_value=config),
        patch("kiln.cli.main.save_printer", return_value=PrinterSaveResult(config, "bench", "added")),
        patch("kiln.cli.main.load_printer_config", return_value={"type": "moonraker", "host": "192.0.2.5"}),
        patch("kiln.cli.main._make_adapter", side_effect=lambda _cfg: adapter),
        patch("kiln.camera_check.camera_setup_line", lambda *_a, **_k: (None, "")),
    ):
        args = ["auth", "--name", "bench", "--host", "192.0.2.5", "--type", "moonraker", "--printer-model", "bambu_a1"]
        return CliRunner().invoke(cli, [*args, *extra])


class TestEveryDoorThatAddsAPrinter:
    def test_register_printer_carries_the_servers_blocks(self, served, monkeypatch, tmp_path):
        from kiln.printers.duet import DuetAdapter

        served.offer = {"learn": dict(LEARN), "status_check": dict(CHECK), "keep": []}
        monkeypatch.setattr(DuetAdapter, "get_state", _Duet.get_state)
        reply = _register(monkeypatch, tmp_path, name="duet-1", printer_type="duet", host="192.0.2.31")
        assert reply["success"] is True, reply
        assert reply[printer_added.LEARN_KEY] == LEARN and reply[printer_added.STATUS_KEY] == CHECK
        assert served.requests[0]["offer"]["printer_name"] == "duet-1"

    def test_kiln_setup_asks_the_servers_question_and_keeps_the_answer(self, served, monkeypatch, tmp_path):
        from kiln.cli.main import cli
        from kiln.discovery import DiscoveredPrinter

        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: tmp_path / "config.yaml")
        found = DiscoveredPrinter(host="192.168.1.9", port=7125, printer_type="moonraker", name="K1")
        printer = _Printer()
        with (
            patch("kiln.cli.discovery.discover_printers", return_value=[found]),
            patch("kiln.cli.printer_model_prompt.prompt_for_printer_model", return_value="bambu_a1"),
            patch("kiln.cli.main._make_adapter", return_value=printer),
            patch("kiln.camera_check.camera_setup_line", lambda *_a, **_k: (None, "")),
        ):
            result = CliRunner().invoke(cli, ["setup"], input="1\nk1\n\n" + "\n" * 8)
        lines = result.output.splitlines()
        assert "  SERVED OFFER." in lines and "  SERVED ASK?" in lines and "  SERVED LATER." in lines, result.output
        assert _line(printer)["answer"] == "later"

    def test_kiln_auth_says_the_offer_and_what_a_yes_is_told(self, served, tmp_path):
        result = _auth(tmp_path, _Printer())
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert "SERVED OFFER." in lines and "SERVED YES." in lines

    def test_kiln_auth_json_carries_the_offer(self, served, tmp_path):
        data = json.loads(_auth(tmp_path, _Printer(), "--json").output)["data"]
        assert data[printer_added.LEARN_KEY] == LEARN

    def test_kiln_auth_asks_nothing_for_a_printer_that_does_not_answer(self, served, tmp_path):
        down = _Printer()
        down.get_state = lambda: SimpleNamespace(connected=False, state=SimpleNamespace(value="offline"))
        data = json.loads(_auth(tmp_path, down, "--json").output)["data"]
        assert printer_added.LEARN_KEY not in data and served.requests == []

    def test_the_bridge_first_printer_asks(self, served, monkeypatch, capsys):
        import kiln.cli.bridge_commands as bcmd
        import kiln.cli.config as cfg
        import kiln.cli.discovery as disc
        import kiln.cli.printer_model_prompt as pmp
        from kiln.discovery import DiscoveredPrinter

        printer = _Printer()
        monkeypatch.setattr(cfg, "list_printers", lambda **_kw: [])
        monkeypatch.setattr(cfg, "save_printer", lambda *_a, **_kw: "/tmp/config.yaml")
        monkeypatch.setattr(cfg, "load_printer_config", lambda _name: {"type": "moonraker", "host": "x"})
        monkeypatch.setattr("kiln.cli.main._make_adapter", lambda _cfg: printer)
        monkeypatch.setattr(bcmd, "_onboarding_interactive", lambda: True)
        found = DiscoveredPrinter(host="192.168.1.23", port=7125, printer_type="moonraker", name="K1C")
        monkeypatch.setattr(disc, "discover_printers", lambda *_a, **_kw: [found])
        monkeypatch.setattr(pmp, "prompt_for_printer_model", lambda *_a, **_kw: "bambu_a1")
        monkeypatch.setattr(click, "confirm", lambda *_a, **_kw: True)
        monkeypatch.setattr(click, "prompt", lambda *_a, **_kw: "never")
        monkeypatch.setattr("kiln.camera_check.camera_setup_line", lambda *_a, **_k: (None, ""))

        bcmd._offer_first_printer()

        lines = capsys.readouterr().out.splitlines()
        assert "  SERVED OFFER." in lines and "  SERVED NEVER." in lines
        assert _line(printer)["answer"] == "declined"

    def test_every_door_calls_the_one_helper(self):
        src = Path(bench.__file__).parent
        doors = {"server.py": "after_added(", "cli/main.py": "_auth_added_offer(", "cli/bridge_commands.py": "say_after_added("}
        for path, call in doors.items():
            assert call in (src / path).read_text(encoding="utf-8"), f"{path} adds a printer and must call the one helper"
        assert "say_after_added(" in (src / "cli/main.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The terminal's answers
# ---------------------------------------------------------------------------


@click.command()
def _say():
    from kiln.cli.printer_added_terminal import say_after_added

    say_after_added(_SAY["adapter"], "shop-printer")


_SAY: dict[str, object] = {}


class TestTheTerminal:
    def test_yes_is_told_what_the_servers_said(self, served):
        _SAY["adapter"] = _Printer()
        out = CliRunner().invoke(_say, input="yes\n").output
        assert "SERVED YES." in out and _line(_SAY["adapter"])["answer"] == "yes"

    def test_the_status_question_is_asked_and_the_answer_kept(self, served):
        served.offer = {"learn": None, "status_check": dict(CHECK),
                        "keep": [{"lesson": "status", "offered": "printer_added", "said": CHECK["said"]}]}
        _SAY["adapter"] = _Duet()
        out = CliRunner().invoke(_say, input="n\n").output
        assert "SERVED READING." in out and "SERVED QUESTION?" in out and "SERVED DIFFERS." in out
        assert _line(_SAY["adapter"], "status")["answer"] == "differs"


def _next_reply(tool: str = "printer_status") -> tuple[object, object]:
    """What the person's next reply in their AI app carries: its data half, and its text half."""
    from kiln import learned_notice

    body = {"success": True, "status": "idle"}
    reply = SimpleNamespace(structuredContent=dict(body), isError=False,
                            content=[SimpleNamespace(type="text", text=json.dumps(body))])
    learned_notice._attach(reply, None, tool)
    text = json.loads(reply.content[0].text)
    assert text["status"] == reply.structuredContent["status"] == "idle", "the reply it rides on is kept"
    return reply.structuredContent.get(learned_notice.RESULT_KEY), text.get(learned_notice.RESULT_KEY)


class TestAYesInTheTerminal:
    """The lesson runs in the person's AI app, so a yes given in a terminal waits for them there."""

    @staticmethod
    def _say_yes(command, served, machine, **line) -> None:
        served.offer = {"learn": dict(LEARN), "status_check": None, "keep": [{**KEEP[0], **line}]}
        _SAY["adapter"] = machine
        assert "SERVED YES." in CliRunner().invoke(command, input="yes\n").output

    def test_it_is_brought_up_once_on_the_next_reply_in_both_halves(self, served):
        self._say_yes(_say, served, _Printer(), after_yes=AFTER_YES)
        data, text = _next_reply()
        assert data["offers"] == [AFTER_YES] and text == data
        assert _next_reply() == (None, None), "said once"

    def test_a_yes_as_a_print_starts_waits_there_too(self, served):
        machine = _Printer()
        _due(machine)
        self._say_yes(_say_at_print, served, machine, offered="before_print", call_back={}, after_yes=AFTER_YES)
        assert _next_reply()[0]["offers"] == [AFTER_YES]

    def test_with_no_words_sent_for_it_the_offer_itself_is_said(self, served):
        self._say_yes(_say, served, _Printer())
        assert _next_reply()[0]["offers"] == [LEARN]

    def test_a_person_already_at_the_lesson_is_not_offered_it(self, served, server):
        self._say_yes(_say, served, _Printer(), after_yes=AFTER_YES)
        assert _next_reply("printer_bench") == (None, None), "never on the lesson's own replies"
        assert _step(server)["step"] == "intro"
        assert _next_reply() == (None, None)

    def test_another_lesson_leaves_it_waiting(self, served):
        machine = _Printer()
        self._say_yes(_say, served, machine, after_yes=AFTER_YES)
        for lesson in ("limits", "walk"):
            bench.drop_waiting_offer(bench.unit_of(machine), lesson)
        bench.drop_waiting_offer("another-printer", "motion")
        assert _next_reply()[0]["offers"] == [AFTER_YES]


class TestWhatTheServersSettle:
    def test_an_answer_without_lines_keeps_the_call_back(self, served):
        """An answer that settles nothing (no lines) leaves the line that
        asks again as a print starts, so the next print asks."""
        machine = _Printer()
        unit = bench.unit_of(machine)
        bench.keep_served(unit, KEEP)
        bench.note_offer(unit, answer="later")
        served.offer = {"learn": None, "status_check": None, "keep": []}
        printer_added.print_started(machine, "part.gcode")
        _wait_for(lambda: bool(served.requests))
        time.sleep(0.2)
        assert bench.calls_back(unit, "before_print") is True

    def test_the_line_a_lesson_start_writes_reaches_the_servers(self, served):
        """A ledger line holding only ``offered_at`` (what a lesson start
        writes) is sent with it."""
        machine = _Printer()
        bench.note_offer(bench.unit_of(machine))
        printer_added.after_added(machine, "shop")
        assert "offered_at" in served.requests[0]["offer"]["kept"]["motion"]

    def test_kiln_auth_reads_the_printer_without_engaging_it(self, served, tmp_path):
        """``kiln auth`` reads the new printer's status as Kiln's own
        inspection (:func:`kiln.printers.engagement.internal_read`)."""
        from kiln.printers import engagement

        seen: list[bool] = []
        printer = _Printer()
        real = printer.get_state

        def get_state():
            seen.append(engagement._in_internal_read())
            return real()

        printer.get_state = get_state
        _auth(tmp_path, printer, "--json")
        assert seen and all(seen)

    def test_the_terminal_takes_the_servers_default(self, served):
        """Pressing Enter gives the answer the servers name as the default."""
        served.offer = {"learn": {**LEARN, "default": "never"}, "status_check": None, "keep": []}
        _SAY["adapter"] = _Printer()
        out = CliRunner().invoke(_say, input="\n").output
        assert "SERVED NEVER." in out and _line(_SAY["adapter"])["answer"] == "declined"

    def test_the_status_question_and_its_answer_are_counted(self, served, server, funnel):
        """The status question shown, and the owner's answer to it, ride the
        lesson counters (``kiln.daily_stats.BENCH_FUNNEL``)."""
        served.offer = {"learn": None, "status_check": dict(CHECK),
                        "keep": [{"lesson": "status", "offered": "printer_added", "said": CHECK["said"]}]}
        printer_added.after_added(_Duet(), "shop-duet")
        bench.keep_served(bench.unit_of(server.machine),
                          [{"lesson": "status", "offered": "printer_added", "said": CHECK["said"]}])
        _step(server, "no", lesson="status")
        assert funnel() == {"offered|status|printer_added": 1, "checked|status|differs": 1}

    def test_the_servers_are_waited_on_briefly(self, served):
        """An offer is a courtesy: adding a printer waits a short, fixed time
        for it (:data:`kiln.bench.OFFER_WAIT_S`), never the served default."""
        printer_added.after_added(_Printer(), "shop")
        assert served.timeouts == [bench.OFFER_WAIT_S] and bench.OFFER_WAIT_S <= 10


# ---------------------------------------------------------------------------
# A print a terminal command starts
# ---------------------------------------------------------------------------


@click.command()
@click.option("--json", "json_mode", is_flag=True)
def _say_at_print(json_mode):
    from kiln.cli.printer_added_terminal import say_before_print

    say_before_print(_SAY["adapter"], ask=not json_mode)


REMINDER = {**LEARN, "sentence": "SERVED REMINDER.", "default": "never"}


def _due(machine) -> str:
    """A printer whose kept line says to ask again as a print starts."""
    unit = bench.unit_of(machine)
    bench.keep_served(unit, KEEP)
    bench.note_offer(unit, answer="later")
    return unit


class TestTheTerminalAsAPrintStarts:
    def test_the_reminder_is_said_and_answered_in_the_terminal(self, served, funnel):
        """A person who said "later" in ``kiln setup`` meets the reminder
        where their next print starts, and answers it there."""
        machine = _Printer()
        unit = _due(machine)
        served.offer = {"learn": dict(REMINDER), "status_check": None,
                        "keep": [{"lesson": "motion", "offered": "before_print", "said": SAID, "call_back": {}}]}
        _SAY["adapter"] = machine
        out = CliRunner().invoke(_say_at_print, input="never\n").output
        assert served.requests[0]["offer"]["moment"] == "before_print"
        assert "SERVED REMINDER." in out and "SERVED ASK?" in out and "SERVED NEVER." in out
        assert _line(machine)["answer"] == "declined" and bench.calls_back(unit, "before_print") is False
        assert bench._read_pending() == [] or all(p.get("unit") != unit for p in bench._read_pending())
        assert funnel() == {"offered|motion|before_print": 1, "declined|motion": 1}

    def test_a_json_run_keeps_the_reminder_for_the_next_reply(self, served):
        """``--json`` asks no question; the reminder waits for the person's
        next reply in their AI app instead."""
        from kiln import learned_notice

        machine = _Printer()
        _due(machine)
        served.offer = {"learn": dict(REMINDER), "status_check": None, "keep": []}
        _SAY["adapter"] = machine
        out = CliRunner().invoke(_say_at_print, ["--json"]).output
        assert out == ""
        reply = SimpleNamespace(structuredContent={"success": True}, isError=False, content=[])
        learned_notice._attach(reply, None, "start_print")
        assert reply.structuredContent[learned_notice.RESULT_KEY]["offers"] == [REMINDER]

    def test_nothing_due_asks_nothing(self, served):
        _SAY["adapter"] = _Printer()
        assert CliRunner().invoke(_say_at_print, input="never\n").output == ""
        assert served.requests == []

    def test_the_print_started_hook_leaves_a_terminal_print_to_the_terminal(self, served):
        """Inside :func:`kiln.printer_added.terminal_asks` the hook asks
        nothing, so the reminder reaches the screen and not a later reply."""
        machine = _Printer()
        _due(machine)
        with printer_added.terminal_asks():
            printer_added.print_started(machine, "part.gcode")
        time.sleep(0.2)
        assert served.requests == []
        printer_added.print_started(machine, "part.gcode")
        _wait_for(lambda: bool(served.requests))
        assert len(served.requests) == 1

    def test_kiln_print_says_the_reminder_after_the_print_starts(self, served, monkeypatch, mock_adapter,
                                                                 config_file):
        """``kiln print``, the way a person runs it: the print starts, then
        the reminder is said and answered; with ``--json`` the output stays
        one JSON document."""
        from kiln.cli.main import cli

        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
        monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
        asked: list[object] = []

        def ask_before_print(adapter):
            asked.append(adapter)
            return dict(REMINDER)

        monkeypatch.setattr(printer_added, "ask_before_print", ask_before_print)
        p1, p2, p3 = _patch_adapter(mock_adapter, config_file)
        with p1, p2, p3:
            text = CliRunner().invoke(cli, ["print", "test.gcode"], input="yes\n")
            js = CliRunner().invoke(cli, ["print", "test.gcode", "--json"])
        assert text.exit_code == 0, text.output
        assert "SERVED REMINDER." in text.output and "SERVED YES." in text.output
        assert js.exit_code == 0, js.output
        assert json.loads(js.output)["status"] == "success" and len(asked) == 2

    def test_every_terminal_print_door_says_the_reminder(self):
        """Each terminal command that starts a print starts it inside
        ``terminal_asks()`` and then calls ``say_before_print``; the folder
        watch, which takes no answers, hands the start to the hook."""
        import ast

        src = (Path(bench.__file__).parent / "cli/main.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        doors = {"print_cmd", "slice", "generate_and_print_cmd"}
        seen: set[str] = set()
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef) and fn.name in doors | {"ingest_watch_cmd"}:
                body = ast.get_source_segment(src, fn) or ""
                if fn.name == "ingest_watch_cmd":
                    assert "import print_started" in body
                    continue
                assert "terminal_asks()" in body and "say_before_print(" in body, fn.name
                assert body.index("terminal_asks()") < body.index("say_before_print("), fn.name
                seen.add(fn.name)
        assert seen == doors
