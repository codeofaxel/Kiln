"""The schedule runner: pace the print the schedule was made for, and only it.

The runner decides no speed -- a schedule arrives checked -- and does the
one thing only the computer attached to the printer can: watch the layer and
set each segment's speed as the print reaches it.  These tests hold what it
must refuse (a malformed schedule, a printer with nothing printing), when it
must stop (the print ended, a different print appeared, it was asked to),
and that a backend naming no job is not read as a different one.  A print
Kiln has just started is paced once the printer shows it, never by what the
printer still shows of the print before.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

from kiln import monitor_twin
from kiln import speed_schedule_runner as runner
from kiln.printers import job_identity
from kiln.printers.base import CommandVerdict, JobProgress, PrinterError, PrinterState, PrinterStatus
from tests._a_printer_day import APrinterDay


class _Printer:
    def __init__(self, layers, *, state=PrinterStatus.PRINTING, job_id="job-1", file_name="part.gcode"):
        self.layers = list(layers)
        self.state = state
        self.job_id = job_id
        self.file_name = file_name
        self.sent: list[str] = []
        self.presets: list[str] = []
        self.refuse = False
        self.looks = 0

    def get_state(self):
        return PrinterState(state=self.state, connected=True, tool_temp_actual=200.0,
                            tool_temp_target=200.0, bed_temp_actual=60.0, bed_temp_target=60.0)

    def get_job(self):
        self.looks += 1
        layer = self.layers.pop(0) if len(self.layers) > 1 else self.layers[0]
        return JobProgress(file_name=self.file_name, completion=10.0, current_layer=layer,
                           total_layers=100, job_id=self.job_id, print_time_seconds=120)

    def send_gcode(self, commands):
        self.sent.extend(commands)
        return CommandVerdict.accepted_only("sent") if not self.refuse else CommandVerdict.refused("no")


class BambuPrinter(_Printer):
    def set_speed_profile(self, profile):
        self.presets.append(profile)
        return CommandVerdict.accepted_only("set")


SCHEDULE = [
    {"from_layer": 1, "to_layer": 5, "speed_percent": 100},
    {"from_layer": 6, "to_layer": 10, "speed_percent": 140},
    {"from_layer": 11, "to_layer": 20, "speed_percent": 80},
]


def _run_until_done(printer, schedule=SCHEDULE, **kw):
    run = runner.start(schedule, lambda: printer, poll_s=0.005, **kw)
    deadline = time.time() + 5
    while run.thread.is_alive() and time.time() < deadline:
        time.sleep(0.01)
    runner.stop(run)
    return run


def _until_looked(printer: _Printer, times: int) -> None:
    """Return once *printer* has been asked for its job *times* times: every speed due at the looks before is set."""
    by = time.monotonic() + 30.0
    while printer.looks < times:
        assert time.monotonic() < by, f"asked only {printer.looks} times"
        time.sleep(0.002)


class TestTheSchedule:
    @pytest.mark.parametrize(
        "schedule",
        [
            [], "fast", None,
            [{"from_layer": 1, "to_layer": 5}],
            [{"from_layer": 5, "to_layer": 1, "speed_percent": 100}],
            [{"from_layer": -1, "to_layer": 5, "speed_percent": 100}],
            [{"from_layer": 1, "to_layer": 5, "speed_percent": 5}],
            [{"from_layer": 1, "to_layer": 5, "speed_percent": 400}],
            [{"from_layer": 1, "to_layer": 5, "speed_percent": True}],
            [{"from_layer": 1, "to_layer": 5, "speed_percent": 100}, {"from_layer": 3, "to_layer": 8, "speed_percent": 100}],
            [{"from_layer": i, "to_layer": i, "speed_percent": 100} for i in range(65)],
        ],
    )
    def test_a_malformed_schedule_is_refused_before_anything_runs(self, schedule):
        with pytest.raises(runner.ScheduleRefused):
            runner.parse_segments(schedule)

    def test_segments_are_sorted(self):
        segs = runner.parse_segments([SCHEDULE[2], SCHEDULE[0], SCHEDULE[1]])
        assert [s.from_layer for s in segs] == [1, 6, 11]
        assert runner.segment_for(segs, 7) == 1 and runner.segment_for(segs, 25) is None


class TestTheRun:
    def test_each_segment_is_set_once_as_the_print_reaches_it(self):
        printer = _Printer([1, 1, 2, 6, 7, 11, 12, 12])  # the first read is the start's own
        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.005)
        _until_looked(printer, 12)
        runner.stop(run)
        assert printer.sent == ["M220 S100", "M220 S140", "M220 S80", "M220 S100"]  # the last as it is stopped
        assert [pct for _l, pct in run.applied] == [100, 140, 80]

    def test_a_bambu_takes_the_nearest_preset(self):
        printer = BambuPrinter([1, 1, 6, 11, 11])
        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.005)
        _until_looked(printer, 9)
        runner.stop(run)
        assert printer.presets == ["standard", "sport", "standard"] and printer.sent == []  # 80% is nearer standard than silent

    def test_it_stops_when_the_print_ends(self):
        printer = _Printer([3, 4, 4])

        def resolve():
            if len(printer.layers) == 1:
                printer.state = PrinterStatus.IDLE
            return printer

        run = runner.start(SCHEDULE, resolve, poll_s=0.005)
        run.thread.join(30)
        assert not run.thread.is_alive() and run.ended == "the print ended"

    def test_it_stops_the_moment_a_different_print_appears(self):
        printer = _Printer([3, 4, 5, 6, 7, 7])

        def resolve():
            if len(printer.layers) <= 3:
                printer.job_id = "job-2"
                printer.file_name = "other.gcode"
            return printer

        run = runner.start(SCHEDULE, resolve, poll_s=0.005)
        run.thread.join(30)
        assert not run.thread.is_alive()
        assert "different print" in run.ended
        assert "M220 S140" not in printer.sent  # the other print was never paced

    def test_a_long_pause_is_not_a_different_print(self, monkeypatch):
        printer, now = _Printer([3], job_id=None), [time.time()]
        monkeypatch.setattr(job_identity.time, "time", lambda: now[0])
        run = runner.start(SCHEDULE, lambda: printer, poll_s=3600)
        try:
            printer.state = PrinterStatus.PAUSED
            for _minute in range(40):
                now[0] += 60.0
                assert runner._tick(run, printer), run.ended
        finally:
            runner.stop(run)

    def test_a_backend_naming_no_job_is_not_read_as_a_different_one(self):
        printer = _Printer([1, 1, 6, 6], job_id=None, file_name=None)
        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.005)
        _until_looked(printer, 8)
        alive, sent = run.thread.is_alive(), list(printer.sent)
        runner.stop(run)
        assert alive and sent == ["M220 S100", "M220 S140"]

    def test_it_refuses_a_printer_with_nothing_printing(self):
        with pytest.raises(runner.ScheduleRefused, match="not printing"):
            runner.start(SCHEDULE, lambda: _Printer([1, 1], state=PrinterStatus.IDLE))

    def test_a_refused_speed_is_said_and_the_run_goes_on(self):
        printer = _Printer([1, 6, 6])
        printer.refuse = True
        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.005)
        _until_looked(printer, 7)
        runner.stop(run)
        assert run.error and "refused" in run.error and run.applied == []

    def test_stop_ends_the_thread_and_sends_nothing_at_the_sliced_speed(self):
        printer = _Printer([3, 3, 3])
        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.005)
        _until_looked(printer, 6)
        runner.stop(run)
        assert not run.thread.is_alive() and run.ended == "stopped"
        assert printer.sent == ["M220 S100"]  # the segment the print was already in
        assert run.to_dict()["running"] is False


# -- a print's first seconds ---------------------------------------------------

PRINTING, PAUSED, BUSY, OFFLINE = PrinterStatus.PRINTING, PrinterStatus.PAUSED, PrinterStatus.BUSY, PrinterStatus.OFFLINE
IDLE = PrinterStatus.IDLE
LAST, THIS, NEXT = "yesterday.gcode", "bracket.gcode", "vase.gcode"
NUMBERS = {LAST: "1", THIS: "2", NEXT: "3"}
#: What a printer calls its print by: ``(its name, its number)``.
CALLED = {"name and number": (True, True), "name": (True, False), "number": (False, True), "nothing": (False, False)}
#: Speeds for every layer, the ones the last print ended on too.
WHOLE = [
    {"from_layer": 1, "to_layer": 5, "speed_percent": 100}, {"from_layer": 6, "to_layer": 10, "speed_percent": 140},
    {"from_layer": 11, "to_layer": 100, "speed_percent": 80},
]


class _Clock:
    """The time every module here reads.  A sleep moves it, and the first one a computer sleeps through moves it on by *asleep*.
    Only the test's own thread moves it: a thread an earlier test left running sleeps for real."""

    def __init__(self) -> None:
        self.began = self.now = float(int(time.time()))
        self.asleep = 0.0
        self._owner, self._real_sleep = threading.get_ident(), time.sleep

    def __call__(self) -> float:
        return self.now

    @property
    def at(self) -> float:
        return self.now - self.began

    def sleep(self, seconds: float) -> None:
        if threading.get_ident() != self._owner:
            self._real_sleep(seconds)
            return
        self.now += seconds + self.asleep
        self.asleep = 0.0


class _HereAndNow:
    """The runner's thread, which the test runs itself (:func:`_goes_on`)."""

    def __init__(self, *, target, args, **_kw) -> None:
        self.run = lambda: target(*args)

    def start(self) -> None:
        pass

    def is_alive(self) -> bool:
        return False


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    ticking = _Clock()
    monkeypatch.setattr(time, "time", ticking)
    monkeypatch.setattr(time, "monotonic", ticking)
    monkeypatch.setattr(time, "sleep", ticking.sleep)
    monkeypatch.setattr(
        monitor_twin, "_now_iso", lambda: datetime.fromtimestamp(ticking.now, timezone.utc).isoformat(),
    )
    monkeypatch.setattr(runner, "threading", SimpleNamespace(Thread=_HereAndNow))
    return ticking


class _ByTheClock(_Printer):
    """A printer that shows, from each second given, a state and a job."""

    name = "voron"

    def __init__(self, clock: _Clock, *shows) -> None:
        super().__init__([0])
        self.clock, self.shows = clock, shows

    def _shown(self):
        return [what for since, *what in self.shows if since <= self.clock.at][-1]

    def get_state(self):
        self.state = self._shown()[0]
        return super().get_state()

    def get_job(self):
        return self._shown()[1]

    def send_gcode(self, commands):
        job = self.get_job()
        self.sent.extend((line, job.file_name or job.job_id, job.current_layer) for line in commands)
        return CommandVerdict.accepted_only("sent")


def _job(file: str, percent: float, layer: int, called: str = "name and number") -> JobProgress:
    named, numbered = CALLED[called]
    return JobProgress(
        file_name=file if named else None, job_id=NUMBERS[file] if numbered else None, completion=percent,
        current_layer=layer, total_layers=100,
    )


def _kiln_starts(file: str) -> None:
    monitor_twin.note_print_started("voron", file)


def _goes_on(run, clock: _Clock, seconds: float) -> None:
    """Run the schedule's own loop for *seconds*, after which it is still going: the speed is not given back."""
    until = clock.now + seconds
    run.stop = SimpleNamespace(is_set=lambda: clock.now >= until, wait=clock.sleep, set=lambda: None)
    run.ended = None
    with mock.patch.object(runner, "_give_back"):
        run.thread.run()


def _speeds(printer: _ByTheClock) -> list[tuple[str, int]]:
    return [(line, layer) for line, _file, layer in printer.sent]


class TestAPrintsFirstSeconds:
    """For a few seconds a printer can go on showing the print before the one it has begun."""

    @pytest.mark.parametrize("called", list(CALLED))
    @pytest.mark.parametrize(
        "left_over", [(LAST, 100.0, 100), (LAST, 43.0, 37), (THIS, 100.0, 100)],
        ids=["another file, finished", "another file, canceled", "the same file"],
    )
    def test_the_print_kiln_started_is_paced_once_it_is_shown(self, left_over, called, clock):
        printer = _ByTheClock(
            clock, (0, PRINTING, _job(*left_over, called)), (4, PRINTING, _job(THIS, 0.0, 0, called)),
            (200, PRINTING, _job(THIS, 3.0, 1, called)), (400, PRINTING, _job(THIS, 9.0, 7, called)),
        )
        _kiln_starts(THIS)
        run = runner.start(WHOLE, lambda: printer)
        _goes_on(run, clock, 600)
        assert _speeds(printer) == [("M220 S100", 1), ("M220 S140", 7)]
        assert run.ended == "stopped", "the schedule was dropped"

    @pytest.mark.parametrize("started_by_kiln", [True, False], ids=["started by Kiln", "started at the printer"])
    def test_no_speed_goes_by_the_layer_a_real_printer_had_left_over(self, started_by_kiln, clock):
        from tests.test_start_up_is_not_a_stall import FIRST_LAYER_AT, _replaying

        class Since:
            now = property(lambda _self: clock.at)

        printer, told = _replaying(Since()), []
        printer.set_speed_profile = lambda preset: told.append((preset, printer.get_job().current_layer))
        assert (printer.get_state().state, printer.get_job().current_layer) == (BUSY, 20)  # of the print before
        if started_by_kiln:
            monitor_twin.note_print_started("bambu", "start.3mf")
        run = runner.start(
            [{"from_layer": 1, "to_layer": 5, "speed_percent": 50}, {"from_layer": 10, "to_layer": 24, "speed_percent": 166}],
            lambda: printer,
        )
        _goes_on(run, clock, FIRST_LAYER_AT + 10)
        assert told == [("silent", 1)]

    @pytest.mark.parametrize(
        ("shown", "said"),
        [
            ((PRINTING, _job(LAST, 100.0, 100)), LAST), ((PRINTING, _job(NEXT, 5.0, 8)), NEXT),
            ((PRINTING, _job(THIS, 100.0, 100)), "a finished print"), ((PRINTING, _job(THIS, 0.0, 20)), "already shows layer 20"),
            ((PRINTING, JobProgress()), "doesn't say yet what it is printing"), ((OFFLINE, JobProgress()), "isn't answering"),
            ((IDLE, _job(LAST, 43.0, 37)), "says it isn't printing"), ((IDLE, JobProgress()), "says it isn't printing"),
        ],
        ids=[
            "the last print", "a print of somebody else's", "the same file, finished", "the last print's layer", "nothing", "silence",
            "not printing, and the last print", "not printing, and nothing",
        ],
    )
    def test_a_print_not_shown_in_time_is_said_and_asking_again_in_a_minute_works(self, shown, said, clock):
        printer = _ByTheClock(clock, (0, *shown), (70, PRINTING, _job(THIS, 2.0, 1)))
        _kiln_starts(THIS)
        with pytest.raises(PrinterError) as refused:
            runner.start(WHOLE, lambda: printer)
        words = str(refused.value)
        assert refused.value.code == runner.NOT_SHOWN_YET and said in words and THIS in words
        assert "changed no speed" in words and words.endswith("Ask again in a minute.")
        assert clock.at <= runner.CATCH_UP_S and printer.sent == []

        clock.now += 60.0
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert _speeds(printer) == [("M220 S100", 1)]

    @pytest.mark.parametrize("idle_for", [0.0, 3.0], ids=["for one look", "for a few seconds"])
    def test_a_printer_that_says_idle_at_first_is_waited_for_and_never_paced_by_the_last_prints_layer(self, idle_for, clock):
        class IdleAtFirst(_ByTheClock):
            asked = 0

            def get_state(self):
                self.asked += 1
                shown = super().get_state()
                shown.state = IDLE if self.asked == 1 or clock.at < idle_for else shown.state
                return shown

        printer = IdleAtFirst(clock, (0, PRINTING, _job(LAST, 43.0, 37)), (6, PRINTING, _job(THIS, 3.0, 1)))
        _kiln_starts(THIS)
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert _speeds(printer) == [("M220 S100", 1)]

    def test_a_print_slow_to_begin_is_never_paced_by_the_layer_the_same_file_ended_on(self, clock):
        left_over, own = _job(THIS, 43.0, 37), _job(THIS, 3.0, 1)
        printer = _ByTheClock(clock, (0, IDLE, left_over), (63, PRINTING, left_over), (67, PRINTING, own))
        _kiln_starts(THIS)
        clock.now += 50.0
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert _speeds(printer) == [("M220 S100", 1)]

    @pytest.mark.parametrize("woke_to", [_job(NEXT, 30.0, 50), _job(THIS, 30.0, 50)], ids=["another print", "the same print"])
    def test_a_computer_that_slept_through_the_wait_starts_nothing(self, woke_to, clock):
        printer = _ByTheClock(clock, (0, PRINTING, _job(LAST, 100.0, 100)), (60, PRINTING, woke_to))
        _kiln_starts(THIS)
        clock.asleep = 3 * 3600.0
        with pytest.raises(PrinterError) as refused:
            runner.start(WHOLE, lambda: printer)
        assert refused.value.code == runner.NOT_SHOWN_YET and printer.sent == []

    def test_a_print_a_minute_old_is_taken_at_the_printers_word(self, clock):
        printer = _ByTheClock(clock, (0, PRINTING, _job(NEXT, 9.0, 7)))  # what this printer calls the file it was sent
        _kiln_starts(THIS)
        clock.now += job_identity.OUT_OF_SIGHT_S
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert _speeds(printer) == [("M220 S140", 7)]

    def test_a_clock_set_back_a_moment_does_not_lose_the_start(self, clock):
        printer = _ByTheClock(clock, (-9, PRINTING, _job(LAST, 43.0, 37)), (4, PRINTING, _job(THIS, 3.0, 1)))
        _kiln_starts(THIS)
        clock.now -= 2.0
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert _speeds(printer) == [("M220 S100", 1)]

    def test_a_print_already_a_few_layers_in_is_paced_as_soon_as_its_layer_can_be_its_own(self, clock):
        printer = _ByTheClock(clock, (0, PRINTING, _job(THIS, 9.0, 7)))
        _kiln_starts(THIS)
        clock.now += job_identity.OUT_OF_SIGHT_S - 5.0
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert _speeds(printer) == [("M220 S140", 7)]

    def test_a_real_start_leaves_the_record_the_wait_goes_by(self, clock, tmp_path):
        class Voron(APrinterDay):
            def get_job(self):
                return _job(LAST, 100.0, 100, "name") if clock.at < 4 else _job(THIS, 3.0, 1, "name")

        file = tmp_path / THIS
        file.write_text("; generated by PrusaSlicer 2.8.1\nG1 X0 Y0\n")
        printer = Voron(PrinterStatus.IDLE)
        assert printer.start_print(str(file)).success
        printer.days, printer.told = [PRINTING], []
        _goes_on(runner.start(WHOLE, lambda: printer), clock, 30)
        assert printer.told == ["gcode ['M220 S100']"]


class TestAPrintStartedAtThePrinter:
    """Kiln has no record of it, so it is held to the printer's first word."""

    def test_one_still_shown_as_the_finished_print_before_is_refused_with_what_to_do(self, clock):
        printer = _ByTheClock(clock, (0, PRINTING, _job(LAST, 100.0, 100)))
        with pytest.raises(runner.ScheduleRefused, match="at 100%.*ask again in a minute"):
            runner.start(WHOLE, lambda: printer)
        assert clock.at == 0 and printer.sent == []

    @pytest.mark.parametrize("called", ["name and number", "name", "number"])
    def test_one_shown_as_the_print_before_while_it_gets_ready_is_sent_nothing_and_the_end_is_said(self, called, clock):
        printer = _ByTheClock(clock, (0, BUSY, _job(LAST, 43.0, 37, called)), (12, PRINTING, _job(THIS, 0.0, 0, called)))
        run = runner.start(WHOLE, lambda: printer)
        _goes_on(run, clock, 600)
        assert printer.sent == []
        assert "different print" in run.ended and "start a schedule again" in run.ended


#: What happens at the 300th second, before the printer is read again: ``(what it shows then, the seconds the computer sleeps)``.
MEANWHILE = {
    "between two looks": ([], 0.0),
    "through a short silence": ([(300, OFFLINE, JobProgress())], 25.0),
    "through a long silence": ([(300, OFFLINE, JobProgress())], 1500.0),
    "through a long pause": ([(300, PAUSED, None)], 2400.0),
    "while the computer slept": ("asleep", 3 * 3600.0),
}


class TestAfterThatTheSamePrintAndNoOther:
    """A schedule begun in a print's first seconds is held to that print from then on."""

    @staticmethod
    def _goes_through(clock: _Clock, meanwhile: str, then: JobProgress, called: str, before_it=lambda: None):
        first = _job(THIS, 30.0, 3, called)
        shows, lasts = MEANWHILE[meanwhile]
        asleep = shows == "asleep"
        shows = [] if asleep else [(at, state, first if job is None else job) for at, state, job in shows]
        printer = _ByTheClock(
            clock, (0, PRINTING, _job(LAST, 100.0, 100, called)), (3, PRINTING, _job(THIS, 0.0, 0, called)),
            (100, PRINTING, first), *shows, (300 + lasts, PRINTING, then),
        )
        _kiln_starts(THIS)
        run = runner.start(WHOLE, lambda: printer)
        _goes_on(run, clock, 299 - clock.at)
        assert _speeds(printer) == [("M220 S100", 3)]
        before_it()
        clock.asleep = lasts if asleep else 0.0
        _goes_on(run, clock, lasts + 60)
        return run, printer

    @pytest.mark.parametrize("called", list(CALLED))
    @pytest.mark.parametrize("meanwhile", list(MEANWHILE))
    def test_the_same_print_is_paced_on(self, meanwhile, called, clock):
        run, printer = self._goes_through(clock, meanwhile, _job(THIS, 41.0, 7, called), called)
        assert _speeds(printer) == [("M220 S100", 3), ("M220 S140", 7)]
        assert run.ended == "stopped"

    @pytest.mark.parametrize("called", ["name and number", "name", "number"])
    @pytest.mark.parametrize("started_by", ["Kiln", "somebody at the printer"])
    @pytest.mark.parametrize("meanwhile", list(MEANWHILE))
    def test_another_print_is_never_paced(self, meanwhile, started_by, called, clock):
        kiln = (lambda: _kiln_starts(NEXT)) if started_by == "Kiln" else (lambda: None)
        run, printer = self._goes_through(clock, meanwhile, _job(NEXT, 2.0, 7, called), called, kiln)
        assert _speeds(printer) == [("M220 S100", 3)], "a speed made for one print reached another"
        assert "different print" in run.ended
