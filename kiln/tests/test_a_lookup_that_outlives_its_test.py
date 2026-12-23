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


def test_a_short_job_is_finished_before_the_next_test_starts():
    from .conftest import _finish_short_jobs

    done: list[str] = []
    job = threading.Thread(target=lambda: (time.sleep(0.2), done.append("done")), name="kiln-update-check", daemon=True)
    job.start()
    _finish_short_jobs()
    assert done == ["done"] and not job.is_alive()
