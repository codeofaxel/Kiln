"""A Kiln below the version Kiln's servers require says so first, once.

The servers name the version they require in two answers: the account check
this install makes when it starts, and their refusal of a tool.  Either one
is kept for a day, the session's first result carries "Kiln X is required.
Update now?" and one line of why, and a reconnect within the day is not told
again.  Nothing is said unless the servers said it: offline, signed out or
unanswered, the first result is left as it was.  An ask this install makes
on its own that the servers refused for its version is not sent again in the
session.  A Kiln whose copy on disk is already the required version, while
the one running is not, restarts itself onto it, and is told that a restart
finishes it only when it cannot.

Through the real served door (``kiln.server._pro_api_call``) against a
loopback server answering the way Kiln's servers do.
"""

from __future__ import annotations

import json
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from kiln import update_nudge, version_check

REASON = "Kiln 1.6.1 keeps your printer listed on the web"
FLOOR_BODY = {
    "success": False,
    "error": "Kiln 1.6.1 is required to continue (you're on 1.6.0): ask your AI app to update Kiln.",
    "code": "UPDATE_REQUIRED",
    "upgrade": {"state": "required", "current": "1.6.0", "target": "1.6.1", "blocking": True,
                "headline": "Kiln 1.6.1 is required to continue.", "reason": REASON},
}


class _Result:
    """A tool result as the lowlevel handler hands it to the attach path."""

    def __init__(self, structured=None, is_error=False):
        self.structuredContent = structured
        self.isError = is_error
        self.content = []


class _Floor:
    """A loopback server that refuses every tool for this install's version."""

    def __init__(self, status: int = 426, body: dict[str, Any] | None = None) -> None:
        hits: list[str] = []
        answer = json.dumps(body or FLOOR_BODY).encode()

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - the stdlib's name
                hits.append(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_args):
                pass

        self.hits = hits
        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture(autouse=True)
def _session(tmp_path, monkeypatch):
    import kiln.server as srv

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.delenv("KILN_OFFLINE", raising=False)
    monkeypatch.setattr(srv, "_served_bearer", lambda: ("signed-in-account", None))
    monkeypatch.setattr(srv, "_FLOOR_REFUSED_ASKS", {})
    monkeypatch.setattr(version_check, "_current_version", lambda: "1.6.0")
    monkeypatch.setattr(version_check, "installed_version", lambda: "1.6.0")
    monkeypatch.setattr(version_check, "check_for_update", lambda *a, **k: None)
    monkeypatch.setattr("kiln.daily_stats.record_update_nudge", lambda stage: None)
    from kiln import update_restart

    update_nudge._reset_for_tests()
    update_restart._reset_for_tests()
    yield
    update_nudge._reset_for_tests()
    update_restart._reset_for_tests()


@pytest.fixture
def floor(monkeypatch):
    server = _Floor()
    monkeypatch.setenv("KILN_API_URL", f"http://127.0.0.1:{server.port}")
    yield server
    server.close()


def _ask(tool: str = "recommend_adhesive", *, by_user: bool = True) -> dict:
    import kiln.server as srv

    return srv._pro_api_call(tool, _asked_by_user=by_user, material_a="PLA", material_b="PETG")


def _first_result(answer: Any) -> dict | None:
    result = _Result(structured=dict(answer) if isinstance(answer, dict) else {"success": True},
                     is_error=isinstance(answer, dict) and answer.get("success") is False)
    update_nudge._attach(result, None, "recommend_adhesive")
    return (result.structuredContent or {}).get(update_nudge.RESULT_KEY)


def test_the_first_refusal_is_said_as_a_required_update_first(floor):
    answer = _ask()

    block = _first_result(answer)

    assert block is not None, "the first result carries nothing about the update"
    assert block["required"] is True
    assert block["say"] == "Kiln 1.6.1 is required. Update now?"
    assert block["why"] == REASON + "."
    assert block["action"] == "upgrade_kiln"
    assert "restart" in block["note"]


def test_a_reconnect_within_the_day_is_not_told_again(floor):
    assert _first_result(_ask()) is not None

    update_nudge._reset_for_tests()  # a new session: a reconnect
    assert _first_result({"success": True}) is None


def test_the_account_check_names_the_floor_before_any_refusal(monkeypatch):
    from kiln import account_plan

    class _Answer:
        status_code = 200

        def json(self):
            return {"success": True, "tier": "free",
                    "update": {"blocking": True, "target": "1.6.1", "current": "1.6.0", "reason": REASON}}

    monkeypatch.setattr("kiln.auth_session.resolve_session_bearer",
                        lambda: types.SimpleNamespace(token="signed-in-account"))
    monkeypatch.setattr("requests.get", lambda *a, **k: _Answer())

    assert account_plan._ask_account() is not None
    block = _first_result({"success": True, "designs": []})

    assert block and block["say"] == "Kiln 1.6.1 is required. Update now?"


def test_a_server_that_requires_nothing_ends_the_requirement(floor):
    _ask()
    version_check.note_server_verdict(None)

    assert version_check.required_update() is None
    assert _first_result({"success": True}) is None


def test_offline_says_nothing_about_an_update(monkeypatch):
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setenv("KILN_API_URL", f"http://127.0.0.1:{port}")  # nothing listens

    answer = _ask()

    assert answer.get("why") in ("offline", "unanswered"), answer
    assert version_check.required_update() is None
    assert _first_result(answer) is None


def test_an_ask_nobody_made_is_not_sent_again_once_refused(floor):
    first = _ask(by_user=False)
    again = _ask(by_user=False)

    assert len(floor.hits) == 1, floor.hits
    assert again == first
    _ask(by_user=True)  # a person's ask always goes
    assert len(floor.hits) == 2


def test_updated_but_not_restarted_restarts_itself(floor, monkeypatch):
    import kiln.server as srv
    from kiln import update_restart

    restarts: list = []
    monkeypatch.setattr(srv, "_schedule_restart", lambda **kw: restarts.append(kw) or {})
    update_restart._reset_for_tests()
    update_restart.mark_serving()
    _ask()
    monkeypatch.setattr(version_check, "installed_version", lambda: "1.6.1")

    block = _first_result({"success": True})
    update_restart._reset_for_tests()

    assert block and block["restarting"] == "now", block
    assert block["say"] == "Kiln is restarting now to finish updating to Kiln 1.6.1; it will be back in a few seconds."
    assert len(restarts) == 1


def test_updated_but_unable_to_restart_hears_only_the_restart(floor, monkeypatch):
    _ask()
    monkeypatch.setattr(version_check, "installed_version", lambda: "1.6.1")

    block = _first_result({"success": True})  # not the MCP server an AI app started

    assert block == {
        "required": True, "restart_only": True, "current": "1.6.0", "latest": "1.6.1",
        "restarting": False,
        "say": "Restart Kiln once to finish updating to Kiln 1.6.1.",
        "note": update_nudge._RESTART_NOTE,
    }


def test_running_the_required_version_hears_nothing(floor, monkeypatch):
    _ask()
    monkeypatch.setattr(version_check, "_current_version", lambda: "1.6.1")

    assert _first_result({"success": True}) is None


def test_the_shared_hosted_server_keeps_none_of_it(floor, monkeypatch):
    import kiln.server as srv

    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")

    _ask(by_user=False)
    version_check.note_server_verdict(FLOOR_BODY["upgrade"])

    assert version_check._load_required() is None
    assert srv._FLOOR_REFUSED_ASKS == {}
