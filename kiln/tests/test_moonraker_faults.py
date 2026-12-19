"""What Kiln says about a fault the printer itself lists."""

from __future__ import annotations

from kiln.printers.moonraker import _fault_note, _printer_faults
from kiln.quoted_text import fence


def _status(*faults: object) -> dict:
    return {"exception_manager": {"exceptions": list(faults)}}


def test_a_listed_fault_is_quoted_and_coded() -> None:
    faults = _printer_faults(_status({"level": 2, "id": 523, "index": 0, "code": 4, "message": "Nozzle clog"}))
    assert faults == [{
        "code": "0002-0523-0000-0004",
        "kind": "printer_exception",
        "raw": {"id": 523, "index": 0, "code": 4, "level": 2},
        "screen_text": fence("Nozzle clog"),
        "source": "printer",
    }]
    assert _fault_note(faults) == f"The printer reports a fault: {fence('Nozzle clog')}."


def test_a_fault_with_no_words_still_says_there_is_one() -> None:
    faults = _printer_faults(_status({"level": 1, "id": 2, "index": 0, "code": -1}))
    assert faults[0]["code"] is None
    assert _fault_note(faults) == "The printer reports a fault."


def test_no_list_and_junk_entries_say_nothing() -> None:
    assert _printer_faults({}) == []
    assert _printer_faults(_status("not a fault", 7)) == []
    assert _fault_note([]) is None
