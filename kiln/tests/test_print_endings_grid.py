"""Every way a print can end, through the real adapters, to the account.

One row per kind of ending.  Each row drives a real adapter class: the Bambu
adapter is fed status messages through its own message handler, and the
Moonraker, PrusaLink, OctoPrint and USB adapters run their own state parsing
over a stand-in for the wire (the HTTP session, the serial port).  Each row
then checks three things:

* the word on this computer's print row, and who decided it;
* the row the courier sends names the start it ends (``print_event_id`` is
  the id the start carried), or, for a yes the account recorded no start for,
  goes under the print's own id and names none;
* an ending nobody could name is ``unknown`` on the row and on the wire, and
  is never a success.

Every row runs both ways: most yeses are given at the computer, and the
account has no record of those starts.

The start is opened the way ``PrinterAdapter.start_print`` opens it: the
identity read at the start, under the yes the start rests on, then the
pending row, on a computer signed in to a Kiln account.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest
import requests

# Imported at module scope so the tool plugins load before the fixture below
# points KILN_DB_PATH at a throwaway database.
import kiln.server  # noqa: F401  (registers the tool plugins)
from kiln import auto_record_hook as hook
from kiln import outcome_courier
from kiln.print_consent import PrintConsent, as_start_event_id, reset_consent, set_consent
from kiln.printers import progress_motion as pm
from kiln.printers.base import outcome_printer_name
from kiln.registry import PrinterRegistry
from tests import _account_bench

EVT = "evt_0123456789abcdef"
#: Two fault codes: one whose reading names the kind of failure, and one whose reading names none.
NAMED_FAULT = 0x0F000001
START_ROUTINE_FAULT = 0x03004000


# ---------------------------------------------------------------------------
# The bench: a throwaway database, a signed-in account, a recording server
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def bench(tmp_path, monkeypatch):
    import kiln.persistence as persistence

    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setenv("KILN_HOME", str(tmp_path / ".kiln"))
    monkeypatch.setattr(persistence, "_db", None)
    hook._HOOK_STATE = hook._HookState()
    pm.reset_progress_observations()
    pro = False
    try:
        from kiln_pro.print_learning import auto_record as _pro_auto_record

        pro = _pro_auto_record.uninstall_auto_record_hook()
    except ImportError:
        pass
    yield
    if pro:
        _pro_auto_record.install_auto_record_hook()
    hook._HOOK_STATE = hook._HookState()
    pm.reset_progress_observations()
    persistence._db = None


@pytest.fixture
def account(monkeypatch, tmp_path):
    """The person's account, recording every row pushed to it."""
    computer, account = _account_bench.here(monkeypatch, tmp_path)
    computer.sign_in("acct-1")
    return account


#: The start the account recorded for the print under test; ``None`` when it
#: recorded none.
_recorded: dict[str, str | None] = {"start": EVT}


@pytest.fixture(autouse=True, params=[EVT, None], ids=["a start on record", "no start on record"])
def recorded(request):
    _recorded["start"] = request.param
    yield request.param
    _recorded["start"] = EVT


#: For a test about the start record itself.
on_record = pytest.mark.parametrize("recorded", [EVT], indirect=True, ids=["a start on record"])


def _db():
    from kiln.persistence import get_db

    return get_db()


def _start(adapter, file_name: str, event_id: str | None = "") -> str:
    """Open the print's row as a start does, under a yes that carries
    *event_id* (or under no yes at all); left out, the start on record."""
    event_id = _recorded["start"] if event_id == "" else event_id
    token = None
    if event_id:
        token = set_consent(PrintConsent(
            tool="start_print", file_name=file_name, printer_name=None, start_event_id=event_id,
        ))
    try:
        identity = hook.print_identity_at_start(adapter, {}, file_name)
        job_id = hook.open_pending_outcome(outcome_printer_name(adapter), file_name, identity=identity)
    finally:
        if token is not None:
            reset_consent(token)
    assert job_id
    return job_id


def _row() -> dict[str, Any]:
    rows = _db()._conn.execute(
        "SELECT * FROM print_outcomes WHERE COALESCE(start_event_id, '') = ?", (_recorded["start"] or "",)
    ).fetchall()
    assert len(rows) == 1, f"one row per start, found {len(rows)}"
    return dict(rows[0])


def _send(account) -> dict[str, Any] | None:
    """Run the courier now; the row it sent for the start, or ``None``.  It
    names the start on record, or none, and always carries the print's own id."""
    account.sent()
    outcome_courier.push_owed(db=_db())
    rows = account.sent()
    assert len(rows) <= 1, rows
    if not rows:
        return None
    assert rows[0].get("print_event_id") == _recorded["start"], rows[0]
    assert re.fullmatch(r"[0-9a-f]{32}", rows[0]["source_job_id"]), rows[0]
    return rows[0]


def _no_success_anywhere() -> None:
    words = [r[0] for r in _db()._conn.execute("SELECT outcome FROM print_outcomes").fetchall()]
    assert "success" not in words, words


def _assert_private(sent: dict[str, Any], *secrets: str) -> None:
    text = json.dumps(sent)
    for secret in secrets:
        assert secret not in text, f"{secret!r} left this computer"


# ---------------------------------------------------------------------------
# The adapters, each on a stand-in wire
# ---------------------------------------------------------------------------


def _bambu(monkeypatch):
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: None)
    adapter = BambuAdapter(host="192.0.2.20", access_code="00000000", serial="00M09A000000000")
    PrinterRegistry().register("garage", adapter)
    return adapter


def _frame(adapter, gcode_state: str, *, error: int = 0, layer: int | None = None,
           percent: int | None = None, job: str = "bracket") -> None:
    """One status message, as the printer sends it."""
    body: dict[str, Any] = {
        "command": "push_status",
        "gcode_state": gcode_state,
        "subtask_name": job,
        "gcode_file": f"/sdcard/{job}.3mf",
        "print_error": error,
    }
    if layer is not None:
        body["layer_num"] = layer
    if percent is not None:
        body["mc_percent"] = percent
    adapter._on_message(None, None, SimpleNamespace(payload=json.dumps({"print": body}).encode()))


class _Reply:
    ok = True
    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, body: Any) -> None:
        self._body = body
        self.text = json.dumps(body)
        self.content = self.text.encode()

    def json(self) -> Any:
        return self._body


class _Wire:
    """Stands in for an adapter's HTTP session: answers each path from a
    table the test edits, or refuses every connection while ``down``."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.down = False
        self.headers: dict[str, str] = {}

    def request(self, method: str, url: str, **kwargs: Any) -> _Reply:
        if self.down:
            raise requests.ConnectionError("no route to the printer")
        return _Reply(self.routes.get(urlparse(url).path, {}))


def _on_wire(adapter, name: str = "shop") -> _Wire:
    wire = _Wire()
    adapter._session = wire
    adapter._retries = 1
    PrinterRegistry().register(name, adapter)
    return wire


def _moonraker():
    from kiln.printers.moonraker import MoonrakerAdapter

    adapter = MoonrakerAdapter(host="http://192.0.2.30")
    wire = _on_wire(adapter)
    wire.routes["/printer/info"] = {"result": {"state": "ready"}}

    def say(state: str, *, file: str = "bracket.gcode", progress: float | None = 0.4) -> None:
        wire.routes["/printer/objects/query"] = {"result": {"status": {
            "print_stats": {"state": state, "filename": file, "print_duration": 600},
            "virtual_sdcard": {"progress": progress},
            "extruder": {}, "heater_bed": {},
        }}}

    return adapter, wire, say


def _prusalink():
    from kiln.printers.prusalink import PrusaLinkAdapter

    adapter = PrusaLinkAdapter(host="http://192.0.2.40", api_key="k")
    wire = _on_wire(adapter)

    def say(state: str, *, progress: float | None = 40.0, job: int | None = 7) -> None:
        wire.routes["/api/v1/status"] = {
            "printer": {"state": state},
            "job": {"id": job, "progress": progress} if job is not None else {},
        }

    return adapter, wire, say


def _octoprint():
    from kiln.printers.octoprint import OctoPrintAdapter

    adapter = OctoPrintAdapter(host="http://192.0.2.50", api_key="k")
    wire = _on_wire(adapter)

    def say(flags: dict[str, bool], *, completion: float | None = 40.0, file: str = "bracket.gcode") -> None:
        wire.routes["/api/printer"] = {"state": {"flags": flags}, "temperature": {}}
        wire.routes["/api/job"] = {"job": {"file": {"name": file}},
                                   "progress": {"completion": completion, "printTime": 600}}

    return adapter, wire, say


PRINTING = {"printing": True, "operational": True}
OPERATIONAL = {"ready": True, "operational": True}


class _Port:
    """Stands in for the serial port: answers each command the adapter
    writes with the lines the test set for it."""

    is_open = True
    timeout = 1.0

    def __init__(self) -> None:
        self.m27 = "Not SD printing"
        self._lines: list[bytes] = []

    def reset_input_buffer(self) -> None:
        self._lines = []

    def write(self, data: bytes) -> None:
        command = data.decode().strip()
        if command.startswith("M105"):
            self._lines = [b"ok T:210.0 /210.0 B:60.0 /60.0\n"]
        elif command.startswith("M27"):
            self._lines = [f"{self.m27}\n".encode(), b"ok\n"]
        else:
            self._lines = [b"ok\n"]

    def flush(self) -> None: ...

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def close(self) -> None: ...


def _usb(monkeypatch):
    import sys
    from types import ModuleType

    from kiln.printers.serial_adapter import SerialPrinterAdapter

    # The port below is the stand-in, so the serial library is never opened.
    if "serial" not in sys.modules:
        monkeypatch.setitem(sys.modules, "serial", ModuleType("serial"))
    monkeypatch.setattr(SerialPrinterAdapter, "connect", lambda self: None)
    adapter = SerialPrinterAdapter(port="/dev/null-printer")
    port = _Port()
    adapter._serial = port
    adapter._connected = True
    adapter._current_file = "bracket.gco"
    PrinterRegistry().register("bench-usb", adapter)
    return adapter, port


# ---------------------------------------------------------------------------
# Finished
# ---------------------------------------------------------------------------


def test_finished_on_a_bambu(monkeypatch, account):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "RUNNING", layer=12, percent=40)
    _frame(adapter, "FINISH", layer=80, percent=100)

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("success", "observed")
    assert row["reached_plastic"] == 1
    sent = _send(account)
    assert sent["ending"] == "success" and sent["reached_plastic"] is True
    _assert_private(sent, "garage", "bracket", "00M09A000000000", "192.0.2.20")


def test_finished_on_moonraker(account):
    adapter, _wire, say = _moonraker()
    _start(adapter, "bracket.gcode")
    say("printing")
    adapter.get_state()
    say("complete", progress=1.0)
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("success", "observed")
    sent = _send(account)
    assert sent["ending"] == "success"
    assert "version_id" not in sent, "a print of no kept version names no version"
    _assert_private(sent, "shop", "bracket", "192.0.2.30")


# ---------------------------------------------------------------------------
# Failed by a fault mid-print
# ---------------------------------------------------------------------------


@pytest.fixture
def ran_out(monkeypatch):
    monkeypatch.setattr("kiln._pro_fault_bridge.failure_mode_of", lambda *a, **k: "filament_runout")


def test_a_fault_mid_print_on_a_bambu_is_a_failure(monkeypatch, account, ran_out):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "RUNNING", layer=12, percent=40)
    _frame(adapter, "FAILED", error=NAMED_FAULT, layer=12, percent=40)

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("failed", "observed")
    assert row["failure_mode"] == "filament_runout" and row["print_error"] == NAMED_FAULT
    assert row["reached_plastic"] == 1
    sent = _send(account)
    assert (sent["ending"], sent["failure_mode"]) == ("failed", "filament_runout")
    assert sent["reached_plastic"] is True


def test_a_fault_showing_at_a_bare_idle_is_a_failure_not_unknown(monkeypatch, account, ran_out):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "RUNNING", layer=12, percent=40)
    _frame(adapter, "IDLE", error=NAMED_FAULT, layer=12, percent=40)

    row = _row()
    assert (row["outcome"], row["failure_mode"]) == ("failed", "filament_runout")
    assert _send(account)["ending"] == "failed"


def test_an_error_state_on_prusalink_is_a_failure(account):
    adapter, _wire, say = _prusalink()
    _start(adapter, "bracket.bgcode")
    say("PRINTING")
    adapter.get_state()
    say("ERROR")
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("failed", "observed")
    assert row["reached_plastic"] == 1
    sent = _send(account)
    assert sent["ending"] == "failed"


# ---------------------------------------------------------------------------
# Cancelled
# ---------------------------------------------------------------------------


def test_a_cancel_from_kiln_is_cancelled(account):
    adapter, _wire, say = _octoprint()
    _start(adapter, "bracket.gcode")
    say(PRINTING)
    adapter.get_state()
    hook.note_cancel_requested(adapter)
    say(OPERATIONAL)
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("cancelled", "observed")
    sent = _send(account)
    assert sent["ending"] == "cancelled"


def test_a_stop_at_the_printer_on_prusalink_is_cancelled(account):
    adapter, _wire, say = _prusalink()
    _start(adapter, "bracket.bgcode")
    say("PRINTING")
    adapter.get_state()
    say("STOPPED")
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("cancelled", "observed")
    assert _send(account)["ending"] == "cancelled"


def test_a_cancel_at_the_printer_on_moonraker_is_cancelled(account):
    adapter, _wire, say = _moonraker()
    _start(adapter, "bracket.gcode")
    say("printing")
    adapter.get_state()
    say("cancelled")
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("cancelled", "observed")
    sent = _send(account)
    assert sent["ending"] == "cancelled"


# ---------------------------------------------------------------------------
# Stopped before any plastic
# ---------------------------------------------------------------------------


def test_a_fault_in_the_start_routine_is_a_failure_before_plastic(monkeypatch, account):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "PREPARE", layer=0, percent=0)
    _frame(adapter, "FAILED", error=START_ROUTINE_FAULT, layer=0, percent=0)

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("failed", "observed")
    assert row["reached_plastic"] == 0
    sent = _send(account)
    assert sent["ending"] == "failed"
    assert sent["reached_plastic"] is False


def test_an_idle_out_of_the_start_routine_is_unknown_before_plastic(monkeypatch, account):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "PREPARE", layer=0, percent=0)
    _frame(adapter, "IDLE", layer=0, percent=0)

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("unknown", "inferred")
    assert row["reached_plastic"] == 0
    sent = _send(account)
    assert sent["ending"] == "unknown"
    assert sent["reached_plastic"] is False
    _no_success_anywhere()


# ---------------------------------------------------------------------------
# Power loss and a printer that drops off mid-print
# ---------------------------------------------------------------------------


def test_offline_mid_print_then_idle_is_unknown_until_the_person_says(account):
    adapter, wire, say = _moonraker()
    _start(adapter, "bracket.gcode")
    say("printing")
    adapter.get_state()
    wire.down = True
    adapter.get_state()
    assert _row()["outcome"] == "pending", "a printer that cannot be reached settles nothing"
    wire.down = False
    say("standby", file="", progress=0.0)
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("unknown", "inferred")
    first = _send(account)
    assert first["ending"] == "unknown"
    _no_success_anywhere()

    # The person says it was a power cut.
    from kiln.plugins.learning_tools import record_print_outcome

    said = record_print_outcome(job_id=row["job_id"], outcome="failed", failure_mode="power_loss")
    assert said.get("success") is True, said
    row = _row()
    assert (row["outcome"], row["failure_mode"], row["determined_by"]) == ("failed", "power_loss", "user_reported")
    again = _send(account)
    assert again is not None, "a surer word is sent again"
    assert (again["ending"], again["failure_mode"]) == ("failed", "power_loss")
    assert again["determined_by"] == "user_reported"
    assert again["source_job_id"] == first["source_job_id"]


def test_offline_mid_print_then_shown_finished_is_a_success(account):
    adapter, wire, say = _moonraker()
    _start(adapter, "bracket.gcode")
    say("printing")
    adapter.get_state()
    wire.down = True
    adapter.get_state()
    wire.down = False
    say("complete", progress=1.0)
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("success", "inferred")
    sent = _send(account)
    assert sent["ending"] == "success"


def test_the_watcher_gone_is_unknown_on_the_next_connection(account):
    adapter, _wire, say = _octoprint()
    _start(adapter, "bracket.gcode")
    say(PRINTING)
    adapter.get_state()

    # The process that watched is gone; a later one connects to an idle printer.
    hook._HOOK_STATE = hook._HookState()
    pm.reset_progress_observations()
    later, _wire2, say2 = _octoprint()
    say2(OPERATIONAL, completion=None, file="other.gcode")
    later.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("unknown", "inferred")
    sent = _send(account)
    assert sent["ending"] == "unknown"
    _no_success_anywhere()


# ---------------------------------------------------------------------------
# A bare idle names no ending
# ---------------------------------------------------------------------------


def test_a_bare_idle_on_octoprint_is_unknown_never_success(account):
    adapter, _wire, say = _octoprint()
    _start(adapter, "bracket.gcode")
    say(PRINTING, completion=40.0)
    adapter.get_state()
    say(OPERATIONAL, completion=40.0)
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("unknown", "inferred")
    assert row["reached_plastic"] == 1
    sent = _send(account)
    assert sent["ending"] == "unknown"
    _no_success_anywhere()


def test_a_bare_idle_on_usb_is_unknown_never_success(monkeypatch, account):
    adapter, port = _usb(monkeypatch)
    _start(adapter, "bracket.gco")
    port.m27 = "SD printing byte 400/1000"
    adapter.get_state()
    port.m27 = "Not SD printing"
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("unknown", "inferred")
    sent = _send(account)
    assert sent["ending"] == "unknown"
    _no_success_anywhere()


def test_an_idle_with_the_job_at_all_of_it_is_a_reasoned_success(account):
    adapter, _wire, say = _octoprint()
    _start(adapter, "bracket.gcode")
    say(PRINTING, completion=97.0)
    adapter.get_state()
    say(OPERATIONAL, completion=100.0)
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("success", "inferred")
    sent = _send(account)
    assert (sent["ending"], sent["determined_by"]) == ("success", "inferred")


def test_usb_names_a_finish_when_the_file_ran_out(monkeypatch, account):
    adapter, port = _usb(monkeypatch)
    _start(adapter, "bracket.gco")
    port.m27 = "SD printing byte 400/1000"
    adapter.get_state()
    port.m27 = "SD printing byte 1000/1000"
    adapter.get_state()

    row = _row()
    assert (row["outcome"], row["determined_by"]) == ("success", "observed")
    assert _send(account)["ending"] == "success"


# ---------------------------------------------------------------------------
# The key: which start an ending ends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("recorded", [None], indirect=True, ids=["no start on record"])
def test_a_start_with_no_record_sends_its_ending_and_names_no_start(monkeypatch, account):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "RUNNING", layer=12, percent=40)
    _frame(adapter, "FINISH", layer=80, percent=100)

    row = _row()
    assert (row["outcome"], row["start_event_id"]) == ("success", None)
    sent = _send(account)
    assert (sent["ending"], sent["determined_by"]) == ("success", "observed")
    assert "print_event_id" not in sent and "version_id" not in sent
    assert sent["source_job_id"] not in (row["job_id"], "bracket")
    _assert_private(sent, "garage", "bracket", "00M09A000000000", "192.0.2.20")
    assert _send(account) is None, "sent once"


def test_a_print_is_sent_when_it_ends_and_not_before(monkeypatch, account):
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf")
    _frame(adapter, "RUNNING", layer=12, percent=40)

    assert _row()["outcome"] == "pending"
    assert _send(account) is None
    _frame(adapter, "FINISH", layer=80, percent=100)
    assert _send(account)["ending"] == "success"


@on_record
def test_one_start_keys_one_row(monkeypatch):
    adapter = _bambu(monkeypatch)
    _start(adapter, "first.3mf")
    _start(adapter, "second.3mf")

    assert _row()["file_name"] == "first.3mf"


@on_record
def test_an_id_that_is_not_a_start_record_is_dropped(monkeypatch):
    for bad in ("evt_123", "EVT_0123456789ABCDEF", "evt_0123456789abcdef; drop", "auth_0123456789abcdef", 7, None):
        assert as_start_event_id(bad) == ""
    adapter = _bambu(monkeypatch)
    _start(adapter, "bracket.3mf", event_id="evt_not-an-id")
    held = _db()._conn.execute("SELECT start_event_id FROM print_outcomes").fetchall()
    assert [r[0] for r in held] == [None]


@on_record
def test_a_relayed_start_carries_the_servers_record_onto_its_yes():
    from kiln.bridge_client import _consent_from_authority

    block = {"kind": "approval", "id": "appr_1", "grantor": "account:acct_1", "event_id": EVT}
    consent = _consent_from_authority(block, file_name="", printer_name="garage")
    assert consent.start_event_id == EVT
    consent = _consent_from_authority({**block, "event_id": "evt_nope"}, file_name="", printer_name="garage")
    assert consent.start_event_id == ""


@on_record
def test_a_local_start_keeps_the_record_the_account_answered(monkeypatch):
    from kiln import bridge_client

    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "tok")
    answers = iter([
        (200, {"event": {"id": EVT}}),
        (200, {"event": {"id": "not-one"}}),
        (409, {"error": {"code": "nope"}}),
    ])
    monkeypatch.setattr(bridge_client, "_account_call", lambda *a, **k: next(answers))
    ask = {"authority_id": "appr_1", "kind": "approval", "file_sha256": "ab" * 32, "printer_name": "garage"}
    assert bridge_client.record_start(**ask) == EVT
    assert bridge_client.record_start(**ask) is True
    assert bridge_client.record_start(**ask) is False


@on_record
def test_an_older_database_gains_the_two_columns(tmp_path):
    import sqlite3

    from kiln.persistence import KilnDB

    path = tmp_path / "old.db"
    first = KilnDB(db_path=str(path))
    first.close()
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE print_outcomes DROP COLUMN start_event_id")
    raw.execute("ALTER TABLE print_outcomes DROP COLUMN reached_plastic")
    raw.commit()
    raw.close()

    upgraded = KilnDB(db_path=str(path))
    try:
        have = {r[1] for r in upgraded._conn.execute("PRAGMA table_info(print_outcomes)").fetchall()}
    finally:
        upgraded.close()
    assert {"start_event_id", "reached_plastic"} <= have
