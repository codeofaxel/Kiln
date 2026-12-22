"""A plain install gets a fault code's reading and the maker's repair guide
from Kiln's servers, and says why when it cannot.

A fault bridge or guide bridge that answers only where kiln-pro is
installed beside public Kiln answers nowhere a customer is: every ``pip
install kiln3d`` would show a fault code's family line ("this is an AMS
lite filament load / unload fault ... free with a Kiln sign-in") to every
account, paying or not, with the sign-in it names changing nothing; the
repair guides, free at every tier, would reach no plain install at all,
while the doctor line told those installs a plan would add them.

So both bridges ask Kiln's servers when kiln-pro is not here
(``fault_reading`` for one code, ``maintenance_guide`` for one step).  Pinned
here, against a stand-in for the servers that answers in the wires' shape:

* signed in, the reading and the fix arrive at every door, once per code;
* a paid row below the plan answers with the servers' one line, said by
  the status door and never as a second nudge on the troubleshoot door;
* signed out or offline, the family line stands and the miss is said once,
  in the shared voice, with why beside it -- never "fine", never "the
  maker publishes no guide";
* the printer's own message thread never waits on the network;
* the AMS safety alert rides the same answer to every door at every tier;
* a guide step arrives one step at a time, as the door asked for it.

The real wires, at each tier and through the real hosted posture, are
pinned on the kiln-pro side (``tests/test_fault_and_guide_served.py``).
"""

from __future__ import annotations

import builtins
import importlib
import json
import threading
from typing import Any
from unittest import mock

import paho.mqtt.client as mqtt
import pytest

import kiln._pro_fault_bridge as fault_bridge
import kiln._pro_guide_bridge as guide_bridge
import kiln.server as srv
from kiln.plugins import repair_guide_tools as rg
from kiln.printers.bambu import BambuAdapter, read_bambu_fault

CUTTER_DECIMAL = 302022657
CUTTER = "1200-8001"
PAID_DECIMAL = 50338304  # 0300-1A00, a paid row in the stand-in below
PAID = "0300-1A00"
AMS_RUNAWAY = "0700-9600-0001-0001"

CUTTER_ROW = {
    "title": "Example fault",
    "cause": "Example cause: the red block is not on its shelf.",
    "fix": "Example fix: switch off, then put the red block back on its shelf.",
    "severity": "warning",
    "namespace": "print_error",
}
RUNAWAY = {
    "code": AMS_RUNAWAY,
    "means": "AMS dryer thermal runaway risk -- turn off the AMS power supply.",
    "action": "escalate_to_recovery",
    "severity": "critical",
}
UPGRADE = "Kiln Pro reads this code for you: what it means on your printer, the fix, and how serious it is."

#: A made-up guide: an invented maker, page and wording.
GUIDE_SLUG = "made-up-guide"
GUIDE = {
    "vendor": "example printers",
    "maker_page_url": "https://example.com/guide",
    "maker_page_title": "Changing the widget",
    "topic": "belts",
    "power_off_warning": "Power off the printer first.",
    "steps": [
        {"n": 1, "title": "Open the lid", "do": "Lift the lid."},
        {"n": 2, "title": "Swap the widget", "do": "Swap the widget."},
        {"n": 3, "title": "Close the lid", "do": "Close the lid."},
    ],
}
COVERAGE = {"maker": "Example Printers", "count": 1, "topics": ["belts"]}


def _hex(code: str) -> str:
    return "".join(c for c in code.split()[0].upper() if c in "0123456789ABCDEF")


class _Servers:
    """Kiln's servers as the two wires answer: one fault code, one guide step."""

    def __init__(self, tier: str = "free") -> None:
        self.tier = tier
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.offline = False
        self.signed_out = False
        self.busy = False
        self.has_guide = True

    def __call__(self, tool_name: str, _timeout: float | None = None, _asked_by_user: bool = True, **kw: Any):
        self.calls.append((tool_name, dict(kw)))
        if self.offline:
            return {"status": "error", "success": False, "code": "SERVER_UNREACHABLE", "error": "x",
                    "why": "offline", "tool": tool_name}
        if self.signed_out:
            return {"status": "error", "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "sign in", "why": "signed_out"}
        if self.busy:
            return {"status": "error", "success": False, "code": "SERVICE_BUSY", "error": "Kiln's servers are busy."}
        if tool_name == "fault_reading":
            return self._fault(kw)
        if tool_name == "maintenance_guide":
            return self._guide(kw)
        raise AssertionError(f"unexpected wire {tool_name}")

    def _fault(self, kw: dict[str, Any]) -> dict[str, Any]:
        digits = _hex(kw["code"])
        out: dict[str, Any] = {"success": True, "reading": None, "guide": None}
        if digits == "12008001" and kw.get("kind") == "print_error":
            out["reading"] = dict(CUTTER_ROW)
            out["guide"] = {"slug": GUIDE_SLUG, "start_at_step": 2}
        elif digits == "03001A00" and kw.get("kind") == "print_error":
            if self.tier == "pro":
                out["reading"] = {**CUTTER_ROW, "cause": "The nozzle is clogged.", "fix": "Cold pull."}
            else:
                out.update(upgrade=UPGRADE, upgrade_url="https://kiln3d.com/pricing")
        if digits.startswith("07009600"):
            out["safety_alert"] = dict(RUNAWAY)
        return json.loads(json.dumps(out))

    def _guide(self, kw: dict[str, Any]) -> dict[str, Any]:
        found = {"slug": GUIDE_SLUG, "start_at_step": 1, "guide": GUIDE} if self.has_guide else None
        return json.loads(json.dumps({"success": True, "coverage": COVERAGE, "found": found}))


@pytest.fixture
def plain_install(monkeypatch: pytest.MonkeyPatch):
    """No kiln-pro on this computer: every ``kiln_pro`` import fails."""
    importlib.reload(fault_bridge)  # the real functions, past conftest's silence
    real_import = builtins.__import__

    def _no_pro(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "kiln_pro" or name.startswith("kiln_pro."):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pro)
    monkeypatch.setattr(guide_bridge, "_reader", lambda: None)
    monkeypatch.setattr(rg, "_probe_picture", lambda url: "live")
    monkeypatch.setattr(srv, "_check_auth", lambda *a, **k: None)
    yield
    fault_bridge.forget()


@pytest.fixture
def servers(plain_install, monkeypatch: pytest.MonkeyPatch) -> _Servers:
    fake = _Servers()
    monkeypatch.setattr(srv, "_pro_api_call", fake)
    return fake


def _status(adapter: BambuAdapter) -> dict[str, Any]:
    with mock.patch("kiln.server._get_adapter", return_value=adapter):
        return srv.printer_status()


@pytest.fixture
def adapter(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> BambuAdapter:
    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    a = BambuAdapter(host="192.0.2.10", access_code="12345678", serial="TEST1234567890", timeout=2)
    a._mqtt_connected.set()
    a._connected = True
    a._mqtt_client = mock.MagicMock()
    published = mock.MagicMock()
    published.rc = mqtt.MQTT_ERR_SUCCESS
    a._mqtt_client.publish.return_value = published
    return a


def _push(adapter: BambuAdapter, **fields: Any) -> None:
    msg = mock.MagicMock()
    msg.payload = json.dumps({"print": {"command": "push_status", **fields}}).encode()
    adapter._on_message(adapter._mqtt_client, None, msg)


def _fault_calls(fake: _Servers) -> list[dict[str, Any]]:
    return [kw for tool, kw in fake.calls if tool == "fault_reading"]


# ---------------------------------------------------------------------------
# The fault reading
# ---------------------------------------------------------------------------


class TestAReadingArrives:
    def test_signed_in_the_reader_gets_the_cause_and_the_fix(self, servers):
        fault = read_bambu_fault(CUTTER, kind="print_error")
        assert fault.reading == CUTTER_ROW["cause"] and fault.remedy == CUTTER_ROW["fix"]
        assert fault.private is True and fault.note is None
        assert _fault_calls(servers) == [{"code": CUTTER, "kind": "print_error"}]

    def test_one_code_is_asked_once_however_many_doors_read_it(self, servers, adapter):
        _push(adapter, gcode_state="idle", print_error=CUTTER_DECIMAL)
        for _ in range(3):
            adapter.get_state()
        read_bambu_fault(CUTTER, kind="print_error")
        assert len(_fault_calls(servers)) == 1

    def test_the_status_door_shows_the_reading_and_leads_the_remedy_with_the_fix(self, servers, adapter):
        _push(adapter, gcode_state="idle", print_error=CUTTER_DECIMAL)
        state = adapter.get_state()
        assert CUTTER_ROW["cause"] in state.fault_note
        assert state.fault_remedy.startswith(CUTTER_ROW["fix"].rstrip("."))

    def test_troubleshoot_carries_the_decoded_block_and_the_guide_sentence(self, servers):
        out = srv.troubleshoot_printer("bambu_a1_mini", hms_code=CUTTER)
        assert out["hms_decoded"] == CUTTER_ROW
        assert "repair_guide(" in out["repair_guide_next_step"] and "step=2" in out["repair_guide_next_step"]
        assert out["fault_readings"][0]["remedy"] == CUTTER_ROW["fix"]
        assert "fault_reading_note" not in out
        # The reading and the guide pointer came in one answer.
        assert len(_fault_calls(servers)) == 1

    def test_a_pro_account_gets_the_paid_row(self, servers):
        servers.tier = "pro"
        fault = read_bambu_fault(PAID, kind="print_error")
        assert fault.reading == "The nozzle is clogged." and fault.remedy == "Cold pull."


class TestAPaidRowBelowThePlan:
    def test_the_family_line_stands_and_the_note_is_the_servers_own_line(self, servers):
        fault = read_bambu_fault(PAID, kind="print_error")
        assert fault.decoded is None and fault.remedy is None
        assert fault.note == f"{UPGRADE} https://kiln3d.com/pricing"

    def test_the_status_door_says_it_once(self, servers, adapter):
        _push(adapter, gcode_state="idle", print_error=PAID_DECIMAL)
        first = _status(adapter)
        second = _status(adapter)
        assert first["fault_reading_note"].startswith(UPGRADE)
        assert "fault_reading_note" not in second

    def test_the_troubleshoot_door_leaves_the_nudge_to_its_own_hint(self, servers):
        out = srv.troubleshoot_printer("bambu_a1_mini", hms_code=PAID)
        assert "fault_reading_note" not in out


class TestAMissIsSaid:
    def test_signed_out_the_family_line_stands_and_why_is_said_once(self, servers, adapter):
        servers.signed_out = True
        _push(adapter, gcode_state="idle", print_error=CUTTER_DECIMAL)
        first = _status(adapter)
        second = _status(adapter)
        note = first["fault_reading_note"]
        assert "Kiln can't read 1200-8001 right now because Kiln is signed out" in note
        assert "shows only what kind of fault it is" in note and "sign in and ask again" in note
        assert first["fault_reading_why"]["why"] == "signed_out"
        assert "fault_reading_note" not in second
        assert "filament-cut fault" in first["printer"]["fault_note"]

    def test_offline_the_reader_backs_off_instead_of_asking_every_poll(self, servers):
        servers.offline = True
        first = read_bambu_fault(CUTTER, kind="print_error")
        read_bambu_fault(CUTTER, kind="print_error")
        read_bambu_fault("1200-8007", kind="print_error")
        assert "because this computer is offline" in first.note
        assert len(_fault_calls(servers)) == 1, "a dead link costs one ask, not one per read"

    def test_the_troubleshoot_door_says_why_the_reading_is_missing(self, servers):
        servers.signed_out = True
        out = srv.troubleshoot_printer("bambu_a1_mini", hms_code=CUTTER)
        assert "Kiln is signed out" in out["fault_reading_note"] and out["fault_reading_why"]["why"] == "signed_out"
        assert "hms_decoded" not in out and "repair_guide_next_step" not in out


class TestThePrintersOwnThreadNeverWaits:
    def test_a_first_sighting_reads_what_is_known_and_asks_beside_it(self, servers, monkeypatch):
        started = threading.Event()
        release = threading.Event()
        real = servers.__call__

        def slow(tool_name, _timeout=None, _asked_by_user=True, **kw):
            started.set()
            release.wait(5)
            return real(tool_name, _timeout, _asked_by_user, **kw)

        monkeypatch.setattr(srv, "_pro_api_call", slow)
        fault = read_bambu_fault(CUTTER, kind="print_error", wait=False)
        assert fault.decoded is None, "the message thread must not wait for the servers"
        assert started.wait(5)
        release.set()
        for t in threading.enumerate():
            if t.name == "kiln-fault-reading":
                t.join(5)
        assert read_bambu_fault(CUTTER, kind="print_error", wait=False).reading == CUTTER_ROW["cause"]


class _Clock:
    """The bridge's clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(fault_bridge, "time", fake)
    return fake


RUNAWAY_HMS = {"attr": 0x07009600, "code": 0x00010001}


class TestAStandingFaultIsAskedOnce:
    """A printer sitting on one fault is asked about it once, however often
    its status is read and however long the fault stands."""

    def test_a_fault_that_stands_past_the_hour_is_not_asked_again(self, servers, adapter, clock):
        _push(adapter, gcode_state="failed", print_error=CUTTER_DECIMAL)
        adapter.get_state()
        for _ in range(5):
            clock.now += fault_bridge.READING_TTL_S
            state = adapter.get_state()
            assert CUTTER_ROW["cause"] in state.fault_note
        assert len(_fault_calls(servers)) == 1

    def test_a_fault_that_clears_and_comes_back_is_asked_again(self, servers, adapter, clock):
        _push(adapter, gcode_state="failed", print_error=CUTTER_DECIMAL)
        adapter.get_state()
        _push(adapter, gcode_state="idle", print_error=0)
        adapter.get_state()
        clock.now += 1.0
        _push(adapter, gcode_state="failed", print_error=CUTTER_DECIMAL)
        state = adapter.get_state()
        assert CUTTER_ROW["cause"] in state.fault_note
        assert len(_fault_calls(servers)) == 2

    def test_a_new_fault_is_asked_for_beside_one_already_standing(self, servers, adapter, clock):
        _push(adapter, gcode_state="failed", print_error=CUTTER_DECIMAL)
        adapter.get_state()
        _push(adapter, gcode_state="failed", print_error=CUTTER_DECIMAL, hms=[RUNAWAY_HMS])
        adapter.get_state()
        adapter.get_state()
        asked = [(_hex(kw["code"]), kw["kind"]) for kw in _fault_calls(servers)]
        assert asked == [("12008001", "print_error"), ("0700960000010001", "hms")]

    def test_a_refusal_is_not_asked_again_on_every_read(self, servers, adapter, clock):
        servers.busy = True
        _push(adapter, gcode_state="failed", print_error=CUTTER_DECIMAL)
        for _ in range(10):
            clock.now += 2.0
            state = adapter.get_state()
            assert "filament-cut fault" in state.fault_note
        assert len(_fault_calls(servers)) == 1, "one refusal costs one ask, not two per status read"

    def test_after_a_refusal_the_safety_line_arrives_when_the_servers_answer(self, servers, adapter, clock):
        servers.busy = True
        _push(adapter, gcode_state="idle", hms=[RUNAWAY_HMS])
        state = adapter.get_state()
        assert "safety" not in state.faults[0]
        servers.busy = False
        clock.now += fault_bridge.MISS_RETRY_S
        state = adapter.get_state()
        assert state.faults[0]["safety"] == RUNAWAY["means"]
        assert len(_fault_calls(servers)) == 2

    def test_the_safety_line_is_said_on_every_read_of_a_standing_fault(self, servers, adapter, clock):
        _push(adapter, gcode_state="idle", hms=[RUNAWAY_HMS])
        for _ in range(4):
            clock.now += fault_bridge.READING_TTL_S
            state = adapter.get_state()
            assert state.faults[0]["safety"] == RUNAWAY["means"]
        assert len(_fault_calls(servers)) == 1


class TestTheSafetyAlertRides:
    def test_on_the_status_entry_and_the_troubleshoot_answer(self, servers):
        from kiln.printers.bambu import compose_bambu_faults

        faults = compose_bambu_faults({"hms": [{"attr": 0x07009600, "code": 0x00010001}]})
        assert faults and faults[0]["safety"] == RUNAWAY["means"]
        out = srv.troubleshoot_printer("bambu_a1_mini", hms_code=AMS_RUNAWAY)
        assert out["hms_safety_alert"] == RUNAWAY


# ---------------------------------------------------------------------------
# The repair guide
# ---------------------------------------------------------------------------


def _guide_calls(fake: _Servers) -> list[dict[str, Any]]:
    return [kw for tool, kw in fake.calls if tool == "maintenance_guide"]


class TestAGuideStepArrives:
    def test_a_step_is_the_makers_words_one_step_per_call(self, servers):
        out = rg.repair_guide("example_one", topic="belts", step=2, power_off_confirmed=True)
        assert out["success"] is True and out["guide"] == GUIDE_SLUG
        assert out["do"] == "Swap the widget." and out["next_step"]["title"] == "Close the lid"
        assert out["step_count"] == 3 and out["maker"] == "Example Printers"
        assert out["maker_page_url"] == GUIDE["maker_page_url"] and out["maker_page_title"] == GUIDE["maker_page_title"]
        assert _guide_calls(servers) == [{"printer_id": "example_one", "topic": "belts", "step": 2}]

    def test_the_plan_carries_the_titles(self, servers):
        out = rg.repair_guide("example_one", topic="belts", plan_only=True)
        assert [s["title"] for s in out["steps"]] == ["Open the lid", "Swap the widget", "Close the lid"]
        assert out["step_zero"]["text"] == "Power off the printer first."
        assert _guide_calls(servers)[0]["plan_only"] is True

    def test_the_power_off_gate_still_holds(self, servers):
        out = rg.repair_guide("example_one", topic="belts", step=1)
        assert out["error"]["code"] == "POWER_OFF_REQUIRED"

    def test_a_code_is_sent_along_and_its_guide_comes_back(self, servers):
        out = rg.repair_guide("example_one", hms_code="1234-5678", plan_only=True)
        assert out["guide"] == GUIDE_SLUG and out["hms_code"] == "12345678"
        assert _guide_calls(servers)[0]["code"] == "12345678"

    def test_no_guide_for_the_topic_names_what_the_maker_does_have(self, servers):
        servers.has_guide = False
        out = rg.repair_guide("example_one", topic="nozzle")
        assert out["guide"] is None and out["coverage"]["count"] == 1
        assert "none for this topic" in out["kiln_note"]
        assert len(_guide_calls(servers)) == 1, "the coverage rode the same answer"

    def test_the_doctor_line_counts_the_guides(self, servers):
        detail, warn = rg.coverage_line("example_one")
        assert warn is False and detail.startswith("Example Printers: 1 guide(s) for this model")


class TestAGuideMissIsSaid:
    def test_offline_points_at_the_makers_pages_and_says_why(self, servers):
        servers.offline = True
        out = rg.repair_guide("bambu_a1_mini", topic="cutter")
        assert out["guide"] is None and out["why"] == "offline"
        assert "Kiln can't get the guide right now because this computer is offline" in out["kiln_note"]
        assert out["maker_index_url"] == "https://wiki.bambulab.com/en/home"
        assert rg.NO_GUIDE_SENTENCE not in out["kiln_note"]

    def test_the_doctor_line_makes_no_claim_it_could_not_check(self, servers):
        servers.signed_out = True
        detail, warn = rg.coverage_line("bambu_a1_mini")
        assert warn is True and rg.NO_GUIDE_SENTENCE not in detail and "Kiln Pro" not in detail
        assert "(Kiln is signed out); sign in and run kiln doctor again" in detail


class TestAMissStaysAMiss:
    """The ask for a guide got no answer, and the servers would answer a
    question about the model: the person is still told about the miss."""

    LIMIT = "You have opened today's repair guides. Before any repair: turn the printer off and unplug it."

    @pytest.mark.parametrize(("cause", "says"), [
        ("offline", "this computer is offline"),
        ("signed_out", "Kiln is signed out"),
        ("unanswered", "Kiln's servers didn't answer"),
        ("refused", LIMIT),
    ])
    def test_which_of_the_four_is_said_and_nothing_more_is_asked(self, plain_install, monkeypatch, cause, says):
        from kiln.served_answer import envelope_for_http

        missed = {
            "offline": lambda tool: {"status": "error", "code": "SERVER_UNREACHABLE", "error": "x", "why": "offline"},
            "signed_out": lambda tool: {"status": "error", "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "sign in", "why": "signed_out"},
            "unanswered": lambda tool: (_ for _ in ()).throw(TimeoutError("timed out")),
            "refused": lambda tool: envelope_for_http(tool, 429, {"detail": self.LIMIT}),
        }[cause]
        asked = []

        def call(tool, _timeout=None, _asked_by_user=True, **kw):
            asked.append(kw)
            return missed(tool) if kw.get("topic") else {"success": True, "found": None, "coverage": dict(COVERAGE)}

        monkeypatch.setattr(srv, "_pro_api_call", call)
        out = rg.repair_guide("bambu_a1_mini", topic="cutter")
        assert out["why"] == cause and out["guide"] is None
        assert says in out["kiln_note"] and "turn the printer off and unplug it" in out["kiln_note"]
        assert "none for this topic" not in out["kiln_note"] and rg.NO_GUIDE_SENTENCE not in out["kiln_note"]
        assert len(asked) == 1, "one question from the person is one ask, and one wait"

    def test_an_answer_about_an_earlier_topic_does_not_stand_in_for_this_one(self, servers):
        servers.has_guide = False
        rg.repair_guide("bambu_a1_mini", topic="belts")
        servers.offline = True
        out = rg.repair_guide("bambu_a1_mini", topic="cutter")
        assert out["why"] == "offline" and "none for this topic" not in out["kiln_note"]


class TestABrokenAnswerIsNoAnswer:
    @pytest.mark.parametrize("broken", [
        {"found": {"slug": "x"}},
        {"found": {"guide": {"steps": [{"n": 1}]}}},
        {"found": {"slug": "x", "guide": {"topic": "cutter"}}},
        {"found": {}},
        {"found": "x"},
        {"found": None, "choices": ["x"]},
    ])
    def test_it_reads_as_no_answer_never_as_no_guide(self, plain_install, monkeypatch, broken):
        monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: {"success": True, **broken})
        out = rg.repair_guide("bambu_a1_mini", topic="cutter")
        assert out["guide"] is None and out["why"] == "unanswered"
        assert "Kiln's servers didn't answer" in out["kiln_note"]
        assert rg.NO_GUIDE_SENTENCE not in out["kiln_note"] and "choices" not in out

    @pytest.mark.parametrize("address", ["javascript:alert(1)", "http://192.168.1.1/x", "https://printer.local/"])
    def test_a_makers_page_off_the_public_web_is_never_handed_on(self, plain_install, monkeypatch, address):
        monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: {
            "success": True, "found": None,
            "coverage": {"maker": "Bambu Lab", "count": 0, "topics": [], "maker_index_url": address}})
        out = rg.repair_guide("bambu_a1_mini", topic="cutter")
        assert address not in json.dumps(out) and out["maker_index_url"] == "https://wiki.bambulab.com/en/home"
        assert address not in rg.coverage_line("bambu_a1_mini")[0]

    def test_a_plain_none_is_still_an_answer(self, plain_install, monkeypatch):
        monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: {
            "success": True, "found": None, "coverage": {"maker": "Bambu Lab", "count": 0, "topics": []}})
        out = rg.repair_guide("bambu_a1_mini", topic="cutter")
        assert "why" not in out and rg.NO_GUIDE_SENTENCE in out["kiln_note"]


class TestTheVoice:
    """Every miss sentence these two bridges produce, in the one shape."""

    @pytest.mark.parametrize("cause", ["offline", "signed_out", "unanswered", "refused"])
    def test_the_lines_read_in_the_shared_shape(self, plain_install, cause):
        from kiln.served_answer import Miss

        miss = Miss(cause, "X_CODE", "The servers said no." if cause == "refused" else "")
        fault_bridge._misses[(_hex(CUTTER), "print_error")] = miss
        guide_bridge._last_miss["bambu_a1_mini"] = miss
        for text in (fault_bridge.note_for(CUTTER, kind="print_error"),
                     guide_bridge.unavailable_line("bambu_a1_mini", maker="Bambu Lab")["line"]):
            assert "Kiln can't" in text and "right now because" in text and ", so it" in text
            assert "X_CODE" not in text and "kiln-pro" not in text and text.endswith(".")


def test_past_a_days_limit_the_safety_warning_is_said_whole(plain_install, monkeypatch):
    """The servers' answer at the limit ends in the warning for the job asked
    about; cut to a set length it stopped part-way through that warning."""
    from kiln.served_answer import envelope_for_http

    said = (
        "This account has opened repair guides for 2 printer models today. New models open again after midnight UTC. "
        "Before any repair: let the hot end and bed cool, then turn the printer off and unplug it. The maker says: \""
        + "Working on the printer while it is on can hurt you. " * 8 + "\" Your printer maker's own repair pages are always open."
    )
    assert len(said) > 600
    monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: envelope_for_http(tool, 429, {"detail": said}))
    note = rg.repair_guide(printer_id="bambu_p1s", topic="cutter")["kiln_note"]
    assert "turn the printer off and unplug it" in note
    assert "always open" in note
