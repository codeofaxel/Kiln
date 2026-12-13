"""The closing line for a person with no printer, on an install without kiln-pro.

Kiln's servers decide whether a make's reply closes with the line, and they
need one fact only this install has: whether it has a printer set up.  Every
served ask says so as a yes or a no (``X-Kiln-Printers-Here``), and nothing
else about the printer goes with it.  A model made here joins its goal on
Kiln's servers; when their answer carries the line, the make's own reply
carries it too, as sent.

The servers are stood in at the network (``urllib.request.urlopen``), so the
real served door builds the request, and the make runs through the MCP
dispatch a person's agent calls.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys

import pytest

import kiln.server as srv
from kiln import make_words, served_public
from kiln.api_device import PRINTERS_HERE_HEADER, PRINTERS_HERE_NONE, PRINTERS_HERE_SOME
from kiln.front_door import GOAL_NOTES, SAVED_GOAL_KEY
from kiln.tiers_and_terms import MAIL_OFFER_KEY, MAIL_OFFER_LINE

_OFFER = {"say": MAIL_OFFER_LINE, "agent_hint": "Close your reply with `say`, as written, once."}


@pytest.fixture(autouse=True)
def _a_fresh_session():
    served_public._reset_for_tests()
    make_words._reset_for_tests()
    yield
    served_public._reset_for_tests()
    make_words._reset_for_tests()


@pytest.fixture
def plain_install(monkeypatch):
    for name in [n for n in sys.modules if n == "kiln_pro" or n.startswith("kiln_pro.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)


class _Registry:
    """The real registry, but holding *names*."""

    def __init__(self, real, names):
        self._real = real
        self._names = list(names)

    def list_names(self):
        return list(self._names)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def printers(monkeypatch):
    """Set which printers this install has: *names* in the registry, none
    named for the process, none saved in the config file."""
    import kiln.cli.config as config

    real = srv._get_registry()

    def install(names=()):
        monkeypatch.setattr(srv, "_get_registry", lambda: _Registry(real, names))
        monkeypatch.setattr(srv, "_PRINTER_HOST", "")
        monkeypatch.setattr(config, "list_printers", lambda **_k: [])

    return install


def _opened(**extra) -> dict:
    block = {
        "brief_id": "session-1", "joined": True, "opened": True, "version": 1,
        "version_id": "shade",
        "note": GOAL_NOTES["opened"].format(brief_id="session-1", version=1),
    }
    return {"status": "success", "message": "ok", SAVED_GOAL_KEY: block, **extra}


@pytest.fixture
def network(monkeypatch):
    """Kiln's servers at the network: every request's URL and headers are
    recorded, and each is answered with *answer*."""
    import urllib.request

    def install(answer: dict):
        seen: list[dict] = []

        class _Reply:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self):
                return json.dumps(answer).encode()

        def urlopen(req, timeout=None):
            seen.append({"url": req.full_url, "headers": {k.lower(): v for k, v in req.header_items()}})
            return _Reply()

        monkeypatch.setattr(srv, "_served_bearer", lambda: ("bearer", None))
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        return seen

    return install


def _compile(code: str) -> dict:
    out = asyncio.run(
        srv.mcp._tool_manager.call_tool("compile_scad", {"scad_code": code}, context=None, convert_result=False)
    )
    out = next(x for x in out if isinstance(x, dict)) if isinstance(out, list) else out
    assert out.get("success") is True, out
    return out


_SHADE = "module shade() { cylinder(h = 30, d1 = 40, d2 = 60); }\nshade();"


# ---------------------------------------------------------------------------
# The served door says whether a printer is set up, and nothing more
# ---------------------------------------------------------------------------


def test_a_served_ask_from_an_install_with_no_printer_says_none(network, printers):
    seen = network({"success": True})
    printers(())
    srv._pro_api_call("design_session", verb="start", idea="a lamp shade")
    assert seen and seen[-1]["headers"][PRINTERS_HERE_HEADER.lower()] == PRINTERS_HERE_NONE


def test_a_served_ask_from_an_install_with_a_printer_says_some_and_names_none(network, printers):
    seen = network({"success": True})
    printers(("bambu-a1-in-the-garage",))
    srv._pro_api_call("design_session", verb="start", idea="a lamp shade")
    headers = seen[-1]["headers"]
    assert headers[PRINTERS_HERE_HEADER.lower()] == PRINTERS_HERE_SOME
    assert "garage" not in json.dumps(headers), "the yes or no carries no printer's name"


def test_a_printer_saved_in_the_config_file_counts(network, printers, monkeypatch):
    import kiln.cli.config as config

    seen = network({"success": True})
    printers(())
    monkeypatch.setattr(config, "list_printers", lambda **_k: [{"name": "voron", "type": "moonraker"}])
    srv._pro_api_call("design_session", verb="start", idea="a lamp shade")
    assert seen[-1]["headers"][PRINTERS_HERE_HEADER.lower()] == PRINTERS_HERE_SOME


def test_an_unreadable_registry_sends_no_answer_at_all(network, monkeypatch):
    seen = network({"success": True})

    def broken():
        raise RuntimeError("registry not ready")

    monkeypatch.setattr(srv, "_get_registry", broken)
    srv._pro_api_call("design_session", verb="start", idea="a lamp shade")
    assert PRINTERS_HERE_HEADER.lower() not in seen[-1]["headers"], "never a guess"


# ---------------------------------------------------------------------------
# A make here carries the line its goal's answer closes with
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("openscad") is None, reason="OpenSCAD not installed")
def test_a_make_through_the_dispatch_carries_the_line_its_goal_sent(plain_install, network, printers):
    seen = network(_opened(**{MAIL_OFFER_KEY: dict(_OFFER)}))
    printers(())
    out = _compile(_SHADE)
    joins = [s for s in seen if s["url"].endswith("/api/tools/design_session")]
    assert len(joins) == 1, seen
    assert joins[0]["headers"][PRINTERS_HERE_HEADER.lower()] == PRINTERS_HERE_NONE
    assert out[SAVED_GOAL_KEY]["brief_id"] == "session-1"
    assert out[MAIL_OFFER_KEY] == _OFFER
    assert out[MAIL_OFFER_KEY]["say"] == (
        "Want this mailed to you? I can get a price. Or we can pair a 3D printer and make it right now."
    )


@pytest.mark.skipif(shutil.which("openscad") is None, reason="OpenSCAD not installed")
def test_a_make_whose_goal_sent_no_line_carries_none(plain_install, network, printers):
    network(_opened())
    printers(("a1",))
    out = _compile(_SHADE)
    assert out[SAVED_GOAL_KEY]["brief_id"] == "session-1"
    assert MAIL_OFFER_KEY not in out


@pytest.mark.skipif(shutil.which("openscad") is None, reason="OpenSCAD not installed")
def test_a_line_without_words_is_not_carried(plain_install, network, printers):
    network(_opened(**{MAIL_OFFER_KEY: {"say": "", "agent_hint": "x"}}))
    printers(())
    out = _compile(_SHADE)
    assert MAIL_OFFER_KEY not in out
