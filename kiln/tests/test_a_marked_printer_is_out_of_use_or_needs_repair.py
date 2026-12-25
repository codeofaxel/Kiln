"""Every sentence about a marked printer is true whichever the person meant.

A person marks a printer because it needs repair or because they are not
using it.  It is one mark and it keeps neither word, so nothing said about it
may tell somebody whose printer is only out of use that it is broken, or ask
them to fix it.  Each sentence is written out here whole, as the person hears
it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kiln import failure_vocabulary, persistence, server
from kiln import machine_repairs as pr
from kiln.persistence import KilnDB
from kiln.quoted_text import fence
from kiln.scheduler import repair_wait_sentence


@pytest.fixture
def a1(tmp_path, monkeypatch):
    """One printer, ``A1``, marked today."""
    printer = SimpleNamespace(name="x", serial="01P00A000000042", host="10.0.0.5", _kiln_registered_name="A1")
    registry = SimpleNamespace(list_names=lambda: ["A1"], get=lambda _name: printer)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.setattr(server, "_get_registry", lambda: registry)
    monkeypatch.setattr(pr, "day_word", lambda _ts: "Dec 24")
    db = KilnDB(str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "get_db", lambda: db)
    pr.mark("A1", "needed", kind="belts", db=db)
    yield printer
    db.close()


def _marked(_a1) -> str:
    return pr.mark("A1", "needed", kind="belts")["next"]


def _taken_back(_a1) -> str:
    pr.mark("A1", "needed", kind="belts")
    return pr.mark("A1", "clear")["next"]


def _nobody_asked(a1) -> str:
    return pr.unattended_refusal(a1, "vase.gcode", False)["reason"].replace(fence("vase.gcode"), "vase.gcode")


def _queued(_a1) -> str:
    return pr.queue_refusal("A1")["reason"]


def _started_by_the_person(a1) -> str:
    return pr.start_warning(a1)


def _nozzle_swapped(_a1) -> str:
    return pr.mark_nozzle_swap("A1")["next"]


def _job(**aimed) -> SimpleNamespace:
    return SimpleNamespace(id="j", file_name="vase.gcode", printer_name=None, metadata={}, **aimed)


def _a_job_for_it_waits(_a1) -> str:
    job = _job()
    job.printer_name = "A1"
    return repair_wait_sentence(job, ["A1"])


def _a_job_for_any_waits(_a1) -> str:
    return repair_wait_sentence(_job(), ["A1"])


def _a_bad_print_set_aside(_a1) -> str:
    return failure_vocabulary.REPAIR_EXCUSED_WORDS


SAID = {
    _marked: "A1 is out of service until you say it is back to normal: Kiln starts no queued job, standing-window or "
             "always-allow print on it, and routing skips it. A print you start on it yourself still runs, with a "
             "warning.",
    _taken_back: "A1 is marked as out of use or needing repair again, as it was before the cleared mark.",
    _nobody_asked: "A1 is marked as out of use or needing repair since Dec 24, so Kiln did not start vase.gcode on it "
                   "without you. Once it is back to normal, say so and it can print again.",
    _queued: "A1 is marked as out of use or needing repair, so Kiln won't queue a print for it. Queue it for another "
             "printer or for any printer, or say so once A1 is back to normal.",
    _started_by_the_person: "A1 is marked as out of use or needing repair since Dec 24; it was started as asked, and "
                            "Kiln will judge it by how this print goes. Once it is back to normal, say so.",
    _nozzle_swapped: "A1 stays marked as out of use or needing repair: a nozzle swap does not close that. Say when it "
                     "is back to normal.",
    _a_job_for_it_waits: "vase is for A1, which is marked as out of use or needing repair, so it waits until you "
                         "say A1 is back to normal.",
    _a_job_for_any_waits: "vase did not start on A1, marked as out of use or needing repair, and waits for another "
                          "printer, or for A1 to be back to normal.",
    _a_bad_print_set_aside: "Bad print while this printer was marked as out of use or needing repair: not counted "
                            "against the design or the material",
}


@pytest.mark.parametrize("when", SAID, ids=lambda f: f.__name__.strip("_"))
def test_what_is_said(a1, when):
    from tests._chat_words import reads_as_chat

    assert when(a1) == SAID[when]
    reads_as_chat(SAID[when])


def test_what_the_assistant_calls_is_beside_the_sentence(a1):
    calls = {"tool": "set_machine_repair", "machine_name": "A1", "status": "done"}
    assert pr.unattended_refusal(a1, "vase.gcode", False)["record"] == calls
    assert pr.queue_refusal("A1")["record"] == calls


def test_the_tool_says_a_person_may_call_it_out_of_use():
    said = " ".join(server.mcp._tool_manager.get_tool("set_machine_repair").description.split())
    assert said.startswith("Tell Kiln a printer is broken, out of use or needs repair, or that it works again.")
    assert (
        "Mark it ``needed`` when the person says it is broken, out of use or needs repair (their saying so is the yes), "
        "or that they are taking it out of service:"
    ) in said
    assert "Mark it ``done`` once it is back to normal:" in said
