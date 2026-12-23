"""Kiln keeps a Bambu printer line's fault sentences and asks only on a miss.

The list on disk is used however old it is.  Bambu's list is asked for only
when the printer reports a fault code the list Kiln holds has no sentence
for (or Kiln holds no list at all and a fault is reported), at most once a
day per printer line, counted on disk so a restart does not reset it, and a
failed ask counts as that day's try.  The two off switches still stop it.

Bambu's site is never contacted: the module's own fetch is replaced by a
stand-in that counts each ask, or ``urllib.request.urlopen`` is replaced to
read the request Kiln would send.  A "restart" forgets everything the
module holds in memory and keeps what is on disk, as a new program would.
"""

from __future__ import annotations

import importlib.util
import json
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import paho.mqtt.client as mqtt
import pytest

HOST = "192.0.2.10"
ACCESS_CODE = "12345678"
SERIAL = "039TEST34567890"
DEVICE_TYPE = "039"
DAY = 24 * 3600

#: A code on the list, and the sentence the list gives it.  302022657 == 0x12008001.
KNOWN_ERROR = 0x12008001
KNOWN_CODE = "1200-8001"
KNOWN_SENTENCE = (
    "Cutting the filament failed. Please check to see if the cutter is "
    "stuck. Refer to the Assistant for solutions."
)
KNOWN_HMS = {"attr": 0x12008000, "code": 0x00020001}
KNOWN_HMS_SENTENCE = "AMS lite slot 1 filament may be tangled or stuck."

#: Codes no list here has a sentence for.
UNKNOWN_ERROR = 0x0C008099
UNKNOWN_CODE = "0C00-8099"
UNKNOWN_HMS = {"attr": 0x07008000, "code": 0x00020099}
UNKNOWN_SENTENCE = "The heated bed's sensor reads out of range."


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class _Vendor:
    """Stands in for Bambu's site: counts each ask and gives one answer."""

    def __init__(
        self,
        *,
        device_error: dict[str, str] | None = None,
        device_hms: dict[str, str] | None = None,
        fails: bool = False,
    ) -> None:
        self.asked: list[str] = []
        self._device_error = dict(device_error or {})
        self._device_hms = dict(device_hms or {})
        self._fails = fails

    def __call__(self, device_type: str) -> dict[str, Any] | None:
        self.asked.append(device_type)
        if self._fails:
            return None
        return {
            "device_type": device_type,
            "ver": 1,
            "fetched_at": time.time(),
            "device_error": dict(self._device_error),
            "device_hms": dict(self._device_hms),
        }


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The module's disk folder, moved to this test's own temporary folder."""
    from kiln.printers import bambu_hms_text

    where = tmp_path / "bambu_hms"
    monkeypatch.setattr(bambu_hms_text, "_cache_dir", lambda: where)
    monkeypatch.delenv("KILN_OFFLINE", raising=False)
    monkeypatch.delenv("KILN_NO_BAMBU_HMS_TEXT", raising=False)
    bambu_hms_text._reset_for_tests()
    yield where
    _settle()
    bambu_hms_text._reset_for_tests()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """A wall clock the test moves by hand."""
    from kiln.printers import bambu_hms_text

    now = {"t": time.time()}
    monkeypatch.setattr(bambu_hms_text, "_now", lambda: now["t"], raising=False)
    return now


def _use(monkeypatch: pytest.MonkeyPatch, vendor: _Vendor) -> _Vendor:
    from kiln.printers import bambu_hms_text

    monkeypatch.setattr(bambu_hms_text, "_fetch_table", vendor)
    return vendor


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A Bambu adapter with a mocked-connected MQTT client."""
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    a = BambuAdapter(host=HOST, access_code=ACCESS_CODE, serial=SERIAL, timeout=2)
    a._mqtt_connected.set()
    a._connected = True
    a._mqtt_client = mock.MagicMock()
    publish_result = mock.MagicMock()
    publish_result.wait_for_publish = mock.MagicMock()
    publish_result.rc = mqtt.MQTT_ERR_SUCCESS
    a._mqtt_client.publish.return_value = publish_result
    a._confirm_window_s = 0.0
    return a


def _push(adapter: Any, **fields: Any) -> None:
    """Feed *fields* in as a real ``push_status`` message."""
    msg = mock.MagicMock()
    msg.payload = json.dumps({"print": {"command": "push_status", **fields}}).encode()
    adapter._on_message(adapter._mqtt_client, None, msg)


def _settle() -> None:
    """Wait for every background ask and fault notice to finish."""
    for t in threading.enumerate():
        if t.name.startswith("kiln-bambu-hms-text-") or t.name == "kiln-fault-notice":
            t.join(5.0)


def _reads(adapter: Any, times: int = 10) -> Any:
    state = None
    for _ in range(times):
        state = adapter.get_state()
    _settle()
    return state


def _restart() -> None:
    """Forget what the module holds in memory; keep what is on disk."""
    from kiln.printers import bambu_hms_text

    _settle()
    bambu_hms_text._reset_for_tests()


def _seed(
    *,
    device_error: dict[str, str] | None = None,
    device_hms: dict[str, str] | None = None,
    age_seconds: float = 0.0,
) -> Path:
    """Put a list on disk where the lookup keeps it."""
    from kiln.printers import bambu_hms_text

    path = bambu_hms_text._cache_path(DEVICE_TYPE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "device_type": DEVICE_TYPE,
                "ver": 202609171044,
                "fetched_at": time.time() - age_seconds,
                "device_error": dict(device_error or {}),
                "device_hms": dict(device_hms or {}),
            }
        )
    )
    bambu_hms_text._reset_for_tests()
    return path


def _files(where: Path) -> list[str]:
    if not where.exists():
        return []
    return sorted(p.name for p in where.iterdir())


# ---------------------------------------------------------------------------
# No fault, no ask
# ---------------------------------------------------------------------------


class TestNoFaultNoAsk:
    @pytest.mark.parametrize("list_on_disk", [False, True], ids=["no-list", "month-old-list"])
    def test_healthy_reads_ask_for_nothing_across_a_restart(
        self,
        adapter: Any,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        list_on_disk: bool,
    ) -> None:
        vendor = _use(monkeypatch, _Vendor(device_error={"12008001": KNOWN_SENTENCE}))
        if list_on_disk:
            _seed(device_error={"12008001": KNOWN_SENTENCE}, age_seconds=30 * DAY)
        before = _files(folder)

        _push(adapter, gcode_state="IDLE", print_error=0, hms=[])
        _reads(adapter, 25)
        _restart()
        _push(adapter, gcode_state="RUNNING", print_error=0, hms=[])
        _reads(adapter, 25)

        assert vendor.asked == []
        # Nothing was written either: no list, no note of an ask.
        assert _files(folder) == before


# ---------------------------------------------------------------------------
# A code the list knows: words, and no ask, however old the list is
# ---------------------------------------------------------------------------


class TestAKnownCode:
    def test_a_month_old_list_gives_the_words_and_asks_for_nothing(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vendor = _use(
            monkeypatch,
            _Vendor(
                device_error={"12008001": KNOWN_SENTENCE},
                device_hms={"1200800000020001": KNOWN_HMS_SENTENCE},
            ),
        )
        _seed(
            device_error={"12008001": KNOWN_SENTENCE},
            device_hms={"1200800000020001": KNOWN_HMS_SENTENCE},
            age_seconds=30 * DAY,
        )

        _push(adapter, gcode_state="PAUSE", print_error=KNOWN_ERROR, hms=[KNOWN_HMS])
        state = _reads(adapter, 10)
        _restart()
        after_restart = _reads(adapter, 10)

        for seen in (state, after_restart):
            by_code = {f["code"]: f for f in seen.faults}
            assert by_code[KNOWN_CODE]["screen_text"] == KNOWN_SENTENCE
            assert by_code["1200-8000-0002-0001"]["screen_text"] == KNOWN_HMS_SENTENCE
        assert vendor.asked == []

    def test_the_notice_and_the_filament_result_use_the_old_list_without_asking(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The two doors that speak once, not on every read."""
        from kiln.printers.base import FilamentOpPlan

        vendor = _use(monkeypatch, _Vendor(device_error={"12008001": KNOWN_SENTENCE}))
        _seed(device_error={"12008001": KNOWN_SENTENCE}, age_seconds=30 * DAY)
        published: list[Any] = []
        bus = mock.MagicMock()
        bus.publish.side_effect = published.append

        with mock.patch("kiln.server._get_event_bus", return_value=bus):
            _push(adapter, gcode_state="IDLE", print_error=0)
            _push(adapter, gcode_state="PAUSE", print_error=KNOWN_ERROR)
            _settle()
        plan = FilamentOpPlan(action="unload", temperature=220.0, temperature_source="test")
        result = adapter._fault_result(plan, {("1200_8001", "print_error")}, stage="cut")
        _settle()

        assert published and published[0].data["screen_text"] == KNOWN_SENTENCE
        assert result.details["screen_text"] == KNOWN_SENTENCE
        assert vendor.asked == []


# ---------------------------------------------------------------------------
# A code the list does not know: one ask a day
# ---------------------------------------------------------------------------


class TestAnUnknownCode:
    def test_one_ask_then_none_that_day_even_after_a_restart(
        self,
        adapter: Any,
        folder: Path,
        clock: dict[str, float],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A fresh list without the code still asks once; the new list still
        lacks it, so nothing more is asked that day, for that code or another."""
        vendor = _use(monkeypatch, _Vendor(device_error={"12008001": KNOWN_SENTENCE}))
        _seed(device_error={"12008001": KNOWN_SENTENCE})

        _push(adapter, gcode_state="PAUSE", print_error=UNKNOWN_ERROR)
        state = _reads(adapter, 10)
        assert vendor.asked == [DEVICE_TYPE]
        # Still Kiln's own reading beside the code: never a bare code.
        assert state.faults[0]["code"] == UNKNOWN_CODE
        assert state.faults[0]["reading"]

        _restart()
        clock["t"] += 6 * 3600
        _reads(adapter, 10)
        _push(adapter, gcode_state="PAUSE", print_error=UNKNOWN_ERROR, hms=[UNKNOWN_HMS])
        _reads(adapter, 10)

        assert vendor.asked == [DEVICE_TYPE]

    def test_a_failed_ask_is_that_days_try(
        self,
        adapter: Any,
        folder: Path,
        clock: dict[str, float],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vendor = _use(monkeypatch, _Vendor(fails=True))

        _push(adapter, gcode_state="PAUSE", print_error=KNOWN_ERROR)
        _reads(adapter, 10)
        assert vendor.asked == [DEVICE_TYPE]

        # Minutes, then hours, then a restart late the same day: no retry.
        clock["t"] += 5 * 60
        _reads(adapter, 10)
        clock["t"] += 3 * 3600
        _reads(adapter, 10)
        _restart()
        clock["t"] += 19 * 3600
        _reads(adapter, 10)

        assert vendor.asked == [DEVICE_TYPE]

    def test_the_next_day_allows_one_more_ask(
        self,
        adapter: Any,
        folder: Path,
        clock: dict[str, float],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        vendor = _use(monkeypatch, _Vendor(fails=True))
        first = clock["t"]

        _push(adapter, gcode_state="PAUSE", print_error=KNOWN_ERROR)
        _reads(adapter, 5)
        _restart()
        clock["t"] = first + 12 * 3600
        _reads(adapter, 5)
        assert vendor.asked == [DEVICE_TYPE]

        clock["t"] = first + DAY + 1
        _reads(adapter, 5)
        assert vendor.asked == [DEVICE_TYPE, DEVICE_TYPE]

        _restart()
        clock["t"] += 60
        _reads(adapter, 5)
        assert vendor.asked == [DEVICE_TYPE, DEVICE_TYPE]

    def test_the_note_on_disk_holds_only_when_kiln_last_asked(
        self,
        adapter: Any,
        folder: Path,
        clock: dict[str, float],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One small note beside where the list is kept, and nothing in it but a time."""
        from kiln.printers import bambu_hms_text

        _use(monkeypatch, _Vendor(fails=True))

        _push(adapter, gcode_state="PAUSE", print_error=KNOWN_ERROR)
        _reads(adapter, 3)

        names = _files(folder)
        assert len(names) == 1, names
        note = folder / names[0]
        assert note.parent == bambu_hms_text._cache_path(DEVICE_TYPE).parent
        assert json.loads(note.read_text()) == {"asked_at": clock["t"]}


# ---------------------------------------------------------------------------
# The first fault on a fresh install
# ---------------------------------------------------------------------------


class TestTheFirstFaultOnAFreshInstall:
    def test_kilns_reading_first_then_the_screen_words_on_the_next_read(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No list yet and healthy reads ask nothing.  The first fault asks in
        the background: that read carries the code and Kiln's own reading but
        not the screen's sentence; the read after the answer lands carries it.
        The stand-in answers only once the first read is taken, so a busy
        machine cannot let the answer land first."""
        gate = threading.Event()
        vendor = _use(monkeypatch, _HeldVendor(gate, device_error={"12008001": KNOWN_SENTENCE}))

        _push(adapter, gcode_state="RUNNING", print_error=0, hms=[])
        _reads(adapter, 10)
        assert vendor.asked == []

        try:
            _push(adapter, gcode_state="PAUSE", print_error=KNOWN_ERROR)
            first = adapter.get_state()
        finally:
            gate.set()
        assert first.faults[0]["code"] == KNOWN_CODE
        assert first.faults[0]["reading"]
        assert first.fault_note and KNOWN_CODE in first.fault_note
        assert "screen_text" not in first.faults[0]

        _settle()
        second = adapter.get_state()
        assert second.faults[0]["screen_text"] == KNOWN_SENTENCE
        assert vendor.asked == [DEVICE_TYPE]


# ---------------------------------------------------------------------------
# The off switches, the request, and never raising
# ---------------------------------------------------------------------------


class TestSwitchesRequestAndSafety:
    @pytest.mark.parametrize("var", ["KILN_OFFLINE", "KILN_NO_BAMBU_HMS_TEXT"])
    def test_either_switch_asks_for_nothing_and_writes_nothing(
        self,
        adapter: Any,
        folder: Path,
        clock: dict[str, float],
        monkeypatch: pytest.MonkeyPatch,
        var: str,
    ) -> None:
        vendor = _use(monkeypatch, _Vendor(device_error={"12008001": KNOWN_SENTENCE}))
        monkeypatch.setenv(var, "1")

        _push(adapter, gcode_state="PAUSE", print_error=UNKNOWN_ERROR, hms=[UNKNOWN_HMS])
        _reads(adapter, 10)
        _restart()
        clock["t"] += 2 * DAY
        _reads(adapter, 10)

        assert vendor.asked == []
        assert _files(folder) == []

    def test_the_request_is_unchanged(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The address names the language and the three-character printer
        line; the headers are the two it always sent; there is no body."""
        from kiln.printers import bambu_hms_text
        from kiln.version_check import PACKAGE_NAME, _current_version

        # The suite replaces the fetch; load an untouched copy of the module
        # so the real request is built.
        spec = importlib.util.spec_from_file_location(
            "_bambu_hms_text_unreplaced", bambu_hms_text.__file__
        )
        assert spec is not None and spec.loader is not None
        untouched = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(untouched)
        monkeypatch.setattr(bambu_hms_text, "_fetch_table", untouched._fetch_table)

        body = {
            "result": 0,
            "ver": 7,
            "data": {
                "device_error": {"en": [{"ecode": "0C008099", "intro": "A new sentence."}]},
                "device_hms": {"en": []},
            },
        }
        sent: list[tuple[Any, Any]] = []

        class _Answer:
            status = 200

            def read(self) -> bytes:
                return json.dumps(body).encode()

            def __enter__(self) -> _Answer:
                return self

            def __exit__(self, *exc: Any) -> bool:
                return False

        def _urlopen(req: Any, timeout: Any = None) -> _Answer:
            sent.append((req, timeout))
            return _Answer()

        monkeypatch.setattr(urllib.request, "urlopen", _urlopen)

        assert bambu_hms_text.lookup_screen_text(
            UNKNOWN_CODE, device_type=DEVICE_TYPE, kind="print_error"
        ) is None
        _settle()

        to_bambu = [(r, t) for r, t in sent if "bambulab" in r.full_url]
        assert len(to_bambu) == 1
        req, timeout = to_bambu[0]
        assert req.full_url == "https://e.bambulab.com/query.php?lang=en&d=039"
        assert req.get_method() == "GET"
        assert req.data is None
        assert dict(req.header_items()) == {
            "Accept": "application/json",
            "User-agent": f"{PACKAGE_NAME}/{_current_version()}",
        }
        assert timeout == 8.0
        # And the answer is used on the next read.
        found = bambu_hms_text.lookup_screen_text(
            UNKNOWN_CODE, device_type=DEVICE_TYPE, kind="print_error"
        )
        assert found is not None and found[0] == "A new sentence."

    def test_a_lookup_never_raises_when_no_thread_can_start(
        self, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiln.printers import bambu_hms_text

        vendor = _use(monkeypatch, _Vendor(fails=True))
        real_thread = threading.Thread

        class _NoAskThread(real_thread):  # type: ignore[misc,valid-type]
            def start(self) -> None:
                if self.name.startswith("kiln-bambu-hms-text-"):
                    raise RuntimeError("can't start new thread")
                super().start()

        monkeypatch.setattr(threading, "Thread", _NoAskThread)
        assert bambu_hms_text.lookup_screen_text(
            KNOWN_CODE, device_type=DEVICE_TYPE, kind="print_error"
        ) is None
        assert vendor.asked == []

        # The ask that could not start did not use up the day's try.
        monkeypatch.setattr(threading, "Thread", real_thread)
        bambu_hms_text.lookup_screen_text(
            KNOWN_CODE, device_type=DEVICE_TYPE, kind="print_error"
        )
        _settle()
        assert vendor.asked == [DEVICE_TYPE]


# ---------------------------------------------------------------------------
# The two one-time messages on a first sighting
# ---------------------------------------------------------------------------


class _SlowVendor(_Vendor):
    """Answers after *delay* seconds and notes when it answered."""

    def __init__(self, delay: float, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.delay = delay
        self.answered_at: list[float] = []

    def __call__(self, device_type: str) -> dict[str, Any] | None:
        time.sleep(self.delay)
        answer = super().__call__(device_type)
        self.answered_at.append(time.monotonic())
        return answer


class _HeldVendor(_Vendor):
    """Answers only once *gate* opens."""

    def __init__(self, gate: threading.Event, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.gate = gate

    def __call__(self, device_type: str) -> dict[str, Any] | None:
        self.gate.wait(5.0)
        return super().__call__(device_type)


def _join_notice() -> None:
    for t in threading.enumerate():
        if t.name == "kiln-fault-notice":
            t.join(5.0)


class TestTheOneTimeMessages:
    def _fault(self, adapter: Any, code: int) -> tuple[list[Any], list[float], float, float]:
        """Raise *code* on a healthy printer; the notices, when each was sent,
        when the fault arrived, and how long the printer's own message took."""
        published: list[Any] = []
        sent_at: list[float] = []

        def _publish(event: Any) -> None:
            sent_at.append(time.monotonic())
            published.append(event)

        bus = mock.MagicMock()
        bus.publish.side_effect = _publish
        with mock.patch("kiln.server._get_event_bus", return_value=bus):
            _push(adapter, gcode_state="IDLE", print_error=0)
            arrived = time.monotonic()
            _push(adapter, gcode_state="PAUSE", print_error=code)
            heard_for = time.monotonic() - arrived
            _join_notice()
        return published, sent_at, arrived, heard_for

    def test_the_notice_waits_for_the_ask_and_carries_the_words(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _use(monkeypatch, _SlowVendor(0.4, device_error={"0C008099": UNKNOWN_SENTENCE}))

        published, _, _, heard_for = self._fault(adapter, UNKNOWN_ERROR)

        assert len(published) == 1
        assert published[0].data["screen_text"] == UNKNOWN_SENTENCE
        assert published[0].data["faults"][0]["screen_text"] == UNKNOWN_SENTENCE
        # The message from the printer was never held up.
        assert heard_for < 0.3, heard_for

    def test_a_failed_ask_still_sends_the_notice_without_words(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vendor = _use(monkeypatch, _SlowVendor(0.4, fails=True))

        published, sent_at, _, heard_for = self._fault(adapter, UNKNOWN_ERROR)

        assert len(published) == 1
        assert "screen_text" not in published[0].data
        assert published[0].data["faults"][0]["reading"]
        # It was sent once the ask had ended, not before.
        assert vendor.answered_at and sent_at[0] >= vendor.answered_at[0]
        assert heard_for < 0.3, heard_for

    def test_a_slow_ask_holds_the_notice_no_longer_than_its_limit(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiln.printers import bambu_hms_text

        monkeypatch.setattr(bambu_hms_text, "_FETCH_TIMEOUT", 0.3)
        gate = threading.Event()
        _use(monkeypatch, _HeldVendor(gate, device_error={"0C008099": UNKNOWN_SENTENCE}))
        try:
            published, sent_at, arrived, _ = self._fault(adapter, UNKNOWN_ERROR)
        finally:
            gate.set()

        assert len(published) == 1
        assert "screen_text" not in published[0].data
        held = sent_at[0] - arrived
        assert 0.25 <= held < 2.0, held

    @pytest.mark.parametrize(
        ("code", "kilns_reading"),
        [
            (KNOWN_ERROR, None),  # a line for this code in public Kiln's own table
            (UNKNOWN_ERROR, {"cause": "The hotend fan stopped.", "fix": "Clean the fan."}),
            (UNKNOWN_ERROR, None),  # no words for this code at all
        ],
        ids=["kilns-own-line", "kilns-reading", "no-words"],
    )
    def test_only_a_code_kiln_has_no_words_for_waits_for_the_ask(
        self,
        adapter: Any,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        code: int,
        kilns_reading: dict[str, str] | None,
    ) -> None:
        """A fresh install's first fault starts the ask.  The notice for a code
        Kiln has its own words for goes at once, without the screen's words;
        only a notice that would carry no words for its code waits."""
        from kiln import _pro_fault_bridge
        from kiln.printers import bambu_hms_text

        if kilns_reading is not None:
            monkeypatch.setattr(
                _pro_fault_bridge, "decode_fault", lambda *a, **k: dict(kilns_reading)
            )
        monkeypatch.setattr(bambu_hms_text, "_FETCH_TIMEOUT", 0.5)
        gate = threading.Event()
        vendor = _use(
            monkeypatch,
            _HeldVendor(gate, device_error={"12008001": KNOWN_SENTENCE, "0C008099": UNKNOWN_SENTENCE}),
        )
        try:
            published, sent_at, arrived, _ = self._fault(adapter, code)
        finally:
            gate.set()
        _settle()

        assert vendor.asked == [DEVICE_TYPE]
        assert len(published) == 1 and "screen_text" not in published[0].data
        held = sent_at[0] - arrived
        reading = published[0].data["faults"][0]["reading"]
        if kilns_reading is not None:
            assert reading == kilns_reading["cause"]
        if code == KNOWN_ERROR or kilns_reading is not None:
            assert held < 0.3, held
        else:
            assert "no reading" in reading
            assert held >= 0.45, held

    def test_a_code_with_words_is_sent_at_once_even_while_an_ask_runs(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiln.printers import bambu_hms_text

        _seed(device_error={"12008001": KNOWN_SENTENCE})
        gate = threading.Event()
        _use(monkeypatch, _HeldVendor(gate))
        try:
            # Another code's miss has an ask running for this printer line.
            assert bambu_hms_text.lookup_screen_text(
                UNKNOWN_CODE, device_type=DEVICE_TYPE, kind="print_error"
            ) is None
            assert bambu_hms_text.ask_in_flight(DEVICE_TYPE)
            published, sent_at, arrived, _ = self._fault(adapter, KNOWN_ERROR)
        finally:
            gate.set()

        assert published[0].data["screen_text"] == KNOWN_SENTENCE
        assert sent_at[0] - arrived < 0.2, sent_at[0] - arrived

    def test_a_failed_filament_change_never_waits_and_says_the_words_are_coming(
        self, adapter: Any, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from kiln.printers.base import FilamentOpPlan

        gate = threading.Event()
        _use(monkeypatch, _HeldVendor(gate, device_error={"12008001": KNOWN_SENTENCE}))
        plan = FilamentOpPlan(action="unload", temperature=220.0, temperature_source="test")
        try:
            started = time.monotonic()
            result = adapter._fault_result(plan, {("1200_8001", "print_error")}, stage="cut")
            took = time.monotonic() - started
        finally:
            gate.set()
        _settle()

        assert took < 0.3, took
        assert "screen_text" not in result.details
        coming = result.details["screen_text_coming"]
        assert KNOWN_CODE in coming and "printer_status" in coming
        assert result.message.endswith(coming)

        # Once the words are on record they are given, and nothing is promised.
        later = adapter._fault_result(plan, {("1200_8001", "print_error")}, stage="cut")
        assert later.details["screen_text"] == KNOWN_SENTENCE
        assert "screen_text_coming" not in later.details
