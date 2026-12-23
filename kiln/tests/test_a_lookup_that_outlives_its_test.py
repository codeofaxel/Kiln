"""A background lookup still running when its test ends does not reach the network."""

from __future__ import annotations

import threading
import time
import urllib.request

import pytest

from kiln import version_check
from kiln.printers import bambu_hms_text


def test_with_its_tests_stub_undone_it_still_asks_nobody(monkeypatch):
    monkeypatch.undo()  # what the end of a test does
    asked: list[object] = []

    def _network(request, *_a, **_k):
        asked.append(request)
        raise OSError("no network in a test")

    with pytest.MonkeyPatch.context() as here:
        here.setattr(urllib.request, "urlopen", _network)
        assert bambu_hms_text._fetch_table("331") is None
        assert version_check._fetch_latest_from_pypi() is None
    assert asked == []


@pytest.mark.parametrize("name", ["kiln-update-check", "anything-else"])
def test_what_a_test_started_is_finished_before_the_next_one_starts(name):
    from .conftest import _finish_what_the_test_started

    done: list[str] = []
    job = threading.Thread(target=lambda: (time.sleep(0.2), done.append("done")), name=name, daemon=True)
    job.start()
    _finish_what_the_test_started()
    assert done == ["done"] and not job.is_alive()


def test_one_that_runs_until_it_is_stopped_holds_nothing_up():
    from .conftest import _finish_what_the_test_started

    stop = threading.Event()
    job = threading.Thread(target=stop.wait, name="runs-on", daemon=True)
    job.start()
    try:
        began = time.monotonic()
        _finish_what_the_test_started(others_at_most=0.1)
        assert job.is_alive() and time.monotonic() - began < 1.5
    finally:
        stop.set()
