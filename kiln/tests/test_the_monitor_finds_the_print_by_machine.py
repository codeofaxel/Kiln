"""The web Monitor's 3D view finds the print its printer is running.

The Monitor asks this computer's bridge for the print on the printer it
watches, by the name the bridge announces for it.  Another Kiln process on
the same computer (the one an AI app runs) may have started that print and
filed it under another name for the same printer: ``default``, or the name
the printer had before it was renamed.  Asked by any name the printer goes
by, the answer is the newest print on that printer.  A print on another
printer, even one of the same model, never answers.

Driven through the real start step (``PrinterAdapter.start_print``), the
real bridge (its relay handler and its tool caller, started from the
printers saved in ``config.yaml``) and the registered ``publish_print_twin``
tool.  Only the upload to Kiln's servers is stood in.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import kiln.registry as registry_module
import kiln.server as server
from kiln import auth_session, bridge_client, monitor_twin, print_keeping
from kiln.printers import print_gate
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
    name_printer_for_outcomes,
)
from kiln.registry import PrinterRegistry

from ._saved_printer_kinds import saved_entry

LEFT_SERIAL = "01P00A000000001"
RIGHT_SERIAL = "01P00A000000002"


class _ElsewherePrinter(PrinterAdapter):
    """A Bambu printer as another Kiln process on this computer holds it:
    the same machine as one saved here (the same serial), under the name
    that process knows it by."""

    name = "bambu"

    def __init__(self, serial: str, known_as: str) -> None:
        self._serial = serial
        name_printer_for_outcomes(self, known_as)

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=Path(file_path).name, message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        return PrintResult(success=True, message="started")


_ElsewherePrinter.__abstractmethods__ = frozenset()


def _bambu(serial: str, index: int) -> dict[str, str]:
    """A Bambu printer as ``config.yaml`` saves it."""
    return {**saved_entry("bambu", index), "serial": serial}


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """This computer: its saved printers, prints started in another Kiln
    process on it, and its bridge.  Returns ``(start_elsewhere, bridge)``."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_PORT", "KILN_PRINTER_BAUDRATE",
        "KILN_PRINTER_API_KEY", "KILN_PRINTER_SERIAL", "KILN_PRINTER_MODEL",
        "KILN_PRINTER_CONFIG_IGNORE_YAML", "KILN_PRINTER_MAINBOARD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    # The start's printer-side checks are not what is under test here.
    monkeypatch.setattr(print_gate, "run_adapter_gate", lambda *_a, **_k: None)
    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_runtime_config_resolved", False)
    # The upload to the person's own Kiln account answers with a token.
    monkeypatch.setattr(
        auth_session, "resolve_api_bearer",
        lambda *a, **k: auth_session.ApiBearer(token="tok", state="license"),
    )

    class _Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *a, **k: _Answer(json.dumps({"status": "success", "artifact_token": "tw_1"}).encode()),
    )
    config = tmp_path / ".kiln" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    clock = itertools.count(1)
    epoch = datetime(2001, 1, 1, tzinfo=timezone.utc)

    def start_elsewhere(serial: str, known_as: str, job: str) -> None:
        """A print another Kiln process started, unnamed or named, on the
        printer with *serial*, which that process knows as *known_as*."""
        mesh, gcode = tmp_path / f"{job}.stl", tmp_path / job
        mesh.write_bytes(b"solid part\nendsolid part\n")
        gcode.write_text(f"; {job}\nG28\nG1 X10 Y10 E1\n")
        monitor_twin.note_sliced(str(mesh), str(gcode))
        assert _ElsewherePrinter(serial, known_as).start_print(job).success
        # Each start a moment after the one before.
        active = json.loads(monitor_twin._ACTIVE_FILE.read_text())
        active[monitor_twin._slug(known_as)]["started_at"] = (epoch + timedelta(seconds=next(clock))).isoformat()
        monitor_twin._ACTIVE_FILE.write_text(json.dumps(active))

    def bridge(printers: dict[str, dict], active: str):
        """This computer's bridge, started with *printers* saved; returns
        ``ask(name)``: the Monitor's question about the printer *name*."""
        config.write_text(yaml.safe_dump({"printers": printers, "active_printer": active}))
        server._reload_env_config()
        call_tool = bridge_client._default_tool_caller()

        def ask(name: str) -> dict:
            reply = bridge_client.handle_relay_request(
                {"request_id": "r1", "tool_name": "publish_print_twin", "args": {"printer_name": name}},
                call_tool=call_tool,
                fetch_artifact=lambda token: "",
            )
            assert reply["ok"] is True, reply
            return reply["result"]

        return ask

    yield start_elsewhere, bridge
    held = {id(a): a for a in registry.list_all().values()}
    if server._adapter is not None:
        held[id(server._adapter)] = server._adapter
    for adapter in held.values():
        with contextlib.suppress(Exception):  # teardown must never mask a failure
            adapter.disconnect()


def _job(answer: dict) -> str | None:
    """The print an answer is for, or ``None`` when there is none."""
    if answer.get("success"):
        return answer.get("file_name")
    assert answer.get("code") == "NO_ACTIVE_TWIN", answer
    return None


def test_a_print_filed_under_default_answers_for_the_saved_name(computer):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "default", "part.gcode")

    ask = bridge({"workshop": _bambu(LEFT_SERIAL, 0)}, active="workshop")

    assert bridge_client.BridgeClient(
        license_key="test", relay_url="ws://127.0.0.1:9", call_tool=lambda name, args: None,
    )._printers() == ("workshop",)
    assert _job(ask("workshop")) == "part.gcode"
    assert _job(ask("default")) == "part.gcode"


def test_a_print_filed_under_its_old_name_answers_after_a_rename(computer):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "workshop", "part.gcode")

    ask = bridge({"garage": _bambu(LEFT_SERIAL, 0)}, active="garage")

    assert _job(ask("garage")) == "part.gcode"


def test_two_printers_of_one_model_each_answer_with_their_own_print(computer):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "default", "left_part.gcode")
    start_elsewhere(RIGHT_SERIAL, "old_right", "right_part.gcode")

    ask = bridge({"left": _bambu(LEFT_SERIAL, 0), "right": _bambu(RIGHT_SERIAL, 1)}, active="left")

    assert _job(ask("left")) == "left_part.gcode"
    assert _job(ask("right")) == "right_part.gcode"
    assert _job(ask("default")) == "left_part.gcode"


def test_a_printer_with_no_print_of_its_own_answers_with_none(computer):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "default", "left_part.gcode")

    ask = bridge({"left": _bambu(LEFT_SERIAL, 0), "right": _bambu(RIGHT_SERIAL, 1)}, active="right")

    assert _job(ask("right")) is None
    # ``default`` names the right printer here: the left one's print, filed
    # under that name, is not its print.
    assert _job(ask("default")) is None
    assert _job(ask("left")) == "left_part.gcode"


def test_the_newest_print_on_a_printer_answers_whatever_name_it_was_filed_under(computer):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "workshop", "first.gcode")
    start_elsewhere(LEFT_SERIAL, "default", "second.gcode")

    ask = bridge({"workshop": _bambu(LEFT_SERIAL, 0)}, active="workshop")

    assert _job(ask("workshop")) == "second.gcode"


def test_a_print_carried_on_under_another_name_keeps_the_print_it_continues(computer, tmp_path):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "default", "part.gcode")
    active = json.loads(monitor_twin._ACTIVE_FILE.read_text())
    active["default"]["printer_model"] = "bambu_p1s"
    monitor_twin._ACTIVE_FILE.write_text(json.dumps(active))
    first = active["default"]
    bridge({"workshop": _bambu(LEFT_SERIAL, 0)}, active="workshop")
    rest = tmp_path / "part_resume_L12.gcode"
    rest.write_text("; the rest of the print\nG1 X20 Y20 E1\n")

    monitor_twin.note_print_started(
        "workshop", rest.name, machine=first["machine"],
        continues=(str(rest), monitor_twin._sha256(first["gcode"])),
    )

    record = monitor_twin.active_twin("workshop")
    assert record["file_name"] == rest.name
    assert Path(record["original"]).read_text() == Path(first["gcode"]).read_text()
    assert Path(record["mesh"]).read_bytes() == Path(first["mesh"]).read_bytes()
    assert Path(record["mesh"]).name.startswith("workshop-")
    assert record["printer_model"] == "bambu_p1s"


def test_a_print_not_kept_is_found_and_deleted_by_any_name_of_its_printer(computer):
    start_elsewhere, bridge = computer
    start_elsewhere(LEFT_SERIAL, "default", "secret.gcode")
    active = json.loads(monitor_twin._ACTIVE_FILE.read_text())
    active["default"]["kept"] = print_keeping.NONE
    monitor_twin._ACTIVE_FILE.write_text(json.dumps(active))

    ask = bridge({"workshop": _bambu(LEFT_SERIAL, 0)}, active="workshop")

    assert ask("workshop")["code"] == "PRINT_NOT_SENT"
    assert print_keeping.level_of("workshop", "secret.gcode") == print_keeping.NONE
    assert print_keeping.print_ended("workshop") is True
    assert monitor_twin.active_records() == []
    assert not list(monitor_twin._TWIN_DIR.glob("default-*"))
    assert monitor_twin.active_twin("workshop") is None
