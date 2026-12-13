"""Kiln's own power-cut advice says to check the part before a resume.

After a power cut the printer's own recovery offers to carry the print on
over the half-printed part, and a bed that cooled with the power can let
that part come loose.  The advice Kiln gives without its servers (the floor
plan, the fix plan, the refusal a plan without the resume tool gets) asks
for a look that the part hasn't come loose before accepting, from one sentence.
That sentence also points at the printer's camera, where Kiln can read one
(`look_at_plate`), and says the plate is `occupied` while the part is on it.
"""

from __future__ import annotations

import kiln.server as srv
from kiln import failure_recovery as fr
from kiln import recovery_floor
from kiln.failure_recovery import FailureType

CHECK = "still stuck firmly to the plate"
CAMERA = "`look_at_plate` shows you the plate first"
OCCUPIED = "the plate is `occupied`"
MOVED = "if it has moved at all"


def _says_look_with_the_check(text: str) -> None:
    """The camera comes after the check and before what to do if the part moved."""
    assert CAMERA in text and OCCUPIED in text, text
    assert text.index(CHECK) < text.index(CAMERA) < text.index(OCCUPIED) < text.index(MOVED), text


def _refusal(monkeypatch) -> dict:
    """The resume tool's answer to a plan without it."""
    monkeypatch.setattr("kiln.licensing.check_tier", lambda *_a, **_k: (False, "needs Kiln Pro"))
    monkeypatch.setattr("kiln.account_plan._covers", lambda _required: False)
    monkeypatch.setattr(srv, "_check_auth", lambda _scope: None)
    out = srv.firmware_resume_print(
        printer_name="ender", job_id="j1", z_height_mm=12.0, hotend_temp_c=210.0,
        bed_temp_c=60.0, file_name="part.gcode",
    )
    assert out["code"] == "TIER_REQUIRED"
    return out


def test_the_floor_plan_says_check_the_part_before_the_printer_resumes():
    steps = recovery_floor.steps("power_loss")
    resume = next(step for step in steps if "offers to continue" in step)
    assert CHECK in resume
    assert resume.index("offers to continue") < resume.index(CHECK)


def test_the_fix_plan_for_a_printer_that_resumes_itself_says_it_too():
    plan = fr._floor_plan(FailureType.POWER_LOSS, {"power_loss_recovery": True})
    assert any(CHECK in step for step in plan.steps), plan.steps
    restart = fr._floor_plan(FailureType.POWER_LOSS, {"power_loss_recovery": False})
    assert not any(CHECK in step for step in restart.steps), restart.steps


def test_the_refusal_of_the_resume_tool_says_it(monkeypatch):
    assert CHECK in _refusal(monkeypatch)["error"]


def test_the_floor_plan_points_at_the_camera_with_the_check():
    resume = next(step for step in recovery_floor.steps("power_loss") if "offers to continue" in step)
    _says_look_with_the_check(resume)


def test_the_fix_plan_for_a_printer_that_resumes_itself_points_at_the_camera():
    plan = fr._floor_plan(FailureType.POWER_LOSS, {"power_loss_recovery": True})
    _says_look_with_the_check(next(step for step in plan.steps if CHECK in step))
    restart = " ".join(fr._floor_plan(FailureType.POWER_LOSS, {"power_loss_recovery": False}).steps)
    assert CHECK not in restart and CAMERA not in restart and OCCUPIED not in restart, restart


def test_the_refusal_of_the_resume_tool_points_at_the_camera(monkeypatch):
    _says_look_with_the_check(_refusal(monkeypatch)["error"])
