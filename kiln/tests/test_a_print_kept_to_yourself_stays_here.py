"""A print the person keeps to themselves never leaves this computer, and a
print not kept leaves nothing on it.

A print marked not kept, or kept on this computer only, is refused to the web
Monitor by whichever of its printer's names it is asked for, at any moment of
its start, and so is a print that carries it on.  Once a print not kept is
over, nothing of it is left here, whatever names it was filed under.  Every
other print's record, its copies and its slice are left alone.

Driven through the real start step (``PrinterAdapter.start_print``), the
printer's own status read (which sees a print end), the real bridge (its
relay handler and its tool caller) and the registered ``publish_print_twin``
tool.  Only the upload to Kiln's servers is stood in.
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import io
import itertools
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import kiln.registry as registry_module
import kiln.server as server
from kiln import auth_session, bridge_client, monitor_twin, print_keeping, resume_provenance
from kiln.printers import base as printers_base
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
from kiln.registry import PrinterRegistry, machine_fingerprint, stable_machine_fingerprint

from ._kiln_resume import reset_resume_records
from ._saved_printer_kinds import saved_entry

LEFT = "01P00A000000001"
RIGHT = "01P00A000000002"


class _Printer(PrinterAdapter):
    """A Bambu printer as one Kiln process on this computer holds it: the
    machine with *serial*, under the name that process knows it by."""

    name = "bambu"
    _DURATION_SEMANTICS = "frozen"

    def __init__(self, serial: str, known_as: str) -> None:
        self._serial = serial
        self.status = PrinterStatus.IDLE
        self.job = ""
        name_printer_for_outcomes(self, known_as)

    def get_state(self) -> PrinterState:
        return PrinterState(state=self.status, connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress(file_name=self.job or None)

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=Path(file_path).name, message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        self.status, self.job = PrinterStatus.PRINTING, file_name
        return PrintResult(success=True, message="started")


_Printer.__abstractmethods__ = frozenset()


class _Computer:
    """One computer: its Kiln folder, the prints other Kiln processes on it
    started, and the process its bridge runs in (this one)."""

    def __init__(self, folder: Path, registry: PrinterRegistry) -> None:
        self.folder = folder
        self.registry = registry
        #: Every request that left this computer for the person's account.
        self.sent: list[bytes] = []
        self._the_persons_own: set[Path] = set()
        self._call_tool = None

    def slice(self, job: str) -> Path:
        """The person's model, sliced to *job* by Kiln."""
        mesh, gcode = self.folder / f"{job}.stl", self.folder / job
        self._the_persons_own |= {mesh, gcode}
        mesh.write_text(f"solid {job}\nendsolid {job}\n")
        gcode.write_text(f"; {job}\nG28\nG1 X10 Y10 E1\n")
        monitor_twin.note_sliced(str(mesh), str(gcode))
        return gcode

    def start(self, printer: _Printer, job: str, *, sliced: bool = True, **asked) -> None:
        """Slice, upload and start *job* on *printer*, as every door does."""
        if sliced:
            printer.upload_file(str(self.slice(job)))
        result = printer.start_print(job, **asked)
        assert result.success, result.message

    def start_elsewhere(self, serial: str, known_as: str, job: str, **asked) -> None:
        """A print another Kiln process started on the printer with *serial*,
        which that process knows as *known_as*.  What that process remembers
        is its own: only what it wrote down is known here."""
        self.start(_Printer(serial, known_as), job, **asked)
        print_keeping._ended_not_kept.clear()
        reset_resume_records()

    def printer_here(self, serial: str, name: str) -> _Printer:
        """The printer with *serial*, registered in this process as *name*."""
        printer = _Printer(serial, name)
        self.registry.register(name, printer)
        return printer

    def carry_on(self, printer: _Printer, job: str, rest: str) -> None:
        """Start *rest*, a file Kiln made to carry on *job*, the print
        *printer* is holding."""
        printer.job = job
        held = next(r for r in monitor_twin.active_records() if r["file_name"] == job)
        made = self.folder / rest
        self._the_persons_own.add(made)
        made.write_text(f"; the rest of {job}\nG1 X20 Y20 E1\n")
        record, why = resume_provenance.try_record_resume(
            str(made), source=held["gcode"], adapter=printer, made_by="decorate_during_print",
        )
        assert record is not None, why
        printer.upload_file(str(made))
        self.start(printer, rest, sliced=False)

    def end(self, printer: _Printer) -> None:
        """The printer reports it is printing, then that it is not."""
        printer.status = PrinterStatus.PRINTING
        printer.get_state()
        printer.status, printer.job = PrinterStatus.IDLE, ""
        printer.get_state()

    def bridge(self, saved: dict[str, str] | None = None, active: str = "") -> None:
        """Start this computer's bridge, with the printers *saved* (each
        name's serial) in ``config.yaml``."""
        if saved:
            printers = {
                name: {**saved_entry("bambu", i), "serial": serial} for i, (name, serial) in enumerate(saved.items())
            }
            config = self.folder / ".kiln" / "config.yaml"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(yaml.safe_dump({"printers": printers, "active_printer": active}))
            server._reload_env_config()
        self._call_tool = bridge_client._default_tool_caller()

    def ask(self, name: str | None = None) -> dict:
        """The Monitor's question, about the printer *name*."""
        reply = bridge_client.handle_relay_request(
            {"request_id": "r1", "tool_name": "publish_print_twin", "args": {"printer_name": name} if name else {}},
            call_tool=self._call_tool,
            fetch_artifact=lambda token: "",
        )
        assert reply["ok"] is True, reply
        return reply["result"]

    def toolpaths_sent(self) -> list[str]:
        """The first line of every toolpath that left this computer."""
        packed = [body[body.index(b"\x1f\x8b"): body.index(b"\r\n--kiln-twin-", body.index(b"\x1f\x8b"))]
                  for body in self.sent]
        return [gzip.decompress(p).decode().splitlines()[0] for p in packed]

    def left_of(self, text: str) -> list[str]:
        """The files Kiln keeps on this computer that still hold *text*, by
        name or by content.  The person's own model and slice are theirs."""
        return sorted(
            str(path.relative_to(self.folder)) for path in self.folder.rglob("*")
            if path.is_file() and path not in self._the_persons_own
            and (text in path.name or text.encode() in path.read_bytes())
        )


@pytest.fixture
def computer(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    for name in (
        "KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_PORT", "KILN_PRINTER_BAUDRATE",
        "KILN_PRINTER_API_KEY", "KILN_PRINTER_SERIAL", "KILN_PRINTER_MODEL",
        "KILN_PRINTER_CONFIG_IGNORE_YAML", "KILN_PRINTER_MAINBOARD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    # A start's and an upload's printer-side checks, and the reading of the
    # account's choice from the account, are not what is under test here.
    monkeypatch.setattr(print_gate, "run_adapter_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(printers_base, "_preflight_upload_or_raise", lambda _a, path: path)
    monkeypatch.setattr(printers_base, "_incomplete_upload_reason", lambda _a, _path: None)
    monkeypatch.setattr(print_keeping, "_refresh_soon", lambda: None)
    # Every slice and every start is a moment after the one before.
    moments, now = itertools.count(1), datetime.now(timezone.utc)
    monkeypatch.setattr(monitor_twin, "_now_iso", lambda: (now + timedelta(seconds=next(moments))).isoformat())
    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_runtime_config_resolved", False)
    monkeypatch.setattr(
        auth_session, "resolve_api_bearer",
        lambda *a, **k: auth_session.ApiBearer(token="tok", state="license"),
    )
    here = _Computer(tmp_path, registry)

    class _Answer(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _account(request, *a, **k):
        here.sent.append(request.data)
        return _Answer(json.dumps({"status": "success", "artifact_token": "tw_1"}).encode())

    monkeypatch.setattr("urllib.request.urlopen", _account)
    print_keeping._ended_not_kept.clear()
    reset_resume_records()
    yield here
    print_keeping._ended_not_kept.clear()
    reset_resume_records()
    held = {id(a): a for a in registry.list_all().values()}
    if server._adapter is not None:
        held[id(server._adapter)] = server._adapter
    for adapter in held.values():
        with contextlib.suppress(Exception):  # teardown must never mask a failure
            adapter.disconnect()


class TestNothingOfItLeaves:
    @pytest.mark.parametrize(
        ("keeping", "filed_under", "saved", "active"),
        [
            ("not-kept", "default", {"left": LEFT, "right": RIGHT}, "right"),
            ("not-kept", "workshop", {"left": LEFT, "workshop": RIGHT}, "left"),
            ("this-computer-only", "default", {"left": LEFT}, "left"),
            ("this-computer-only", "default", {"left": LEFT, "right": RIGHT}, "right"),
            ("this-computer-only", "workshop", {"left": LEFT, "workshop": RIGHT}, "left"),
        ],
        ids=[
            "not-kept-default-names-another-printer-here", "not-kept-its-old-name-is-another-printers-now",
            "this-computer-only", "this-computer-only-default-names-another-printer-here",
            "this-computer-only-its-old-name-is-another-printers-now",
        ],
    )
    def test_it_is_refused_by_every_name(self, computer, keeping, filed_under, saved, active):
        if keeping == "not-kept":
            computer.start_elsewhere(LEFT, filed_under, "secret.gcode", keep_record=False)
        else:
            # Started while the account keeps print history on this computer
            # only.  The choice is the account by the time the Monitor asks.
            print_keeping.remember_account_choice(print_keeping.COMPUTER)
            computer.start_elsewhere(LEFT, filed_under, "secret.gcode")
            print_keeping.remember_account_choice(print_keeping.ACCOUNT)
        computer.bridge(saved, active=active)

        assert computer.ask("left")["code"] == "PRINT_NOT_SENT"
        assert computer.ask()["code"] == "PRINT_NOT_SENT"
        for name in ("default", *saved):
            assert computer.ask(name)["code"] in ("PRINT_NOT_SENT", "NO_ACTIVE_TWIN"), name
        assert computer.sent == []

    def test_a_kept_print_beside_it_still_goes(self, computer):
        computer.start_elsewhere(LEFT, "default", "secret.gcode", keep_record=False)
        computer.start_elsewhere(RIGHT, "right", "right_part.gcode")
        computer.bridge({"left": LEFT, "right": RIGHT}, active="right")

        assert computer.ask("left")["code"] == "PRINT_NOT_SENT"
        assert computer.ask("right")["file_name"] == "right_part.gcode"
        assert computer.ask("default")["file_name"] == "right_part.gcode"
        assert set(computer.toolpaths_sent()) == {"; right_part.gcode"}

    @pytest.mark.parametrize(
        ("keeping", "registered"),
        [("not-kept", False), ("this-computer-only", False), ("this-computer-only", True)],
        ids=["not-kept-by-a-terminal-command", "this-computer-only-by-a-terminal-command", "this-computer-only"],
    )
    def test_a_print_that_carries_it_on_is_as_private(self, computer, keeping, registered):
        if keeping == "not-kept":
            computer.start_elsewhere(LEFT, "default", "secret.gcode", keep_record=False)
        else:
            print_keeping.remember_account_choice(print_keeping.COMPUTER)
            computer.start_elsewhere(LEFT, "default", "secret.gcode")
            print_keeping.remember_account_choice(print_keeping.ACCOUNT)
        printer = computer.printer_here(LEFT, "workshop") if registered else _Printer(LEFT, "workshop")
        computer.bridge()

        computer.carry_on(printer, "secret.gcode", "secret_resume_L12.gcode")

        answer = computer.ask("workshop")
        assert answer["code"] == "PRINT_NOT_SENT"
        assert "secret" not in json.dumps(answer)
        assert computer.sent == []

    def test_at_any_moment_of_its_start(self, computer, monkeypatch):
        printer = computer.printer_here(LEFT, "workshop")
        computer.bridge()
        computer.start(printer, "open.gcode")
        copy = monitor_twin.shutil.copy2

        def copied_and_asked(src, dst, *a, **k):
            done = copy(src, dst, *a, **k)
            computer.ask("workshop")
            return done

        monkeypatch.setattr(monitor_twin.shutil, "copy2", copied_and_asked)
        computer.start(printer, "secret.gcode", keep_record=False)

        assert computer.ask("workshop")["code"] == "PRINT_NOT_SENT"
        assert "; secret.gcode" not in computer.toolpaths_sent()

    def test_when_it_starts_while_the_print_before_it_is_being_sent(self, computer, monkeypatch):
        printer = computer.printer_here(LEFT, "workshop")
        computer.bridge()
        computer.start(printer, "open.gcode")
        signed_in = auth_session.ApiBearer(token="tok", state="license")
        starts = iter([lambda: computer.start(printer, "secret.gcode", keep_record=False)])

        def signing_in(*a, **k):
            next(starts, lambda: None)()
            return signed_in

        monkeypatch.setattr(auth_session, "resolve_api_bearer", signing_in)

        answer = computer.ask("workshop")
        assert answer["code"] == "PUBLISH_FAILED" and "Try again" in answer["message"]
        assert computer.ask("workshop")["code"] == "PRINT_NOT_SENT"
        assert computer.sent == []

    def test_when_the_disk_is_full_as_it_starts(self, computer, monkeypatch):
        printer = computer.printer_here(LEFT, "workshop")
        computer.bridge()
        computer.start(printer, "open.gcode")

        def full(src, dst, *a, **k):
            Path(dst).write_bytes(Path(src).read_bytes()[:16])
            raise OSError(errno.ENOSPC, "No space left on device")

        with monkeypatch.context() as disk:
            disk.setattr(monitor_twin.shutil, "copy2", full)
            computer.start(printer, "secret.gcode", keep_record=False)

        assert computer.ask("workshop")["code"] == "PRINT_NOT_SENT"
        assert computer.sent == []
        computer.end(printer)
        assert computer.left_of("secret") == []


class TestNothingOfItIsLeft:
    @pytest.mark.parametrize("filed_under", ["default", "workshop"])
    def test_once_the_print_that_carried_it_on_ends(self, computer, filed_under):
        computer.start_elsewhere(LEFT, filed_under, "secret.gcode", keep_record=False)
        printer = computer.printer_here(LEFT, "workshop")
        computer.carry_on(printer, "secret.gcode", "secret_resume_L12.gcode")
        running = monitor_twin.active_twin("workshop")
        assert running["kept"] == print_keeping.NONE
        assert Path(running["original"]).read_text().startswith("; secret.gcode"), "it keeps the whole of itself"

        computer.end(printer)

        assert monitor_twin.active_records() == []
        assert computer.left_of("secret") == []

    @pytest.mark.parametrize("filed_under", ["default", "workshop"])
    @pytest.mark.parametrize("sliced", [True, False], ids=["sliced-here", "not-sliced-here"])
    @pytest.mark.parametrize("registered", [True, False], ids=["registered-here", "started-by-a-terminal-command"])
    def test_once_another_starts_when_nobody_saw_it_end(self, computer, filed_under, sliced, registered):
        computer.start_elsewhere(LEFT, filed_under, "secret.gcode", keep_record=False)
        printer = computer.printer_here(LEFT, "workshop") if registered else _Printer(LEFT, "workshop")

        computer.start(printer, "next.gcode", sliced=sliced)

        [record] = monitor_twin.active_records()
        assert record["file_name"] == "next.gcode"
        assert computer.left_of("secret") == []
        if sliced:
            assert Path(record["gcode"]).read_text().startswith("; next.gcode")
            assert Path(record["mesh"]).read_text().startswith("solid next.gcode")

    def test_under_the_name_a_printers_card_gave_its_file(self, computer):
        printer = computer.printer_here(LEFT, "workshop")
        monitor_twin.note_uploaded(str(computer.slice("secret_part.gcode")), "SECRET~1.GCO")
        computer.start(printer, "SECRET~1.GCO", sliced=False, keep_record=False)

        computer.end(printer)

        assert computer.left_of("secret") == []
        assert computer.left_of("SECRET") == []


class TestEveryOtherPrintIsLeftAlone:
    def test_on_its_printer_and_on_another(self, computer):
        computer.start_elsewhere(LEFT, "old_name", "earlier.gcode")
        computer.start_elsewhere(RIGHT, "a1-mini", "neighbor.gcode")
        computer.start_elsewhere(RIGHT, "right", "neighbor_private.gcode", keep_record=False)
        others = {r["file_name"]: r for r in monitor_twin.active_records()}
        printer = computer.printer_here(LEFT, "a1")
        computer.printer_here(RIGHT, "right")
        computer.start(printer, "secret.gcode", keep_record=False)

        computer.end(printer)

        now = {r["file_name"]: r for r in monitor_twin.active_records()}
        assert now == others, "two kept prints, and the one still running on the other printer"
        for name, record in now.items():
            assert Path(record["gcode"]).read_text().startswith(f"; {name}")
            assert Path(record["mesh"]).read_text().startswith(f"solid {name}")
            assert monitor_twin.sliced_entry_for(name) is not None
        assert computer.left_of("secret") == []

    def test_a_kept_print_of_the_same_file_keeps_its_slice(self, computer):
        computer.start_elsewhere(RIGHT, "right", "bracket.gcode")
        printer = computer.printer_here(LEFT, "left")
        computer.start(printer, "bracket.gcode", sliced=False, keep_record=False)

        computer.end(printer)

        assert [r["printer_name"] for r in monitor_twin.active_records()] == ["right"]
        assert monitor_twin.sliced_entry_for("bracket.gcode") is not None

    def test_a_slice_made_after_it_started_is_another_prints(self, computer):
        printer = computer.printer_here(LEFT, "left")
        computer.start(printer, "bracket.gcode", keep_record=False)
        computer.slice("bracket.gcode")

        computer.end(printer)

        assert monitor_twin.active_records() == []
        assert monitor_twin.sliced_entry_for("bracket.gcode") is not None
        assert not list(monitor_twin._TWIN_DIR.glob("left-*"))

    def test_a_record_not_marked_is_never_deleted(self, computer):
        computer.printer_here(LEFT, "workshop")
        computer.start_elsewhere(LEFT, "default", "kept.gcode")

        assert monitor_twin.forget_print("workshop") is False

        [record] = monitor_twin.active_records()
        assert Path(record["gcode"]).is_file() and Path(record["mesh"]).is_file()


def test_a_records_machine_is_judged_as_the_printer_registry_judges_it():
    """Two printers Kiln cannot tell apart are never taken for one."""
    known, nameless = _Printer(LEFT, "left"), _Printer("", "bench")
    at_an_address = _Printer("", "by-address")
    at_an_address._host = "192.0.2.10"
    for printer in (known, at_an_address, nameless):
        told_apart = stable_machine_fingerprint(printer) is not None
        assert monitor_twin._identifies(machine_fingerprint(printer)) is told_apart
    assert monitor_twin._identifies("") is False
