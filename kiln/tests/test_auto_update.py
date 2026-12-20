"""A Kiln its servers no longer accept updates itself; only a print holds it.

Through the reply hooks the server installs (the update itself, the update
offer, the restart), with the installer, the restart scheduler and the
bridge restart recorded instead of run, a sleeping process standing in for a
running bridge, a print watchdog standing in for a watched print, and a
throwaway home.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import kiln
import kiln.server as server
from kiln import auto_update, self_update, update_nudge, update_restart, version_check

TARGET = "99.0.0"
WHY = "Kiln 99 keeps a print from starting on a printer marked for repair."


class _Result:
    """A tool result as the lowlevel handler hands it to a reply hook."""

    def __init__(self) -> None:
        self.structuredContent = {"success": True}
        self.isError = False
        self.content: list = []


class _Watchdog:
    running = True

    def status(self) -> dict:
        return {"running": self.running, "flags": []}

    def stop(self, timeout: float | None = None) -> None:
        self.running = False


class _Installer:
    """Stands in for the installer: records each run, can be held mid-run,
    and answers as an update, a failure or nothing to do."""

    def __init__(self) -> None:
        self.runs = 0
        self.hold = threading.Event()
        self.hold.set()
        self.status = "updated"

    def __call__(self, **kwargs) -> dict:
        probe = kwargs.get("print_active")
        if probe is not None and probe():
            return {"ok": False, "status": "deferred_active_print", "current": kiln.__version__}
        self.runs += 1
        assert self.hold.wait(10), "the installer was never released"
        if self.status == "updated":
            return {
                "ok": True, "status": "updated", "current": kiln.__version__, "installed": TARGET,
                "restart_required": True, "message": f"Updated Kiln {kiln.__version__} → {TARGET}.",
            }
        if self.status == "already_latest":
            return {"ok": True, "status": "already_latest", "current": kiln.__version__}
        if self.status == "busy":
            return {"ok": False, "status": "busy", "current": kiln.__version__}
        return {"ok": False, "status": "failed", "current": kiln.__version__, "command": "uv tool upgrade kiln3d"}


@pytest.fixture(autouse=True)
def _computer(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("KILN_HOSTED_MULTITENANT", "KILN_OFFLINE", self_update.MANAGED_UPDATE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auto_update, "installed_as_a_package", lambda: True)
    monkeypatch.setattr(version_check, "installed_version", lambda: kiln.__version__)
    monkeypatch.setattr("kiln.daily_stats.record_update_nudge", lambda stage: None)
    monkeypatch.setattr("kiln.serve_siblings.printing_now", lambda: {})
    monkeypatch.setattr(server, "_print_watchdogs", {})
    monkeypatch.setattr(server, "_watchers", {})
    monkeypatch.setattr(server, "_first_layer_monitors", {})
    for module in (auto_update, update_restart, update_nudge):
        module._reset_for_tests()
    update_restart.mark_serving()
    yield
    for module in (auto_update, update_restart, update_nudge):
        module._reset_for_tests()


@pytest.fixture
def installer(monkeypatch) -> _Installer:
    fake = _Installer()
    monkeypatch.setattr(self_update, "perform_upgrade", fake)
    return fake


@pytest.fixture
def restarts(monkeypatch) -> list:
    seen: list = []

    def schedule(clean_env: bool = True, *, on_failure=None) -> dict:
        seen.append(on_failure)
        return {"relaunch": "in-place", "relaunch_note": "", "stripped": [], "keeps_connection": True}

    monkeypatch.setattr(server, "_schedule_restart", schedule)
    return seen


@pytest.fixture
def cycles(monkeypatch) -> list:
    seen: list = []
    monkeypatch.setattr("kiln.cli.bridge_commands.cycle_running_bridge", lambda: seen.append(1) or True)
    return seen


@pytest.fixture
def bridge(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    state = Path(tmp_path, ".kiln", "bridge.state")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"pid": proc.pid, "connected": True, "version": kiln.__version__}))
    yield state
    proc.kill()
    proc.wait()


def _servers_require(target: str = TARGET) -> None:
    version_check.note_server_verdict({"blocking": True, "target": target, "reason": WHY})


def _reply() -> dict | None:
    """One tool reply, through every update hook in the order the server
    installs them."""
    result = _Result()
    for hook in (auto_update._at_reply, update_nudge._attach, update_restart._at_reply):
        hook(result, None, "printer_status")
    return result.structuredContent.get(auto_update.RESULT_KEY)


def _reply_then_install(installer: "_Installer") -> dict | None:
    """One reply that starts the install, with the installer held until the
    reply is out, so the reply and the install's end never race."""
    installer.hold.clear()
    said = _reply()
    installer.hold.set()
    _installed()
    return said


def _installed(timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if auto_update._state != auto_update.INSTALLING:
            return
        time.sleep(0.01)
    raise AssertionError("the install never finished")


def test_below_the_floor_the_first_reply_updates_and_the_next_restarts(installer, restarts, cycles, bridge):
    _servers_require()
    installer.hold.clear()

    first = _reply()

    assert first and first["automatic"] is True and first["required"] is True
    # A restart is said only once the new Kiln is on disk (the second reply).
    assert first["say"] == f"Kiln {TARGET} is required, so Kiln is updating itself now."
    assert first["why"] == WHY
    assert "action" not in first and "Update now?" not in first["say"], "the person was asked"
    assert restarts == [], "restarted before the new Kiln was on disk"

    installer.hold.set()
    _installed()
    second = _reply()

    assert installer.runs == 1
    assert second and second["restarting"] is True
    assert second["say"] == (
        f"Kiln is updated to {TARGET} and restarting now, along with its bridge on this "
        "computer; it will be back in a few seconds."
    )
    assert len(restarts) == 1 and len(cycles) == 1
    assert _reply() is None, "said twice"
    assert installer.runs == 1 and len(restarts) == 1


def test_a_running_print_holds_the_update_until_it_ends(installer, restarts, cycles, bridge):
    _servers_require()
    server._print_watchdogs["garage"] = _Watchdog()

    said = _reply()

    assert said and said["waiting_for_print"] == ["garage"]
    assert said["say"] == (
        f"Kiln {TARGET} is required. A print is running on garage, so Kiln will update itself when it ends."
    )
    assert installer.runs == 0 and restarts == [] and cycles == [], "touched Kiln during a print"
    assert _reply() is None and installer.runs == 0, "said again, or installed, while still printing"

    server._install_print_lifecycle_hooks()
    from kiln.printers.base import fire_print_ended_hooks

    fire_print_ended_hooks("garage")
    auto_update._checked_at = 0.0  # a minute later
    _reply_then_install(installer)
    after = _reply()

    assert installer.runs == 1
    assert after and after["restarting"] is True and len(restarts) == 1 and len(cycles) == 1


def test_a_printer_that_cannot_be_read_holds_it_too(installer, restarts, monkeypatch):
    _servers_require()
    monkeypatch.setattr(
        "kiln.serve_siblings.printing_now", lambda: {"unknown": True, "unknown_names": ["shop"]}
    )

    said = _reply()

    assert said and said["waiting_for_print"] == ["shop"]
    assert installer.runs == 0 and restarts == []


def test_a_print_kiln_started_and_never_saw_end_holds_it(installer, restarts, monkeypatch):
    _servers_require()
    monkeypatch.setattr(update_restart, "open_prints", lambda now=None: ["a1"])

    said = _reply()

    assert said and said["waiting_for_print"] == ["a1"] and installer.runs == 0


def test_nothing_happens_unless_the_servers_require_it(installer, restarts):
    version_check.note_server_verdict({"blocking": False, "target": TARGET})

    assert _reply() is None
    assert installer.runs == 0 and restarts == []


def test_a_copy_that_does_not_update_itself_is_asked_as_before(installer, restarts, monkeypatch):
    _servers_require()
    monkeypatch.setattr(auto_update, "installed_as_a_package", lambda: False)

    said = _reply()

    assert said and said["say"] == f"Kiln {TARGET} is required. Update now?"
    assert said["action"] == "upgrade_kiln"
    assert installer.runs == 0 and restarts == []


def test_a_copy_another_program_updates_is_left_to_it(installer, monkeypatch):
    _servers_require()
    monkeypatch.setenv(self_update.MANAGED_UPDATE_ENV, "brew upgrade kiln")

    _reply()

    assert installer.runs == 0


def test_never_on_the_shared_server(installer, monkeypatch):
    _servers_require()
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")

    assert _reply() is None and installer.runs == 0


def test_an_update_that_fails_says_the_line_that_does_it_by_hand_once(installer, restarts):
    _servers_require()
    installer.status = "failed"

    _reply_then_install(installer)
    said = _reply()

    assert said and said["command"] == "uv tool upgrade kiln3d"
    assert said["say"] == (
        f"Kiln {TARGET} is required, and Kiln could not update itself on this computer. "
        "Update it with `uv tool upgrade kiln3d`, then restart Kiln."
    )
    assert _reply() is None and installer.runs == 1 and restarts == []


def test_a_server_starting_up_asks_and_updates_before_the_first_call(installer, restarts, monkeypatch):
    asked: list = []

    def refresh_plan() -> None:
        asked.append(1)
        _servers_require()

    monkeypatch.setattr("kiln.account_plan.refresh_plan", refresh_plan)

    auto_update.kick()
    deadline = time.monotonic() + 10
    while auto_update._state != auto_update.INSTALLED and time.monotonic() < deadline:
        time.sleep(0.01)

    assert asked == [1] and installer.runs == 1
    assert restarts == [], "restarted with no reply to say it on"
    said = _reply()
    assert said and said["restarting"] is True and len(restarts) == 1


def test_the_bridge_updates_itself_and_starts_again(installer):
    _servers_require()
    started: list = []

    state = auto_update.bridge_tick(restart=lambda: started.append(1))

    assert state == auto_update.DONE and installer.runs == 1 and started == [1]


def test_the_bridge_waits_for_a_print(installer):
    _servers_require()
    server._print_watchdogs["garage"] = _Watchdog()
    started: list = []

    state = auto_update.bridge_tick(restart=lambda: started.append(1))

    assert state == auto_update.WAITING and installer.runs == 0 and started == []


def test_a_source_checkout_is_not_an_installed_package(monkeypatch):
    monkeypatch.undo()  # the real check, on this test run's own Kiln

    from importlib import metadata

    try:
        direct = metadata.distribution("kiln3d").read_text("direct_url.json") or ""
    except metadata.PackageNotFoundError:
        direct = '"editable": true'
    if "editable" in direct or "site-packages" not in kiln.__file__:
        assert auto_update.installed_as_a_package() is False


def test_a_source_folder_with_package_metadata_beside_it_is_not_an_installed_package(monkeypatch):
    """Package metadata sitting next to a source folder (a build leaves it
    there) names that folder as the package's own.  Kiln running from it is
    still a source folder: an installer does not replace it."""
    monkeypatch.undo()  # the real check

    from importlib import metadata
    from pathlib import Path

    source = Path(kiln.__file__).resolve().parent

    class _BesideTheSource:
        files = ()

        def locate_file(self, name):
            return source.parent / name

    assert "site-packages" not in source.parts and "dist-packages" not in source.parts
    monkeypatch.setattr(metadata, "distribution", lambda name: _BesideTheSource())
    assert auto_update.installed_as_a_package() is False


def test_the_bridge_looks_on_its_own_and_restarts_the_way_the_command_does(installer, monkeypatch):
    from kiln import bridge_client

    _servers_require()
    ran: list = []
    from kiln import run_program

    monkeypatch.setattr(run_program, "Popen", lambda argv, **kw: ran.append((argv, kw)))
    monkeypatch.setattr(bridge_client, "_SELF_UPDATE_FIRST_S", 0.01)

    stop = bridge_client._start_self_update_watch()
    deadline = time.monotonic() + 10
    while not ran and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()

    assert installer.runs == 1
    assert [argv for argv, _ in ran] == [[sys.executable, "-m", "kiln", "bridge", "restart"]]
    assert ran[0][1].get("start_new_session") is True, "the restart would end with the bridge it stops"


def test_a_required_version_not_yet_published_is_said_once_and_tried_again(installer, restarts):
    """The servers can require a version before it can be downloaded: the
    person is told that once, never told a restart is coming, and the
    install is tried again later."""
    _servers_require()
    installer.status = "already_latest"

    _reply_then_install(installer)
    said = _reply()

    assert said and "isn't available to download yet" in said["say"] and "restart" not in said["say"]
    assert _reply() is None, "said twice"
    assert installer.runs == 1 and restarts == []
    assert auto_update.owns(version_check.required_update()), "another notice asked to update to it"

    auto_update._failed_at -= auto_update._RETRY_S + 1
    installer.status = "updated"
    _reply_then_install(installer)
    assert installer.runs == 2, "never tried again"


def test_while_another_kiln_updates_this_one_says_so_and_does_not_run_a_second(installer, restarts):
    _servers_require()
    installer.status = "busy"

    _reply_then_install(installer)
    said = _reply()

    assert said and "another Kiln on this computer is updating it" in said["say"]
    assert installer.runs == 1 and restarts == []


def test_two_kilns_never_run_the_installer_at_once(tmp_path, monkeypatch):
    """The real install step takes one lock per computer: a second Kiln that
    asks while the first holds it runs nothing and says why."""
    import threading

    import subprocess

    monkeypatch.setenv("KILN_HOME", str(tmp_path))
    monkeypatch.setattr(self_update, "managed_update_command", lambda: None)
    monkeypatch.setattr(self_update, "update_argvs", lambda **_kw: [["installer", "kiln3d"]])
    started, release, ran = threading.Event(), threading.Event(), []

    def slow_installer(argv, **_kw):
        ran.append(argv)
        started.set()
        release.wait(10)
        return subprocess.CompletedProcess(argv, 0, "", "")

    first: list = []
    worker = threading.Thread(
        target=lambda: first.append(self_update.perform_upgrade(force=True, runner=slow_installer)),
    )
    worker.start()
    assert started.wait(10)
    second = self_update.perform_upgrade(force=True, runner=slow_installer)
    release.set()
    worker.join(10)

    assert second["status"] == "busy" and "Another Kiln on this computer" in second["message"]
    assert len(ran) == 1 and first and first[0]["status"] != "busy"


def test_the_new_kiln_on_disk_restarts_once_not_twice(installer, restarts, cycles, bridge, monkeypatch):
    """Once the installer has run, the Kiln on disk is the required one and
    only the running one is old; the offer's own restart for that case
    leaves this update's restart alone."""
    _servers_require()
    _reply_then_install(installer)
    monkeypatch.setattr(version_check, "installed_version", lambda: TARGET)

    said = _reply()

    assert said and said["restarting"] is True and said["automatic"] is True
    assert len(restarts) == 1 and len(cycles) == 1, "the restart was scheduled twice"
    assert _reply() is None and len(restarts) == 1
