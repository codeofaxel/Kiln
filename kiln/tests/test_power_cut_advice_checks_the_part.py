"""Kiln's own power-cut advice says to check the part before a resume.

After a power cut the printer's own recovery offers to carry the print on
over the half-printed part, and a bed that cooled with the power can let
that part come loose.  The advice Kiln gives without its servers (the floor
plan, the fix plan, the refusal a plan without the resume tool gets) asks
for a look that the part hasn't come loose before accepting, from one sentence.
"""

from __future__ import annotations

import kiln.server as srv
from kiln import failure_recovery as fr
from kiln import recovery_floor
from kiln.failure_recovery import FailureType

CHECK = "still stuck firmly to the plate"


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
    monkeypatch.setattr("kiln.licensing.check_tier", lambda *_a, **_k: (False, "needs Kiln Pro"))
    monkeypatch.setattr("kiln.account_plan._covers", lambda _required: False)
    monkeypatch.setattr(srv, "_check_auth", lambda _scope: None)
    out = srv.firmware_resume_print(
        printer_name="ender", job_id="j1", z_height_mm=12.0, hotend_temp_c=210.0,
        bed_temp_c=60.0, file_name="part.gcode",
    )
    assert out["code"] == "TIER_REQUIRED"
    assert CHECK in out["error"]
