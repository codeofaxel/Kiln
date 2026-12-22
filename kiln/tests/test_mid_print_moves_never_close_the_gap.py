"""While a print is running or paused, raw G-code never brings the bed and nozzle closer.

Covers: the validator every raw door shares (``validate_commands`` with the
printer it goes to), the ``send_gcode`` tool and the ``kiln gcode`` command;
relative and absolute Z, homing, leveling, ``G92``, endstop switches; the
spellings a person types (one line, lowercase, comments, line numbers, arcs,
``G0``); the sentence on a sent move by firmware family; a printer Kiln
cannot read, held to the same rule; a pause sent with a park position of its
own; idle printers left as they were; every state but a current idle reading
held (busy, canceling, a fault, a reading gone stale, a state Kiln does not
know); a printer Kiln cannot read sent only the paused list; homing spelled
with a space or a zero; a Z glued to another letter; one command a line; the
most a pause is moved apart, over every batch.
"""

from __future__ import annotations

import json
from unittest import mock
from unittest.mock import patch

import pytest
from click.testing import CliRunner

import kiln.server as server
from kiln.bed_leveling import LEVELING_MACROS, LEVELING_WORDS
from kiln.cli.main import cli
from kiln.gcode import PAUSE_LIFT_LIMIT_MM, GCodeDialect, print_in_flight, validate_commands
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus
from kiln.printers.safe_motion import homes_z

CODE = "GCODE_MOTION_MID_PRINT"
BAMBU_NOTE = "Resume puts the bed back by itself: do not raise it from here."
BAMBU_CLAUSE = "When the print resumes, the printer puts the bed back where the print needs it."
ELSEWHERE = "Check where the bed and nozzle stand before resuming."
#: The reviewer's list of words that move or redefine Z, and a tool change.
OFF_THE_LIST = [
    "G29", "G29.2 S0", "M420 S0", "G92 Z0", "G92 E0", "G92", "M211 S0", "M121", "G30", "G38.2 Z-10", "G380",
    "G5 X1 Y1 I1 J1 P1 Q1 Z1", "M290 Z-0.1", "M206 Z1", "M428", "M851 Z-1", "G10 L2 P1 Z1", "T1", "M83",
    "G90.1", "G91.1",
]
#: One line for each kind of command a print in flight is still sent.
ANY_TIME = [
    "M220 S80", "M221 S95", "M106 S255", "M107", "M104 S215", "M109 S215", "M140 S60", "M190 S60", "M141 S40",
    "M191 S40", "M105", "M114", "M115", "M119", "M27", "M117 Layer check", "M118 hello", "M400", "M25", "M601",
    "M600",
]


def _printer(state: PrinterStatus | Exception) -> mock.MagicMock:
    adapter = mock.MagicMock()
    if isinstance(state, Exception):
        adapter.get_state.side_effect = state
    else:
        adapter.get_state.return_value = PrinterState(connected=True, state=state)
    adapter.capabilities.can_send_gcode = True
    adapter.send_gcode.return_value = True
    return adapter


def _judge(commands: list[str], state: PrinterStatus | Exception, model: str | None = "bambu_p3c"):
    return validate_commands(commands, model, printer=_printer(state))


class TestPaused:
    def test_a_relative_move_toward_the_nozzle_is_refused(self):
        result = _judge(["G91", "G1 Z-10", "G90"], PrinterStatus.PAUSED)
        assert not result.valid and result.code == CODE
        assert result.blocked_commands == ["G1 Z-10"]
        assert "bring the bed and nozzle closer" in result.errors[0]

    def test_an_absolute_z_move_is_refused(self):
        result = _judge(["G1 Z50"], PrinterStatus.PAUSED)
        assert not result.valid and result.blocked_commands == ["G1 Z50"]

    def test_homing_is_refused(self):
        result = _judge(["G28"], PrinterStatus.PAUSED)
        assert not result.valid and result.blocked_commands == ["G28"]

    @pytest.mark.parametrize("command", OFF_THE_LIST)
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.PRINTING])
    def test_every_command_off_the_list_is_refused(self, command, state):
        result = _judge([command], state)
        assert not result.valid and result.code == CODE and result.blocked_commands == [command]

    @pytest.mark.parametrize("line", ["SET_GCODE_OFFSET Z=-1", "FORCE_MOVE STEPPER=stepper_z DISTANCE=-5 VELOCITY=5"])
    def test_a_firmware_macro_is_refused_with_or_without_macros(self, line):
        assert not _judge([line], PrinterStatus.PAUSED).valid
        assert not validate_commands([line], "bambu_p3c", macros=True, printer=_printer(PrinterStatus.PAUSED)).valid

    @pytest.mark.parametrize("line", ANY_TIME, ids=[line.split()[0] for line in ANY_TIME])
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.PRINTING])
    def test_every_feature_on_the_list_is_still_sent(self, line, state):
        result = _judge([line], state)
        assert result.valid, result.errors

    @pytest.mark.parametrize("line", ["G1 Z5 Z-50", "G1 Z5Z-50", "G1 Z5 Zx"])
    def test_a_move_naming_z_twice_or_unreadably_is_refused(self, line):
        result = _judge(["G91", line, "G90"], PrinterStatus.PAUSED)
        assert not result.valid and result.blocked_commands == [line]

    @pytest.mark.parametrize(
        "line", ["G1 Z\uff15", "G1 Z1\uff15", "G1 Z\u0665", "G1 X\u0665 Z5", "G1 Z5 F6\uff10\uff10"],
        ids=["full-width", "full-width-second", "arabic-indic", "arabic-indic-x", "full-width-speed"],
    )
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_a_move_with_a_digit_that_is_not_0_to_9_is_refused(self, line, state):
        result = _judge(["G91", line, "G90"], state)
        assert not result.valid and result.code == CODE and result.blocked_commands == [line]

    @pytest.mark.parametrize("word", ["G\uff191", "G9\uff11", "G\u06691"])
    def test_a_g91_with_a_digit_that_is_not_0_to_9_does_not_count_as_g91(self, word):
        result = _judge([word, "G1 Z5", "G90"], PrinterStatus.PAUSED)
        assert not result.valid and result.blocked_commands == [word, "G1 Z5"]

    def test_an_arc_center_mode_word_does_not_count_as_g91(self):
        result = _judge(["G91.1", "G1 Z5", "G90"], PrinterStatus.PAUSED)
        assert "G1 Z5" in result.blocked_commands

    def test_an_arc_center_mode_word_does_not_count_as_g90(self):
        result = _judge(["G91", "G90.1", "G1 Z5", "G90"], PrinterStatus.PAUSED)
        assert result.blocked_commands == ["G90.1"]

    def test_moving_apart_is_sent_with_the_bambu_sentence(self):
        result = _judge(["G91", "G1 Z10", "G90"], PrinterStatus.PAUSED)
        assert result.valid
        assert BAMBU_NOTE in result.warnings

    def test_a_head_carried_bambu_is_told_about_the_nozzle(self):
        result = _judge(["G91", "G1 Z10", "G90"], PrinterStatus.PAUSED, model="bambu_a1")
        assert "Resume puts the nozzle back by itself: do not lower it from here." in result.warnings

    @pytest.mark.parametrize("model", ["prusa_mk4", None])
    def test_moving_apart_elsewhere_says_to_check(self, model):
        result = _judge(["G91", "G1 Z10", "G90"], PrinterStatus.PAUSED, model=model)
        assert result.valid
        assert ELSEWHERE in result.warnings and BAMBU_NOTE not in result.warnings

    def test_the_refusal_says_what_still_works_and_what_resume_does(self):
        closing = _judge(["G91", "G1 Z-10"], PrinterStatus.PAUSED).errors[-1]
        assert "G91, then G1 Z with a positive number, then G90" in closing
        assert "pause, resume, cancel and temperatures work as usual" in closing
        assert closing.endswith(BAMBU_CLAUSE)

    def test_the_resume_clause_is_said_only_for_the_bambu_family(self):
        closing = _judge(["G91", "G1 Z-10"], PrinterStatus.PAUSED, model="prusa_mk4").errors[-1]
        assert closing.endswith(ELSEWHERE) and "puts the" not in closing

    @pytest.mark.parametrize("commands", [["G91", "G1 Z10"], ["G91"], ["G91", "G1 Z10", "G90", "G91"]])
    def test_a_batch_that_leaves_g91_on_is_refused(self, commands):
        result = _judge(commands, PrinterStatus.PAUSED)
        assert not result.valid and result.code == CODE
        assert result.blocked_commands == ["G91"]
        assert "Send G91, G1 Z<positive> and G90 together." in result.errors[0]

    @pytest.mark.parametrize(
        "commands",
        [
            ["G91 G1 Z-2", "G90"],
            ["g91 ; lift", "g0 z-1", "G90"],
            ["N10 G91*12", "N11 G1 Z-1", "G90"],
            ["G91", "G2 X1 Y1 I1 J0 Z-1", "G90"],
            ["G91", "G3 X1 Y1 R5 Z-0.2", "G90"],
            ["G91", "G1 Z", "G90"],
            ["G91\nG0 Z-1\nG90"],
        ],
    )
    def test_every_spelling_of_a_move_toward_the_nozzle_is_refused(self, commands):
        assert not _judge(commands, PrinterStatus.PAUSED).valid

    def test_each_small_step_toward_the_nozzle_is_refused_on_its_own(self):
        result = _judge(["G91", *["G1 Z-0.5"] * 20, "G90"], PrinterStatus.PAUSED)
        assert result.blocked_commands == ["G1 Z-0.5"] * 20

    def test_a_z_move_with_no_g91_in_its_own_batch_is_refused(self):
        assert not _judge(["G1 Z5"], PrinterStatus.PAUSED).valid

    def test_xy_moves_are_left_as_they_were(self):
        assert _judge(["G1 X10 Y10", "G28 X Y"], PrinterStatus.PAUSED).valid


class TestRunning:
    @pytest.mark.parametrize("commands", [["G91", "G1 Z10", "G90"], ["G1 X10 Y10"], ["G28 X"], ["G91"]])
    def test_a_running_print_is_not_moved(self, commands):
        result = _judge(commands, PrinterStatus.PRINTING)
        assert not result.valid and result.code == CODE
        assert result.errors[-1].startswith("Pause the print first")


class TestUnchanged:
    COMMANDS = ["G91", "G1 Z-10", "G90", "G28", "G1 Z50", "G29", "G92 Z0", "M211 S0", "M104 S200"]

    @pytest.mark.parametrize("state", [PrinterStatus.IDLE])
    def test_a_printer_that_reports_no_print_is_judged_as_before(self, state):
        before = validate_commands(self.COMMANDS, "bambu_p3c")
        after = _judge(self.COMMANDS, state)
        assert (after.valid, after.errors, after.warnings, after.code) == (
            before.valid, before.errors, before.warnings, before.code,
        )

    def test_a_batch_with_no_move_never_asks_the_printer(self):
        adapter = _printer(PrinterStatus.PAUSED)
        assert validate_commands(["M104 S200", "M106 S255"], "bambu_p3c", printer=adapter).valid
        adapter.get_state.assert_not_called()


class TestUnread:
    """A printer Kiln cannot read may have a print on it."""

    STATES = [
        PrinterStatus.STALE, PrinterStatus.UNKNOWN, PrinterStatus.OFFLINE, PrinterStatus.UNAUTHORIZED,
        PrinterStatus.CONNECTION_LIMIT, RuntimeError("cannot be asked"),
    ]

    @pytest.mark.parametrize("state", STATES)
    @pytest.mark.parametrize("command", ["G28", "G1 Z50", "G29", "G30", "G38.2 Z-10", "G92 Z0", "M290 Z-0.1"])
    def test_nothing_that_could_close_the_gap_is_sent(self, command, state):
        result = _judge([command], state)
        assert not result.valid and result.code == CODE and result.blocked_commands == [command]
        assert "could not read whether a print is on the printer" in result.errors[0]
        assert "Resume puts" not in " ".join(result.errors)

    @pytest.mark.parametrize("state", STATES)
    def test_a_relative_move_toward_the_nozzle_is_refused_and_one_apart_is_sent(self, state):
        assert _judge(["G91", "G1 Z-10", "G90"], state).blocked_commands == ["G1 Z-10"]
        sent = _judge(["G91", "G1 Z10", "G90"], state)
        assert sent.valid and not any("Resume puts" in w for w in sent.warnings)

    @pytest.mark.parametrize("commands", [["M104 S200"], ["M106 S255"], ["G1 X10 Y10"]])
    def test_the_rest_is_judged_as_before(self, commands):
        before = validate_commands(commands, "bambu_p3c")
        after = _judge(commands, PrinterStatus.UNKNOWN)
        assert (after.valid, after.errors, after.warnings) == (before.valid, before.errors, before.warnings)

    def test_a_silence_after_a_print_was_seen_counts_as_that_print(self):
        adapter = _printer(PrinterStatus.STALE)
        adapter.get_state.return_value.last_known_state = PrinterStatus.PRINTING
        result = validate_commands(["G1 X10"], "bambu_p3c", printer=adapter)
        assert not result.valid and "the print is running" in result.errors[0]


def _reading(**fields) -> mock.MagicMock:
    adapter = _printer(PrinterStatus.IDLE)
    adapter.get_state.return_value = PrinterState(connected=True, **fields)
    return adapter


def _went_quiet(last: PrinterStatus) -> mock.MagicMock:
    return _reading(state=last, state_age_seconds=20535.0, state_stale_after_seconds=60.0)


CLOSER = ["G91", "G1 Z-20 F600", "G90"]


class TestOnlyACurrentIdleReadingIsFree:
    @pytest.mark.parametrize("state", list(PrinterStatus), ids=lambda s: s.value)
    def test_every_state_but_idle_is_held(self, state):
        job = print_in_flight(_printer(state))
        assert (job is None) == (state is PrinterStatus.IDLE)
        if state is not PrinterStatus.IDLE:
            assert not _judge(CLOSER, state).valid and not _judge(["G28"], state).valid

    @pytest.mark.parametrize("state", [PrinterStatus.BUSY, PrinterStatus.CANCELLING])
    def test_a_busy_or_canceling_printer_is_held_as_a_running_print(self, state):
        assert print_in_flight(_printer(state)) == "busy"
        for commands in (CLOSER, ["G91", "G1 Z10", "G90"], ["G1 X10 Y10"], ["G28 X"]):
            result = _judge(commands, state)
            assert not result.valid and result.code == CODE
            assert "the printer reports it is busy" in result.errors[0]
        assert _judge(["M104 S200"], state).valid

    @pytest.mark.parametrize("state", [None, "warming_up", mock.MagicMock()])
    def test_a_state_kiln_does_not_know_is_held(self, state):
        adapter = _printer(PrinterStatus.IDLE)
        adapter.get_state.return_value = mock.MagicMock(state=state, effective_state=state)
        assert print_in_flight(adapter) == "unread"
        assert not validate_commands(["G28"], "bambu_p3c", printer=adapter).valid
        assert not validate_commands(CLOSER, "bambu_p3c", printer=adapter).valid

    def test_a_reading_with_no_state_at_all_is_held(self):
        adapter = _printer(PrinterStatus.IDLE)
        adapter.get_state.return_value = None
        assert print_in_flight(adapter) == "unread"

    def test_an_idle_reading_from_a_printer_not_connected_is_held(self):
        adapter = _printer(PrinterStatus.IDLE)
        adapter.get_state.return_value = PrinterState(connected=False, state=PrinterStatus.IDLE)
        assert print_in_flight(adapter) == "unread"
        assert not validate_commands(["G28"], "bambu_p3c", printer=adapter).valid

    def test_a_fault_with_no_print_under_it_is_held_and_says_so(self):
        for adapter in (_printer(PrinterStatus.ERROR), _reading(state=PrinterStatus.IDLE, print_error=0x0300_8003)):
            assert adapter.get_state.return_value.state is PrinterStatus.ERROR
            assert print_in_flight(adapter) == "fault"
            result = validate_commands(["G28"], "bambu_p3c", printer=adapter)
            assert not result.valid and "the printer reports a fault" in result.errors[0]
            assert result.errors[-1].startswith("Clear the fault on the printer's own screen")

    def test_a_print_paused_on_a_fault_is_held_as_paused(self):
        adapter = _reading(state=PrinterStatus.PAUSED, print_error=0x0300_8003)
        reading = adapter.get_state.return_value
        assert (reading.state, reading.last_known_state) == (PrinterStatus.ERROR, PrinterStatus.PAUSED)
        assert print_in_flight(adapter) == "paused"
        closer = validate_commands(CLOSER, "bambu_p3c", printer=adapter)
        assert closer.blocked_commands == ["G1 Z-20 F600"] and "the print is paused" in closer.errors[0]
        assert not validate_commands(["G28"], "bambu_p3c", printer=adapter).valid
        apart = validate_commands(["G91", "G1 Z5", "G90"], "bambu_p3c", printer=adapter)
        assert apart.valid and BAMBU_NOTE in apart.warnings

    def test_a_print_running_under_a_fault_is_held_as_running(self):
        adapter = _reading(state=PrinterStatus.PRINTING, print_error=0x0300_8003)
        assert adapter.get_state.return_value.state is PrinterStatus.ERROR
        assert print_in_flight(adapter) == "running"


class TestAReadingGoneQuiet:
    @pytest.mark.parametrize("last", [PrinterStatus.IDLE, PrinterStatus.PAUSED, PrinterStatus.ERROR])
    def test_what_it_last_said_does_not_free_the_printer(self, last):
        adapter = _went_quiet(last)
        assert adapter.get_state.return_value.state is PrinterStatus.STALE
        assert print_in_flight(adapter) == "unread"
        for commands in (CLOSER, ["G28"], ["G1 Z50"], ["G29"]):
            result = validate_commands(commands, "bambu_p3c", printer=_went_quiet(last))
            assert not result.valid and result.code == CODE
            assert "could not read whether a print is on the printer" in result.errors[0]
            assert "Resume puts" not in " ".join(result.errors)

    @pytest.mark.parametrize("commands", [["M104 S200"], ["M106 S255"], ["G1 X10 Y10"], ["G91", "G1 Z5", "G90"]])
    def test_heat_fans_sideways_moves_and_a_lift_are_still_sent(self, commands):
        assert validate_commands(commands, "bambu_p3c", printer=_went_quiet(PrinterStatus.IDLE)).valid

    def test_a_printer_out_of_reach_after_a_pause_is_not_called_paused(self):
        adapter = _reading(state=PrinterStatus.OFFLINE)
        adapter.get_state.return_value.last_known_state = PrinterStatus.PAUSED
        assert print_in_flight(adapter) == "unread"

    def test_the_tool_sends_neither_the_closer_move_nor_the_home(self, monkeypatch, _tool_door):
        for text in ("G91\nG1 Z-20 F600\nG90", "G28"):
            adapter = _went_quiet(PrinterStatus.IDLE)
            monkeypatch.setattr(server, "_get_adapter", lambda adapter=adapter: adapter)
            monkeypatch.setattr(server, "_tool_limiter", server._ToolRateLimiter())
            result = _tool_door(text)
            assert result["success"] is False and result["error"]["code"] == CODE
            adapter.send_gcode.assert_not_called()


UNREAD_STATES = [PrinterStatus.STALE, PrinterStatus.UNKNOWN, PrinterStatus.OFFLINE, RuntimeError("cannot be asked")]


class TestUnreadIsSentOnlyThePausedList:
    @pytest.mark.parametrize("state", UNREAD_STATES)
    @pytest.mark.parametrize("commands", [["G91"], ["G91", "G1 Z10"], ["G91", "G1 Z5", "G90", "G91"]])
    def test_a_batch_that_leaves_g91_on_is_refused(self, commands, state):
        result = _judge(commands, state)
        assert not result.valid and result.code == CODE and result.blocked_commands == ["G91"]
        assert "no G90 follows it" in result.errors[0]

    OFF_LIST = [
        *sorted(LEVELING_WORDS - {"G28"}), "G380", "G380 S2 Z-5", "G6", "M48", "M23 a.gcode", "M24", "M32 a.gcode",
        "M83", "M82", "T1", "M17", "M18", "M84", "G92 E0", "G20", "M400.1", "M999", "M0", "M1", "M112", "G4 P1",
        "M201 Z5000", "M203 Z50", "M906 Z100", "M913 Z10", "M17 Z", "G27", "G12", "M125", "M701", "M702",
    ]

    @pytest.mark.parametrize("state", [PrinterStatus.UNKNOWN, PrinterStatus.STALE, RuntimeError("cannot be asked")])
    @pytest.mark.parametrize("command", OFF_LIST)
    def test_a_word_off_the_paused_list_is_refused(self, command, state):
        result = _judge([command], state)
        assert not result.valid and command in result.blocked_commands

    MACROS = [*sorted(LEVELING_MACROS), "PROBE", "SET_KINEMATIC_POSITION Z=50", "G28_Z", "MANUAL_PROBE",
              "PROBE_CALIBRATE", "FORCE_MOVE STEPPER=stepper_z DISTANCE=-5 VELOCITY=5", "RESUME", "CANCEL_PRINT"]

    @pytest.mark.parametrize("state", [PrinterStatus.UNKNOWN, RuntimeError("cannot be asked")])
    @pytest.mark.parametrize("line", MACROS)
    def test_a_firmware_macro_is_refused_with_or_without_macros(self, line, state):
        for macros in (False, True):
            result = validate_commands([line], "voron_2", macros=macros, printer=_printer(state))
            assert not result.valid and line in result.blocked_commands

    @pytest.mark.parametrize("state", UNREAD_STATES)
    @pytest.mark.parametrize("command", ["G28 X Y", "G28 X", "G28 Y"])
    def test_no_homing_of_any_axis_is_sent(self, command, state):
        result = _judge([command], state)
        assert not result.valid and result.blocked_commands == [command]
        assert "a print may be running" in result.errors[0]


class TestHomingHoweverItIsSpelled:
    SPELLINGS = ["G 28", "G028", "G 28 Z", "g 28", "N5 G 28*7", "G0028", "G 028 Z0", "G28Z", "G 28 X Z"]

    @pytest.mark.parametrize("command", SPELLINGS)
    @pytest.mark.parametrize("model", ["prusa_mk4", "bambu_p3c"])
    def test_a_z_home_is_refused_while_paused(self, command, model):
        result = _judge([command], PrinterStatus.PAUSED, model=model)
        assert not result.valid and result.code == CODE
        assert "homing Z moves the nozzle down to the plate" in result.errors[0]

    @pytest.mark.parametrize("command", SPELLINGS)
    def test_the_shared_reader_sees_a_z_home(self, command):
        assert homes_z(command)

    @pytest.mark.parametrize("command", ["G 28 X", "G028 X Y", "g 28 y", "G280", "G1 X28", "G 2 8"])
    def test_the_shared_reader_does_not_call_the_rest_a_z_home(self, command):
        assert not homes_z(command)

    @pytest.mark.parametrize("command", ["G 28", "G028", "N5 G 28*7"])
    def test_the_tool_does_not_send_it_to_a_paused_print(self, monkeypatch, _tool_door, command):
        adapter = _printer(PrinterStatus.PAUSED)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        assert _tool_door(command)["success"] is False
        adapter.send_gcode.assert_not_called()


class TestAZGluedToAnotherLetter:
    @pytest.mark.parametrize(
        "commands",
        [["G1 XZ-5"], ["G91", "G1 XZ-5", "G90"], ["G91", "G1 YZ-0.5 F600", "G90"], ["G0 FZ-3"],
         ["G91", "G1 X1Z-5", "G90"], ["G91", "G1 FZ-3", "G90"], ["G91", "G1 EZ-1", "G90"]],
    )
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_it_is_read_as_a_z_move_and_refused(self, commands, state):
        result = _judge(commands, state, model="prusa_mk4")
        assert not result.valid and result.code == CODE
        assert any("Z" in line.upper() for line in result.blocked_commands)

    @pytest.mark.parametrize("command", ["M600 BZ-5", "M25 PZ5", "M601 SX10", "M600 EY3"])
    @pytest.mark.parametrize("state", [PrinterStatus.PRINTING, PrinterStatus.PAUSED])
    def test_a_pause_with_a_glued_axis_is_refused(self, command, state):
        result = _judge([command], state)
        assert not result.valid and "send it without them" in result.errors[0]


class TestAMoveIsPlainWords:
    @pytest.mark.parametrize(
        "line",
        ["G1 Z-0 5", "G1 Z5 0", "G2 8", "G0 28", "G1 H2 Z5", "G1 H1 Z5", "G1 Z5 S1", "G1 Z5 T1", "G1 X5 P1",
         "G1 Z5 (up)", "G1 X=5", "G1 X{5}", "G1 X5 0"],
    )
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_a_move_with_any_other_word_or_a_split_number_is_refused(self, line, state):
        result = _judge(["G91", line, "G90"], state, model="prusa_mk4")
        assert not result.valid and result.code == CODE and line in result.blocked_commands

    @pytest.mark.parametrize("line", ["G1 X10 Y-2.5 F3000", "G0 X1Y1", "g1 x1 e0.5", "G2 X1 Y1 I1 J0", "G3 X1 Y1 R5", "G1 Z5 F600"])
    def test_a_plain_move_is_still_sent(self, line):
        assert _judge(["G91", line, "G90"], PrinterStatus.PAUSED, model=None).valid

    @pytest.mark.parametrize("line", ["G91 Z-5", "G90 Z-5", "G91 1", "G90 X"])
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_a_mode_word_with_words_of_its_own_is_refused(self, line, state):
        result = _judge([line, "G90"], state, model="prusa_mk4")
        assert not result.valid and line in result.blocked_commands
        assert "send it by itself" in result.errors[0]


class TestKilnCanSayWhereAMoveEnds:
    NOT_ONE_READING = [
        "G1 Z5-10", "G1 Z5.5.5", "G1 Z1e3", "G1 Z+-5", "G1 Z5Z-9", "G1 Z0x10", "G1 Z-0X5", "G1 Z0X5", "G1 Z-0x1p3",
        "G1 Z-0", "G1 Z-0.0", "G1 Z-.0", "G1 Z-00", "G1 Z 5", "G1 Z -5", "G1 Z- 5", "G1 Z5e", "G1 Z5 .5",
        "G1 Z5,5", "G1 Z5_0", "G1 Z5'", "G1 Zinf", "G1 Znan", "G1 Z5E1", "G1 Z5X1", "G1 Z5 X0x10", "G1 Z5 X1e3",
        "G1 Z5 X1-2", "G1 Z5 X 1", "G1 Z5 Y0X10", "G1 Z5 F600.0.0", "G1 Z++5", "G1 Z5+", "G1 Z5 -",
    ]

    @pytest.mark.parametrize("line", NOT_ONE_READING)
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_a_number_that_reads_more_than_one_way_is_not_sent(self, line, state):
        for model in ("prusa_mk4", "bambu_p3c", None):
            result = _judge(["G91", line, "G90"], state, model=model)
            assert not result.valid and result.code == CODE and line in result.blocked_commands

    @pytest.mark.parametrize("line", ["G1 Z-0", "G1 Z-0.0", "G1 Z-.0"])
    def test_a_minus_zero_is_said_to_be_no_lift(self, line):
        result = _judge(["G91", line, "G90"], PrinterStatus.PAUSED)
        assert "written with a minus sign" in result.errors[0]

    @pytest.mark.parametrize(
        "line",
        ["G1 Z5", "G1 Z+5", "G1 Z0.5", "G1 Z.5", "G1 Z5.", "G1 Z5 F600", "G1Z5F600", "G1 X1Y1Z5", "g1 z5 f600",
         "G1 X-1.5 Y+2 Z0", "G1 X1 E-0.5"],
    )
    def test_a_plainly_written_move_apart_is_still_sent(self, line):
        assert _judge(["G91", line, "G90"], PrinterStatus.PAUSED, model=None).valid


class TestOneCommandALine:
    CROWDED = ["G91 G1 Z5 G90", "G91 G1 Z5", "G1 X5 G90", "M104 S200 G28", "M106 S255 G1 Z-5", "g91 g1 z5 g90"]

    @pytest.mark.parametrize("line", CROWDED)
    @pytest.mark.parametrize("dialect", list(GCodeDialect), ids=lambda d: d.value)
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.PRINTING, PrinterStatus.UNKNOWN])
    def test_a_line_with_a_second_command_is_refused(self, line, dialect, state):
        result = validate_commands([line], "prusa_mk4", dialect, printer=_printer(state))
        assert not result.valid and result.code == CODE and line in result.blocked_commands
        assert "Send one command per line." in result.errors[0]

    def test_the_same_commands_a_line_each_are_sent(self):
        assert _judge(["G91", "G1 Z5", "G90"], PrinterStatus.PAUSED, model="prusa_mk4").valid

    @pytest.mark.parametrize("line", ["M117 G28 is not run", 'M118 "G1 Z-5"', "M104 S200", "M106 P1 S255"])
    def test_text_and_plain_lines_are_still_sent(self, line):
        assert _judge([line], PrinterStatus.PAUSED).valid

    def test_an_idle_printer_is_judged_as_before(self):
        before = validate_commands(["G91 G1 Z5 G90"], "prusa_mk4")
        after = _judge(["G91 G1 Z5 G90"], PrinterStatus.IDLE, model="prusa_mk4")
        assert (after.valid, after.errors, after.warnings) == (before.valid, before.errors, before.warnings)

    def test_a_refused_batch_of_several_lines_says_nothing_was_sent(self):
        result = _judge(["G91", "G1 Z-10", "G90"], PrinterStatus.PAUSED)
        assert result.errors[-2] == "Nothing in this batch was sent."


def _lift(mm: float) -> list[str]:
    return ["G91", f"G1 Z{mm:g} F600", "G90"]


class TestTheMostAPauseIsMovedApart:
    def test_the_limit_fits_inside_the_shortest_printer_kiln_knows(self):
        from kiln.motion_facts import catalog_keys, motion_facts_for

        heights = [facts.z_travel_limit_mm for key in catalog_keys()
                   if (facts := motion_facts_for(key)) is not None and facts.z_travel_limit_mm]
        assert len(heights) > 40 and 0 < PAUSE_LIFT_LIMIT_MM <= min(heights) / 4

    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    @pytest.mark.parametrize(
        "commands",
        [["G91", "G1 Z200", "G1 Z200", "G1 Z200", "G90"], _lift(PAUSE_LIFT_LIMIT_MM + 0.5), ["G91", "G1 Z257", "G90"],
         ["G91", *["G1 Z5"] * 6, "G90"]],
    )
    def test_one_batch_past_the_limit_is_refused(self, commands, state):
        result = _judge(commands, state)
        assert not result.valid and result.code == CODE
        assert f"at most {PAUSE_LIFT_LIMIT_MM:g} mm apart in one pause" in result.errors[0]

    @pytest.mark.parametrize("line", ["G1 Z1e3", "G1 Z1E3", "G1 Z5e1 F600", "G0 Z2e-1"])
    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_a_z_written_with_an_exponent_is_refused(self, line, state):
        result = _judge(["G91", line, "G90"], state)
        assert not result.valid and result.blocked_commands == [line]

    def test_an_extruder_word_after_a_space_is_no_exponent(self):
        assert _judge(["G91", "G1 Z5 E3", "G90"], PrinterStatus.PAUSED).valid

    def test_a_batch_at_the_limit_is_sent(self):
        assert _judge(_lift(PAUSE_LIFT_LIMIT_MM), PrinterStatus.PAUSED).valid

    @pytest.mark.parametrize("state", [PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    def test_batches_add_up_over_one_pause(self, state):
        adapter = _printer(state)
        sent = [validate_commands(_lift(20), "bambu_p3c", printer=adapter).valid for _ in range(10)]
        assert sent == [True] + [False] * 9

    def test_small_steps_add_up_and_the_refusal_says_how_far_it_has_gone(self):
        adapter = _printer(PrinterStatus.PAUSED)
        results = [validate_commands(_lift(5), "bambu_p3c", printer=adapter) for _ in range(7)]
        assert [r.valid for r in results] == [True] * 5 + [False] * 2
        assert "It has moved them 25 mm apart so far" in results[5].errors[0]
        assert results[5].blocked_commands == ["G1 Z5 F600"]

    def test_a_refused_batch_is_not_counted(self):
        adapter = _printer(PrinterStatus.PAUSED)
        assert not validate_commands(["G91", "G1 Z10", "G1 Z-1", "G90"], "bambu_p3c", printer=adapter).valid
        assert not validate_commands(_lift(26), "bambu_p3c", printer=adapter).valid
        assert validate_commands(_lift(25), "bambu_p3c", printer=adapter).valid

    def test_the_count_carries_through_a_reading_kiln_cannot_vouch_for(self):
        adapter = _printer(PrinterStatus.PAUSED)
        assert validate_commands(_lift(20), "bambu_p3c", printer=adapter).valid
        for state in (PrinterStatus.UNKNOWN, PrinterStatus.BUSY, PrinterStatus.ERROR):
            adapter.get_state.return_value = PrinterState(connected=True, state=state)
            assert not validate_commands(_lift(10), "bambu_p3c", printer=adapter).valid
        adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PAUSED)
        assert not validate_commands(_lift(10), "bambu_p3c", printer=adapter).valid

    @pytest.mark.parametrize("between", [PrinterStatus.PRINTING, PrinterStatus.IDLE])
    def test_the_count_starts_again_once_the_print_has_run_or_the_plate_is_free(self, between):
        adapter = _printer(PrinterStatus.PAUSED)
        assert validate_commands(_lift(25), "bambu_p3c", printer=adapter).valid
        adapter.get_state.return_value = PrinterState(connected=True, state=between)
        validate_commands(["G1 X1"], "bambu_p3c", printer=adapter)
        adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PAUSED)
        assert validate_commands(_lift(25), "bambu_p3c", printer=adapter).valid

    def test_the_count_starts_again_for_a_pause_on_a_later_layer_and_not_on_the_same_one(self):
        adapter = _printer(PrinterStatus.PAUSED)
        adapter.get_job.return_value = JobProgress(file_name="part.3mf", current_layer=12)
        assert validate_commands(_lift(25), "bambu_p3c", printer=adapter).valid
        adapter.get_job.return_value = JobProgress(file_name="part.3mf")
        assert not validate_commands(_lift(5), "bambu_p3c", printer=adapter).valid
        adapter.get_job.side_effect = RuntimeError("cannot be asked")
        assert not validate_commands(_lift(5), "bambu_p3c", printer=adapter).valid
        adapter.get_job.side_effect = None
        adapter.get_job.return_value = JobProgress(file_name="part.3mf", current_layer=12)
        assert not validate_commands(_lift(5), "bambu_p3c", printer=adapter).valid
        adapter.get_job.return_value = JobProgress(file_name="part.3mf", current_layer=40)
        assert validate_commands(_lift(5), "bambu_p3c", printer=adapter).valid

    def test_an_idle_printer_is_not_counted(self):
        adapter = _printer(PrinterStatus.IDLE)
        for _ in range(3):
            assert validate_commands(_lift(100), "bambu_p3c", printer=adapter).valid

    def test_the_tool_counts_over_calls(self, monkeypatch, _tool_door):
        adapter = _printer(PrinterStatus.PAUSED)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        results = []
        for _ in range(3):
            monkeypatch.setattr(server, "_tool_limiter", server._ToolRateLimiter())
            results.append(_tool_door("G91\nG1 Z20 F600\nG90"))
        assert [r["success"] for r in results] == [True, False, False]
        assert [r["error"]["code"] for r in results[1:]] == [CODE, CODE]
        assert adapter.send_gcode.call_count == 1


class TestAPauseWithAPlaceOfItsOwn:
    @pytest.mark.parametrize("state", [PrinterStatus.PRINTING, PrinterStatus.PAUSED, PrinterStatus.UNKNOWN])
    @pytest.mark.parametrize("command", ["M600 Z-10", "M600 X0 Y0", "m600 z5", "M601 Z-5", "M25 X10", "M600Z-10"])
    def test_a_park_position_or_a_lift_is_not_sent(self, command, state):
        result = _judge([command], state)
        assert not result.valid and result.code == CODE and len(result.blocked_commands) == 1
        assert "send it without them" in result.errors[0]

    @pytest.mark.parametrize("command", ["M600", "M600 B3", "M601", "M25", "M25 P1"])
    def test_the_pause_itself_is_sent(self, command):
        assert _judge([command], PrinterStatus.PRINTING).valid


@pytest.fixture()
def _tool_door(monkeypatch):
    monkeypatch.setattr(server, "_resolve_printer_model_live", lambda: "bambu_p3c")
    monkeypatch.setattr(server, "_PRINTER_MODEL", None)
    monkeypatch.setattr(server, "_tool_limiter", server._ToolRateLimiter())
    fn = server.send_gcode
    return getattr(fn, "fn", getattr(fn, "callback", fn))


class TestTheSendGcodeTool:
    def test_paused_move_toward_the_nozzle_is_not_sent(self, monkeypatch, _tool_door):
        adapter = _printer(PrinterStatus.PAUSED)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        result = _tool_door("G91\nG1 Z-10\nG90")
        assert result["success"] is False and result["error"]["code"] == CODE
        assert BAMBU_CLAUSE in result["error"]["message"]
        adapter.send_gcode.assert_not_called()

    def test_paused_move_apart_is_sent_with_the_sentence(self, monkeypatch, _tool_door):
        adapter = _printer(PrinterStatus.PAUSED)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        result = _tool_door("G91\nG1 Z10\nG90")
        assert result["success"] is True, result
        assert BAMBU_NOTE in result["warnings"]
        adapter.send_gcode.assert_called_once()

    def test_idle_move_is_sent_as_before(self, monkeypatch, _tool_door):
        adapter = _printer(PrinterStatus.IDLE)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        assert _tool_door("G91\nG1 Z-10\nG90")["success"] is True
        adapter.send_gcode.assert_called_once()


class TestTheGcodeCommand:
    def _run(self, adapter, *commands):
        config = {"type": "bambu", "host": "10.0.0.2", "timeout": 30, "retries": 3}
        with (
            patch("kiln.cli.main._make_adapter", return_value=adapter),
            patch("kiln.cli.main.load_printer_config", return_value=config),
            patch("kiln.cli.main.validate_printer_config", return_value=(True, None)),
            patch("kiln.cli.main._saved_printer_model", return_value="bambu_p3c"),
        ):
            return CliRunner().invoke(cli, ["gcode", *commands, "--json"])

    def test_paused_move_toward_the_nozzle_is_not_sent(self, monkeypatch):
        monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
        adapter = _printer(PrinterStatus.PAUSED)
        result = self._run(adapter, "G91", "G1 Z-10", "G90")
        assert result.exit_code != 0 and CODE in result.output
        adapter.send_gcode.assert_not_called()

    def test_paused_move_apart_is_sent_with_the_sentence(self, monkeypatch):
        monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
        adapter = _printer(PrinterStatus.PAUSED)
        result = self._run(adapter, "G91", "G1 Z10", "G90")
        assert result.exit_code == 0, result.output
        assert BAMBU_NOTE in json.loads(result.output)["data"]["warnings"]
        adapter.send_gcode.assert_called_once()
