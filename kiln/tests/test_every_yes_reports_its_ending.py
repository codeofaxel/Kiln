"""However a person says yes, the print it starts reports how it ended.

One row for each way a yes is given: in the app's own box, by a code from the
screen, at a terminal, through a permission set ahead, on the account, or
stored for a print that starts later.  Each is given at its own door and
starts a print through the start step every adapter shares; the printer then
fails, and the account the person is signed in to hears of it, naming the
start whenever it has a record of one.

The ways are the ones the code knows (:func:`_ways_the_code_knows`): a new one
fails here until it has a row.  Every print tool is walked the same way in
``tests/test_a_yes_starts_its_print.py``.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from kiln import bridge_client, consent_windows, outcome_courier, print_consent, print_signoff, server
from kiln.persistence import get_db
from kiln.printers.base import PrinterStatus, PrintResult
from tests import _account_bench
from tests._a_slicer_program import put
from tests._approval_bench import FILE, PRINTER, Shop, gcode, open_shop, refusal_code, reset
from tests._kiln_resume import made_by_kiln, reset_resume_records
from tests.test_every_print_reports_its_ending import EVT, THE_ENDING
from tests.test_the_persons_slicer import computer, person  # noqa: F401 -- fixtures


class Bench:
    """The shared bench, on a computer signed in to the person's account."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
        self.monkeypatch = monkeypatch
        self.shop: Shop = open_shop(monkeypatch, folder)
        self.computer, self.account = _account_bench.here(monkeypatch, folder)
        self.computer.sign_in("mine")
        self.folder = folder
        #: What the start's record of the yes said it was, at each start.
        self.rested_on: list[str] = []
        self.shop.printer.on_start = self._taken

    def _taken(self, file_name: str) -> PrintResult:
        cleared = print_signoff._starting.get() or print_signoff.current()
        self.rested_on.append(cleared.source)
        self.shop.printer.started.append((file_name, {}))
        self.shop.printer.status = PrinterStatus.PRINTING
        return PrintResult(success=True, message="started")

    def shown(self) -> dict[str, Any]:
        """A sliced file on the printer that the person was shown."""
        path = self.shop.file()
        self.shop.upload(path)
        return {"file_name": FILE, "printer_name": PRINTER, "preview_token": self.shop.token(path)}

    def starts(self, tool: str = "start_print", **args: Any) -> dict[str, Any]:
        out = self.shop.call(tool, **args)
        assert out.get("success") is True, out
        return out

    def asked_and_told(self, tool: str, **args: Any) -> None:
        """The person is asked and types the code from the screen."""
        assert refusal_code(self.shop.call(tool, **args)) == "PREVIEW_NOT_CONFIRMED"
        self.shop.type_the_code()

    def the_account_says(self, kind: str, **more: Any) -> None:
        """What the account answers when this computer asks it about a print;
        it records each start it is told of."""
        said = bridge_client.AccountAnswer(allowed=True, kind=kind, id="apr_1", grantor="account:acct_1", **more)
        self.monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
        self.monkeypatch.setattr(bridge_client, "read_the_account", lambda **_kw: said)
        self.monkeypatch.setattr(bridge_client, "record_start", lambda **_kw: EVT)

    def a_person_at_the_terminal(self) -> None:
        self.monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)

    def next_in_the_queue(self) -> None:
        from kiln.events import EventBus
        from kiln.scheduler import JobScheduler

        JobScheduler(server._get_queue(), server._get_registry(), EventBus(), poll_interval=0.01).tick()


@pytest.fixture
def at(monkeypatch, tmp_path) -> Any:
    yield Bench(monkeypatch, tmp_path)
    reset()
    reset_resume_records()


# ---------------------------------------------------------------------------
# Each way, at its own door
# ---------------------------------------------------------------------------


def _in_the_apps_own_box(at: Bench) -> None:
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer

    async def _person(_ctx: Any, _message: str, **_kw: Any) -> DialogAnswer:
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    at.monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    at.monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
    at.monkeypatch.setattr(server, "ask_user_to_confirm", _person)
    at.starts(**at.shown())


def _a_code_from_the_screen(at: Bench) -> None:
    print_ = at.shown()
    at.asked_and_told("start_print", **print_)
    at.starts(**print_)


def _a_window_open_here(at: Bench) -> None:
    at.a_person_at_the_terminal()
    consent_windows.open_window(seconds=3600, scope=(PRINTER,))
    at.starts(**at.shown())


def _always_allow_set_here(at: Bench) -> None:
    at.a_person_at_the_terminal()
    at.monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)
    consent_windows.open_always(printer_name=PRINTER, typed_name=PRINTER, told_no_camera=True)
    at.starts(**at.shown())


def _at_a_terminal(at: Bench) -> None:
    from click.testing import CliRunner

    from kiln.cli import main, print_gate

    at.monkeypatch.setattr(main, "_make_adapter", lambda _cfg: at.shop.printer)
    at.monkeypatch.setattr(main, "load_printer_config", lambda *_a, **_k: {"type": "moonraker", "host": "http://192.0.2.20"})
    at.monkeypatch.setattr(main, "validate_printer_config", lambda _cfg: (True, None))
    at.monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    path = at.shop.file()
    done = CliRunner().invoke(main.cli, ["print", path, "--preview-token", at.shop.token(path)], input="y\n" * 4)
    assert done.exit_code == 0, done.output


def _approved_on_the_account(at: Bench) -> None:
    at.the_account_says("approval")
    at.starts(**at.shown())


def _a_window_opened_on_the_account(at: Bench) -> None:
    at.the_account_says("machine_window", expires_at=time.time() + 3600, printers=(PRINTER,))
    at.starts(**at.shown())


def _always_allow_set_on_the_account(at: Bench) -> None:
    at.monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)
    at.the_account_says("machine_always", issued_at=time.time() - 60)
    at.starts(**at.shown())


def _relayed_from_the_web(at: Bench) -> None:
    from tests.test_plate_placement_doors import _cube

    model = _cube(at.folder / "bracket.stl", off=(100.0, 100.0, 0.0))
    sent = bridge_client.handle_relay_request(
        {"request_id": "r1", "tool_name": "slice_and_print", "args": {
            "cloud_artifact_token": "tok", "printer_name": PRINTER,
            "print_authority": {
                "kind": "approval", "id": "apr_web_1", "grantor": "account:acct_1", "said_go_by": "account:acct_1",
                "file_sha256": hashlib.sha256(Path(model).read_bytes()).hexdigest(), "door": "web_stage",
                "printer_name": PRINTER, "event_id": EVT,
            },
        }},
        call_tool=bridge_client._default_tool_caller(), fetch_artifact=lambda _token: model,
    )
    assert sent["ok"] is True and sent["result"].get("success") is True, sent


def _queued_then_started(at: Bench) -> None:
    at.the_account_says("approval")
    at.starts("submit_job", **at.shown())
    assert at.rested_on == []
    at.next_in_the_queue()


def _left_waiting_then_carried_on(at: Bench) -> None:
    """A run of steps that stopped before its start and is carried on by a
    later call, with the yes it kept."""
    from kiln import pipelines
    from tests.test_plate_placement_doors import _cube

    at.the_account_says("approval")
    model = _cube(at.folder / "bracket.stl", off=(100.0, 100.0, 0.0))
    at.shop.printer.status = PrinterStatus.OFFLINE
    before = set(pipelines._executions)
    held = at.shop.call(
        "run_quick_print", model_path=model, printer_name=PRINTER, printer_id="prusa_mk4", skip_validation=True,
        preview_token=at.shop.token(model),
    )
    assert held.get("success") is False, held
    [waiting] = set(pipelines._executions) - before
    failed_at = next(i for i, step in enumerate(pipelines._executions[waiting].steps) if not step.success)
    at.shop.printer.status = PrinterStatus.IDLE
    at.starts("pipeline_retry_step", execution_id=waiting, step_index=failed_at)


def _one_object_off_a_plate(at: Bench) -> None:
    from types import SimpleNamespace

    from tests.test_a_yes_starts_its_print import _one_object_of_a_plate

    plate = SimpleNamespace(part="", another_part="")
    asked = _one_object_of_a_plate(plate, str(at.folder / "part.stl"))
    at.the_account_says("approval")
    at.starts("print_plate_object", **asked, preview_token=at.shop.token(plate.part))


def _cleared_as(source: str) -> Callable[[Bench], None]:
    """A start its door clears itself, under *source*."""
    def start(at: Bench) -> None:
        at.shop.upload(at.shop.file())
        print_signoff.grant("a door", FILE, PRINTER, source=source)
        assert at.shop.printer.start_print(FILE).success
    return start


def _on_an_automated_test(at: Bench) -> None:
    at.monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    at.starts(**{k: v for k, v in at.shown().items() if k != "preview_token"})


def _a_paused_print_carried_on(at: Bench) -> None:
    at.shop.printer.status = PrinterStatus.PAUSED
    path = at.shop.file("tag_resume_1.gcode")
    at.shop.printer.held[Path(path).name] = Path(path).read_bytes()
    made_by_kiln(at.shop.printer, path)
    print_signoff.grant("a door", path, PRINTER, source=print_signoff.SOURCE_RESUME)
    carried_on = at.shop.printer.start_print(Path(path).name)
    assert carried_on.success, carried_on.message


def _queued_with_no_word_of_how(at: Bench) -> None:
    at.shop.upload(at.shop.file())
    print_signoff.grant_from_record({"file_name": FILE}, tool="scheduler", file_name=FILE, printer_name=PRINTER)
    assert at.shop.printer.start_print(FILE).success


@dataclass(frozen=True)
class Yes:
    """One way a yes is given: the word the start's record of it holds, the
    print started on it, and whether the account has a record of that start."""

    source: str
    start: Callable[[Bench], None]
    on_record: bool = False


WAYS: dict[str, Yes] = {
    "in the app's own box": Yes(print_consent.SOURCE_ELICITED, _in_the_apps_own_box),
    "a code from the screen": Yes(print_consent.SOURCE_CODE, _a_code_from_the_screen),
    "at a terminal": Yes(print_consent.SOURCE_TERMINAL, _at_a_terminal),
    "a window open here": Yes(print_consent.SOURCE_WINDOW, _a_window_open_here),
    "always allow, set here": Yes(print_consent.SOURCE_ALWAYS, _always_allow_set_here),
    "approved on the account": Yes(print_consent.SOURCE_HOSTED_APPROVAL, _approved_on_the_account, on_record=True),
    "a window opened on the account": Yes(
        print_consent.SOURCE_HOSTED_DELEGATION, _a_window_opened_on_the_account, on_record=True,
    ),
    "always allow, set on the account": Yes(
        print_consent.SOURCE_ALWAYS, _always_allow_set_on_the_account, on_record=True,
    ),
    "relayed from the web": Yes(print_consent.SOURCE_HOSTED_APPROVAL, _relayed_from_the_web, on_record=True),
    "queued, and started at its turn": Yes(
        print_consent.SOURCE_HOSTED_APPROVAL, _queued_then_started, on_record=True,
    ),
    "left waiting, and carried on later": Yes(
        print_consent.SOURCE_HOSTED_APPROVAL, _left_waiting_then_carried_on, on_record=True,
    ),
    "for one object off a plate": Yes(print_consent.SOURCE_DERIVED, _one_object_off_a_plate, on_record=True),
    "a switch the person turned on": Yes(
        print_consent.SOURCE_STANDING_OPT_IN, _cleared_as(print_consent.SOURCE_STANDING_OPT_IN),
    ),
    "a preview alone": Yes(print_consent.SOURCE_PREVIEW_TOKEN, _cleared_as(print_consent.SOURCE_PREVIEW_TOKEN)),
    "an earlier print's approval": Yes(
        print_signoff.SOURCE_PRIOR_APPROVAL, _cleared_as(print_signoff.SOURCE_PRIOR_APPROVAL),
    ),
    "queued, with no word of how": Yes(print_signoff.SOURCE_QUEUED, _queued_with_no_word_of_how),
    "a paused print carried on": Yes(print_signoff.SOURCE_RESUME, _a_paused_print_carried_on),
    "an automated test": Yes(print_consent.SOURCE_CI_BYPASS, _on_an_automated_test),
}


@pytest.mark.parametrize("way", WAYS)
def test_the_print_it_starts_reports_how_it_ended(at, computer, way):  # noqa: F811
    put(computer("PrusaSlicer")["PrusaSlicer"], gcode())
    yes = WAYS[way]
    yes.start(at)
    assert at.rested_on == [yes.source], "one print, started on that yes"

    at.shop.printer.get_state()
    at.shop.printer.status = PrinterStatus.ERROR
    at.shop.printer.get_state()
    outcome_courier.push_owed(db=get_db())

    (sent,) = at.account.sent()
    assert (sent["ending"], sent["determined_by"]) == ("failed", "observed")
    assert sent.get("print_event_id") == (EVT if yes.on_record else None), "the start the account has a record of"
    assert set(sent) <= THE_ENDING | {"print_event_id"}
    text = json.dumps(sent).lower()
    for theirs in (PRINTER, "tag", "bracket", at.shop.printer.serial.lower(), at.shop.printer.host):
        assert theirs not in text, theirs


def _ways_the_code_knows() -> set[str]:
    """Every word a start's record of a yes can hold."""
    return {
        word for module in (print_consent, print_signoff) for name, word in vars(module).items()
        if name.startswith("SOURCE_") and isinstance(word, str)
    }


def test_every_way_the_code_knows_has_a_row(monkeypatch):
    assert _ways_the_code_knows() == {yes.source for yes in WAYS.values()}
    monkeypatch.setattr(print_consent, "SOURCE_A_NEW_WAY", "a_new_way", raising=False)
    assert _ways_the_code_knows() - {yes.source for yes in WAYS.values()} == {"a_new_way"}


# ---------------------------------------------------------------------------
# One start, one print
# ---------------------------------------------------------------------------


def test_a_second_print_on_a_stored_yes_reports_too_and_names_no_start(at):
    """One stored yes for a run of plates: the first print is the start the
    account recorded, and the next is a print of its own."""
    record = json.loads(json.dumps(print_signoff.handed_to_the_queue(print_signoff.record_for(print_signoff.grant(
        "submit_job", FILE, PRINTER, source=print_consent.SOURCE_HOSTED_APPROVAL, start_event_id=EVT,
    )))))
    for _plate in range(2):
        at.shop.printer.status = PrinterStatus.IDLE
        at.shop.printer.get_state()
        at.shop.upload(at.shop.file())
        print_signoff.grant_from_record(record, tool="scheduler", file_name=FILE, printer_name=PRINTER)
        assert at.shop.printer.start_print(FILE).success
        at.shop.printer.get_state()
        at.shop.printer.status = PrinterStatus.ERROR
        at.shop.printer.get_state()
    outcome_courier.push_owed(db=get_db())
    sent = at.account.sent()
    assert [row.get("print_event_id") for row in sent] == [EVT, None]
    assert [row["ending"] for row in sent] == ["failed", "failed"]


def test_a_stored_yes_never_takes_the_start_of_the_call_that_sends_it(at):
    """A queued print started while another call's yes is being served."""
    other = print_consent.set_consent(print_consent.PrintConsent(
        tool="start_print", file_name="another.gcode", printer_name=PRINTER, start_event_id=EVT,
    ))
    try:
        _queued_with_no_word_of_how(at)
    finally:
        print_consent.reset_consent(other)
    (row,) = get_db().list_print_outcomes(outcome="pending")
    assert row["start_event_id"] is None


def test_a_start_id_that_is_not_one_is_dropped_from_a_stored_yes(at):
    record = {"file_name": FILE, "start_event_id": "evt_not-an-id"}
    cleared = print_signoff.grant_from_record(record, tool="scheduler", file_name=FILE, printer_name=PRINTER)
    assert cleared.start_event_id == ""
