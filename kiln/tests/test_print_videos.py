"""Print videos on this computer: the door to Kiln's servers and the pictures.

Pins the courier's contract (:mod:`kiln.print_videos`,
:mod:`kiln._pro_print_video_bridge`): nothing happens or is written on Kiln's
shared server; a print not kept, a print whose record stays here and a
printer with no camera are never asked about; no design, file or printer
name and no picture rides an ask; replies are kept only in the contract's
shape; a capture follows the served schedule, never keeps more than the
served most, stops below the served disk floor, reads the printer only while Kiln works with it and never inside Kiln's exempt reads;
the served question rides the next reply; the hooks are installed where every
printer tool resolves a printer, and the ending watch carries a capture on.
"""

from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kiln import _pro_print_video_bridge as bridge
from kiln import print_videos as pv
from kiln.printers.base import CameraHandshake, JobProgress, JobResult, PrinterEngagementError

UNIT_LIKE = "0123456789abcdef0123456789abcdef"


def _jpeg(color=(200, 80, 40), size=(64, 48)) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="JPEG")
    return out.getvalue()


#: A made-up time between pictures, in seconds.
EVERY_S = 5


def _capture(**over):
    """A made-up picture schedule in the contract's shape."""
    block = {
        "each_layer": True, "poll_seconds": 1, "every_seconds_without_layers": EVERY_S, "most_pictures": 40,
        "keep_one_in": 7, "color_at": [1, 3], "least_free_mb": 1, "said_when_disk_low": "The disk is nearly full.",
    }
    block.update(over)
    return block


def _ask_reply(*, drop=(), **over):
    reply = {
        "success": True, "status": "ok", "step": "ask", "ask": True, "record": True, "answer": "asked",
        "if_missed": {"record": False, "at_start": None, "at_end": "Kept for later."},
        "question": {
            "text": "Make a video of every print on this printer?", "detail": "Pictures stay here.",
            "where": "Videos are saved in {folder}.", "mark": "Each video has a small mark.",
            "rule": "Show this once and make the call the person picks.",
            "choices": [
                {"answer": "yes", "label": "Yes", "call": f'print_video_choice(printer_unit="{UNIT_LIKE}", answer="yes")'},
                {"answer": "never", "label": "No", "call": f'print_video_choice(printer_unit="{UNIT_LIKE}", answer="never")'},
            ],
        },
        "capture": _capture(poll_seconds=0.5),
    }
    reply.update(over)
    for key in drop:
        reply.pop(key, None)
    return reply


class FakePrinter:
    """A printer with a camera, reporting the jobs it is handed, one per read."""

    name = "bambu"
    serial = "SER-PV-1"
    capabilities = SimpleNamespace(can_snapshot=True)
    _external_camera = None
    camera_fitted_at_factory = None

    def __init__(self, jobs=(), *, snapshot=None, answered=True):
        self.jobs = list(jobs)
        self.snapshot = _jpeg() if snapshot is None else snapshot
        self.answered = answered
        self.reads: list[str] = []
        self._kiln_registered_name = "desk-a1"

    @property
    def snapshot_source(self):
        return "printer"

    def camera_handshake(self):
        return CameraHandshake(self.answered, "port", "")

    def camera_needs_addon(self):
        return False

    def declared_printer_model(self):
        return "bambu_a1"

    def camera_catalog_model(self):
        return "bambu_a1"

    def _look(self, what):
        from kiln.printers.engagement import _in_internal_read

        assert not _in_internal_read(), f"{what} was read inside Kiln's exempt reads"
        self.reads.append(what)

    def get_job(self):
        self._look("get_job")
        if self.jobs:
            job = self.jobs.pop(0)
            if isinstance(job, Exception):
                raise job
            return job
        return JobProgress(file_name="part.3mf", ended_as=JobResult.COMPLETED, active=False, current_layer=9)

    def get_snapshot(self):
        self._look("get_snapshot")
        return self.snapshot

    def disconnect(self):
        pass


def _layers(*layers, total=9):
    return [JobProgress(file_name="part.3mf", current_layer=n, total_layers=total, print_time_seconds=60 * (n or 1),
                        active=True) for n in layers]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home of its own, Kiln's records inside it, the hooks switched on."""
    home = tmp_path / "home"
    (home / ".kiln").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("KILN_HOME", str(home / ".kiln"))
    monkeypatch.setenv(pv.TEST_OPT_IN_ENV, "1")
    monkeypatch.delenv(pv.SWITCH_ENV, raising=False)
    bridge._reset_for_tests()
    pv._reset_for_tests()
    yield home
    pv._reset_for_tests()
    bridge._reset_for_tests()


@pytest.fixture
def served(monkeypatch):
    """Kiln's servers, as the served door reaches them: every call recorded."""
    from kiln import server

    calls: list[dict] = []
    replies: dict[str, object] = {}

    def fake(tool, /, _timeout=None, _asked_by_user=True, **kwargs):
        calls.append({"tool": tool, "timeout": _timeout, "asked_by_user": _asked_by_user, **kwargs})
        answer = replies.get(kwargs.get("step"))
        if isinstance(answer, Exception):
            raise answer
        return answer if answer is not None else {"success": False, "status": "error", "code": "X", "error": "no"}

    monkeypatch.setattr(server, "_pro_api_call", fake)
    return SimpleNamespace(calls=calls, replies=replies)


@pytest.fixture
def started_here(home, monkeypatch):
    """A print Kiln started and keeps, on a printer Kiln is working with."""
    from kiln import print_keeping
    from kiln.printers import engagement

    monkeypatch.setattr(print_keeping, "keeps", lambda *a, **k: True)
    monkeypatch.setattr(print_keeping, "may_leave", lambda *a, **k: True)
    monkeypatch.setattr(pv, "helper_word", lambda: "ready")
    monkeypatch.setattr(engagement, "multi_machine_tier", lambda: False)
    spawned: list[Path] = []
    monkeypatch.setattr(pv, "spawn_maker", lambda folder: spawned.append(Path(folder)) or 1)
    monkeypatch.setattr(pv, "_names", lambda name, file_name: {
        "design_id": "desk-hook", "version_id": "v-1", "version": 3, "design": "Desk hook", "row_id": 7,
        "send_design_id": True,
    })
    return SimpleNamespace(spawned=spawned, engage=lambda printer: engagement.engage(printer, None, reason="started"))


@pytest.mark.skipif(sys.platform == "win32", reason="the other program holds the lock the POSIX way")
def test_a_start_never_waits_on_another_programs_hold_of_the_record(home):
    """What a printer's start reads of the record is read without its lock:
    another Kiln program holding that lock, however long, costs a start no
    time, and the read still sees what was kept."""
    import subprocess

    pv._keep_for_printer("unit-a", answer="yes", own_recording=True)
    lock = pv._store_path().with_name(pv._store_path().name + ".lock")
    holder = subprocess.Popen([
        sys.executable, "-c",
        "import fcntl, sys, time\n"
        "fh = open(sys.argv[1], 'a+b'); fcntl.flock(fh, fcntl.LOCK_EX)\n"
        "print('held', flush=True); time.sleep(30)", str(lock),
    ], stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline().strip() == b"held"
        began = time.monotonic()
        kept = pv.printer_kept("unit-a")
        waited = time.monotonic() - began
    finally:
        holder.kill()
        holder.wait()
    assert kept.get("answer") == "yes" and kept.get("own_recording") is True
    assert waited < 1.0, f"the read waited {waited:.1f} s on the lock"


def test_a_prints_design_is_named_here_and_its_id_is_never_marked_to_send(home, monkeypatch):
    """A design's id is usually its name.  The print's record names the
    design for the video made on this computer, and nothing in it says to
    send that id to Kiln's servers, locked or not."""
    from kiln import history_vault, persistence

    row = {"id": 7, "outcome": "pending", "file_name": "dragon.gcode", "design_id": "my-secret-dragon",
           "version_id": "v-1"}
    monkeypatch.setattr(persistence, "get_db", lambda: SimpleNamespace(latest_outcome_row=lambda name: row))
    monkeypatch.setattr(history_vault, "design_locked", lambda design_id: False)
    named = pv._names("desk-a1", "dragon.gcode")
    assert named["design_id"] == "my-secret-dragon" and named["row_id"] == 7
    assert named["send_design_id"] is False


def _files_under(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")} if root.exists() else set()


# ---------------------------------------------------------------------------
# Kiln's shared server
# ---------------------------------------------------------------------------


class TestTheSharedServer:
    def test_nothing_is_asked_taken_or_written_there(self, home, served, monkeypatch):
        from kiln.errors import HostedUnavailableError
        from kiln.runtime_env import hosted_multitenant

        begun: list[object] = []
        monkeypatch.setattr(pv, "_begin_quietly", lambda *a: begun.append(a))
        before = _files_under(home)
        printer = FakePrinter(_layers(1, 2))
        with hosted_multitenant():
            pv.print_started(printer, "part.3mf")
            pv.print_ended("desk-a1")
            assert pv.take_over("desk-a1", printer) == ""
            assert pv.spawn_maker(home / "anything") is None
            assert pv._sweep(printer) == []
            with pytest.raises(HostedUnavailableError):
                pv.work_root()
            with pytest.raises(HostedUnavailableError):
                pv.videos_root()
        assert begun == [] and served.calls == [] and printer.reads == []
        assert _files_under(home) == before
        assert not (home / "Kiln").exists()

    def test_an_unreadable_posture_is_treated_as_the_shared_server(self, home, monkeypatch):
        from kiln import runtime_env

        def broken():
            raise RuntimeError("unreadable")

        monkeypatch.setattr(runtime_env, "is_hosted_multitenant", broken)
        assert pv._enabled() is False

    @pytest.mark.parametrize("door", [
        "recipe", "print_started", "begin", "sweep", "take_over", "spawn_maker",
    ])
    def test_the_shared_servers_refusal_is_never_caught_as_a_quiet_nothing(self, home, monkeypatch, door):
        from kiln import history_vault
        from kiln.errors import HostedUnavailableError

        def refused(*_a, **_k):
            raise HostedUnavailableError("refused")

        calls = {
            "recipe": lambda: (monkeypatch.setattr(history_vault, "_designs_root", refused),
                               pv._recipe("desk-hook", None)),
            "print_started": lambda: (monkeypatch.setattr(pv, "_enabled", refused),
                                      pv.print_started(object(), "part.3mf")),
            "begin": lambda: (monkeypatch.setattr(pv, "_begin", refused),
                              pv._begin_quietly(object(), "part.3mf")),
            "sweep": lambda: (monkeypatch.setattr(pv, "_begin", lambda *a: {}),
                              monkeypatch.setattr(pv, "_sweep", refused),
                              pv._begin_quietly(object(), "part.3mf")),
            "take_over": lambda: (monkeypatch.setattr(pv, "_enabled", lambda: True),
                                  monkeypatch.setattr(pv, "work_root", refused),
                                  pv.take_over("desk-a1", object())),
            "spawn_maker": lambda: (monkeypatch.setattr(pv, "_enabled", refused),
                                    pv.spawn_maker(home / "anything")),
        }
        with pytest.raises(HostedUnavailableError):
            calls[door]()


# ---------------------------------------------------------------------------
# Asking as a print starts
# ---------------------------------------------------------------------------


class TestAskingAtTheStart:
    def test_a_print_not_kept_is_never_asked_about(self, home, served, started_here, monkeypatch):
        from kiln import print_keeping

        monkeypatch.setattr(print_keeping, "keeps", lambda *a, **k: False)
        assert pv._begin(FakePrinter(), "part.3mf") == {"done": "not_kept"}
        assert served.calls == []

    def test_a_print_whose_record_stays_here_is_never_asked_about(self, home, served, started_here, monkeypatch):
        from kiln import print_keeping

        monkeypatch.setattr(print_keeping, "may_leave", lambda *a, **k: False)
        assert pv._begin(FakePrinter(), "part.3mf") == {"done": "stays_here"}
        assert served.calls == []

    def test_a_printer_with_no_camera_is_never_asked_about(self, home, served, started_here, monkeypatch):
        printer = FakePrinter(answered=False)
        monkeypatch.setattr(FakePrinter, "snapshot_source", property(lambda self: None))
        assert pv._begin(printer, "part.3mf") == {"done": "no_camera"}
        assert served.calls == []

    def test_a_camera_only_the_catalog_knows_of_is_asked_about_as_unreachable(self, home, served, started_here,
                                                                                 monkeypatch):
        from kiln import _pro_camera_bridge

        monkeypatch.setattr(FakePrinter, "snapshot_source", property(lambda self: None))
        monkeypatch.setattr(_pro_camera_bridge, "kept_word", lambda model: "fitted" if model == "bambu_a1" else None)
        served.replies["ask"] = {"success": True, "status": "ok", "step": "ask", "ask": False, "record": False,
                                 "say": "Its camera works only in its maker's app.", "keep": "unreachable"}
        assert pv._begin(FakePrinter(), "part.3mf") == {"done": "not_filmed"}
        (call,) = served.calls
        assert call["camera"] == "unreachable"

    def test_the_ask_carries_readings_only_and_is_one_the_person_never_made(self, home, served, started_here):
        served.replies["ask"] = _ask_reply(record=False, ask=True)
        pv._begin(FakePrinter(), "secret-name-part.3mf")
        (call,) = served.calls
        assert call["tool"] == bridge.WIRE_TOOL and call["asked_by_user"] is False and call["timeout"]
        sent = {k: v for k, v in call.items() if k not in ("tool", "timeout", "asked_by_user")}
        assert set(sent) == {"step", "printer_unit", "printer_model", "camera", "helper", "camera_needs_helper",
                             "said", "cached_answer"}
        text = json.dumps(sent).lower()
        for private in ("secret-name-part", "Desk hook", "desk-a1", "SER-PV-1", str(home)):
            assert private.lower() not in text, private
        assert sent["camera"] == "built_in" and len(sent["printer_unit"]) == 32

    def test_the_question_rides_the_next_reply_with_the_folder_filled(self, home, served, started_here):
        from kiln import bench

        served.replies["ask"] = _ask_reply(record=False)
        assert pv._begin(FakePrinter(), "part.3mf")["done"] == "asked"
        (pending,) = [p for p in bench._read_pending() if "served" in p]
        block = pending["served"]
        assert block["print_video"] == "question" and block["printer_name"] == "desk-a1"
        assert str(pv.videos_root()) in block["where"] and "{folder}" not in block["where"]
        assert block["choices"][0]["call"].startswith("print_video_choice(")
        assert pending["unit"].endswith(":print_video:start")

    def test_what_a_reply_says_to_keep_is_kept_for_the_printer(self, home, served, started_here):
        served.replies["ask"] = _ask_reply(ask=False, record=False, answer="never", keep="helper", say="Once.",
                                           drop=("question",))
        pv._begin(FakePrinter(), "part.3mf")
        (unit,) = json.loads((home / ".kiln" / pv.STORE_NAME).read_text())["printers"]
        kept = pv.printer_kept(unit)
        assert kept["answer"] == "never" and kept["said"] == ["helper"] and kept["asked_row"] == 7
        served.calls.clear()
        pv._begin(FakePrinter(), "part.3mf")
        assert served.calls[0]["said"] == ["helper"] and served.calls[0]["cached_answer"] == "never"

    def test_a_reply_that_records_starts_filming(self, home, served, started_here):
        served.replies["ask"] = _ask_reply()
        printer = FakePrinter(_layers(1))
        started_here.engage(printer)
        done = pv._begin(printer, "part.3mf")
        assert done["done"] == "filming"
        pv._captures["desk-a1"].join(10)
        record = pv.read_record(Path(done["folder"]))
        assert record["state"] == "ended" and record["design"] == "Desk hook" and record["pictures"]

    @pytest.mark.parametrize("comes", [True, False])
    def test_a_yes_that_waits_on_the_helper_has_it_added_and_is_not_asked_again(
        self, home, served, started_here, monkeypatch, comes,
    ):
        from kiln import bench, camera_addon

        helper = {"word": "missing"}
        monkeypatch.setattr(pv, "helper_word", lambda: helper["word"])
        served.replies["ask"] = _ask_reply(ask=False, record=False, answer="yes", keep="helper", say="It needs the helper.",
                                           drop=("question",))

        def add() -> bool:
            if comes:
                helper["word"] = "ready"
                served.replies["ask"] = _ask_reply(ask=False, answer="yes", drop=("question",))
            return comes

        monkeypatch.setattr(camera_addon, "add_and_wait", add)
        printer = FakePrinter(_layers(1))
        started_here.engage(printer)
        done = pv._begin(printer, "part.3mf")
        said = [p["served"]["say"] for p in bench._read_pending() if "served" in p]
        if comes:
            assert done["done"] == "filming" and said == []
            assert [call["helper"] for call in served.calls] == ["missing", "ready"]
            pv._captures["desk-a1"].join(10)
        else:
            assert done == {"done": "not_filmed"} and said == ["It needs the helper."]

    @pytest.mark.parametrize("answer", ["", "not_now", "never"])
    def test_nothing_is_added_for_a_person_who_has_not_said_yes(self, home, served, started_here, monkeypatch, answer):
        from kiln import camera_addon

        monkeypatch.setattr(pv, "helper_word", lambda: "missing")
        monkeypatch.setattr(camera_addon, "add_and_wait", lambda: pytest.fail("nobody said yes to videos"))
        drop = () if not answer else ("question",)
        served.replies["ask"] = _ask_reply(ask=not answer, record=False, answer=answer, drop=drop)
        pv._begin(FakePrinter(), "part.3mf")

    def test_a_miss_films_only_a_printer_kept_as_a_yes_and_says_so_once(self, home, served, started_here):
        from kiln import bench

        printer = FakePrinter(_layers(1))
        started_here.engage(printer)
        served.replies["ask"] = ConnectionResetError("down")
        assert pv._begin(printer, "part.3mf") == {"done": "no_answer"}
        unit = bench.unit_of(printer)
        pv._keep_for_printer(unit, answer="yes", capture=_capture(poll_seconds=0.5),
                             if_missed={"record": True, "at_start": "Kept anyway.", "at_end": None})
        bridge._reset_for_tests()
        done = pv._begin(printer, "part.3mf")
        assert done["done"] == "filming"
        pv._captures["desk-a1"].join(10)
        said = [p["served"]["say"] for p in bench._read_pending() if "served" in p]
        assert said == ["Kept anyway."]

    def test_a_yes_the_servers_say_to_forget_is_forgotten_and_films_nothing_after(self, home, served, started_here):
        """Kiln's servers can tell a computer to forget a yes it kept.  From
        then on a start that gets no answer films nothing, the printer is not
        asked to record too, and no picture is taken."""
        from kiln import bench

        printer = FakePrinter(_layers(1))
        started_here.engage(printer)
        unit = bench.unit_of(printer)
        pv._keep_for_printer(unit, answer="yes", own_recording=True, capture=_capture(poll_seconds=0.5),
                             if_missed={"record": True, "at_start": "Kept anyway.", "at_end": None})
        served.replies["ask"] = {
            "success": True, "status": "ok", "step": "ask", "ask": False, "record": False,
            "answer": "", "own_recording": False,
            "if_missed": {"record": False, "at_start": None, "at_end": None},
        }
        bridge._reset_for_tests()
        assert pv._begin(printer, "part.3mf")["done"] != "filming"
        kept = pv.printer_kept(unit)
        assert kept["answer"] == "" and kept["own_recording"] is False
        assert kept["if_missed"] == {"record": False, "at_start": None, "at_end": None}
        # The servers stop answering: the forgotten yes films nothing.
        served.replies["ask"] = ConnectionResetError("down")
        bridge._reset_for_tests()
        assert pv._begin(printer, "part.3mf") == {"done": "no_answer"}
        assert "get_snapshot" not in printer.reads and "desk-a1" not in pv._captures

    def test_a_kept_capture_not_in_the_contracts_shape_films_nothing(self, home, served, started_here):
        from kiln import bench

        printer = FakePrinter()
        served.replies["ask"] = ConnectionResetError("down")
        pv._keep_for_printer(bench.unit_of(printer), capture={"most_pictures": "lots"},
                             if_missed={"record": True, "at_start": None, "at_end": None})
        assert pv._begin(printer, "part.3mf") == {"done": "no_answer"}


# ---------------------------------------------------------------------------
# The reply's shape
# ---------------------------------------------------------------------------


class TestFilmingAtTheAnswer:
    """A yes given while the print it was asked about still runs films the
    rest of that print at once and hands over its first picture, saved in the
    videos folder; anything else takes no picture."""

    @pytest.fixture
    def asked(self, home, served, started_here, monkeypatch):
        from kiln import registry

        printer = FakePrinter(_layers(3, 3, 4, 5, 6, 7, 8, 9))
        started_here.engage(printer)
        monkeypatch.setattr(registry, "get_printer_registry", lambda: SimpleNamespace(get=lambda name: printer))
        served.replies["ask"] = _ask_reply(record=False)
        assert pv._begin(printer, "part.3mf")["done"] == "asked"
        (unit,) = json.loads((home / ".kiln" / pv.STORE_NAME).read_text())["printers"]
        served.calls.clear()
        printer.reads.clear()
        return SimpleNamespace(printer=printer, unit=unit)

    @staticmethod
    def _filming(**over):
        reply = {
            "success": True, "status": "ok", "step": "ask", "ask": False, "record": True, "answer": "yes",
            "if_missed": {"record": True, "at_start": "Filming.", "at_end": "Kept for later."},
            "capture": _capture(poll_seconds=0.5),
            "first_picture": {
                "say": "Filming this one now. Here's your first shot: {path}", "say_if_none": "Filming this one now.",
                "replaces": "Starting with the next one.", "file_name": "Latest first shot",
            },
        }
        reply.update(over)
        return reply

    @staticmethod
    def _asks(served):
        return [c for c in served.calls if c.get("step") == "ask"]

    def test_a_yes_while_the_print_runs_films_it_now_and_hands_over_the_first_shot(self, asked, served):
        served.replies["ask"] = self._filming()
        out = pv.after_answer({"success": True, "said": "Kept. Starting with the next one."},
                              {"printer_unit": asked.unit, "answer": "yes"})
        (call,) = self._asks(served)
        assert call["moment"] == "answered" and call["asked_by_user"] is False
        shot = pv.videos_root() / "Latest first shot.jpg"
        assert shot.read_bytes() == asked.printer.snapshot
        assert out["said"] == f"Kept. Filming this one now. Here's your first shot: {shot}"
        kept = pv.printer_kept(asked.unit)
        assert kept["answer"] == "yes" and "waiting" not in kept
        assert pv._captures["desk-a1"].record["pictures"][0]["layer"] == 3

    @pytest.mark.parametrize(("started", "reported", "films"), [
        ("part.gcode.3mf", "part.gcode", True),   # reported without the file's last ending
        ("part.3mf", "/sdcard/part.3mf", True),
        ("part.3mf", "another.3mf", False),
    ])
    def test_the_running_print_is_known_by_its_name_whatever_its_endings(
            self, home, served, started_here, monkeypatch, started, reported, films):
        from kiln import registry

        jobs = [JobProgress(file_name=reported, current_layer=n, total_layers=9, active=True) for n in range(3, 9)]
        printer = FakePrinter(jobs)
        started_here.engage(printer)
        monkeypatch.setattr(registry, "get_printer_registry", lambda: SimpleNamespace(get=lambda name: printer))
        served.replies["ask"] = _ask_reply(record=False)
        assert pv._begin(printer, started)["done"] == "asked"
        (unit,) = json.loads((home / ".kiln" / pv.STORE_NAME).read_text())["printers"]
        served.replies["ask"] = self._filming()
        said = pv.after_answer({"success": True, "said": "Kept. Starting with the next one."},
                               {"printer_unit": unit, "answer": "yes"})["said"]
        assert ("Filming this one now." in said) is films

    def test_a_yes_films_a_running_print_that_was_not_asked_about(self, home, served, started_here, monkeypatch):
        from kiln import registry

        printer = FakePrinter(_layers(3, 3, 4, 5, 6, 7, 8, 9))
        started_here.engage(printer)
        monkeypatch.setattr(registry, "get_printer_registry", lambda: SimpleNamespace(get=lambda name: printer))
        served.replies["ask"] = _ask_reply(drop=("question",), ask=False, record=False, answer="not_now")
        assert pv._begin(printer, "part.3mf")["done"] == "not_filmed"
        (unit,) = json.loads((home / ".kiln" / pv.STORE_NAME).read_text())["printers"]
        served.replies["ask"] = self._filming()
        out = pv.after_answer({"success": True, "said": "Kept. Starting with the next one."},
                              {"printer_unit": unit, "answer": "yes"})
        shot = pv.videos_root() / "Latest first shot.jpg"
        assert out["said"] == f"Kept. Filming this one now. Here's your first shot: {shot}"
        assert pv._captures["desk-a1"].record["pictures"][0]["layer"] == 3

    def test_a_print_being_filmed_is_not_kept_as_waiting(self, home, served, started_here):
        printer = FakePrinter(_layers(1, 2))
        started_here.engage(printer)
        served.replies["ask"] = _ask_reply(drop=("question",), ask=False, record=True, answer="yes")
        pv._begin(printer, "part.3mf")
        (unit,) = json.loads((home / ".kiln" / pv.STORE_NAME).read_text())["printers"]
        assert "waiting" not in pv.printer_kept(unit)

    @pytest.mark.parametrize("answer", ["not_now", "never", "", None])
    def test_any_other_answer_asks_nothing_and_takes_no_picture(self, asked, served, answer):
        served.replies["ask"] = self._filming()
        reply = {"success": True, "said": "Kept."}
        assert pv.after_answer(dict(reply), {"printer_unit": asked.unit, "answer": answer}) == reply
        assert self._asks(served) == [] and "get_snapshot" not in asked.printer.reads
        assert not pv.videos_root().exists() or not any(pv.videos_root().iterdir())

    def test_a_yes_for_every_printer_starts_nothing_now(self, asked, served):
        served.replies["ask"] = self._filming()
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": "all", "answer": "yes"})
        assert self._asks(served) == [] and "get_snapshot" not in asked.printer.reads

    def test_a_print_that_has_ended_is_not_filmed(self, asked, served):
        asked.printer.jobs[:] = [JobProgress(file_name="part.3mf", active=False, ended_as=JobResult.COMPLETED)]
        served.replies["ask"] = self._filming()
        reply = {"success": True, "said": "Kept."}
        assert pv.after_answer(dict(reply), {"printer_unit": asked.unit, "answer": "yes"}) == reply
        assert self._asks(served) == [] and "get_snapshot" not in asked.printer.reads

    def test_another_file_on_the_printer_is_not_filmed(self, asked, served):
        asked.printer.jobs[:] = _layers(4)
        asked.printer.jobs[0] = JobProgress(file_name="other.3mf", current_layer=4, total_layers=9, active=True)
        served.replies["ask"] = self._filming()
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": asked.unit, "answer": "yes"})
        assert self._asks(served) == [] and "get_snapshot" not in asked.printer.reads

    def test_servers_that_say_not_to_film_leave_the_answer_and_take_no_picture(self, asked, served):
        not_now = self._filming(record=False)
        for key in ("first_picture", "capture", "answer", "if_missed"):
            not_now.pop(key)
        served.replies["ask"] = not_now
        reply = {"success": True, "said": "Kept."}
        assert pv.after_answer(dict(reply), {"printer_unit": asked.unit, "answer": "yes"}) == reply
        assert "get_snapshot" not in asked.printer.reads

    def test_no_first_picture_is_said_without_a_path(self, asked, served):
        asked.printer.snapshot = b""
        served.replies["ask"] = self._filming()
        out = pv.after_answer({"success": True, "said": "Kept. Starting with the next one."},
                              {"printer_unit": asked.unit, "answer": "yes"})
        assert out["said"] == "Kept. Filming this one now."
        assert not (pv.videos_root() / "Latest first shot.jpg").exists()

    def _filming_now(self, asked, served):
        served.replies["ask"] = self._filming()
        pv.after_answer({"success": True, "said": "Kept. Starting with the next one."},
                        {"printer_unit": asked.unit, "answer": "yes"})
        capture = pv._captures["desk-a1"]
        assert capture.alive() and capture.folder.is_dir()
        return capture

    @pytest.mark.parametrize("answer, unit", [("not_now", None), ("never", None), ("never", "all")])
    def test_a_no_while_filming_stops_the_pictures_at_once_and_deletes_them(self, asked, served, answer, unit):
        asked.printer.jobs[:] = _layers(*range(3, 9), *([9] * 400))
        capture = self._filming_now(asked, served)
        shot = pv.videos_root() / "Latest first shot.jpg"
        assert shot.is_file()
        reply = {"success": True, "said": "Kiln won't make a video of this print."}
        out = pv.after_answer(dict(reply), {"printer_unit": unit or asked.unit, "answer": answer})
        assert out == reply
        assert not capture.alive() and not capture.folder.exists() and not shot.exists()
        assert "desk-a1" not in pv._captures and not any(pv.work_root().iterdir())
        taken = asked.printer.reads.count("get_snapshot")
        time.sleep(1.2)
        assert asked.printer.reads.count("get_snapshot") == taken
        # The camera itself still answers anything else that asks.
        assert asked.printer.get_snapshot() == asked.printer.snapshot
        kept = pv.printer_kept(asked.unit)
        assert kept["answer"] == answer and kept["if_missed"]["record"] is False

    def test_a_no_for_another_printer_stops_nothing_here(self, asked, served):
        capture = self._filming_now(asked, served)
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": "f" * 32, "answer": "never"})
        assert capture.alive() and capture.folder.is_dir()
        assert (pv.videos_root() / "Latest first shot.jpg").is_file()
        assert pv.printer_kept(asked.unit)["answer"] == "yes"

    def test_a_no_the_servers_did_not_keep_stops_nothing(self, asked, served):
        capture = self._filming_now(asked, served)
        pv.after_answer({"success": False, "error": "Not kept."}, {"printer_unit": asked.unit, "answer": "never"})
        assert capture.alive() and capture.folder.is_dir()

    def test_a_capture_another_program_is_filling_stops_at_its_next_look(self, asked, served, home):
        asked.printer.jobs[:] = _layers(*range(3, 9), *([9] * 400))
        capture = self._filming_now(asked, served)
        # As another Kiln program on this computer would: only the mark in the folder.
        (capture.folder / pv.DISCARD_NAME).touch()
        capture.join(10)
        assert not capture.alive() and not capture.folder.exists()
        assert not (pv.videos_root() / "Latest first shot.jpg").exists()

    def test_a_marked_folder_nobody_is_filling_is_deleted_at_the_next_sweep(self, asked, served, monkeypatch):
        folder = pv.work_root() / "left-behind"
        folder.mkdir(parents=True)
        (folder / "00001.jpg").write_bytes(_jpeg())
        pv.write_record(folder, {"state": "capturing", "unit": asked.unit, "printer_name": "desk-a1",
                                 "taker_pid": 2 ** 22 + 7, "started_at": time.time(), "pictures": []})
        monkeypatch.setattr(pv, "_taker_gone", lambda record: True)
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": asked.unit, "answer": "never"})
        assert (folder / pv.DISCARD_NAME).exists()
        pv._sweep()
        assert not folder.exists()

    def test_a_shot_name_that_could_leave_the_videos_folder_is_not_in_the_contract(self):
        for name in ("../up", "a/b", ".hidden", "c:x", "x\\y"):
            words = {"say": "s {path}", "say_if_none": "s", "replaces": "r", "file_name": name}
            assert bridge.checked_ask(self._filming(first_picture=words)) is None, name
        assert bridge.checked_ask(self._filming())["first_picture"]["file_name"] == "Latest first shot"


class TestTheRepliesShape:
    def test_an_ask_reply_in_shape_keeps_only_the_named_fields(self):
        kept = bridge.checked_ask({**_ask_reply(), "extra": "dropped"})
        assert kept is not None and "extra" not in kept and "success" not in kept

    @pytest.mark.parametrize("broken", [
        {"capture": _capture(least_free_mb=None)},
        {"capture": {k: v for k, v in _capture().items() if k != "least_free_mb"}},
        {"capture": _capture(keep_one_in=1)},
        {"capture": _capture(color_at=["soon"])},
        {"question": {**_ask_reply()["question"], "rule": ""}},
        {"question": {**_ask_reply()["question"], "choices": [{"answer": "maybe", "label": "x", "call": "a_b()"}]}},
        {"question": {**_ask_reply()["question"], "choices": [{"answer": "yes", "label": "x", "call": "rm -rf"}]}},
        {"ask": "yes"},
        {"step": "plan"},
        {"keep": "everything"},
    ])
    def test_an_ask_reply_out_of_shape_is_no_answer(self, broken):
        assert bridge.checked_ask(_ask_reply(**broken)) is None

    def test_a_reply_that_records_without_saying_how_is_no_answer(self):
        reply = _ask_reply()
        del reply["capture"]
        assert bridge.checked_ask(reply) is None


# ---------------------------------------------------------------------------
# Taking the pictures
# ---------------------------------------------------------------------------


def _record(capture=None, **over):
    record = {
        "schema": 1, "state": "capturing", "printer_name": "desk-a1", "unit": UNIT_LIKE, "camera": "built_in",
        "printer_model": "bambu_a1", "file_name": "part.3mf", "started_at": 1000.0, "taker_pid": os.getpid(),
        "capture": capture or _capture(), "stride": 1, "interval_s": float(EVERY_S), "next_index": 1, "pictures": [],
    }
    record.update(over)
    return record


class _Clock:
    def __init__(self, start=1000.0, step=1.0):
        self.now, self.step = start, step

    def __call__(self):
        self.now += self.step
        return self.now


def _capture_run(printer, record, folder, *, step=1.0):
    """Run one capture to its end on this thread, its sleeps skipped."""
    folder.mkdir(parents=True, exist_ok=True)
    capture = pv.Capture(printer, folder, record, sleep=lambda s: None, clock=_Clock(step=step))
    capture.run()
    return capture


@pytest.mark.parametrize(("file_name", "design"), [
    ("0:/gcodes/desk-gear_bedcentered.gcode", "desk-gear"),
    ("hook_repaired_oriented_bedcentered.gcode.3mf", "hook"),
    ("bedcentered.gcode", "bedcentered"),
    ("_oriented.stl", "_oriented"),
    ("my_part_v2.stl", "my_part_v2"),
    ("", "Print"),
])
def test_a_file_is_named_as_the_person_knows_it(file_name, design):
    assert pv._stem(file_name) == design


def _spools(feeding):
    trays = [{"slot": 0, "tray_type": "PLA", "tray_color": "FF6A13FF"},
             {"slot": 1, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]
    return {"units": [{"unit_id": 0, "trays": trays}], "feeding": feeding}


class _SpoolPrinter(FakePrinter):
    """A printer that says which spool feeds, one answer per read."""

    def __init__(self, jobs, feeding):
        super().__init__(jobs)
        self.feeding = list(feeding)

    def get_ams_status(self):
        said = self.feeding.pop(0) if len(self.feeding) > 1 else self.feeding[0]
        if isinstance(said, Exception):
            raise said
        return _spools(said)


SLOT_1, SLOT_2 = {"unit": 0, "slot": 0}, {"unit": 0, "slot": 1}


class TestTheSpoolsColor:
    def test_it_is_the_feeding_spools_and_unknown_is_unknown(self):
        assert pv.spool_color(_SpoolPrinter((), [SLOT_2])) == "#FFFFFF"
        assert pv.spool_color(_SpoolPrinter((), [None])) is None
        assert pv.spool_color(_SpoolPrinter((), [{"unit": 255, "slot": 254}])) is None
        assert pv.spool_color(_SpoolPrinter((), [RuntimeError("no answer")])) is None
        assert pv.spool_color(FakePrinter()) is None

    @pytest.mark.parametrize(("feeding", "colors"), [
        ([SLOT_1], ["#FF6A13"]),
        ([SLOT_1, SLOT_2], ["#FF6A13", "#FFFFFF"]),
        ([None], None),
    ])
    def test_a_capture_keeps_each_color_it_reads_once(self, home, started_here, feeding, colors):
        printer = _SpoolPrinter(_layers(*range(1, 12)), feeding)
        started_here.engage(printer)
        capture = _capture_run(printer, _record(), pv.work_root() / "spools")
        assert len(capture.record["pictures"]) >= 10
        assert capture.record.get("colors") == colors


class TestTheVideosFolder:
    def test_it_is_kiln_print_videos_in_the_home_folder(self, home):
        assert pv.videos_root() == home / "Kiln" / "Print videos"
        assert pv.save_folder(["Kiln", "Print videos", "Donut"]) == home / "Kiln" / "Print videos" / "Donut"

    @pytest.mark.parametrize("worktree", [False, True])
    def test_kilns_own_source_code_there_moves_the_videos_beside_it(self, home, worktree):
        source = home / "Kiln"
        source.mkdir()
        if worktree:
            (source / ".git").write_text("gitdir: /elsewhere")
        else:
            (source / ".git").mkdir()
        assert pv.videos_root() == home / "Kiln print videos"
        assert pv.save_folder(["Kiln", "Print videos", "Donut"]) == home / "Kiln print videos" / "Donut"


class _FlakyCamera(FakePrinter):
    """A printer whose camera fails the reads numbered in *fail_on*."""

    def __init__(self, jobs, fail_on):
        super().__init__(jobs)
        self.camera_reads, self.fail_on = 0, set(fail_on)

    def get_snapshot(self):
        self.camera_reads += 1
        if self.camera_reads in self.fail_on:
            self._look("get_snapshot")
            raise TimeoutError("the camera did not answer")
        return super().get_snapshot()


class TestTakingThePictures:
    def test_a_camera_read_that_fails_costs_one_look_never_the_video(self, home, started_here):
        printer = _FlakyCamera(_layers(1, 2, 2, 3, 4, 5), fail_on={2})
        started_here.engage(printer)
        capture = _capture_run(printer, _record(), pv.work_root() / "flaky")
        # Layer 2's first read failed; it was read again at the next look.
        assert [p["layer"] for p in capture.record["pictures"]] == [1, 2, 3, 4, 5, 9]
        assert capture.stopped_by == "ended" and capture.record["ended"] == "finished"

    def test_pictures_follow_the_served_schedule_and_the_last_shows_the_print_as_it_ended(self, home, started_here):
        printer = FakePrinter(_layers(0, 1, 1, 2, 2, 2, 3))
        started_here.engage(printer)
        folder = pv.work_root() / "a"
        capture = _capture_run(printer, _record(), folder)
        layers = [p["layer"] for p in capture.record["pictures"]]
        assert len(set(layers)) == len(layers) >= 3 and layers[-1] == 9
        assert capture.record["state"] == "ended" and capture.record["ended"] == "finished"
        assert started_here.spawned == [folder]
        for picture in capture.record["pictures"]:
            assert (folder / picture["file"]).read_bytes()[:3] == b"\xff\xd8\xff"
        assert not list(folder.glob(".*.part"))

    def _looked(self, started_here, name, jobs, **record):
        printer = FakePrinter(jobs)
        started_here.engage(printer)
        capture = _capture_run(printer, _record(**record), pv.work_root() / name, step=1.0)
        return capture.record["pictures"]

    def test_a_layer_is_looked_at_again_while_it_prints_as_often_as_served(self, home, started_here):
        served = _capture(looks_each_layer=3, seconds_between_looks=4)
        # Each layer is on the printer for many reads.
        pictures = self._looked(started_here, "looks", _layers(*([1] * 30 + [2] * 30 + [3] * 30)), capture=served)
        by_layer = {n: [p["seconds"] for p in pictures if p["layer"] == n] for n in (1, 2, 3)}
        assert [len(v) for v in by_layer.values()] == [3, 3, 3]
        assert all(b - a >= 4 for looks in by_layer.values() for a, b in zip(looks, looks[1:], strict=False))
        assert pictures[-1]["layer"] == 9  # the print as it ended still closes it

    def test_a_layer_that_passes_quickly_is_looked_at_once(self, home, started_here):
        served = _capture(looks_each_layer=3, seconds_between_looks=60)
        pictures = self._looked(started_here, "quick", _layers(*([1] * 5 + [2] * 5 + [3] * 5)), capture=served)
        assert [p["layer"] for p in pictures] == [1, 2, 3, 9]

    def test_a_capture_served_no_number_of_looks_takes_one_a_layer(self, home, started_here):
        pictures = self._looked(started_here, "one", _layers(*([1] * 30 + [2] * 30)))
        assert [p["layer"] for p in pictures] == [1, 2, 9]

    def test_more_looks_are_taken_only_while_every_layer_can_have_them(self, home, started_here):
        # Extra looks are taken only as far as the served limits allow.
        served = _capture(looks_each_layer=3, seconds_between_looks=2, most_pictures=25)
        pictures = self._looked(started_here, "room", _layers(*([1] * 30 + [2] * 30)), capture=served)
        assert [p["layer"] for p in pictures] == [1, 1, 2, 2, 9]
        # Tighter served limits: no extra looks.
        served = _capture(looks_each_layer=3, seconds_between_looks=2, most_pictures=12)
        pictures = self._looked(started_here, "tight", _layers(*([1] * 30 + [2] * 30)), capture=served)
        assert [p["layer"] for p in pictures] == [1, 2, 9]

    def test_a_print_pictured_every_few_layers_takes_no_second_look(self, home, started_here):
        served = _capture(looks_each_layer=3, seconds_between_looks=2)
        pictures = self._looked(started_here, "stride", _layers(*([1] * 30 + [2] * 30 + [3] * 30)), capture=served,
                                stride=2)
        assert [p["layer"] for p in pictures] == [1, 3, 9]

    def test_a_capture_picked_up_again_counts_the_looks_already_taken(self, home, started_here):
        served = _capture(looks_each_layer=3, seconds_between_looks=2)
        folder = pv.work_root() / "again"
        folder.mkdir(parents=True)
        taken = []
        for index, seconds in ((1, 0.0), (2, 5.0)):
            (folder / f"{index:05d}.jpg").write_bytes(_jpeg())
            taken.append({"index": index, "layer": 1, "seconds": seconds, "file": f"{index:05d}.jpg"})
        printer = FakePrinter(_layers(*([1] * 30)))
        started_here.engage(printer)
        record = _record(capture=served, pictures=taken, next_index=3, first_at=1000.0, total_layers=9)
        capture = _capture_run(printer, record, folder, step=1.0)
        assert [p["layer"] for p in capture.record["pictures"]] == [1, 1, 1, 9]

    def test_a_served_time_between_pictures_is_kept_to(self, home, started_here):
        jobs = [JobProgress(file_name="part.3mf", active=True) for _ in range(12)]
        printer = FakePrinter(jobs)
        started_here.engage(printer)
        record = _record(capture=_capture(every_seconds_without_layers=3), interval_s=3.0)
        capture = _capture_run(printer, record, pv.work_root() / "b", step=1.0)
        timed = [p["seconds"] for p in capture.record["pictures"][:-1]]
        assert len(timed) >= 3 and all(p["layer"] is None for p in capture.record["pictures"][:-1])
        assert all(b - a >= 3 for a, b in zip(timed, timed[1:], strict=False))
        assert len(timed) < len(jobs)

    def test_a_long_print_never_keeps_more_than_the_served_most_and_the_folder_matches(self, home, started_here):
        printer = FakePrinter(_layers(1, 2, 3, 4, 5, 6, 7, 8))
        started_here.engage(printer)
        folder = pv.work_root() / "c"
        capture = _capture_run(printer, _record(capture=_capture(most_pictures=4, keep_one_in=3)), folder)
        kept = capture.record["pictures"]
        assert 2 <= len(kept) <= 4 and kept[0]["layer"] == 1 and kept[-1]["layer"] == 9
        on_disk = sorted(p.name for p in folder.iterdir() if pv.PICTURE_NAME.fullmatch(p.name))
        assert on_disk == sorted(p["file"] for p in kept)

    def test_how_far_the_kept_set_is_reduced_is_the_served_number(self, home):
        kept, spacing = {}, {}
        for served in (3, 7):
            folder = pv.work_root() / f"served-{served}"
            folder.mkdir(parents=True)
            pictures = []
            for i in range(1, 13):
                (folder / f"{i:05d}.jpg").write_bytes(_jpeg())
                pictures.append({"index": i, "layer": i, "seconds": float(i), "file": f"{i:05d}.jpg"})
            capture = pv.Capture(FakePrinter(), folder, _record(capture=_capture(keep_one_in=served), pictures=pictures))
            capture._thin()
            kept[served], spacing[served] = capture.record["pictures"], capture.record["interval_s"]
            assert kept[served][0]["index"] == 1 and kept[served][-1]["index"] == 12
            assert sorted(p.name for p in folder.glob("*.jpg")) == [p["file"] for p in kept[served]]
        assert len(kept[7]) < len(kept[3]) < 12
        assert spacing[7] > spacing[3] > EVERY_S

    def test_below_the_served_disk_floor_no_picture_is_taken_and_it_is_said(self, home, started_here, monkeypatch):
        from kiln import bench

        monkeypatch.setattr(pv.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 * 1024 * 1024))
        printer = FakePrinter(_layers(1, 2, 3))
        started_here.engage(printer)
        capture = _capture_run(printer, _record(capture=_capture(least_free_mb=11)), pv.work_root() / "d")
        assert capture.record["pictures"] == [] and capture.record["disk_low"] is True
        assert "get_snapshot" not in printer.reads
        said = [p["served"]["say"] for p in bench._read_pending() if "served" in p]
        assert said == ["The disk is nearly full."]
        assert capture.record["state"] == "ended"

    def test_a_printer_kiln_stepped_away_from_is_not_read(self, home, started_here):
        printer = FakePrinter(_layers(1, 2))
        other = FakePrinter()
        other.serial = "SER-OTHER"
        started_here.engage(other)
        capture = _capture_run(printer, _record(), pv.work_root() / "e")
        assert printer.reads == [] and capture.stopped_by == "stepped_away"
        assert capture.record["state"] == "stopped" and started_here.spawned == []

    def test_a_plan_that_runs_several_printers_reads_each(self, home, started_here, monkeypatch):
        from kiln.printers import engagement

        monkeypatch.setattr(engagement, "multi_machine_tier", lambda: True)
        printer = FakePrinter(_layers(1))
        other = FakePrinter()
        other.serial = "SER-OTHER"
        started_here.engage(other)
        capture = _capture_run(printer, _record(), pv.work_root() / "f")
        assert capture.record["pictures"]

    def test_a_refusal_under_the_one_printer_rule_stops_the_capture(self, home, started_here):
        printer = FakePrinter([*_layers(1), PrinterEngagementError({"reason": "busy elsewhere"}), *_layers(2)])
        started_here.engage(printer)
        capture = _capture_run(printer, _record(), pv.work_root() / "g")
        assert capture.stopped_by == "stepped_away"
        assert [p["layer"] for p in capture.record["pictures"]] == [1]

    def test_the_print_ended_hook_closes_the_capture(self, home, started_here):
        printer = FakePrinter(_layers(*([1] * 5000)))
        started_here.engage(printer)
        folder = pv.work_root() / "h"
        folder.mkdir(parents=True)
        capture = pv.Capture(printer, folder, _record(started_at=time.time()))
        pv._run(capture)
        pv.print_ended("desk-a1")
        capture.join(10)
        assert not capture.alive() and capture.record["state"] == "ended"
        assert capture.stopped_by == "ended" and capture.record["stopped_by"] == "ended"
        assert started_here.spawned == [folder]


# ---------------------------------------------------------------------------
# Pictures whose taker is gone, and the ending watch
# ---------------------------------------------------------------------------


def _dead_pid() -> int:
    from kiln.proc_alive import pid_alive

    pid = 4_000_000
    while pid_alive(pid, unknown=True):
        pid += 1
    return pid


class TestCarryingOn:
    @pytest.fixture
    def left(self, home, served, started_here, monkeypatch):
        """A picture folder a program that is gone left open for print 7, on a
        printer whose newest print is 7 unless a test says otherwise."""
        from kiln import bench, persistence

        row = {"id": 7, "outcome": "pending", "file_name": "part.3mf"}
        monkeypatch.setattr(persistence, "get_db", lambda: SimpleNamespace(
            latest_outcome_row=lambda name: row, print_outcome_row=lambda row_id: None))
        printer = FakePrinter(_layers(4))
        started_here.engage(printer)
        unit = bench.unit_of(printer)
        folder = pv.work_root() / "i"
        folder.mkdir(parents=True)
        (folder / "00001.jpg").write_bytes(_jpeg())
        pv.write_record(folder, _record(
            capture=_capture(poll_seconds=0.5), taker_pid=_dead_pid(), next_index=2, started_at=time.time(),
            unit=unit, row_id=7, file_name="part.3mf", camera="built_in",
            pictures=[{"index": 1, "layer": 3, "seconds": 0.0, "file": "00001.jpg"}]))
        yes = {"record": True, "at_start": None, "at_end": None}
        pv._keep_for_printer(unit, answer="yes", if_missed=yes, capture=_capture(), asked_row=7)
        served.replies["ask"] = _ask_reply(ask=False, record=True, answer="yes", drop=("question",))
        return SimpleNamespace(folder=folder, printer=printer, unit=unit, row=row)

    def _pictures(self, left):
        return [p["index"] for p in pv.read_record(left.folder)["pictures"]]

    def test_a_capture_whose_taker_is_gone_is_carried_on_here(self, left, served, started_here):
        assert pv.take_over("desk-a1", left.printer) == "carried_on"
        pv._captures["desk-a1"].join(10)
        assert self._pictures(left) == [1, 2, 3] and pv.read_record(left.folder)["state"] == "ended"
        assert started_here.spawned == [left.folder]
        assert [c["cached_answer"] for c in served.calls] == ["yes"]

    @pytest.mark.parametrize("changed", ["another print", "no print id", "another printer", "print over"])
    def test_only_the_print_the_pictures_are_of_is_carried_on(self, left, changed):
        """An earlier print's folder takes no picture of the print running now."""
        record = pv.read_record(left.folder)
        if changed == "another print":
            left.row["id"] = 8
            pv._keep_for_printer(left.unit, asked_row=8)
        elif changed == "no print id":
            record["row_id"] = None
        elif changed == "another printer":
            record["unit"] = "f" * 32
        else:
            left.row["outcome"] = "success"
        pv.write_record(left.folder, record)
        assert pv.take_over("desk-a1", left.printer) == ""
        assert pv._captures == {} and "get_snapshot" not in left.printer.reads
        assert self._pictures(left) == [1] and (left.folder / "00001.jpg").exists()

    def test_a_printer_that_names_another_file_is_not_filmed(self, left, started_here):
        """The record still says the print is open, but the printer has moved on."""
        for job in left.printer.jobs:
            job.file_name = "someone-elses.3mf"
        assert pv.take_over("desk-a1", left.printer) == "carried_on"
        capture = pv._captures.get("desk-a1")
        if capture is not None:
            capture.join(10)
        assert "get_snapshot" not in left.printer.reads and self._pictures(left) == [1]
        assert pv.read_record(left.folder)["stopped_by"] == "another_print"
        assert started_here.spawned == [left.folder]

    @pytest.mark.parametrize("no", ["never", "not_now"])
    def test_a_no_given_anywhere_since_stops_it_and_deletes_the_pictures(self, left, served, no):
        served.replies["ask"] = _ask_reply(ask=False, record=False, answer=no, drop=("question",))
        assert pv.take_over("desk-a1", left.printer) == ""
        assert pv._captures == {} and "get_snapshot" not in left.printer.reads
        assert not left.folder.exists() and pv.printer_kept(left.unit)["answer"] == no

    def test_a_no_heard_here_holds_while_kiln_cannot_be_reached(self, left, served):
        served.replies["ask"] = OSError("offline")
        pv._forget_yes(left.unit, "never")
        assert pv.take_over("desk-a1", left.printer) == ""
        assert pv._captures == {} and "get_snapshot" not in left.printer.reads
        assert not left.folder.exists()

    def test_a_yes_heard_here_carries_on_while_kiln_cannot_be_reached(self, left, served):
        served.replies["ask"] = OSError("offline")
        assert pv.take_over("desk-a1", left.printer) == "carried_on"
        pv._captures["desk-a1"].join(10)
        assert self._pictures(left) == [1, 2, 3]

    def test_videos_switched_off_stop_it_and_leave_the_pictures(self, left, served):
        served.replies["ask"] = _ask_reply(ask=False, record=False, answer="", drop=("question", "capture"))
        assert pv.take_over("desk-a1", left.printer) == ""
        assert pv._captures == {} and "get_snapshot" not in left.printer.reads
        assert pv.read_record(left.folder)["state"] == "stopped" and self._pictures(left) == [1]

    def test_a_capture_whose_taker_lives_is_left_to_it(self, left, served):
        record = pv.read_record(left.folder)
        record["taker_pid"] = os.getpid()
        pv.write_record(left.folder, record)
        assert pv.take_over("desk-a1", left.printer) == ""
        assert pv._captures == {} and served.calls == []

    def test_a_print_no_program_asked_about_is_asked_about_once(self, home, served, started_here, monkeypatch):
        from kiln import bench, persistence

        row = {"id": 41, "outcome": "pending", "file_name": "part.3mf"}
        monkeypatch.setattr(persistence, "get_db", lambda: SimpleNamespace(latest_outcome_row=lambda name: row))
        begun: list[str] = []
        monkeypatch.setattr(pv, "_begin", lambda adapter, file_name: begun.append(file_name) or {})
        printer = FakePrinter()
        assert pv.take_over("desk-a1", printer) == "asked" and begun == ["part.3mf"]
        pv._keep_for_printer(bench.unit_of(printer), asked_row=41)
        assert pv.take_over("desk-a1", printer) == ""
        assert begun == ["part.3mf"]

    def test_the_ending_watch_carries_the_capture_on_once_it_holds_the_printer(self, home, monkeypatch):
        from kiln import ending_watch

        seen: list[tuple] = []
        monkeypatch.setattr(pv, "take_over", lambda name, adapter: seen.append((name, adapter)) or "carried_on")
        printer = FakePrinter()
        rows = [[{"outcome": "pending", "created_at": 0}], []]
        why = ending_watch.watch(
            "desk-a1", 0, sleep=lambda s: None, resolve=lambda name: printer,
            pending=lambda name: rows.pop(0) if rows else [],
        )
        assert why == "settled" and seen == [("desk-a1", printer)]

    def test_a_folder_no_capture_fills_goes_to_the_maker_once_its_print_is_over(self, home, started_here):
        from kiln import bench

        printer = FakePrinter()
        over = pv.work_root() / "k"
        still = pv.work_root() / "l"
        for folder in (over, still):
            folder.mkdir(parents=True)
        pv.write_record(over, _record(unit=bench.unit_of(printer), taker_pid=_dead_pid()))
        pv.write_record(still, _record(unit="f" * 32, taker_pid=_dead_pid(), started_at=9e12))
        assert pv._sweep(printer) == ["k"]
        assert pv.read_record(over)["state"] == "ended" and pv.read_record(still)["state"] == "capturing"
        assert started_here.spawned == [over]


# ---------------------------------------------------------------------------
# Where the hooks are installed
# ---------------------------------------------------------------------------


class TestTheHooks:
    def test_every_program_that_resolves_a_printer_installs_both(self, monkeypatch):
        from kiln import server
        from kiln.printers import base

        monkeypatch.setattr(base, "_PRINT_STARTED_HOOKS", ())
        monkeypatch.setattr(base, "_PRINT_ENDED_HOOKS", ())
        monkeypatch.setattr(server, "_print_lifecycle_hooks_installed", False)
        server._install_print_lifecycle_hooks()
        assert pv.print_started in base._PRINT_STARTED_HOOKS
        assert pv.print_ended in base._PRINT_ENDED_HOOKS

    def test_the_started_hook_returns_at_once_and_never_raises(self, home, monkeypatch):
        import threading

        gate = threading.Event()
        monkeypatch.setattr(pv, "_begin", lambda *a: gate.wait(5))
        monkeypatch.setattr(pv, "_sweep", lambda *a: None)
        pv.print_started(FakePrinter(), "part.3mf")
        gate.set()
        pv.print_ended("nobody")

    def test_switched_off_on_this_computer_nothing_happens(self, home, monkeypatch):
        monkeypatch.setenv(pv.SWITCH_ENV, "0")
        begun: list[object] = []
        monkeypatch.setattr(pv, "_begin_quietly", lambda *a: begun.append(a))
        pv.print_started(FakePrinter(), "part.3mf")
        assert begun == [] and pv.spawn_maker(home) is None
