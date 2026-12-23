"""One app is told one thing about Kiln's live panel, whichever tool answers it.

``monitor_print`` says a panel is attached to its answer in an app that says it
draws panels.  The report the wait hands over in that app, with no panel up, says
none is open and asks for ``monitor_print``, which draws one.  Only an app that
draws no panels is told it shows none.

Run over a real connection that says of itself what an app says, through the real
wait on Kiln's own server; the printer and the report's words are stand-ins.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest import mock

import pytest

pytest.importorskip("mcp.client.extension")

from mcp import Client  # noqa: E402
from mcp.client import advertise  # noqa: E402

from kiln import local_monitor, local_stage, report_clock, server, watch_plan  # noqa: E402
from kiln.mcp_compat import FastMCP, result_structured_content  # noqa: E402
from kiln.printers.base import JobProgress, PrinterCapabilities, PrinterState, PrinterStatus  # noqa: E402

REPORT = "Print Status — 14% complete\n- Layer: 5 / 40\nCamera: /tmp/kiln_monitor_abc123def456.jpg\nComments: none."
SAYS_IT_DRAWS_PANELS = advertise(local_stage.MCP_APPS_EXTENSION_ID, {"mimeTypes": ["text/html;profile=mcp-app"]})


@pytest.fixture(autouse=True)
def _no_panel_seen_yet(monkeypatch: pytest.MonkeyPatch):
    """No panel document read and no panel polling, and no limit on calls."""
    from kiln.server import _tool_limiter

    monkeypatch.setattr(_tool_limiter, "check", lambda *a, **kw: None)
    monkeypatch.delenv(local_monitor._OPT_OUT_ENV, raising=False)
    local_monitor._reset_for_tests()
    local_stage._reset_for_tests()
    yield
    local_monitor._reset_for_tests()
    local_stage._reset_for_tests()


def _call(mcp: Any, tool: str, args: dict[str, Any], *, draws_panels: bool, mode: str = "legacy") -> Any:
    """*tool*'s answer to an app that connects and says whether it draws panels."""

    async def go() -> Any:
        says = [SAYS_IT_DRAWS_PANELS] if draws_panels else None
        async with Client(mcp, extensions=says, mode=mode) as app:
            return await app.call_tool(tool, args)

    return asyncio.run(go())


def _the_wait(**app: Any) -> dict[str, Any]:
    """What the wait answers an app when a report is due and no panel is up."""
    printer = mock.MagicMock()
    printer.name, printer.serial = "bench", "ONE-ANSWER"
    printer.capabilities = PrinterCapabilities(can_snapshot=False)
    printer.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PRINTING)
    printer.get_job.return_value = JobProgress(completion=14.0, file_name="part.3mf")
    report_clock._reset_for_tests()
    report_clock.begin(printer, watch_plan.build_watch_plan())
    with (
        mock.patch("kiln.server._get_adapter", return_value=printer),
        mock.patch("kiln.hardware_stops.observe", return_value=None),
        mock.patch("kiln.server.monitor_print", return_value=REPORT),
    ):
        answer = _call(server.mcp, "await_print_completion", {"timeout": 5, "poll_interval": 1}, **app)
    out = json.loads(answer.content[0].text)
    assert out["outcome"] == "report_due", out
    return out


def _monitor_print(monkeypatch: pytest.MonkeyPatch, **app: Any) -> str:
    """What ``monitor_print``'s own answer says of the panel in an app."""
    mcp = FastMCP("panel")

    @mcp.tool(name="monitor_print")
    def monitor_print(printer_name: str | None = None) -> str:
        """One-shot print status report."""
        return REPORT

    monkeypatch.setattr(local_monitor, "compose_local_payload", lambda **_: {"kind": "kiln.monitor.v1"})
    assert local_monitor.install(mcp)["hook"]
    return result_structured_content(_call(mcp, "monitor_print", {}, **app))["live_monitor"]["panel"]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_an_app_that_draws_panels_and_has_none_up_is_asked_to_open_one(mode: str) -> None:
    out = _the_wait(draws_panels=True, mode=mode)
    assert out["live_monitor"]["panel"] == "closed"
    assert local_monitor.LIVE_MONITOR_LINES["closed"] in out["report"]
    assert "does not show Kiln's live panel" not in out["report"]
    assert "monitor_print(" in out["next"]


def test_each_app_is_answered_by_what_it_said_of_itself() -> None:
    """One server, one app after another: what one said is never said of the next."""
    for draws, panel in ((False, "none"), (True, "closed"), (False, "none")):
        out = _the_wait(draws_panels=draws)
        assert out["live_monitor"]["panel"] == panel, draws
        assert ("monitor_print(" in out["next"]) is draws
    # A call with no app on the other end, as from a terminal.
    assert local_monitor.carried_report(REPORT, None)[1]["panel"] == "none"


def test_monitor_print_and_the_wait_never_disagree_about_an_app(monkeypatch: pytest.MonkeyPatch) -> None:
    said = {
        draws: (_monitor_print(monkeypatch, draws_panels=draws), _the_wait(draws_panels=draws)["live_monitor"]["panel"])
        for draws in (True, False)
    }
    assert said == {True: ("attached", "closed"), False: ("none", "none")}


def test_with_the_panel_switched_off_there_is_none_to_open(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _the_wait(draws_panels=True)["live_monitor"]["panel"] == "closed"
    monkeypatch.setenv(local_monitor._OPT_OUT_ENV, "1")
    out = _the_wait(draws_panels=True)
    assert out["live_monitor"]["panel"] == "none" and "monitor_print(" not in out["next"]
