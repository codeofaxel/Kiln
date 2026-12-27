"""Kiln adds its camera add-on by itself the first time a camera needs it.

Every camera door is opened here on a computer that lacks the add-on, on good
days and bad ones: a quick connection, a slow one, none, an installer that
fails, no build for the computer, many asks at once, another Kiln already
adding it, and a Kiln that was closed part way.  The installer is a stand-in;
``test_camera_addon_real.py`` runs the real one.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from kiln import camera_addon
from kiln.printers import bambu as bambu_mod
from kiln.printers import base as base_mod
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import CameraStreamError, ExternalCamera
from tests._camera_addon_fakes import (
    MODULE,
    NO_BUILD_ANSWERS,
    FakeInstaller,
    bare_computer,
    forget_package,
    has_pip,
    write_package,
)
from tests.test_camera_addon import BANNED

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 300 + b"\xff\xd9"
READY_SOON = "Getting your camera ready. This takes about a minute."
OFFLINE = "Could not fetch: Failed to establish a new connection: [Errno 8] nodename nor servname provided"


class SlowInstaller(FakeInstaller):
    """An installer that finishes when a test lets it."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.started = threading.Event()
        self.let_go = threading.Event()

    def __call__(self, argv, **kwargs):
        if "--target" in argv:
            self.started.set()
            assert self.let_go.wait(20), "the test never let the installer finish"
        return super().__call__(argv, **kwargs)


@pytest.fixture
def home(monkeypatch, tmp_path):
    yield bare_computer(monkeypatch, tmp_path)
    for job in list(camera_addon._ADDING.values()):
        job.done.wait(10)
    forget_package()


@pytest.fixture
def by_itself(home, monkeypatch):
    """A person's own computer, where Kiln adds the add-on through the installer a test hands in."""
    monkeypatch.setattr(camera_addon, "adds_itself", lambda: True)
    monkeypatch.setattr(camera_addon, "_ADDING", {})
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 0.3)
    monkeypatch.setattr(camera_addon, "_JOINED_WAIT_S", 0.05)
    monkeypatch.setattr(camera_addon.run_program, "run", lambda *a, **k: pytest.fail("no real program may run here"))
    monkeypatch.setattr(bambu_mod, "capture_rtsp_frame", mock.Mock(return_value=JPEG))
    monkeypatch.setattr(base_mod, "capture_rtsp_frame", mock.Mock(return_value=JPEG))
    real = camera_addon._add_part

    def use(installer):
        def add(part, **kwargs):
            kwargs.update(runner=installer, find_spec=has_pip, which=lambda _name: None)
            return real(part, **kwargs)

        monkeypatch.setattr(camera_addon, "_add_part", add)
        return installer

    return use


def _printer(model: str | None = "bambu_p2s") -> BambuAdapter:
    return BambuAdapter(
        host="127.0.0.1", access_code="12345678", serial="ZZZ00A000000001", timeout=1, printer_model=model,
    )


def _refused(ask) -> tuple[CameraStreamError, dict]:
    with pytest.raises(CameraStreamError) as caught:
        ask()
    return caught.value, camera_addon.refusal_fields(caught.value)[camera_addon.RESULT_KEY]


def _finished() -> None:
    for job in camera_addon._ADDING.values():
        assert job.done.wait(10)


# ---------------------------------------------------------------------------
# Good days
# ---------------------------------------------------------------------------


def test_the_first_ask_comes_back_with_the_picture(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    installer = by_itself(FakeInstaller())
    assert _printer().get_snapshot() == JPEG
    assert len(installer.installs) == 1
    program = bambu_mod.capture_rtsp_frame.call_args.kwargs["ffmpeg"]
    assert program.startswith(str(camera_addon.addon_dir()))


def test_a_slow_one_is_said_once_as_getting_ready_and_the_picture_comes_by_itself(by_itself):
    installer = by_itself(SlowInstaller())
    printer = _printer()
    for _ask in range(3):
        said, block = _refused(printer.get_snapshot)
        assert said.code == camera_addon.GETTING_READY_CODE == "CAMERA_GETTING_READY"
        assert str(said) == READY_SOON
        assert block["status"] == "adding" and block["message"] == READY_SOON
        assert block["try_again_in_s"] == camera_addon.TRY_AGAIN_IN_S
        assert not {"ask", "install", "command"} & set(block), "nothing is asked of the person"
    installer.let_go.set()
    _finished()
    assert printer.get_snapshot() == JPEG
    assert len(installer.installs) == 1


def test_after_a_while_the_minute_is_no_longer_promised(by_itself, monkeypatch):
    installer = by_itself(SlowInstaller())
    _refused(_printer().get_snapshot)
    monkeypatch.setattr(camera_addon, "_SLOW_AFTER_S", 0.0)
    said, block = _refused(_printer().get_snapshot)
    assert str(said) == block["message"] == camera_addon.WORDS["getting_ready_slow"]
    assert "about a minute" not in str(said)
    installer.let_go.set()


def test_many_asks_at_once_run_one_installer(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    monkeypatch.setattr(camera_addon, "_JOINED_WAIT_S", 10.0)
    installer = by_itself(SlowInstaller())
    pictures: list[bytes] = []
    asks = [threading.Thread(target=lambda: pictures.append(_printer().get_snapshot())) for _ in range(8)]
    for ask in asks:
        ask.start()
    assert installer.started.wait(5)
    installer.let_go.set()
    for ask in asks:
        ask.join(10)
    assert pictures == [JPEG] * 8
    assert len(installer.installs) == 1


def test_a_camera_the_person_registered_is_got_ready_too(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    by_itself(FakeInstaller())
    camera = ExternalCamera(snapshot_url=None, stream_url="rtsp://viewer:hunter2@cam.local:554/live")
    assert base_mod.fetch_external_snapshot(camera) == JPEG


def test_a_camera_found_beside_the_printer_is_got_ready_too(by_itself, monkeypatch, tmp_path):
    from kiln import camera_find

    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    monkeypatch.setattr("kiln.output_paths.kiln_temp_dir", lambda: str(tmp_path))
    by_itself(FakeInstaller())
    found = mock.Mock(url="rtsp://192.0.2.9:554/live", address="192.0.2.9")
    assert camera_find.picture_of(found)


def test_work_nobody_waits_on_sees_it_through_and_says_nothing(by_itself, home):
    installer = by_itself(SlowInstaller())
    threading.Timer(0.6, installer.let_go.set).start()
    assert camera_addon.add_and_wait() is True and len(installer.installs) == 1
    assert camera_addon.add_and_wait() is True and len(installer.installs) == 1


def test_work_nobody_waits_on_is_told_when_it_could_not_be_added(by_itself):
    by_itself(FakeInstaller(returncode=1, stderr=OFFLINE))
    assert camera_addon.add_and_wait() is False


# ---------------------------------------------------------------------------
# Bad days
# ---------------------------------------------------------------------------


def test_no_internet_is_said_and_kiln_tries_again_once_it_may_be_back(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    printer = _printer()
    offline = by_itself(FakeInstaller(returncode=1, stderr=OFFLINE))
    for _ask in range(3):
        said, block = _refused(printer.get_snapshot)
        assert said.code == camera_addon.REFUSAL_CODE
        assert "couldn't reach the internet" in str(said) and "this computer" not in str(said)
        assert block["status"] == "offline" and block["message"] == str(said)
        assert not {"ask", "install"} & set(block)
    assert len(offline.installs) == 1, "an ask right after a try does not start another"
    monkeypatch.setattr(camera_addon, "_OFFLINE_REST_S", 0.0)
    by_itself(FakeInstaller())
    assert printer.get_snapshot() == JPEG


def test_a_failure_hands_over_a_line_that_works_and_does_not_promise_a_minute_twice(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    monkeypatch.setattr(camera_addon, "_FAILED_REST_S", 0.0)
    printer = _printer()
    installer = by_itself(FakeInstaller(returncode=1, stderr="disk is full"))
    first, block = _refused(printer.get_snapshot)
    assert block["status"] == "failed" and block["command"] == "kiln install-camera"
    assert "Try again in a minute" in str(first) and "`kiln install-camera`" in str(first)
    assert "disk is full" in block["detail"] and "disk is full" not in str(first)
    second, _block = _refused(printer.get_snapshot)
    assert "Try again in a minute" not in str(second) and "`kiln install-camera`" in str(second)
    _refused(printer.get_snapshot)
    assert len(installer.installs) == 2, "after another failure in a row Kiln rests longer"
    # The line it handed over is tried at once, whatever Kiln's own last try came to.
    by_itself(FakeInstaller())
    added = camera_addon.install(confirm=True)
    assert added["status"] == "installed"
    assert printer.get_snapshot() == JPEG


def test_no_build_for_the_computer_is_said_and_never_tried_again(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    installer = by_itself(FakeInstaller(returncode=1, stderr=NO_BUILD_ANSWERS["pip"]))
    asked = []
    for _ask in range(2):
        said, block = _refused(_printer().get_snapshot)
        assert "doesn't come in a version" in str(said) and block["status"] == "no_build"
        asked.append(len(installer.installs))
    assert asked[0] == asked[1]


@pytest.mark.parametrize("account", ["", "  Skipping link: not a file: http://hotel.example/login"])
def test_a_network_that_would_not_hand_it_over_is_not_a_computer_it_cannot_run_on(by_itself, monkeypatch, account):
    """Behind a sign-in page pip says what it says on a computer no build fits; the person is told about the
    network, and the picture comes by itself once it is a real one."""
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    monkeypatch.setattr(camera_addon, "_OFFLINE_REST_S", 0.0)
    by_itself(FakeInstaller(returncode=1, stderr=NO_BUILD_ANSWERS["pip"], account=account))
    said, block = _refused(_printer().get_snapshot)
    assert str(said) == camera_addon.WORDS["offline"] and block["status"] == "offline"
    by_itself(FakeInstaller())
    assert _printer().get_snapshot() == JPEG


def test_a_computer_told_to_stay_offline_is_asked_first_as_before(home, monkeypatch):
    monkeypatch.setattr("kiln.dev_home_guard._pytest_running", lambda: False)
    monkeypatch.setattr("kiln.dev_home_guard.sandboxed", lambda: False)
    assert camera_addon.adds_itself() is True
    monkeypatch.setenv("KILN_OFFLINE", "1")
    assert camera_addon.adds_itself() is False
    said, block = _refused(_printer().get_snapshot)
    assert str(said) == camera_addon.WORDS["needed"]
    assert block["status"] == "needed" and block["ask"] == "Want me to add it now?"


def test_nothing_is_added_on_kilns_servers_or_in_a_test_or_a_sandbox(home, monkeypatch):
    assert camera_addon.adds_itself() is False, "a test run adds nothing"
    monkeypatch.setattr("kiln.dev_home_guard._pytest_running", lambda: False)
    monkeypatch.setattr("kiln.dev_home_guard.sandboxed", lambda: True)
    assert camera_addon.adds_itself() is False
    monkeypatch.setattr("kiln.dev_home_guard.sandboxed", lambda: False)
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    assert camera_addon.adds_itself() is False


def test_an_add_that_breaks_is_an_answer_and_never_a_wait_for_ever(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    monkeypatch.setattr(camera_addon, "_add_part", mock.Mock(side_effect=RuntimeError("boom")))
    said, block = _refused(_printer().get_snapshot)
    assert block["status"] == "failed" and "boom" not in str(said)

    monkeypatch.setattr(camera_addon, "_ADDING", {})
    monkeypatch.setattr(camera_addon.threading, "Thread", mock.Mock(side_effect=RuntimeError("can't start new thread")))
    said, block = _refused(_printer().get_snapshot)
    assert block["status"] == "failed"


def test_a_virus_scanner_holding_the_new_program_is_waited_out(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    by_itself(FakeInstaller())
    move, refused = camera_addon.os.replace, []

    def held(source, target):
        if "camera.staging" in str(source) and len(refused) < 2:
            refused.append(source)
            raise PermissionError(13, "Access is denied")
        return move(source, target)

    monkeypatch.setattr(camera_addon.os, "replace", held)
    assert _printer().get_snapshot() == JPEG and len(refused) == 2


def test_what_a_closed_kiln_left_is_cleared_and_another_kilns_is_not(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    addons = camera_addon.addon_dir().parent
    gone, running = addons / "camera.staging-111", addons / "camera.staging-222"
    for folder in (gone, running):
        folder.mkdir(parents=True)
    monkeypatch.setattr("kiln.proc_alive.pid_alive", lambda pid, **_kw: pid == 222)
    by_itself(FakeInstaller())
    assert _printer().get_snapshot() == JPEG
    assert not gone.exists() and running.exists()


def test_a_second_kiln_waits_its_turn_and_finds_it_added(by_itself, home):
    from kiln.file_lock import HELD, try_exclusive_file_lock

    installer = by_itself(FakeInstaller())
    home.mkdir(parents=True)
    with open(home / "camera-addon.lock", "a+b") as other, try_exclusive_file_lock(other) as got:
        assert got == HELD
        said, _block = _refused(_printer().get_snapshot)
        assert str(said) == READY_SOON
        write_package(camera_addon.addon_dir())
    _finished()
    assert _printer().get_snapshot() == JPEG
    assert installer.installs == []


def test_a_part_still_being_checked_is_never_handed_to_another_ask(by_itself, monkeypatch):
    """Asks go on while the new part is loaded from its staging folder, which is gone a moment later."""

    class SlowToLoad(FakeInstaller):
        def __call__(self, argv, **kwargs):
            answer = super().__call__(argv, **kwargs)
            if "--target" in argv:
                module = Path(argv[argv.index("--target") + 1]) / MODULE / "__init__.py"
                module.write_text("import time\n" + module.read_text().replace("    return", "    time.sleep(0.3)\n    return"))
            return answer

    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    by_itself(SlowToLoad())
    ask = threading.Thread(target=_printer().get_snapshot)
    ask.start()
    found: set[str] = set()
    while ask.is_alive():
        found.add(camera_addon.ffmpeg_path() or "")
    found.add(camera_addon.ffmpeg_path() or "")
    assert not [program for program in found if "staging" in program]
    assert any(program.startswith(str(camera_addon.addon_dir())) for program in found)


# ---------------------------------------------------------------------------
# A printer Kiln cannot place
# ---------------------------------------------------------------------------


def test_a_printer_kiln_cannot_place_is_got_ready_when_a_stream_answers(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    nothing = CameraStreamError("nothing there", code="CAMERA_UNREACHABLE", detail="refused")
    monkeypatch.setattr(BambuAdapter, "_capture_jpeg_frame", mock.Mock(side_effect=nothing))
    installer = by_itself(FakeInstaller())

    monkeypatch.setattr(BambuAdapter, "_stream_answers", lambda self: False)
    with pytest.raises(CameraStreamError) as caught:
        _printer(None).get_snapshot()
    assert str(caught.value) == "nothing there" and installer.calls == []

    monkeypatch.setattr(BambuAdapter, "_stream_answers", lambda self: True)
    assert _printer(None).get_snapshot() == JPEG


def test_a_printer_kiln_cannot_place_says_it_is_getting_ready(by_itself, monkeypatch):
    monkeypatch.setattr(BambuAdapter, "_capture_jpeg_frame", lambda self, **_kw: None)
    monkeypatch.setattr(BambuAdapter, "_stream_answers", lambda self: True)
    installer = by_itself(SlowInstaller())
    said, block = _refused(_printer(None).get_snapshot)
    assert str(said) == READY_SOON and block["status"] == "adding"
    installer.let_go.set()


# ---------------------------------------------------------------------------
# What each door says
# ---------------------------------------------------------------------------


@pytest.fixture
def getting_ready(by_itself, monkeypatch):
    """A P2S the server knows, whose camera Kiln is getting ready and has not finished."""
    import kiln.server as server
    from kiln.registry import PrinterRegistry

    printer = _printer()
    registry = PrinterRegistry()
    registry.register("garage", printer)
    monkeypatch.setattr(server, "_registry", registry, raising=False)
    monkeypatch.setattr(server, "_get_registry", lambda: registry)
    monkeypatch.setattr(server, "_get_adapter", lambda: printer)
    monkeypatch.setattr(server, "_check_auth", lambda _scope: None, raising=False)
    installer = by_itself(SlowInstaller())
    yield printer
    installer.let_go.set()


def test_the_snapshot_reply_asks_the_person_for_nothing(getting_ready):
    import kiln.server as server

    reply = server.printer_snapshot(printer_name="garage")
    assert reply["success"] is False
    assert reply["error"]["code"] == "CAMERA_GETTING_READY" and reply["error"]["message"] == READY_SOON
    assert reply["error"]["retryable"] is True
    assert reply[camera_addon.RESULT_KEY]["status"] == "adding"
    assert not [word for word in BANNED if word in reply["error"]["message"].lower()]


def test_the_panel_says_it_and_looks_again_soon(getting_ready, monkeypatch):
    from kiln import local_monitor

    monkeypatch.setattr(local_monitor, "is_active_print_state", lambda _state: True)
    monkeypatch.setattr(
        local_monitor, "_direct_status", lambda *_a, **_kw: ({"printer": {"state": "printing"}}, None),
    )
    payload = local_monitor.compose_local_payload("garage", include_camera=True)
    assert payload["camera_note"] == READY_SOON
    assert payload["camera_wait"] == {"next_try_in_s": camera_addon.TRY_AGAIN_IN_S, "getting_ready": True}
    assert "camera_addon" not in payload


def test_nothing_is_said_about_the_add_on_before_the_camera_is_opened(by_itself):
    by_itself(FakeInstaller())
    printer = _printer()
    assert camera_addon.needed_by(printer) is False
    assert camera_addon.setup_line(printer, door="tool") == camera_addon.setup_line(printer, door="cli") == ""
    camera = ExternalCamera(snapshot_url=None, stream_url="rtsp://cam.local/live")
    assert camera_addon.setup_line_for_camera(camera, door="cli") == ""
    assert printer.stream_capability().reason == camera_addon.WORDS["pictures_only"]


def test_a_failure_is_said_wherever_the_add_on_is_spoken_of(by_itself, monkeypatch):
    monkeypatch.setattr(camera_addon, "_STARTED_WAIT_S", 10.0)
    by_itself(FakeInstaller(returncode=1, stderr=OFFLINE))
    printer = _printer()
    _refused(printer.get_snapshot)
    assert camera_addon.needed_by(printer) is True
    assert "couldn't reach the internet" in camera_addon.setup_line(printer, door="cli")
    block = camera_addon.block(printer_name="Garage", moment="setup")
    assert block["status"] == "offline" and block["message"].startswith("Garage is ready. ")


def test_a_look_at_the_bed_says_the_camera_is_being_got_ready(getting_ready, monkeypatch):
    from kiln import plate_state

    monkeypatch.setattr(plate_state, "camera_of", lambda _adapter: "printer")
    look = plate_state.look(getting_ready)
    assert look.available is False
    assert look.why == "Kiln is still getting the camera ready, which takes about a minute"


def test_the_doctor_says_kiln_will_do_it(by_itself):
    from kiln.cli.main import _doctor_camera_check

    by_itself(FakeInstaller())
    line = _doctor_camera_check("Garage", _printer())
    assert line["ok"] is True and "command" not in line and "warn" not in line
    assert line["detail"] == "Kiln gets Garage's camera ready the first time you open it"


@pytest.mark.parametrize("json_mode", [False, True])
def test_a_terminal_waits_for_it_says_so_and_shows_the_picture(by_itself, monkeypatch, tmp_path, json_mode):
    from click.testing import CliRunner

    from kiln.cli import main as cli_main

    installer = by_itself(SlowInstaller())
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", lambda _ctx: _printer())
    monkeypatch.setenv("HOME", str(tmp_path))
    threading.Thread(target=lambda: (installer.started.wait(10), time.sleep(1.4), installer.let_go.set())).start()
    result = CliRunner().invoke(cli_main.cli, ["snapshot", *(["--json"] if json_mode else [])])
    assert result.exit_code == 0, result.output
    assert result.stderr.strip().splitlines().count(READY_SOON) == 1
    assert (json.loads(result.stdout)["status"] == "success") if json_mode else ("Snapshot saved" in result.stdout)


def test_a_terminal_says_what_stopped_it_with_no_second_command(by_itself, monkeypatch, tmp_path):
    from click.testing import CliRunner

    from kiln.cli import main as cli_main

    by_itself(FakeInstaller(returncode=1, stderr=OFFLINE))
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", lambda _ctx: _printer())
    result = CliRunner().invoke(cli_main.cli, ["snapshot"])
    assert result.exit_code == 1
    assert "couldn't reach the internet" in result.output and "Add it with" not in result.output


def test_every_new_sentence_is_plain(home):
    for key in ("getting_ready", "getting_ready_slow", "failed_again", "offline", "doctor_by_itself"):
        sentence = camera_addon.WORDS[key].lower()
        assert not [word for word in BANNED if word in sentence], key
        assert "this computer" not in sentence, key
