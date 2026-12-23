"""Every start the printer took carries a watch plan, and the plan spends wisely.

A print start said "monitor_printer shows it from here" and nothing else, so
whether anyone watched depended on the person asking.  Now every start the
printer took or may have taken carries ``watch``: when to look, how to wait,
when to speak, what it costs, and how to turn it off.  A refusal carries
nothing -- there is nothing to watch.

A/B: ``test_a_started_print_carries_the_plan`` and its accepted twin fail on
the code before the plan (``KeyError: 'watch'``); the rest pin the shape.
"""

from __future__ import annotations

import math
import sys
import time
from types import SimpleNamespace

import pytest

from kiln import watch_plan as wp
from kiln.print_start_verdict import resolve_print_start
from kiln.printers.base import PrinterState, PrinterStatus, PrintResult


class _Adapter:
    def __init__(self, *, result: PrintResult, status: PrinterStatus) -> None:
        self.name = "bench"
        self._printer_model = ""
        self._result = result
        self._status = status

    def get_state(self) -> PrinterState:
        return PrinterState(connected=True, state=self._status)


def _verdict(result: PrintResult, status: PrinterStatus) -> dict:
    a = _Adapter(result=result, status=status)
    return resolve_print_start(a, result, sent_at=time.monotonic(), file_name="part.3mf").to_dict()


# ---------------------------------------------------------------------------
# The plan rides every start the printer took
# ---------------------------------------------------------------------------


def test_a_started_print_carries_the_plan():
    out = _verdict(PrintResult(success=True, message="started"), PrinterStatus.PRINTING)
    assert out["print_start"] == "started"
    assert out["watch"]["default"] == "on"
    assert out["watch"]["wait_with"] == wp.LOCAL_WAIT_TOOL


def test_an_accepted_but_unconfirmed_start_carries_it_too():
    out = _verdict(PrintResult(success=True, message="sent"), PrinterStatus.IDLE)
    assert out["print_start"] == "accepted"
    assert "watch" in out


def test_a_refused_start_carries_no_plan():
    out = _verdict(
        PrintResult(success=False, message="refused", refused_before_send=True),
        PrinterStatus.IDLE,
    )
    assert out["success"] is False
    assert "watch" not in out


def test_a_start_the_printer_refuted_carries_no_plan():
    out = _verdict(PrintResult(success=False, message="failed"), PrinterStatus.ERROR)
    assert out["print_start"] == "failed"
    assert "watch" not in out


# ---------------------------------------------------------------------------
# No private package is asked in-process
# ---------------------------------------------------------------------------


def test_a_private_bridge_in_the_process_is_never_asked(monkeypatch):
    """A plan read from the part would be served from Kiln's servers; a
    plain install has no private package, so the start never reaches for one."""
    asked = []

    def door(**kw):
        asked.append(kw)
        return {"mode": "risk_mapped"}

    bridge = SimpleNamespace(pro_features=SimpleNamespace(watch_plan=door))
    monkeypatch.setitem(sys.modules, "kiln_pro", SimpleNamespace(bridge=bridge))
    monkeypatch.setitem(sys.modules, "kiln_pro.bridge", bridge)
    out = _verdict(PrintResult(success=True, message="started"), PrinterStatus.PRINTING)
    assert asked == []
    assert out["watch"]["mode"] == wp.MODE_TO_THE_END and "key_moments" not in out["watch"]


# ---------------------------------------------------------------------------
# The floor spends where failures concentrate, and says the price of the rest
# ---------------------------------------------------------------------------


def test_a_print_of_unknown_length_is_watched_to_the_end():
    plan = wp.build_watch_plan()
    assert plan["mode"] == wp.MODE_TO_THE_END and plan["watch_until_s"] is None
    assert [(c["layer"], c["at_s"]) for c in plan["checkpoints"]] == [(1, wp.FIRST_LAYER_AT_S), (3, wp.EARLY_LAYERS_AT_S)]
    assert all(c["camera"] for c in plan["checkpoints"])
    assert "about 6 reports an hour" in plan["say_once"]


def test_a_short_print_is_watched_to_the_end():
    plan = wp.build_watch_plan(estimated_s=25 * 60)
    assert plan["mode"] == wp.MODE_TO_THE_END
    assert plan["watch_until_s"] == 25 * 60
    assert plan["checkpoints"][-1]["at_s"] == 25 * 60 and plan["finish"] == {"look": "finish"}
    assert "to the end" in plan["say_once"]


def test_a_long_print_is_watched_to_the_end_too_and_the_person_is_told_what_it_takes():
    """A 20-hour print is watched to the end, and the person hears the cost first."""
    plan = wp.build_watch_plan(estimated_s=20 * 3600)
    assert plan["mode"] == wp.MODE_TO_THE_END and plan["watch_until_s"] == 20 * 3600
    said = plan["say_once"]
    assert "every 10 minutes or every 10% of the print, whichever comes first" in said
    assert "about 120 reports for this print" in said and "each one a turn on your AI plan" in said
    assert wp.END_ONLY_PHRASE in said and "how often" in said
    assert plan["cost"]["reports"] == 120


def test_the_person_is_told_the_waits_between_the_reports_cost_turns_too():
    """A door that blocks on each wait wakes the agent every two minutes."""
    plan = wp.build_watch_plan(estimated_s=20 * 3600)
    assert plan["cost"]["wakeups"] == 600
    assert "a short check about every 2 minutes between them (at most about 600 turns in all)" in plan["say_once"]
    assert "30 turns an hour in all" in wp.build_watch_plan()["say_once"]
    assert "stop_watching=true" in plan["how"]
    assert "cost.wakeups_per_hour" in plan["how"] and "does not stop the waits themselves" in plan["how"]
    background = wp.build_watch_plan(estimated_s=20 * 3600, background=True)
    assert "short check" not in background["say_once"] and "wakeups_per_hour" not in background["how"]


@pytest.mark.parametrize(
    ("wait_s", "turns", "an_hour"),
    [(45, 1680, 84), (105, 720, 36), (120, 600, 30), (285, 360, 18), (585, 240, 12), (600, 120, 6)],
)
def test_the_turns_said_cover_every_wait_up_to_each_report(wait_s, turns, an_hour):
    """The last wait before a report is a turn too, however short it is."""
    plan = wp.build_watch_plan(wait_s=wait_s, estimated_s=20 * 3600)
    assert (plan["cost"]["reports"], plan["cost"]["wakeups"], plan["cost"]["wakeups_per_hour"]) == (120, turns, an_hour)
    unknown = wp.build_watch_plan(wait_s=wait_s)
    assert unknown["cost"]["wakeups_per_hour"] == an_hour
    if turns > 120:
        assert f"(at most about {turns} turns in all)" in plan["say_once"]
        assert f"(at most about {an_hour} turns an hour in all)" in unknown["say_once"]


def test_a_short_print_reports_by_the_tenth_not_the_clock():
    """A ten-minute print is told ten times, not once at the end."""
    plan = wp.build_watch_plan(estimated_s=10 * 60)
    assert wp.report_every_s(10 * 60) == 60 and plan["cost"]["reports"] == 10
    assert wp.report_every_s(20 * 3600) == wp.REPORT_EVERY_S and wp.report_every_s(None) == wp.REPORT_EVERY_S
    assert plan["report"] == {
        "every_s": wp.REPORT_EVERY_S, "every_percent": wp.REPORT_EVERY_PERCENT, "end_only_phrase": wp.END_ONLY_PHRASE,
    }


def test_the_cost_counts_the_waits_that_return_with_nothing_too():
    plan = wp.build_watch_plan(wait_s=150, estimated_s=2 * 3600)
    assert plan["cost"]["reports"] == 12
    assert plan["cost"]["wakeups"] == math.ceil(2 * 3600 / 150)
    assert plan["cost"]["wakeups_per_hour"] == math.ceil(3600 / 150)
    assert "150 seconds" in plan["cost"]["why"]


def test_the_plan_tells_the_agent_to_show_the_report_and_wait_again():
    how = wp.build_watch_plan(printer="p3c")["how"]
    assert 'monitor_print(printer_name="p3c")' in how and 'await_print_completion(printer_name="p3c", timeout=' in how
    assert "whole report as written" in how and "Do not end your turn while the print is on" in how
    assert "report_every_minutes" in how and "0 for the end only" in how
    assert "never recite readings" not in how


def test_a_hardware_stop_gets_a_look_before_at_and_after_it():
    plan = wp.build_watch_plan(estimated_s=6 * 3600, hardware_stops_s=[47 * 60])
    stop = 47 * 60
    looks = {c["at_s"]: c for c in plan["checkpoints"]}
    assert looks[stop - wp.STOP_APPROACH_S]["camera"] is False
    assert looks[stop]["camera"] is True
    after = looks[wp.AFTER_RESUME_S]
    assert after["relative_to"] == "resume"
    assert "47 minutes" in plan["say_once"]


def _sliced(tmp_path, said: str = "9m 12s"):
    path = tmp_path / "tag.gcode"
    path.write_text(
        "; generated by PrusaSlicer 2.8.0\nG28\nG1 X10 Y10 E1\n"
        f"; estimated printing time (normal mode) = {said}\n"
    )
    return str(path)


def test_the_plan_is_told_how_long_the_sliced_file_says_the_print_takes(tmp_path):
    """A nine-minute print is watched to its end: the plan is handed the
    length the sliced file states."""
    a = _Adapter(result=PrintResult(success=True, message="started"), status=PrinterStatus.PRINTING)
    out = resolve_print_start(
        a, a._result, sent_at=time.monotonic(), file_name="tag.stl", print_file=_sliced(tmp_path),
    ).to_dict()["watch"]
    assert out["estimated_s"] == 9 * 60 + 12
    assert out["mode"] == wp.MODE_TO_THE_END and out["watch_until_s"] == 9 * 60 + 12
    finish = [c for c in out["checkpoints"] if c["look"] == "the finished print"]
    assert [c["at_s"] for c in finish] == [9 * 60 + 12]


def test_a_long_file_is_watched_to_the_end_and_says_what_that_takes(tmp_path):
    a = _Adapter(result=PrintResult(success=True, message="started"), status=PrinterStatus.PRINTING)
    out = resolve_print_start(
        a, a._result, sent_at=time.monotonic(), file_name="tag.stl", print_file=_sliced(tmp_path, "6h 2m 0s"),
    ).to_dict()["watch"]
    assert out["mode"] == wp.MODE_TO_THE_END and "about 37 reports for this print" in out["say_once"]


def test_a_start_with_no_file_here_is_a_print_of_unknown_length():
    out = _verdict(PrintResult(success=True, message="started"), PrinterStatus.PRINTING)["watch"]
    assert out["estimated_s"] is None and out["mode"] == wp.MODE_TO_THE_END


def test_the_printer_is_not_asked_how_long_the_print_is():
    """The plan takes the print's length from the sliced file only; the
    printer is never asked for it."""

    class _Asked(_Adapter):
        def get_job(self):  # pragma: no cover -- the test is that this is never reached
            raise AssertionError("the printer was asked for the length")

    a = _Asked(result=PrintResult(success=True, message="started"), status=PrinterStatus.PRINTING)
    out = resolve_print_start(a, a._result, sent_at=time.monotonic(), file_name="tag.3mf").to_dict()
    assert out["watch"]["estimated_s"] is None


def test_the_door_names_its_own_wait_tool():
    plan = wp.build_watch_plan(wait_with="watch_printer", wait_s=150)
    assert plan["wait_with"] == "watch_printer" and plan["wait_s"] == 150
    assert "watch_printer" in plan["how"]


def test_the_person_is_told_how_to_stop():
    for plan in (wp.build_watch_plan(), wp.build_watch_plan(estimated_s=600)):
        assert wp.STOP_PHRASE in plan["say_once"]
        assert plan["stop_phrase"] == wp.STOP_PHRASE


def test_the_agent_rule_says_watching_is_the_default():
    from kiln.skill_manifest import SkillManifest

    rule = [r for r in SkillManifest().agent_rules if "WATCH IT TO THE END by default" in r]
    assert len(rule) == 1
    assert wp.LOCAL_WAIT_TOOL in rule[0] and wp.STOP_PHRASE in rule[0] and wp.END_ONLY_PHRASE in rule[0]
    assert "every 10 minutes or every 10% of the print" in rule[0] and "whole report as written" in rule[0]
