"""A print's own row keeps which AI app asked for it.

Decided as the print starts, by the process that starts it, and carried to the
person's account with the print's ending, whichever Kiln on the computer sends
that.  A print no app asked for says how it started instead, and one nobody
can speak for says nothing: no app is ever credited with a print by being
connected while it happened.

Each print here is started at its own door, on the bench
``tests/test_every_yes_reports_its_ending.py`` uses.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import InitializeRequestParams

from kiln import agent_host, bridge_client, outcome_courier, print_asked_from, server, surface
from kiln.persistence import get_db
from kiln.printers.base import PrinterStatus
from tests import _account_bench
from tests._a_slicer_program import put
from tests._approval_bench import FILE, PRINTER, gcode, reset
from tests._kiln_resume import reset_resume_records
from tests.test_every_print_reports_its_ending import EVT
from tests.test_every_yes_reports_its_ending import Bench, _at_a_terminal
from tests.test_folder_watcher_waits_like_the_queue import _once, watcher  # noqa: F401 -- a fixture
from tests.test_the_persons_slicer import computer, person  # noqa: F401 -- fixtures


@pytest.fixture
def at(monkeypatch, tmp_path) -> Any:
    for name in (agent_host.APP_ENV, "KILN_SURFACE", "CLAUDE_CODE_ENTRYPOINT",
                 *(marker for marker, _app in agent_host._SHELL_MARKERS)):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(surface, "process_started", agent_host.time.monotonic())
    surface.reset_surface()
    agent_host.reset_recorded()
    yield Bench(monkeypatch, tmp_path)
    agent_host.reset_recorded()
    surface.reset_surface()
    reset()
    reset_resume_records()


def _driven_by(name: str) -> None:
    """This process is the Kiln the app called *name* runs."""
    agent_host.reset_recorded()
    surface.set_surface("mcp")
    params = {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": name, "version": "1.0.0"},
    }
    agent_host.record_once(SimpleNamespace(), SimpleNamespace(session=SimpleNamespace(
        client_params=InitializeRequestParams.model_validate(params)
    )))


def _a_terminal_command() -> None:
    agent_host.reset_recorded()
    surface.set_surface("cli")


def _row() -> dict[str, Any]:
    (row,) = get_db().list_print_outcomes(include_all=True)
    return row


def _ends(at: Bench) -> None:
    at.shop.printer.get_state()
    at.shop.printer.status = PrinterStatus.ERROR
    at.shop.printer.get_state()


def _sent(at: Bench) -> list[dict[str, Any]]:
    outcome_courier.push_owed(db=get_db())
    return at.account.sent()


def _relayed(at: Bench, computer: Any, **says: Any) -> None:  # noqa: F811
    """Kiln's servers send this computer a print, with what their record of
    the start says.  The print is sliced here, by the stand-in slicer
    *computer* is given, so it needs none installed."""
    from tests.test_plate_placement_doors import _cube

    put(computer("PrusaSlicer")["PrusaSlicer"], gcode())
    model = _cube(at.folder / "bracket.stl", off=(100.0, 100.0, 0.0))
    sent = bridge_client.handle_relay_request(
        {"request_id": "r1", "tool_name": "slice_and_print", "args": {
            "cloud_artifact_token": "tok", "printer_name": PRINTER,
            "print_authority": {
                "kind": "approval", "id": "apr_web_1", "grantor": "account:acct_1", "said_go_by": "account:acct_1",
                "file_sha256": hashlib.sha256(Path(model).read_bytes()).hexdigest(), "door": "web_stage",
                "printer_name": PRINTER, "event_id": EVT, **says,
            },
        }},
        call_tool=bridge_client._default_tool_caller(), fetch_artifact=lambda _token: model,
    )
    assert sent["ok"] is True and sent["result"].get("success") is True, sent


# ---------------------------------------------------------------------------
# An app asked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "word"), [
    ("codex-mcp-client", "codex"), ("gemini-cli-mcp-client", "gemini"), ("An App Of Dana's", "other"),
])
def test_a_print_started_by_a_connected_app(at, name, word):
    _driven_by(name)
    at.the_account_says("approval")
    at.starts(**at.shown())
    assert _row()["asked_from"] == word
    _ends(at)
    (sent,) = _sent(at)
    assert sent["agent_app"] == word and sent["print_event_id"] == EVT


def test_a_print_asked_for_in_a_chat_names_the_chats_app_and_never_the_bridge(at, computer):  # noqa: F811
    """The bridge was itself switched on by Claude Code in a terminal, which
    did not ask for this print."""
    _a_terminal_command()
    at.monkeypatch.setenv("CLAUDECODE", "1")
    assert agent_host.connected_app() == "claude-code"
    _relayed(at, computer, asking_app="gemini")
    assert _row()["asked_from"] == "gemini"
    _ends(at)
    assert [row["agent_app"] for row in _sent(at)] == ["gemini"]
    assert print_asked_from.now() == "claude-code", "only for as long as the relayed call ran"


@pytest.mark.parametrize("said", [{}, {"asking_app": "Dana's phone"}, {"asking_app": 7}])
def test_a_relayed_print_that_names_no_app_names_nobody(at, computer, said):  # noqa: F811
    _a_terminal_command()
    at.monkeypatch.setenv("CLAUDECODE", "1")
    _relayed(at, computer, **said)
    assert _row()["asked_from"] is None
    _ends(at)
    (sent,) = _sent(at)
    assert "agent_app" not in sent and sent["print_event_id"] == EVT


def test_a_command_an_app_typed_is_that_apps(at):
    _a_terminal_command()
    at.monkeypatch.setenv("CODEX_THREAD_ID", "t-1")
    _at_a_terminal(at)
    assert _row()["asked_from"] == "codex"


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


def test_a_queued_print_is_the_app_that_queued_its(at):
    """Not the app whose Kiln happens to run the queue."""
    _driven_by("codex-mcp-client")
    at.the_account_says("approval")
    at.starts("submit_job", **at.shown())
    _driven_by("claude-ai")
    at.next_in_the_queue()
    assert _row()["asked_from"] == "codex"
    _ends(at)
    assert [row["agent_app"] for row in _sent(at)] == ["codex"]


def test_a_queued_print_nobody_put_their_name_to_is_the_queues(at):
    """Queued with no app connected; an app is connected by the time it
    starts."""
    at.the_account_says("approval")
    at.starts("submit_job", **at.shown())
    _driven_by("claude-ai")
    at.next_in_the_queue()
    assert _row()["asked_from"] == print_asked_from.QUEUE
    _ends(at)
    (sent,) = _sent(at)
    assert "agent_app" not in sent


def test_the_plate_after_a_plate_is_the_same_persons(at):
    """Copies that did not fit are queued by the queue itself, for whoever
    asked for the first of them."""
    from kiln.events import EventBus
    from kiln.queue import PrintQueue
    from kiln.scheduler import JobScheduler

    _driven_by("claude-ai")
    queue = PrintQueue(db_path=str(at.folder / "line.db"))
    line = JobScheduler(queue, server._get_registry(), EventBus(), poll_interval=0.01)
    for kept, word in (("codex", "codex"), (None, print_asked_from.QUEUE)):
        first = SimpleNamespace(
            id="j", file_name=FILE, printer_name=PRINTER, priority=0,
            metadata={"fill": {"copies": 4}, **({"asked_from": kept} if kept else {})},
        )
        before = {job.id for job in queue.list_jobs()}
        line._queue_rest(first, 2)
        (rest,) = [job for job in queue.list_jobs() if job.id not in before]
        assert print_asked_from.of_job(rest) == word


# ---------------------------------------------------------------------------
# No app asked
# ---------------------------------------------------------------------------


def test_a_persons_own_command_says_so(at):
    _a_terminal_command()
    _at_a_terminal(at)
    assert _row()["asked_from"] == print_asked_from.TERMINAL
    _ends(at)
    assert all("agent_app" not in row for row in _sent(at))


@pytest.mark.parametrize("why", ["a service Kiln started", "still running long after", "two apps' markers"])
def test_a_command_nobody_can_speak_for_says_nothing(at, why):
    _a_terminal_command()
    if why == "a service Kiln started":
        at.monkeypatch.setenv(agent_host.APP_ENV, agent_host.NO_APP)
    elif why == "still running long after":
        at.monkeypatch.setattr(
            surface, "process_started", agent_host.time.monotonic() - agent_host._SHELL_WORD_S - 60.0,
        )
    else:
        at.monkeypatch.setenv("CODEX_THREAD_ID", "t-1")
        at.monkeypatch.setenv("GEMINI_CLI", "1")
    assert print_asked_from.now() == ""


def test_a_print_started_on_kilns_page_says_so(at, computer):  # noqa: F811
    _relayed(at, computer, on_the_page=True)
    assert _row()["asked_from"] == print_asked_from.KILN_PAGE
    _ends(at)
    assert "agent_app" not in _sent(at)[0]


def test_a_file_dropped_in_a_watched_folder_is_the_folders(watcher):  # noqa: F811
    """Codex typed the command that began the watching; nobody asks as a file
    lands."""
    printer, folder = watcher
    said: list[str] = []
    started = printer.start_print.return_value
    printer.start_print.side_effect = lambda *_a, **_kw: said.append(print_asked_from.now()) or started
    assert len(_once(folder)["dispatched"]) == 1
    assert said == [print_asked_from.WATCHED_FOLDER]


@pytest.mark.parametrize("claimed", [{}, {"asked_from": "codex"}])
def test_a_print_started_at_the_printer_is_no_apps(at, claimed):
    """Kiln sees it run and end while an app is connected."""
    _driven_by("codex-mcp-client")
    get_db().save_print_outcome({
        "job_id": "theirs", "printer_name": PRINTER, "file_name": "theirs.gcode", "outcome": "failed",
        "determined_by": "observed", "agent_id": "auto", **claimed,
    })
    assert _row()["asked_from"] == print_asked_from.NOT_STARTED_HERE


def test_an_app_that_gives_no_name_is_not_known(at):
    _driven_by("")
    at.the_account_says("approval")
    at.starts(**at.shown())
    assert _row()["asked_from"] is None


# ---------------------------------------------------------------------------
# Whoever carries the ending
# ---------------------------------------------------------------------------


def test_the_ending_another_apps_kiln_sends_keeps_the_app_that_asked(at):
    """Codex starts it, and Claude's Kiln, open on the same computer, sees it
    end, records it and sends it: that request says Claude, and the print
    says Codex."""
    from kiln import api_device

    _driven_by("codex-mcp-client")
    at.the_account_says("approval")
    at.starts(**at.shown())
    _driven_by("claude-ai")
    _ends(at)
    get_db().save_print_outcome({
        "job_id": _row()["job_id"], "printer_name": PRINTER, "outcome": "success", "determined_by": "user_reported",
        "asked_from": "claude-desktop",
    })
    said_by: list[str] = []
    real = api_device.client_headers

    def headers(*args: Any, **kwargs: Any) -> dict[str, str]:
        out = real(*args, **kwargs)
        said_by.append(out.get(api_device.AGENT_APP_HEADER, ""))
        return out

    at.monkeypatch.setattr(api_device, "client_headers", headers)
    at.monkeypatch.setattr("kiln.history_courier.client_headers", headers, raising=False)
    (sent,) = _sent(at)
    assert sent["ending"] == "success" and sent["agent_app"] == "codex"
    assert "claude-desktop" in said_by, "the request itself names the app that sends it"


def test_the_app_is_sent_for_a_print_whose_yes_never_left_the_computer(at):
    """Kiln's servers have no record of its start, and hear of it as it ends."""
    _driven_by("codex-mcp-client")
    path = at.shop.file()
    at.shop.upload(path)
    at.monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    at.starts(file_name=FILE, printer_name=PRINTER)
    assert _row()["asked_from"] == "codex" and not _row()["start_event_id"]
    _ends(at)
    (sent,) = _sent(at)
    assert sent["agent_app"] == "codex" and "print_event_id" not in sent


# ---------------------------------------------------------------------------
# Servers that do not keep the app yet
# ---------------------------------------------------------------------------


def _servers_keep_the_app(at: Bench) -> None:
    import httpx

    real = _account_bench.Account._act

    def act(account: Any, path: str, whose: str, json: Any) -> httpx.Response:
        answered = real(account, path, whose, json)
        if path == _account_bench.PUSH and any("agent_app" in row for row in json["rows"]):
            return httpx.Response(200, json={**answered.json(), "asking_app": "kept"})
        return answered

    at.monkeypatch.setattr(_account_bench.Account, "_act", act)


def test_a_print_sent_before_the_servers_kept_the_app_goes_up_once_more(at):
    _driven_by("codex-mcp-client")
    at.the_account_says("approval")
    at.starts(**at.shown())
    _ends(at)
    (first,) = _sent(at)
    assert first["agent_app"] == "codex"
    assert _sent(at) == [], "taken by servers that say nothing of the app: not sent over and over"

    _servers_keep_the_app(at)
    at.monkeypatch.setattr(bridge_client, "record_start", lambda **_kw: "evt_00000000000000bb")
    at.shop.printer.status = PrinterStatus.IDLE
    at.shop.printer.get_state()
    from kiln import plate_state

    plate_state.mark_clear(at.shop.printer, "test")
    at.starts(**at.shown())
    _ends(at)
    (second,) = _sent(at)
    assert second["source_job_id"] != first["source_job_id"]
    (again,) = _sent(at)
    assert again["source_job_id"] == first["source_job_id"] and again["agent_app"] == "codex"
    assert again["ending"] == first["ending"]
    assert _sent(at) == [], "once"
