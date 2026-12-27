"""Every tool that names a printer, called at one that is saved.

An AI app hands Kiln a printer's name and trusts the answer.  Each tool is
called as an app calls it, against a small Klipper printer answering on this
computer, and none may say that printer is not there.  They are called again
while its answers leave out that it is printing: a printer that does not say
may be printing, so none may do more to it than to one that says so.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._a_klipper_printer import FAILED, NOT_THERE, UNANSWERED, UNSAID
from tests._call_every_printer_tool import AS_ASKED, LEFT_ALONE

PARTS = 4
CALLER = Path(__file__).with_name("_call_every_printer_tool.py")
#: Tools whose answer is about something else the call named, and what that is.
ABOUT_SOMETHING_ELSE = {
    "generate_from_template": "a template", "smart_generate_from_template": "a template",
    "load_safety_interception_rules": "a watch on its G-code", "stop_printer_health_monitoring": "a health watch",
    "get_safety_profile": "a printer model", "get_slicer_profile": "a printer model", "validate_gcode_safe": "a printer model",
}
#: The tools that do something to a printer, each one shown here to do it to an idle one.
ACTS = {
    "calibrate_direct", "cancel_print", "delete_file", "emergency_stop", "emergency_trip_input", "home_axes", "load_filament",
    "park_head", "pause_print", "purge_filament", "roll_back_machine_firmware", "run_calibrate", "send_gcode", "set_fan",
    "set_speed_profile", "set_temperature", "trigger_bed_level", "unload_filament", "update_machine_firmware", "upload_file",
}
#: The ones an idle Klipper printer gets nothing from.
NOT_THIS_PRINTER = {
    "set_printer_light": "another make's", "wipe_nozzle": "another make's", "skip_print_objects": "a print has to be on it",
    "firmware_resume_print": "asks Kiln's servers first",
}
#: Sent to a printer that does not say it is printing, and not to one that does.
SENT_ALL_THE_SAME = {"resume_print": "a printer that is printing stays as it is"}


def _called(doing: str, *only: str) -> dict[str, Any]:
    running = [
        subprocess.Popen(
            [sys.executable, str(CALLER), str(part), str(PARTS), doing, *([",".join(only)] if only else [])],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        for part in range(PARTS)
    ]
    found: dict[str, Any] = {"called": {}, "nobody": []}
    for child in running:
        out, err = child.communicate(timeout=240)
        lines = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        assert child.returncode == 0 and len(lines) > 2, err[-2000:]
        found["tools"] = lines[0]["tools"]
        found["nobody"].append(lines[1]["said"])
        found["called"].update({line["tool"]: line for line in lines[2:]})
    return found


def _told(answers: dict[str, Any]) -> dict[str, set[str]]:
    """What each tool told the printer to do, without the parts that differ every time."""
    return {
        tool: {re.sub(r"%3B\+kiln\+\w+|[0-9a-f]{32}", "", said) for said in line["told"]}
        for tool, line in answers["called"].items() if line["told"]
    }


@pytest.fixture(scope="module")
def answers() -> dict[str, Any]:
    return _called("printing")


def test_every_one_of_them_was_called(answers: dict[str, Any]) -> None:
    assert len(answers["tools"]) > 100
    assert set(answers["tools"]) - set(answers["called"]) == set(LEFT_ALONE) & set(answers["tools"])
    assert set(ABOUT_SOMETHING_ELSE) - set(answers["called"]) == set(), "these are gone"


def test_none_says_a_saved_printer_is_not_there(answers: dict[str, Any]) -> None:
    lost = {
        tool: line["said"][:400] for tool, line in answers["called"].items()
        if NOT_THERE.search(line["said"]) and tool not in ABOUT_SOMETHING_ELSE
    }
    assert lost == {}


def test_a_printer_nobody_saved_is_told_apart(answers: dict[str, Any]) -> None:
    assert all(NOT_THERE.search(words) for words in answers["nobody"]), answers["nobody"]


def test_each_tool_that_acts_does_so_on_an_idle_printer() -> None:
    assert set(AS_ASKED) <= ACTS | set(NOT_THIS_PRINTER)
    assert set(_told(_called("standby", *ACTS))) == ACTS, "called as it is here, one of these does nothing, so nothing here tests it"


@pytest.mark.parametrize("doing", [UNSAID, FAILED, UNANSWERED])
def test_a_printer_that_does_not_say_it_is_printing_is_told_no_more_than_one_that_does(doing: str, answers: dict[str, Any]) -> None:
    printing, unsaid = _told(answers), _told(_called(doing))
    assert set(printing) | set(unsaid) <= ACTS | set(SENT_ALL_THE_SAME), "show these at an idle printer too"
    more = {tool: told - printing.get(tool, set()) for tool, told in unsaid.items() if tool not in SENT_ALL_THE_SAME}
    assert {tool: told for tool, told in more.items() if told} == {}
