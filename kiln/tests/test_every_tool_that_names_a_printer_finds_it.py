"""Every tool that names a printer, called at one that is saved.

An AI app hands Kiln a printer's name and trusts the answer.  Each tool is
called as an app calls it, against a small Klipper printer answering on this
computer, and none may say that printer is not there.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._a_klipper_printer import NOT_THERE
from tests._call_every_printer_tool import LEFT_ALONE

PARTS = 4
CALLER = Path(__file__).with_name("_call_every_printer_tool.py")
#: Tools whose answer is about something else the call named, and what that is.
ABOUT_SOMETHING_ELSE = {
    "generate_from_template": "a template", "smart_generate_from_template": "a template",
    "load_safety_interception_rules": "a watch on its G-code", "stop_printer_health_monitoring": "a health watch",
    "get_safety_profile": "a printer model", "get_slicer_profile": "a printer model", "validate_gcode_safe": "a printer model",
}


@pytest.fixture(scope="module")
def answers() -> dict[str, Any]:
    running = [
        subprocess.Popen(
            [sys.executable, str(CALLER), str(part), str(PARTS)],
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
