"""A printer that only went idle is never a finished print, at any door.

Kiln tells how a print ended on evidence only
(:func:`kiln.printers.base.ending_on_evidence`): the ending the printer named,
a fault code it still shows, or a job it shows at 100%.  A printer that goes
idle mid-print and names nothing looks exactly like a cancel pressed on its
own screen, so that ending is ``unknown``.

Every door that says or keeps how a print ended asks that one rule: the print
queue (its outcome, its print-history row, its printer success rate), the
wait tool, ``kiln wait`` and the background watch.  The census below fails a
new reader of the printer's named ending outside the rule, so a second copy
of it cannot start to drift.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock

import pytest

from kiln.printers.base import (
    ENDING_UNKNOWN,
    JobProgress,
    JobResult,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
    PrintResult,
    ending_on_evidence,
)

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"

def test_the_rule_reads_a_bare_idle_as_unknown():
    idle = PrinterState(connected=True, state=PrinterStatus.IDLE)
    assert ending_on_evidence(idle, JobProgress(file_name=None, completion=None)) == ENDING_UNKNOWN
    assert ending_on_evidence(idle, JobProgress(file_name="part.gcode", completion=40.0)) == ENDING_UNKNOWN
    assert ending_on_evidence(idle, JobProgress(file_name="part.gcode", completion=100.0)) == "completed"
    named = PrinterState(connected=True, state=PrinterStatus.IDLE, last_job_result=JobResult.CANCELLED)
    assert ending_on_evidence(named, JobProgress(file_name=None, completion=None)) == "cancelled"


def _adapter(name: str) -> MagicMock:
    a = MagicMock()
    type(a).name = PropertyMock(return_value=name)
    type(a).capabilities = PropertyMock(return_value=PrinterCapabilities())
    a.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
    a.get_job.return_value = JobProgress(file_name=None, completion=None)
    a.start_print.return_value = PrintResult(success=True, message="OK")
    a.upload_file.return_value = MagicMock(success=True, file_name="bracket.gcode", message="ok")
    return a


def _call(tool: str, **kw) -> dict:
    from kiln import server as ks

    raw = asyncio.run(ks.mcp.call_tool(tool, kw))
    if isinstance(raw, tuple):
        raw = raw[0]
    sc = getattr(raw, "structuredContent", None)
    if isinstance(sc, dict) and sc:
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads("".join(getattr(b, "text", "") for b in getattr(raw, "content", [])))


@pytest.fixture
def queued(tmp_path, monkeypatch):
    """A queue job dispatched to a printer that prints to 40%, then goes idle
    naming no ending (a cancel pressed on its own screen)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    from kiln import server as ks
    from kiln import terms

    terms.record_acceptance(method="test")
    monkeypatch.setattr(ks, "_check_auth", lambda *a, **k: None)
    # A queue, and a scheduler reading it, of this test's own: neither the job
    # nor its ending is left for the next test to find.
    monkeypatch.setattr(ks, "_queue", None)
    monkeypatch.setattr(ks, "_scheduler", None)
    queue, registry, sched = ks._get_queue(), ks._get_registry(), ks._get_scheduler()
    a = _adapter("octo_ending")
    registry.register("octo_ending", a)
    job_id = queue.submit(file_name="bracket.gcode", printer_name="octo_ending", metadata={"material_type": "PLA"})
    sched.tick()
    a.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PRINTING)
    a.get_job.return_value = JobProgress(file_name="bracket.gcode", completion=40.0)
    sched.tick()

    def ends(state: PrinterState, job: JobProgress) -> str:
        a.get_state.return_value = state
        a.get_job.return_value = job
        sched.tick()
        return job_id

    return ends


def test_the_queue_does_not_call_a_bare_idle_a_finished_print(queued):
    from kiln.persistence import get_db

    job_id = queued(PrinterState(connected=True, state=PrinterStatus.IDLE), JobProgress(file_name=None, completion=None))
    rows = [r for r in get_db().list_print_history(limit=20) if r.get("job_id") == job_id]
    assert [r["status"] for r in rows] == ["unknown"]
    waited = _call("await_print_completion", job_id=job_id, timeout=5)
    assert waited["outcome"] == "unknown" and "can't tell whether it finished" in waited["message"]
    stats = get_db().get_printer_stats("octo_ending")
    assert stats["settled_prints"] == 0 and stats["total_prints"] == 1


def test_a_print_the_printer_says_finished_is_still_finished(queued):
    from kiln.persistence import get_db

    named = PrinterState(connected=True, state=PrinterStatus.IDLE, last_job_result=JobResult.COMPLETED)
    job_id = queued(named, JobProgress(file_name=None, completion=None))
    rows = [r for r in get_db().list_print_history(limit=20) if r.get("job_id") == job_id]
    assert [r["status"] for r in rows] == ["completed"]
    assert _call("await_print_completion", job_id=job_id, timeout=5)["outcome"] == "completed"
    assert get_db().get_printer_stats("octo_ending")["success_rate"] == 1.0


def test_kiln_wait_does_not_exit_zero_on_a_bare_idle(monkeypatch):
    from click.testing import CliRunner

    from kiln.cli import main as cli_main

    printing = PrinterState(connected=True, state=PrinterStatus.PRINTING)
    a = _adapter("cli_ending")
    a.get_job.return_value = JobProgress(file_name="part.gcode", completion=40.0)
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", lambda ctx: a)
    monkeypatch.setattr("time.sleep", lambda _s: None)

    a.get_state.side_effect = [printing, PrinterState(connected=True, state=PrinterStatus.IDLE)]
    out = CliRunner().invoke(cli_main.cli, ["wait", "--json", "--interval", "0.01"])
    assert out.exit_code == 4, out.output
    assert json.loads(out.output)["data"]["ended_as"] == ENDING_UNKNOWN

    named = PrinterState(connected=True, state=PrinterStatus.IDLE, last_job_result=JobResult.COMPLETED)
    a.get_state.side_effect = [printing, named]
    assert CliRunner().invoke(cli_main.cli, ["wait", "--json", "--interval", "0.01"]).exit_code == 0

    # Idle from the first look: nothing was printing, which is not a print's ending.
    a.get_state.side_effect = None
    a.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
    idle = CliRunner().invoke(cli_main.cli, ["wait", "--json", "--interval", "0.01"])
    assert idle.exit_code == 0 and json.loads(idle.output)["data"]["ended_as"] is None


# ---------------------------------------------------------------------------
# The census: the printer's named ending is read in one place
# ---------------------------------------------------------------------------

#: Every module allowed to read a printer's named job ending, and why.  The
#: rule lives in printers/base.py; anything else that reads the ending to
#: decide how a print went is a second copy of the rule.
READERS: dict[str, str] = {
    "printers/base.py": "the rule itself, the job/state reconcile, the state's own to_dict and the lifecycle feed",
    "printers/progress_motion.py": "carries the printer's reading into a progress sample; decides nothing",
}


def _readers(src: Path = SRC) -> set[str]:
    found: set[str] = set()
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            attr = isinstance(node, ast.Attribute) and node.attr == "last_job_result" and isinstance(node.ctx, ast.Load)
            by_name = (
                isinstance(node, ast.Call)
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "last_job_result"
            )
            if attr or by_name:
                found.add(path.relative_to(src).as_posix())
    return found


def test_no_door_reads_a_printers_ending_outside_the_one_rule():
    stray = sorted(_readers() - set(READERS))
    assert not stray, (
        f"these read a printer's named job ending outside kiln.printers.base.ending_on_evidence: {stray}. "
        "Ask the rule (or ending_the_printer_said) instead, so an idle printer is never read as a finished print."
    )


def test_the_census_finds_a_new_reader(tmp_path):
    """The census can fail: a module reading the ending by attribute or by
    name is found."""
    fake = tmp_path / "kiln"
    fake.mkdir()
    (fake / "door.py").write_text("def ended(state):\n    return state.last_job_result\n", encoding="utf-8")
    (fake / "other.py").write_text("def ended(s):\n    return getattr(s, 'last_job_result', None)\n", encoding="utf-8")
    assert _readers(fake) == {"door.py", "other.py"}


def test_every_allowed_reader_still_reads_it():
    assert set(READERS) <= _readers(), sorted(set(READERS) - _readers())


def _calls_without(src: Path, method: str, keyword: str) -> list[str]:
    """Calls of ``.<method>(...)`` in *src* that do not pass *keyword*."""
    missing: list[str] = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == method
                and keyword not in {k.arg for k in node.keywords}
            ):
                missing.append(f"{path.relative_to(src).as_posix()}:{node.lineno}")
    return missing


def test_every_queue_job_marked_done_says_how_it_ended():
    """A job the queue marks done carries how the print ended, so no door
    reading the job later can take "done" for "finished"."""
    assert not _calls_without(SRC, "mark_completed", "ended_as")


def test_every_job_done_signal_says_how_it_ended():
    """Every job-done event the queue publishes names how the print ended,
    so print history, webhooks and every other listener read the same."""
    missing: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "publish"):
                continue
            if not node.args or not (isinstance(node.args[0], ast.Attribute) and node.args[0].attr == "JOB_COMPLETED"):
                continue
            data = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "data"), None)
            keys = {k.value for k in getattr(data, "keys", []) if isinstance(k, ast.Constant)}
            if "ended_as" not in keys:
                missing.append(f"{path.relative_to(SRC).as_posix()}:{node.lineno}")
    assert not missing, missing


def test_the_job_censuses_can_fail(tmp_path):
    fake = tmp_path / "kiln"
    fake.mkdir()
    (fake / "q.py").write_text("def done(q, j):\n    q.mark_completed(j)\n", encoding="utf-8")
    assert _calls_without(fake, "mark_completed", "ended_as") == ["q.py:2"]
