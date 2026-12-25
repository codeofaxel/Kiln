"""A printer marked needs repair takes no print nobody asked for in that moment.

A person who starts a print on a printer they marked needs repair gets it,
with one warning sentence: they asked for that print, on that printer, then.
Every other start -- a queued job, a standing window, always allow, a plate
derived from another yes, a yes stored earlier and granted again -- is
refused at the printer before anything is sent.  The queue holds such jobs
off that printer, sends work it could take elsewhere to a printer in good
standing, and says why a job waits.  Job routing never offers the printer,
probed or not.

The rule sits in the start template every door reaches, so a door added
later is held to it without knowing it exists, and every consent source is
decided here: a new one is treated as nobody asking until it is named.
"""

from __future__ import annotations

import os

import pytest

from kiln import machine_repairs as pr
from kiln import persistence as persistence_mod
from kiln import preview_evidence, print_consent, print_signoff, server
from kiln.persistence import KilnDB
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)
from kiln.quoted_text import fence

#: The sources that are a person's yes for one print, given in the call
#: that starts it.
PERSON_ASKED = {
    print_consent.SOURCE_ELICITED,
    print_consent.SOURCE_TERMINAL,
    print_consent.SOURCE_CODE,
    print_consent.SOURCE_HOSTED_APPROVAL,
    print_consent.SOURCE_PREVIEW_TOKEN,
}
#: The sources that start a print nobody is asked about at that moment.
NOBODY_ASKED = {
    print_consent.SOURCE_STANDING_OPT_IN,
    print_consent.SOURCE_CI_BYPASS,
    print_consent.SOURCE_DERIVED,
    print_consent.SOURCE_WINDOW,
    print_consent.SOURCE_ALWAYS,
    print_consent.SOURCE_HOSTED_DELEGATION,
    print_signoff.SOURCE_QUEUED,
    print_signoff.SOURCE_PRIOR_APPROVAL,
    print_signoff.SOURCE_RESUME,
}


class _Printer(PrinterAdapter):
    """A real adapter subclass, so every start runs the whole template."""

    def __init__(self, serial: str, *, extensions: tuple[str, ...] | None = None) -> None:
        self.serial = serial
        self.host = ""
        self.sent: list[str] = []
        self._extensions = extensions

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        if self._extensions is not None:
            return PrinterCapabilities(supported_extensions=self._extensions)
        return PrinterCapabilities()

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True, state_age_seconds=3600.0)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name="part.gcode", path="part.gcode", size_bytes=1)]

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=os.path.basename(file_path), message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        self.sent.append(file_name)
        return PrintResult(success=True, message="started")

    def cancel_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def pause_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def emergency_stop(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def _load_filament_impl(self, plan):
        raise NotImplementedError

    def _unload_filament_impl(self, plan):
        raise NotImplementedError

    def _purge_filament_impl(self, plan):
        raise NotImplementedError

    def set_tool_temp(self, target: float) -> bool:
        return True

    def set_bed_temp(self, target: float) -> bool:
        return True

    def send_gcode(self, commands: list[str]) -> bool:
        return True

    def delete_file(self, file_path: str) -> bool:
        return True


@pytest.fixture
def db(tmp_path):
    return KilnDB(str(tmp_path / "kiln.db"))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path, db):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.setattr(persistence_mod, "get_db", lambda: db)
    monkeypatch.setattr(server, "_read_config_printers", lambda: {})
    preview_evidence._reset_for_tests()
    print_signoff._reset_for_tests()
    print_consent._reset_for_tests()
    yield
    preview_evidence._reset_for_tests()
    print_signoff._reset_for_tests()
    print_consent._reset_for_tests()


def _registered(name: str, serial: str, **kwargs) -> _Printer:
    """A printer as a door meets it: registered, so its starts need a yes."""
    from kiln.registry import PrinterRegistry

    printer = _Printer(serial, **kwargs)
    PrinterRegistry().register(name, printer)
    return printer


# ---------------------------------------------------------------------------
# Every consent source is decided
# ---------------------------------------------------------------------------


def test_every_consent_source_is_decided():
    """A source added later counts as nobody asking until it is named in
    :data:`kiln.print_signoff.PERSON_NOW_SOURCES`; this test makes the
    choice a conscious one."""
    sources = {
        value
        for module in (print_consent, print_signoff)
        for key, value in vars(module).items()
        if key.startswith("SOURCE_") and isinstance(value, str)
    }
    assert sources == PERSON_ASKED | NOBODY_ASKED, sorted(sources ^ (PERSON_ASKED | NOBODY_ASKED))
    assert print_signoff.PERSON_NOW_SOURCES == PERSON_ASKED


# ---------------------------------------------------------------------------
# The start template, which every door reaches
# ---------------------------------------------------------------------------


class TestTheStart:
    @pytest.fixture(autouse=True)
    def _consent_not_under_test(self, monkeypatch):
        # The consent check is not what is under test: the yes each test
        # grants is still the one the start reads.
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")

    def test_a_persons_own_yes_starts_with_the_warning(self, db):
        printer = _registered("a1", "SERIAL-A")
        pr.mark(printer, "needed", db=db)
        print_signoff.grant("start_print", "part.gcode", "a1", source=print_consent.SOURCE_ELICITED)
        result = printer.start_print("part.gcode")
        assert result.success is True and printer.sent == ["part.gcode"]
        assert "a1 is marked as out of use or needing repair since " in result.message and "started as asked" in result.message

    @pytest.mark.parametrize("source", sorted(NOBODY_ASKED))
    def test_a_start_nobody_asked_for_is_refused_before_anything_is_sent(self, db, source):
        printer = _registered("a1", "SERIAL-A")
        pr.mark(printer, "needed", db=db)
        print_signoff.grant("scheduler", "part.gcode", "a1", source=source)
        result = printer.start_print("part.gcode")
        assert printer.sent == []
        assert result.success is False and result.refused_before_send is True
        assert result.code == pr.NEEDS_REPAIR_CODE
        assert result.message.startswith("a1 is marked as out of use or needing repair since ")
        assert f"did not start {fence('part.gcode')} on it without you" in result.message
        # The sentence names no tool; what an assistant calls travels beside it.
        assert "set_machine_repair" not in result.message and "say so and it can print again" in result.message

    def test_a_persons_yes_given_earlier_and_granted_again_is_refused(self, db):
        """A job queued with a person's yes yesterday starts tonight with
        nobody there: the yes was not about the printer as it stands now."""
        printer = _registered("a1", "SERIAL-A")
        pr.mark(printer, "needed", db=db)
        print_signoff.grant_from_record(
            {"source": print_consent.SOURCE_ELICITED}, tool="scheduler", file_name="part.gcode", printer_name="a1",
        )
        result = printer.start_print("part.gcode")
        assert printer.sent == [] and result.code == pr.NEEDS_REPAIR_CODE

    def test_no_yes_at_all_is_refused(self, db):
        printer = _registered("a1", "SERIAL-A")
        pr.mark(printer, "needed", db=db)
        result = printer.start_print("part.gcode")
        assert printer.sent == [] and result.code == pr.NEEDS_REPAIR_CODE

    def test_a_printer_in_good_standing_or_repaired_starts_as_before(self, db):
        printer = _registered("a1", "SERIAL-A")
        print_signoff.grant("scheduler", "part.gcode", "a1", source=print_signoff.SOURCE_QUEUED)
        assert printer.start_print("part.gcode").message == "started"
        pr.mark(printer, "needed", db=db)
        pr.mark(printer, "done", kind="nozzle", db=db)
        print_signoff.grant("scheduler", "part.gcode", "a1", source=print_signoff.SOURCE_QUEUED)
        assert printer.start_print("part.gcode").message == "started"
        assert printer.sent == ["part.gcode", "part.gcode"]


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


def _queue_and_scheduler(tmp_path, registry):
    from kiln.events import EventBus
    from kiln.queue import PrintQueue
    from kiln.scheduler import JobScheduler

    queue = PrintQueue(db_path=str(tmp_path / "q.db"))
    return queue, JobScheduler(queue, registry, EventBus(), poll_interval=0.01)


class TestTheQueue:
    @pytest.fixture(autouse=True)
    def _no_yes_needed(self, monkeypatch):
        # A job's stored yes is not what is under test here.
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")

    def test_a_job_for_any_printer_goes_to_the_one_in_good_standing(self, tmp_path, db):
        from kiln.registry import PrinterRegistry

        registry = PrinterRegistry()
        broken, fine = _Printer("SERIAL-A"), _Printer("SERIAL-B")
        registry.register("a1", broken)
        registry.register("b1", fine)
        pr.mark(broken, "needed", db=db)
        queue, scheduler = _queue_and_scheduler(tmp_path, registry)
        job = queue.submit("part.gcode", None, "test")
        scheduler.tick()
        assert broken.sent == [] and fine.sent == ["part.gcode"]
        assert queue.get_job(job).status.value != "queued"

    def test_a_job_for_the_marked_printer_waits_and_says_why(self, tmp_path, db):
        from kiln.registry import PrinterRegistry

        registry = PrinterRegistry()
        broken = _Printer("SERIAL-A")
        registry.register("a1", broken)
        pr.mark(broken, "needed", db=db)
        queue, scheduler = _queue_and_scheduler(tmp_path, registry)
        job = queue.submit("part.gcode", "a1", "test")
        scheduler.tick()
        assert broken.sent == []
        waiting = queue.get_job(job)
        assert waiting.status.value == "queued"
        note = waiting.metadata["waiting"]
        assert note["kind"] == "repair" and note["printers"] == ["a1"]
        assert "a1, which is marked as out of use or needing repair" in note["sentence"]
        assert "set_machine_repair" not in note["sentence"] and "back to normal" in note["sentence"]

    def test_a_mark_made_after_the_pick_puts_the_job_back_in_line(self, tmp_path, db, monkeypatch):
        """The printer is marked between the queue's pick and the start: the
        start is refused at the printer and the job waits, never fails."""
        from kiln.registry import PrinterRegistry
        from kiln.scheduler import JobScheduler

        registry = PrinterRegistry()
        broken = _Printer("SERIAL-A")
        registry.register("a1", broken)
        pr.mark(broken, "needed", db=db)
        monkeypatch.setattr(JobScheduler, "_marked_needs_repair", lambda self, name: False)
        queue, scheduler = _queue_and_scheduler(tmp_path, registry)
        job = queue.submit("part.gcode", "a1", "test")
        summary = scheduler.tick()
        assert broken.sent == [] and summary["failed"] == []
        waiting = queue.get_job(job)
        assert waiting.status.value == "queued"
        assert waiting.metadata["waiting"]["kind"] == "repair"


class TestQueueing:
    """A printer marked needs repair is out of the queue: a new job for it is
    refused before any approval is asked for, and nothing is queued."""

    @pytest.fixture
    def marked(self, db, monkeypatch, tmp_path):
        from kiln.queue import PrintQueue

        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
        monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
        queue = PrintQueue(db_path=str(tmp_path / "q.db"))
        monkeypatch.setattr(server, "_get_queue", lambda: queue)
        printer = _Printer("SERIAL-Q")
        server._get_registry().register("q1", printer)
        pr.mark(printer, "needed", db=db)
        yield queue
        server._get_registry().unregister("q1")

    def test_a_job_for_the_marked_printer_is_refused_and_not_queued(self, marked):
        from kiln.plugins.queue_tools import submit_job

        out = submit_job(file_name="part.gcode", printer_name="q1")
        assert out["success"] is False and out["error"]["code"] == pr.NEEDS_REPAIR_CODE
        assert "q1 is marked as out of use or needing repair, so Kiln won't queue a print for it." in out["error"]["message"]
        assert marked.list_jobs() == []

    def test_a_job_for_any_printer_is_queued_as_before(self, marked):
        from kiln.plugins.queue_tools import submit_job

        out = submit_job(file_name="part.gcode")
        assert out["success"] is True and len(marked.list_jobs()) == 1

    # --- every door says it before anyone is asked, and the mark says what it holds back ---

    def test_marking_it_says_what_the_mark_now_holds_back(self, marked, db):
        """Marking a printer needs repair tells the person everything the
        mark holds back: queued jobs, standing windows and always allow, as
        well as routing, and that their own start still runs."""
        printer = server._get_registry().get("q1")
        out = pr.mark(printer, "needed", db=db)
        for words in ("queued job", "standing-window", "always-allow", "routing skips it", "still runs"):
            assert words in out["next"], (words, out["next"])


    def test_the_terminal_says_no_before_it_asks_for_a_yes(self, marked, monkeypatch):
        """``kiln queue submit --printer q1`` refuses for the repair mark
        before the person at the terminal is asked to approve anything:
        nobody is asked for a yes to a print that cannot be queued."""
        from click.testing import CliRunner

        from kiln.cli import print_gate
        from kiln.cli.main import cli

        asked: list[str] = []
        monkeypatch.setattr(
            print_gate, "confirm_print_at_terminal", lambda **kw: asked.append(kw.get("tool", "")) or True,
        )
        result = CliRunner().invoke(cli, ["queue", "submit", "part.gcode", "--printer", "q1"], input="y\n")
        assert result.exit_code == 1, result.output
        assert asked == []
        assert "q1 is marked as out of use or needing repair, so Kiln won't queue a print for it." in result.output
        assert marked.list_jobs() == []


# ---------------------------------------------------------------------------
# Job routing, probed or not
# ---------------------------------------------------------------------------


def test_routing_keeps_the_mark_on_a_printer_it_could_not_probe(db):
    """Every printer advertises only 3MF, so a G-code job falls back to the
    unprobed list; the marked printer still carries its repair block."""
    from kiln.routing_candidates import collect_routing_candidates

    broken = _Printer("SERIAL-A", extensions=(".3mf",))
    broken._kiln_registered_name = "a1"
    pr.mark(broken, "needed", db=db)
    candidates = collect_routing_candidates(adapters={"a1": broken}, material="PLA", file_extension=".gcode")
    assert [c["printer_id"] for c in candidates] == ["a1"]
    assert candidates[0]["status"] == "unknown"
    assert candidates[0]["repair"]["status"] == "needed"
