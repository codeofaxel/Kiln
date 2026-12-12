"""Capturing the firmware code locally is only half of what it was for.

A single machine cannot characterize a fault (which models, which firmware,
or what predicts it), so the code has to reach the shared corpus.
``sync_community_print`` builds its wire body from a fixed list of named
fields, so the code must be one of them.  Contributions go through the Kiln
API, and the server writes the columns it has.

Cancelled prints contribute nothing: ``translate_outcome`` refuses them
because they carry no verdict on the settings, and a cancel's code stays on
the local row.
"""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any
from unittest import mock

import pytest

_Z_HOMING_FAILED = 50348044  # 0x0300400C


@pytest.fixture(autouse=True)
def _opt_in(monkeypatch):
    """Exercise the wire function against a mocked urllib, as its own suite does."""
    monkeypatch.setenv("KILN_COMMUNITY_OPT_IN", "true")
    monkeypatch.setenv("KILN_COMMUNITY_TEST_SEND", "1")


class _FakeResp:
    status = 201

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(message: str) -> urllib.error.HTTPError:
    """A PostgREST rejection, with the body it really returns."""
    payload = json.dumps({"code": "PGRST204", "message": message}).encode()
    return urllib.error.HTTPError(
        "https://example.invalid", 400, "Bad Request", {},  # type: ignore[arg-type]
        io.BytesIO(payload),
    )


def _sender(*, fail_first_with: str | None = None):
    """Capture every body POSTed; optionally reject the first attempt."""
    bodies: list[dict[str, Any]] = []

    def fake_urlopen(req, *a, **k):
        bodies.append(json.loads(req.data.decode())["record"])
        if fail_first_with is not None and len(bodies) == 1:
            raise _http_error(fail_first_with)
        return _FakeResp()

    return bodies, fake_urlopen


def _record(**over: Any) -> dict[str, Any]:
    base = {
        "geometric_signature": "sig-abc",
        "geometric_signature_v2": "v2:1234567890abcdef",
        "printer_model": "bambu_a1",
        "material": "PLA",
        "outcome": "failed",
        "print_error": _Z_HOMING_FAILED,
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# The code actually leaves the machine
# ---------------------------------------------------------------------------


def test_the_code_reaches_the_wire():
    """The code leaves the outbox in the body ``sync_community_print`` sends.

    ``sync_community_print`` names every field it sends.
    """
    from kiln import community_sync

    bodies, fake = _sender()
    with mock.patch("urllib.request.urlopen", fake):
        assert community_sync.sync_community_print(_record()) is True

    assert bodies[0]["print_error"] == _Z_HOMING_FAILED
    # And the fields it always carried are untouched.
    assert bodies[0]["outcome"] == "failed"
    assert "geometric_signature_v2" not in bodies[0]


def test_a_print_with_no_code_ships_no_column():
    """Absent means absent — not a zero standing in for one.

    A corpus counting 0 as a fault would report one on every clean print.
    """
    from kiln import community_sync

    bodies, fake = _sender()
    with mock.patch("urllib.request.urlopen", fake):
        community_sync.sync_community_print(_record(print_error=0))

    assert "print_error" not in bodies[0]


# ---------------------------------------------------------------------------
# A refusal is about the row
# ---------------------------------------------------------------------------


def test_a_rejection_with_a_real_cause_is_not_retried_forever():
    """A row with nothing optional left to drop fails rather than looping."""
    from kiln import community_sync

    bodies, fake = _sender(fail_first_with="permission denied for table")
    with mock.patch("urllib.request.urlopen", fake):
        ok = community_sync.sync_community_print(
            {"geometric_signature": "sig-abc", "outcome": "failed"}
        )

    assert ok is False
    assert len(bodies) == 1


# ---------------------------------------------------------------------------
# The contribution door, and the vocabulary it must NOT loosen
# ---------------------------------------------------------------------------


def test_the_door_normalizes_the_code_once():
    """Owned by the door, like the outcome word and the model name.

    Two spellings of one code would count one fault as two, which is the
    whole failure mode ``canonical_printer_model`` already exists to stop.
    """
    from kiln import community_outbox

    sent: list[dict[str, Any]] = []
    with mock.patch.object(
        community_outbox, "contribute",
        lambda key, record, **k: sent.append(record) or {"queued": True},
    ):
        # The person reports the part failed; the printer's code rides along.
        community_outbox.contribute_print_outcome(
            outcome="failed",
            geometric_signature="sig-abc",
            print_error="50348044",          # a digit string is still a code
            determined_by="user_reported",
        )
        community_outbox.contribute_print_outcome(
            outcome="failed",
            geometric_signature="sig-def",
            print_error=0,                   # no fault to name
            determined_by="user_reported",
        )

    assert sent[0]["print_error"] == _Z_HOMING_FAILED
    assert "print_error" not in sent[1]


def test_a_cancelled_print_still_contributes_nothing():
    """A cancel says nothing about whether the settings were good, so it is
    not contributed, even with a code; the code stays on the local row.
    """
    from kiln import community_outbox

    out = community_outbox.contribute_print_outcome(
        outcome="cancelled",
        geometric_signature="sig-abc",
        print_error=_Z_HOMING_FAILED,
    )
    assert out == {"contributed": False, "reason": "non_quality_outcome"}


@pytest.mark.parametrize(
    ("module", "symbol"),
    [
        ("kiln.plugins.learning_tools", "record_print_outcome"),
        ("kiln.community_autofire", "contribute_resolved_outcome"),
        ("kiln.auto_record_hook", "reconcile_pending_outcomes"),
    ],
)
def test_every_federating_door_passes_the_code(module, symbol):
    """Pinned by source, because what regresses here is an argument going missing.

    A door that federates an outcome without its code is invisible from the
    corpus — the print is there, counted, simply never carrying the one
    field a fleet would group it by.
    """
    import importlib
    import inspect

    mod = importlib.import_module(module)
    fn = getattr(mod, symbol)
    source = inspect.getsource(getattr(fn, "fn", getattr(fn, "callback", fn)))

    assert "print_error=" in source, (
        f"{module}.{symbol} federates an outcome without carrying its "
        "firmware code"
    )
