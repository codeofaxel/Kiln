"""One yes starts one print: never none, never two.

A person's yes to a print, and the preview it was given on, are used at the
moment a printer is told to start.  A start refused before that sent the
printer nothing, so both still cover the same print, however many times it is
refused, within the yes's own time.  They cover nothing else, and once a
start command has gone out they cover nothing at all.
"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest

from kiln import kept_yes, print_signoff, server
from kiln.plate_state import PlateJob, mark_occupied
from kiln.printers.base import PrinterError, PrinterStatus, PrintResult
from tests._approval_bench import FILE, PRINTER, Machine, gcode, open_shop, refusal_code, reset, tray

ORANGE, WHITE = "FF6A13", "FFFFFF"
STALE = PlateJob(file="jar_v2.gcode", footprint_mm=[90, 90, 160, 160], max_z_mm=42.0, printer_id="prusa_mk4")


@pytest.fixture
def shop(monkeypatch, tmp_path):
    yield open_shop(monkeypatch, tmp_path)
    reset()


def _asked(shop, path: str, **args) -> str:
    """The first call: the person is shown the file and asked; they type the
    code.  The preview token every later call carries."""
    token = shop.token(path)
    first = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token, **args)
    assert refusal_code(first) == "PREVIEW_NOT_CONFIRMED", first
    shop.type_the_code()
    return token


class TestTheFoundersStart:
    def test_a_plate_that_looked_taken_costs_no_second_yes(self, shop):
        """The yes, the start held for a plate record a day old, the person's
        word that the bed is clear, and the same start again: it prints."""
        path = shop.file()
        shop.upload(path)
        mark_occupied(shop.printer, STALE)
        token = _asked(shop, path)

        held = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert refusal_code(held) == "PLATE_OCCUPIED_START_NOT_YET", held

        cleared = shop.call("look_at_plate", person_says="the bed is clear", printer_name=PRINTER)
        assert cleared.get("success") is not False, cleared
        started = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)

        assert started.get("success") is True, started
        assert [name for name, _kw in shop.printer.started] == [FILE]
        assert len(shop.codes) == 1, "the person was asked once"
        assert held["approval"]["still_stands"] is True, "and the agent was told not to ask again"

    def test_a_token_that_ran_out_costs_a_new_look_and_not_a_new_yes(self, shop):
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path)
        from kiln.preview_gate import get_preview_gate

        get_preview_gate()._tokens[token].issued_at -= 3600
        stale = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert refusal_code(stale) == "PREVIEW_TOKEN_INVALID", stale

        started = shop.call(
            "start_print", file_name=FILE, printer_name=PRINTER, preview_token=shop.token(path),
        )
        assert started.get("success") is True, started
        assert len(shop.codes) == 1


def _busy(shop, monkeypatch):
    shop.printer.status = PrinterStatus.PRINTING
    return lambda: setattr(shop.printer, "status", PrinterStatus.IDLE)


def _offline(shop, monkeypatch):
    shop.printer.status = PrinterStatus.OFFLINE
    return lambda: setattr(shop.printer, "status", PrinterStatus.IDLE)


def _plate(shop, monkeypatch):
    from kiln.plate_state import mark_clear

    mark_occupied(shop.printer, STALE)
    return lambda: mark_clear(shop.printer, "test")


def _latched(shop, monkeypatch):
    held = {"on": True}
    real = server._emergency_latch_error
    monkeypatch.setattr(
        server, "_emergency_latch_error",
        lambda tool, name: server._error_dict("stopped", code="EMERGENCY_LATCHED") if held["on"] else real(tool, name),
    )
    return lambda: held.update(on=False)


def _stopped_at_the_step(shop, monkeypatch):
    """The start step's own first check, past every check of the tool's."""
    held = {"on": True}
    from kiln import emergency_start

    real = emergency_start.start_refusal
    monkeypatch.setattr(
        emergency_start, "start_refusal",
        lambda adapter: {"reason": "stopped", "code": "EMERGENCY_STOPPED"} if held["on"] else real(adapter),
    )
    return lambda: held.update(on=False)


def _gate_says_no(shop, monkeypatch):
    held = {"on": True}
    from kiln.printers import print_gate

    real = print_gate.run_adapter_gate
    monkeypatch.setattr(
        print_gate, "run_adapter_gate",
        lambda *a, **k: {"blocked": True, "code": "EXCEEDS_BED", "reason": "too big"} if held["on"] else real(*a, **k),
    )
    return lambda: held.update(on=False)


def _spool_missing(shop, monkeypatch):
    held = {"on": True}
    real = server._resolve_use_ams
    monkeypatch.setattr(
        server, "_resolve_use_ams",
        lambda *a, **k: {"use_ams": True, "blocked": True, "code": "AMS_MATERIAL_NOT_LOADED", "warnings": ["no spool"]}
        if held["on"] else real(*a, **k),
    )
    return lambda: held.update(on=False)


def _nozzle_worn(shop, monkeypatch):
    from kiln import _pro_nozzle_bridge

    held = {"on": True}
    monkeypatch.setattr(
        _pro_nozzle_bridge, "consult_capacity",
        lambda **_k: {"status": "exceeded_p90", "narrative": "worn"} if held["on"] else None,
    )
    return lambda: held.update(on=False)


def _team_keeps_prints(shop, monkeypatch):
    from kiln import print_keeping

    held = {"on": True}
    real = print_keeping.decide

    def _decide(*a, **k):
        if not held["on"]:
            return real(*a, **k)
        return print_keeping.Decision(print_keeping.KEPT, held=True, said="your team keeps its prints")

    monkeypatch.setattr(print_keeping, "decide", _decide)
    return lambda: held.update(on=False)


def _printers_own_code_refuses(shop, monkeypatch):
    """The adapter turns the start down before it sends anything."""
    shop.printer.on_start = lambda name: PrintResult(success=False, message="not this file", refused_before_send=True)
    return lambda: setattr(shop.printer, "on_start", None)


def _never_connected(shop, monkeypatch):
    from requests.exceptions import ConnectTimeout

    def _fail(name):
        raise PrinterError("Kiln couldn't reach the printer.", cause=ConnectTimeout("no route"))

    shop.printer.on_start = _fail
    return lambda: setattr(shop.printer, "on_start", None)


def _turned_down(shop, monkeypatch):
    """The printer's own server answers the start with a refusal."""

    def _fail(name):
        refused = PrinterError("The printer can't do that right now.", detail="HTTP 409 on POST /start: busy")
        refused.http_status = 409
        raise refused

    shop.printer.on_start = _fail
    return lambda: setattr(shop.printer, "on_start", None)


BEFORE_A_SEND = [
    _busy, _offline, _plate, _latched, _stopped_at_the_step, _gate_says_no, _spool_missing, _nozzle_worn,
    _team_keeps_prints, _printers_own_code_refuses, _never_connected, _turned_down,
]


class TestEveryRefusalBeforeASend:
    @pytest.mark.parametrize("door", ["start_print", "start_monitored_print"])
    @pytest.mark.parametrize("held_by", BEFORE_A_SEND, ids=lambda f: f.__name__.strip("_"))
    def test_leaves_the_yes_and_its_preview_good_for_the_same_print(self, shop, monkeypatch, held_by, door):
        if door == "start_monitored_print" and held_by in (_spool_missing, _nozzle_worn):
            pytest.skip("this door asks neither")
        if held_by is _spool_missing:
            shop.printer.trays = [tray(0, ORANGE)]
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path)
        let_go = held_by(shop, monkeypatch)

        refused = []
        for _ in range(3):  # refused more than once, as a stuck start is
            out = shop.call(door, file_name=FILE, printer_name=PRINTER, preview_token=token)
            assert out.get("success") is False, out
            assert shop.printer.started == []
            refused.append(out)

        let_go()
        out = shop.call(door, file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert out.get("success") is True, out
        assert [name for name, _kw in shop.printer.started] == [FILE]
        assert len(shop.codes) == 1, "one question for one print"
        assert all(r["approval"]["still_stands"] is True for r in refused), refused

    def test_the_dialogs_yes_is_kept_the_same_way(self, shop, monkeypatch):
        """An app that draws the approval dialog: the person answers it once."""
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer

        asked: list[str] = []

        async def _person(ctx, message, **_kw):
            asked.append(message)
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        path = shop.file()
        shop.upload(path)
        let_go = _busy(shop, monkeypatch)
        token = shop.token(path)
        assert shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)["success"] is False
        let_go()
        out = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert out.get("success") is True, out
        assert len(asked) == 1

    def test_the_accounts_yes_is_kept_the_same_way(self, shop, monkeypatch):
        """An approval tapped on the account page is reported to the account
        once; the start it was for goes ahead when it can."""
        from kiln import bridge_client

        path = shop.file()
        shop.upload(path)
        reported: list[str] = []
        live = {"on": True}

        def _read(*, file_sha256, printer_name):
            return bridge_client.AccountAnswer(
                allowed=live["on"], kind="approval" if live["on"] else "", id="apr_1" if live["on"] else "",
                grantor="account:acct_1",
            )

        def _record(**kw):
            reported.append(kw["file_sha256"])
            live["on"] = False  # one approval is one start, as the account counts it
            return True

        monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
        monkeypatch.setattr(bridge_client, "read_the_account", _read)
        monkeypatch.setattr(bridge_client, "record_start", _record)
        monkeypatch.setattr(server, "_ask_the_account", _nobody)
        let_go = _busy(shop, monkeypatch)
        token = shop.token(path)
        held = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert held["success"] is False, held
        let_go()
        out = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert out.get("success") is True, out
        assert len(reported) == 1 and shop.codes == []

    def test_a_window_asked_for_with_the_yes_opens_once(self, shop, monkeypatch):
        """``4821 2h`` opens two hours when it is typed, not two hours again at
        every start it is kept for."""
        from kiln import consent_windows

        path = shop.file()
        shop.upload(path)
        token = shop.token(path)
        shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert shop.call("give_print_code", words=f"{shop.codes[-1].code} 2h")["success"] is True
        _busy(shop, monkeypatch)
        for _ in range(3):
            shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert len(consent_windows.live_windows()) == 1


async def _nobody(*_a, **_k):
    return ""


class TestAYesNeverCarriesFurther:
    """Kept after a refusal, the yes is for what the person was told."""

    @pytest.fixture
    def kept(self, shop, monkeypatch):
        """Asked with an orange and a white spool loaded, printing from the
        orange one; then refused with nothing sent."""
        shop.printer.trays = [tray(0, ORANGE), tray(1, WHITE)]
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path, use_ams="true", ams_mapping=[0])
        assert "orange PLA" in shop.banners[-1]
        let_go = _busy(shop, monkeypatch)
        out = shop.call(
            "start_print", file_name=FILE, printer_name=PRINTER, preview_token=token, use_ams="true", ams_mapping=[0],
        )
        assert out.get("success") is False, out
        let_go()
        return path, token

    def _refused_and_asked_again(self, shop, **args):
        asked = len(shop.codes)
        out = shop.call("start_print", **{"file_name": FILE, "printer_name": PRINTER, **args})
        assert out.get("success") is False, out
        assert all(not p.started for p in shop.printers.values()), "nothing printed on a yes for something else"
        assert len(shop.codes) == asked + 1, "the person is asked about this one"
        return out

    def test_the_same_print_goes_ahead(self, shop, kept):
        _path, token = kept
        out = shop.call(
            "start_print", file_name=FILE, printer_name=PRINTER, preview_token=token, use_ams="true", ams_mapping=[0],
        )
        assert out.get("success") is True, out

    def test_not_to_another_color(self, shop, kept):
        _path, token = kept
        self._refused_and_asked_again(shop, preview_token=token, use_ams="true", ams_mapping=[1])
        assert "white PLA" in shop.banners[-1]

    def test_not_to_a_spool_changed_meanwhile(self, shop, kept):
        _path, token = kept
        shop.printer.trays = [tray(0, WHITE), tray(1, WHITE)]
        self._refused_and_asked_again(shop, preview_token=token, use_ams="true", ams_mapping=[0])

    def test_not_to_another_plastic(self, shop, kept):
        _path, token = kept
        shop.printer.trays = [tray(0, ORANGE, "PETG"), tray(1, WHITE)]
        self._refused_and_asked_again(shop, preview_token=token, use_ams="true", ams_mapping=[0])

    def test_not_to_another_plate_of_the_file(self, shop, kept):
        _path, token = kept
        self._refused_and_asked_again(shop, preview_token=token, use_ams="true", ams_mapping=[0], plate_number=2)

    def test_not_to_another_file_of_the_same_name(self, shop, kept):
        path, _token = kept
        changed = shop.file(text=gcode(size=30.0))
        shop.upload(changed)
        self._refused_and_asked_again(shop, preview_token=shop.token(path), use_ams="true", ams_mapping=[0])

    def test_not_to_another_printer(self, monkeypatch, tmp_path):
        shop = open_shop(monkeypatch, tmp_path, workshop=Machine(), garage=Machine())
        try:
            path = shop.file()
            shop.upload(path)
            shop.upload(path, "garage")
            token = _asked(shop, path)
            let_go = _busy(shop, monkeypatch)
            shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
            let_go()
            self._refused_and_asked_again(shop, printer_name="garage", preview_token=token)
        finally:
            reset()

    def test_not_past_its_own_time(self, shop, kept, monkeypatch):
        _path, _token = kept
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + kept_yes.KEPT_FOR_S + 1)
        path = shop.folder / FILE
        self._refused_and_asked_again(shop, preview_token=shop.token(str(path)), use_ams="true", ams_mapping=[0])

    def test_the_typed_code_itself_is_for_the_words_it_was_shown_with(self, shop):
        """Before any refusal: a code typed under "orange" does not start white."""
        shop.printer.trays = [tray(0, ORANGE), tray(1, WHITE)]
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path, use_ams="true", ams_mapping=[0])
        self._refused_and_asked_again(shop, preview_token=token, use_ams="true", ams_mapping=[1])


class TestNeverTwoPrints:
    def _start(self, shop, token):
        return shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)

    def test_a_print_that_started_used_its_yes(self, shop):
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path)
        assert self._start(shop, token)["success"] is True
        shop.printer.status = PrinterStatus.IDLE
        again = self._start(shop, shop.token(path))
        assert again.get("success") is False and len(shop.printer.started) == 1, again

    def test_a_lost_reply_keeps_the_yes_used(self, shop):
        """The printer took the job and its answer never came back."""
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path)

        def _lost(name):
            shop.printer.started.append((name, {}))
            raise PrinterError("The printer took longer than 10s to answer.", detail="POST /start (try 1 of 3)")

        shop.printer.on_start = _lost
        out = self._start(shop, token)
        assert out.get("success") is False and "approval" not in out, out
        assert kept_yes.waiting() == []
        shop.printer.on_start = None
        again = self._start(shop, shop.token(path))
        assert again.get("success") is False, again
        assert len(shop.printer.started) == 1, "the print that may be running is the only one"

    @pytest.mark.parametrize("said", ["the printer reported an error", ""])
    def test_a_start_the_printer_took_and_failed_keeps_the_yes_used(self, shop, said):
        path = shop.file()
        shop.upload(path)
        token = _asked(shop, path)
        shop.printer.on_start = lambda name: PrintResult(success=False, message=said)
        out = self._start(shop, token)
        assert out.get("success") is False and "approval" not in out, out
        assert kept_yes.waiting() == []

    def test_two_starts_at_once_on_one_yes_start_one_print(self, shop):
        """Two holders of one yes reach the start step together."""
        approval = print_signoff.new_approval_id()
        shop.upload(shop.file())
        together = threading.Barrier(2)
        results: list[bool] = []

        def _go():
            print_signoff.grant(
                "start_print", FILE, PRINTER, source=print_signoff.SOURCE_ELICITED, approval_id=approval,
            )
            together.wait()
            results.append(shop.printer.start_print(FILE).success)

        threads = [threading.Thread(target=_go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert sorted(results) == [False, True] and len(shop.printer.started) == 1

    def test_one_preview_token_is_held_by_one_start_at_a_time(self, shop):
        from kiln.preview_gate import get_preview_gate

        path = shop.file()
        token = shop.token(path)
        gate = get_preview_gate()
        assert gate.hold(token, FILE)[0] is True
        assert gate.hold(token, FILE)[1] == "token_in_use"
        gate.release(token)
        assert gate.hold(token, FILE)[0] is True
        gate.spend(token)
        assert gate.hold(token, FILE)[1] == "token_not_found_or_already_used"

    def test_a_queued_print_took_the_yes_with_it(self, shop):
        path = shop.file()
        shop.upload(path)
        token = shop.token(path)
        shop.call("submit_job", file_name=FILE, printer_name=PRINTER, preview_token=token)
        shop.type_the_code()
        queued = shop.call("submit_job", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert queued.get("success") is True, queued
        assert kept_yes.waiting() == []
        now = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=shop.token(path))
        assert now.get("success") is False and shop.printer.started == [], now

    def test_a_print_the_queue_turned_away_did_not(self, shop, monkeypatch):
        from kiln.plugins import queue_tools

        path = shop.file()
        shop.upload(path)
        token = shop.token(path)
        shop.call("submit_job", file_name=FILE, printer_name=PRINTER, preview_token=token)
        shop.type_the_code()
        monkeypatch.setattr(queue_tools, "_is_free_tier", lambda: True)
        monkeypatch.setattr(queue_tools, "_free_tier_queue_cap", lambda: 0)
        full = shop.call("submit_job", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert full.get("success") is False, full
        now = shop.call("start_print", file_name=FILE, printer_name=PRINTER, preview_token=token)
        assert now.get("success") is True, now
        assert len(shop.codes) == 1


class TestTheQueuesOwnTries:
    """A queued job holds its yes; the queue tries it again only when it
    knows the last try started nothing."""

    def _queue(self, shop):
        from kiln.events import EventBus
        from kiln.queue import PrintQueue
        from kiln.scheduler import JobScheduler

        queue = PrintQueue()
        job = queue.submit(
            file_name=FILE, printer_name=PRINTER,
            metadata={"preview_signoff": print_signoff.record_for(print_signoff.Clearance(
                tool="submit_job", file_name=FILE, printer_name=PRINTER, source=print_signoff.SOURCE_ELICITED,
                approval_id=print_signoff.new_approval_id(),
            ))},
        )
        registry = server._get_registry()
        return queue, job, JobScheduler(queue, registry, EventBus(), poll_interval=0.01, retry_backoff_base=0.0)

    def test_a_start_nobody_answered_is_never_sent_again(self, shop):
        shop.upload(shop.file())
        sent: list[str] = []

        def _lost(name):
            sent.append(name)
            raise PrinterError("The printer took longer than 10s to answer.", detail="POST /start (try 1 of 3)")

        shop.printer.on_start = _lost
        queue, job, scheduler = self._queue(shop)
        for _ in range(4):
            scheduler.tick()
        assert sent == [FILE], "told once, and it may be printing"
        assert queue.get_job(job).status.value == "failed"
        assert "may be printing" in str(queue.get_job(job).error)

    def test_a_start_that_never_left_is_tried_again_on_the_same_yes(self, shop):
        shop.upload(shop.file())
        tries: list[str] = []

        def _once(name):
            tries.append(name)
            if len(tries) == 1:
                return PrintResult(success=False, message="busy", refused_before_send=True)
            shop.printer.started.append((name, {}))
            shop.printer.status = PrinterStatus.PRINTING
            return PrintResult(success=True, message="started")

        shop.printer.on_start = _once
        _queue, _job, scheduler = self._queue(shop)
        for _ in range(4):
            scheduler.tick()
        assert len(shop.printer.started) == 1 and len(tries) == 2


class TestTheHostedServer:
    def test_no_yes_is_ever_kept_there(self, monkeypatch):
        """One process serves every account there."""
        from kiln.print_consent import PrintConsent

        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        now = time.time()
        yes = kept_yes.KeptYes(
            consent=PrintConsent(tool="t", file_name=FILE, printer_name="default", approval_id="yes_1"),
            file_name=FILE, printer_name="default", terms={}, given_at=now, until=now + 60,
        )
        assert kept_yes.keep(yes) is False and kept_yes.waiting() == []


@pytest.fixture
def model(shop, monkeypatch, tmp_path):
    from kiln.monitor_twin import note_sliced
    from kiln.slicer import SliceResult, SlicerInfo
    from tests.test_plate_placement_doors import _cube

    def _slice(path, **kw):
        out = tmp_path / f"{Path(path).stem}.gcode"
        out.write_text(gcode())
        note_sliced(path, str(out))
        return SliceResult(success=True, output_path=str(out), slicer="bench", message="sliced")

    monkeypatch.setattr("kiln.slicer.slice_file", _slice)
    # A door that asks which slicer is installed finds the stand-in, on a
    # computer with no slicer too.
    monkeypatch.setattr(
        "kiln.slicer.find_slicer",
        lambda *a, **k: SlicerInfo(path="/bench/prusa-slicer", name="prusa-slicer", version="PrusaSlicer-2.8.1"),
    )
    monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: None)
    return _cube(tmp_path / "bracket.stl", off=(100.0, 100.0, 0.0))


class TestTheDoorsThatSliceFirst:
    """The same rule at every door that turns a model into a print, through a
    stand-in slicer: refused after the yes with nothing sent, then started on
    that same yes."""

    DOORS = {
        "slice_and_print": lambda m: {"input_path": m, "skip_validation": True},
        "run_quick_print": lambda m: {"model_path": m, "skip_validation": True},
        "run_reslice_and_print": lambda m: {"model_path": m, "skip_validation": True},
        "retry_print_with_fix": lambda m: {"model_path": m, "skip_validation": True, "skip_diagnosis": True},
        "reprint_with_material": lambda m: {"file_path": m, "material_id": "PLA"},
        "multi_copy_print": lambda m: {"model_path": m, "copies": 2},
    }

    @pytest.mark.parametrize("door", sorted(DOORS))
    def test_a_start_that_waits_costs_no_second_yes(self, shop, model, monkeypatch, door):
        args = {**self.DOORS[door](model), "printer_name": PRINTER, "printer_id": "prusa_mk4"}
        token = shop.token(model)
        first = shop.call(door, **args, preview_token=token)
        assert first.get("success") is False and len(shop.codes) == 1, first
        shop.type_the_code()

        let_go = _offline(shop, monkeypatch)
        for _ in range(2):
            held = shop.call(door, **args, preview_token=token)
            assert held.get("success") is False and shop.printer.started == [], held
        let_go()
        out = shop.call(door, **args, preview_token=token)

        assert out.get("success") is True, out
        assert len(shop.printer.started) == 1
        assert len(shop.codes) == 1, "one question for one print"

    def test_other_settings_are_another_slice(self, shop, model, monkeypatch):
        token = shop.token(model)
        args = {"model_path": model, "printer_name": PRINTER, "printer_id": "prusa_mk4", "skip_validation": True}
        shop.call("run_reslice_and_print", **args, preview_token=token)
        shop.type_the_code()
        let_go = _offline(shop, monkeypatch)
        assert shop.call("run_reslice_and_print", **args, preview_token=token)["success"] is False
        let_go()
        thinner = shop.call(
            "run_reslice_and_print", **args, overrides='{"fill_density": "5%"}', preview_token=token,
        )
        assert thinner.get("success") is False and shop.printer.started == [], thinner
        assert len(shop.codes) == 2, "asked about the slice they were not told of"
        # The one they said yes to still starts.
        out = shop.call("run_reslice_and_print", **args, preview_token=token)
        assert out.get("success") is True, out

    def test_a_pipeline_left_waiting_cannot_use_a_yes_again(self, shop, model, monkeypatch):
        """The first try kept its own copy of the yes for a later retry; the
        second try printed on it."""
        token = shop.token(model)
        args = {"model_path": model, "printer_name": PRINTER, "printer_id": "prusa_mk4", "skip_validation": True}
        shop.call("run_quick_print", **args, preview_token=token)
        shop.type_the_code()
        let_go = _offline(shop, monkeypatch)
        from kiln import pipelines

        before = set(pipelines._executions)
        assert shop.call("run_quick_print", **args, preview_token=token)["success"] is False
        [waiting] = set(pipelines._executions) - before
        let_go()
        assert shop.call("run_quick_print", **args, preview_token=token)["success"] is True
        shop.printer.status = PrinterStatus.IDLE

        failed_at = next(i for i, s in enumerate(pipelines._executions[waiting].steps) if not s.success)
        again = shop.call("pipeline_retry_step", execution_id=waiting, step_index=failed_at)

        assert again.get("success") is False, again
        assert len(shop.printer.started) == 1, "one yes, one print"


#: A yes that starts a print on each of several printers is asked for at every
#: go: it is not one print's yes.
RUNS = server._RUN_TOOLS


@pytest.mark.parametrize("door", sorted((set(server._CONSENT_FILE_ARG) | set(server._CONSENT_BUILT_PLATE)) - RUNS))
def test_every_door_a_person_is_asked_at_keeps_the_yes_a_refusal_did_not_use(shop, monkeypatch, door):
    """No door is on a list: whichever tool the person is asked at, a refusal
    that sent nothing leaves both the yes and the preview good, and a second
    refusal does too.  The tool's own work is stood in; the wrapper, the
    question and the gate are real."""
    from kiln.preview_gate import get_preview_gate

    path = shop.file("tag.stl", "solid tag\nendsolid tag\n")
    if door in server._CONSENT_BUILT_PLATE:
        monkeypatch.setitem(server._CONSENT_BUILT_PLATE, door, lambda: path)
        args = {"objects_json": "[]"}
    else:
        args = {server._CONSENT_FILE_ARG[door]: path}
    args.update({"copies": 2} if door == "multi_copy_print" else {})
    args.update({"object_name": "cap"} if door == "print_plate_object" else {})
    args.update({"material_id": "PLA"} if door == "reprint_with_material" else {})
    said_yes: list[bool] = []

    def _refuses(**kw):
        block = server._preview_gate_error(door, path, kw.get("preview_token"), printer_name=None)
        said_yes.append(block is None)
        return block or server._error_dict("the printer is not ready", code="PREFLIGHT_FAILED")

    monkeypatch.setattr(server.mcp._tool_manager._tools[door], "fn", _refuses)
    token = shop.token(path)
    shop.call(door, **args, preview_token=token)
    assert len(shop.codes) == 1
    shop.type_the_code()
    for _ in range(3):
        out = shop.call(door, **args, preview_token=token)
        assert refusal_code(out) == "PREFLIGHT_FAILED", out
    assert said_yes == [False, True, True, True] and len(shop.codes) == 1
    assert get_preview_gate().validate(token, path, consume=False)[0] is True


class TestABambuSaysWhetherAStartLeft:
    """A Bambu printer: a start the link never carried says so, and
    one the link carried does not."""

    @pytest.fixture
    def bambu(self):
        from unittest import mock

        import paho.mqtt.client as mqtt

        from kiln.printers.bambu import BambuAdapter

        adapter = BambuAdapter(host="127.0.0.1", access_code="12345678", serial="01P00A000000001", timeout=3)
        adapter._mqtt_client = mock.MagicMock()
        adapter._mqtt_client.is_connected.return_value = True
        adapter._mqtt_client.publish.return_value = mock.MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
        adapter._mqtt_connected.set()
        return adapter

    START = {"print": {"command": "project_file", "sequence_id": "1"}}

    def test_a_link_that_cannot_connect_sent_nothing(self, bambu, monkeypatch):
        def _no_link():
            raise PrinterError("Kiln couldn't reach the printer.")

        bambu._mqtt_client = None
        bambu._mqtt_connected.clear()
        monkeypatch.setattr(bambu, "_connect_mqtt", _no_link)
        with pytest.raises(PrinterError) as raised:
            bambu._publish_command(self.START)
        assert raised.value.nothing_sent is True

    def test_a_link_that_turned_the_command_away_sent_nothing(self, bambu):
        import paho.mqtt.client as mqtt

        bambu._mqtt_client.publish.return_value.rc = mqtt.MQTT_ERR_NO_CONN
        with pytest.raises(PrinterError) as raised:
            bambu._publish_command(self.START)
        assert raised.value.nothing_sent is True

    def test_a_command_the_link_carried_is_not_said_to_be_unsent(self, bambu):
        bambu._mqtt_client.publish.side_effect = OSError("the link dropped mid-send")
        with pytest.raises(Exception) as raised:
            bambu._publish_command(self.START)
        assert getattr(raised.value, "nothing_sent", False) is False


class TestAStartRelayedFromTheWeb:
    """A print approved on the web and carried to this computer: refused with
    nothing sent, the reply says the approval still stands, so the web keeps
    it; a print that started, and a start nobody answered, say nothing of
    the kind.  This computer keeps no copy of the web's approval."""

    def _relayed(self, model: str):
        from kiln import bridge_client

        authority = {
            "kind": "approval", "id": "apr_web_1", "grantor": "account:acct_1", "said_go_by": "account:acct_1",
            "file_sha256": hashlib.sha256(Path(model).read_bytes()).hexdigest(), "door": "web_stage",
            "printer_name": PRINTER,
        }
        args = {
            "cloud_artifact_token": "tok", "printer_name": PRINTER,
            "print_authority": authority,
        }
        sent = bridge_client.handle_relay_request(
            {"request_id": "r1", "tool_name": "slice_and_print", "args": args},
            call_tool=bridge_client._default_tool_caller(), fetch_artifact=lambda _token: model,
        )
        assert sent["ok"] is True, sent
        return sent["result"]

    def test_a_refusal_that_sent_nothing_says_the_approval_stands(self, shop, model, monkeypatch):
        let_go = _offline(shop, monkeypatch)
        held = self._relayed(model)
        assert held.get("success") is False and shop.printer.started == [], held
        assert held["approval"]["still_stands"] is True, held
        assert kept_yes.waiting() == [], "the account keeps its own approval"
        let_go()
        out = self._relayed(model)
        assert out.get("success") is True and "approval" not in out, out
        assert len(shop.printer.started) == 1

    def test_a_start_nobody_answered_does_not(self, shop, model):
        def _lost(name):
            shop.printer.started.append((name, {}))
            raise PrinterError("The printer took longer than 10s to answer.", detail="POST /start (try 1 of 3)")

        shop.printer.on_start = _lost
        out = self._relayed(model)
        assert out.get("success") is False and "approval" not in out, out
