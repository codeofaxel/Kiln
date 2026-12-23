"""The fleet report's ironing block: what ironing adds across the print queue.

For the queued jobs whose files are on this computer, the fleet report reads
each file's own ironing passes, asks Kiln's servers once for the whole queue,
and carries the sentences back.  These tests pin the courier: what it sends
(numbers and the filament, never a file name), what it relays per job, that a
job it cannot read is named and never guessed, that a queue with no ironing
asks nothing, and that a call with no answer leaves the report whole and says
why in one line.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kiln import _pro_ironing_bridge as bridge
from tests.test_ironing_notes import _PRUSA

_PLAIN = _PRUSA.replace(";TYPE:Ironing", ";TYPE:Top solid infill").replace("; ironing = 1", "; ironing = 0")


def _job(job_id, file_name, material=None):
    return SimpleNamespace(id=job_id, file_name=str(file_name), metadata={"material_type": material} if material else {})


@pytest.fixture
def queue(tmp_path):
    ironed = tmp_path / "lid.gcode"
    ironed.write_text(_PRUSA)
    plain = tmp_path / "base.gcode"
    plain.write_text(_PLAIN)
    second = tmp_path / "tray.gcode"
    second.write_text(_PRUSA)
    return [
        _job("j1", ironed, "PETG"), _job("j2", plain, "PLA"), _job("j3", "only-on-the-printer.gcode"),
        _job("j4", second, "PLA"),
    ]


def _served(asked):
    def served(tool, **kwargs):
        asked.update(tool=tool, **kwargs)
        return {"success": True, "queue": {
            "says": ["Ironing adds about 2 min across the 2 queued jobs that iron."],
            "jobs": [{"job": row["job"], "says": [f"Note for job {row['job']}."]} for row in kwargs["queue"]],
        }}
    return served


def test_the_queue_is_asked_about_once_and_each_job_gets_its_notes(queue, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    block = bridge.queue_ironing(queue)
    assert block["says"] == ["Ironing adds about 2 min across the 2 queued jobs that iron."]
    assert block["jobs"] == [
        {"job_id": "j1", "file_name": "lid.gcode", "says": ["Note for job 0."]},
        {"job_id": "j4", "file_name": "tray.gcode", "says": ["Note for job 1."]},
    ]
    assert asked["tool"] == "ironing_queue_report" and asked["_asked_by_user"] is False


def test_what_is_sent_is_numbers_and_the_filament_never_a_file_name(queue, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    bridge.queue_ironing(queue)
    assert [set(row) for row in asked["queue"]] == [{"job", "material", "ironing_type", "passes"}] * 2
    assert [(row["job"], row["material"], row["ironing_type"]) for row in asked["queue"]] == [
        (0, "PETG", "top"), (1, "PLA", "top"),
    ]
    assert asked["queue"][0]["passes"] == [[5.0, pytest.approx(8.0, abs=0.1), 120.0]]
    assert "gcode" not in repr(asked["queue"]) and "j1" not in repr(asked["queue"])


def test_a_job_whose_file_is_not_on_this_computer_is_named_never_guessed(queue, monkeypatch):
    monkeypatch.setattr("kiln.server._pro_api_call", _served({}))
    block = bridge.queue_ironing(queue)
    assert block["not_read"] == [{
        "job_id": "j3", "file_name": "only-on-the-printer.gcode",
        "why": "Kiln has no copy of this file on this computer, so its ironing was not read.",
    }]
    assert block["jobs_read"] == 3 and block["jobs_queued"] == 4


def test_a_queue_with_no_ironing_asks_nothing_and_says_so(tmp_path, monkeypatch):
    def served(tool, **kwargs):
        raise AssertionError("nothing to ask about")

    monkeypatch.setattr("kiln.server._pro_api_call", served)
    plain = tmp_path / "base.gcode"
    plain.write_text(_PLAIN)
    block = bridge.queue_ironing([_job("j1", plain), _job("j2", plain)])
    assert block == {"jobs_queued": 2, "jobs_read": 2, "says": ["None of the 2 queued jobs Kiln read irons."]}


def test_an_empty_queue_has_no_ironing_block(monkeypatch):
    monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: pytest.fail("asked"))
    assert bridge.queue_ironing([]) is None


def test_a_refusal_from_the_servers_is_said_once_with_its_reason(queue, monkeypatch):
    monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: {
        "status": "error", "code": "TIER_REQUIRED", "required_tier": "business",
        "error": "The ironing report for a print queue needs Kiln Business. https://kiln3d.com/pricing",
    })
    block = bridge.queue_ironing(queue)
    assert block["says"] == [] and "jobs" not in block
    assert block["not_answered"].startswith("Kiln's ironing report for the queue was left out. ")
    assert "Kiln Business" in block["not_answered"]


def test_a_call_with_no_answer_leaves_the_report_whole_and_says_why(queue, monkeypatch):
    def served(tool, **kwargs):
        raise ConnectionError("no route")

    monkeypatch.setattr(bridge, "_service_down_until", 0.0)
    monkeypatch.setattr("kiln.server._pro_api_call", served)
    block = bridge.queue_ironing(queue)
    assert block["says"] == [] and block["jobs_read"] == 3
    assert block["not_answered"].startswith("Kiln's ironing report for the queue was left out. ")
    monkeypatch.setattr(bridge, "_service_down_until", 0.0)


def test_more_queued_jobs_than_one_report_reads_says_how_many_were_left(tmp_path, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    monkeypatch.setattr(bridge, "MAX_QUEUE_FILES", 2)
    ironed = tmp_path / "lid.gcode"
    ironed.write_text(_PRUSA)
    block = bridge.queue_ironing([_job(f"j{i}", ironed) for i in range(5)])
    assert len(asked["queue"]) == 2 and block["jobs_read"] == 2 and block["jobs_queued"] == 5
    assert block["left_unread"] == "This report read the first 2 of the 5 queued jobs."


class _FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self, **_kw):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def test_the_fleet_report_carries_the_block_for_the_jobs_still_queued(queue, monkeypatch):
    import kiln.server as srv
    from kiln.plugins.fleet_tools import _FleetToolsPlugin
    from kiln.queue import PrintQueue

    monkeypatch.setattr(srv, "requires_tier", lambda tier: (lambda fn: fn), raising=False)
    monkeypatch.setattr("kiln.server._pro_api_call", _served({}))
    jobs = PrintQueue()
    for job in queue:
        jobs.submit(job.file_name, printer_name="p0")
    done = jobs.submit(queue[0].file_name, printer_name="p0")
    jobs.cancel(done)
    monkeypatch.setattr(srv, "_get_queue", lambda: jobs)
    registry = SimpleNamespace(count=1, list_names=lambda: ["p0"])
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "get_db", lambda: SimpleNamespace(get_printer_stats=lambda name: {
        "total_prints": 0, "total_print_hours": 0.0, "success_rate": 0.0,
    }))
    mcp = _FakeMCP()
    _FleetToolsPlugin().register(mcp)
    answer = mcp.tools["fleet_analytics"]()
    assert answer["success"] is True
    assert answer["queue_ironing"]["jobs_queued"] == 4
    assert [j["file_name"] for j in answer["queue_ironing"]["jobs"]] == ["lid.gcode", "tray.gcode"]


def test_a_block_that_cannot_be_built_never_fails_the_fleet_report(monkeypatch):
    import kiln.server as srv
    from kiln.plugins.fleet_tools import _FleetToolsPlugin
    from kiln.queue import PrintQueue

    monkeypatch.setattr(srv, "requires_tier", lambda tier: (lambda fn: fn), raising=False)
    monkeypatch.setattr(bridge, "queue_ironing", lambda jobs: 1 / 0)
    jobs = PrintQueue()
    jobs.submit("a.gcode", printer_name="p0")
    monkeypatch.setattr(srv, "_get_queue", lambda: jobs)
    monkeypatch.setattr(srv, "_get_registry", lambda: SimpleNamespace(count=1, list_names=lambda: ["p0"]))
    monkeypatch.setattr(srv, "get_db", lambda: SimpleNamespace(get_printer_stats=lambda name: {
        "total_prints": 0, "total_print_hours": 0.0, "success_rate": 0.0,
    }))
    mcp = _FakeMCP()
    _FleetToolsPlugin().register(mcp)
    answer = mcp.tools["fleet_analytics"]()
    assert answer["success"] is True and "queue_ironing" not in answer


def test_a_file_queued_several_times_is_read_once(tmp_path, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    ironed = tmp_path / "lid.gcode"
    ironed.write_text(_PRUSA)
    reads = []
    real = bridge._ironing_in
    monkeypatch.setattr(bridge, "_ironing_in", lambda path: reads.append(path) or real(path))
    block = bridge.queue_ironing([_job(f"j{i}", ironed) for i in range(4)])
    assert len(reads) == 1 and block["jobs_read"] == 4 and len(asked["queue"]) == 4


def test_each_job_says_which_printer_it_is_queued_for(queue, monkeypatch):
    monkeypatch.setattr("kiln.server._pro_api_call", _served({}))
    queue[0].printer_name = "left"
    queue[3].printer_name = None
    block = bridge.queue_ironing(queue)
    assert block["jobs"][0]["printer"] == "left" and "printer" not in block["jobs"][1]


def test_a_queue_that_takes_too_long_to_read_says_how_far_it_got(tmp_path, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    ticks = iter(range(0, 1000, 15))
    monkeypatch.setattr(bridge, "_now", lambda: float(next(ticks)))
    files = []
    for i in range(4):
        path = tmp_path / f"lid{i}.gcode"
        path.write_text(_PRUSA)
        files.append(_job(f"j{i}", path))
    block = bridge.queue_ironing(files)
    assert 0 < block["jobs_read"] < 4
    assert block["left_unread"] == f"This report read the first {block['jobs_read']} of the 4 queued jobs."


def test_more_ironing_than_one_ask_carries_leaves_the_later_jobs_named(tmp_path, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    monkeypatch.setattr(bridge, "MAX_QUEUE_PASSES", 1)
    jobs = []
    for i in range(2):
        path = tmp_path / f"lid{i}.gcode"
        path.write_text(_PRUSA)
        jobs.append(_job(f"j{i}", path))
    block = bridge.queue_ironing(jobs)
    assert len(asked["queue"]) == 1
    assert block["not_read"] == [{
        "job_id": "j1", "file_name": "lid1.gcode",
        "why": "This report had already read as much ironing as it sends in one go, so this job was left out.",
    }]


def test_a_job_left_out_for_its_size_is_never_said_not_to_iron(tmp_path, monkeypatch):
    """A job that irons more layers than one ask carries is named as left
    out, is not counted as read, and the report does not say no job irons."""
    monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: pytest.fail("nothing to ask about"))
    monkeypatch.setattr(bridge, "MAX_PASSES", 0)
    ironed = tmp_path / "lid.gcode"
    ironed.write_text(_PRUSA)
    plain = tmp_path / "base.gcode"
    plain.write_text(_PLAIN)
    block = bridge.queue_ironing([_job("j1", ironed), _job("j2", plain)])
    assert block["not_read"] == [{"job_id": "j1", "file_name": "lid.gcode", "why": bridge.TOO_MANY_LAYERS_IN_JOB}]
    assert block["jobs_read"] == 1
    assert block["says"] == ["The one queued job Kiln read does not iron."]


def test_a_job_left_out_of_a_full_ask_is_not_counted_as_read(tmp_path, monkeypatch):
    asked = {}
    monkeypatch.setattr("kiln.server._pro_api_call", _served(asked))
    monkeypatch.setattr(bridge, "MAX_QUEUE_PASSES", 1)
    ironed = tmp_path / "lid.gcode"
    ironed.write_text(_PRUSA)
    block = bridge.queue_ironing([_job("j1", ironed), _job("j2", ironed)])
    assert len(asked["queue"]) == 1 and block["jobs_read"] == 1
    assert block["not_read"] == [{"job_id": "j2", "file_name": "lid.gcode", "why": bridge.QUEUE_ASK_FULL}]


def test_an_answer_with_no_report_in_it_is_said_as_not_answered(queue, monkeypatch):
    monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kw: {"success": True})
    block = bridge.queue_ironing(queue)
    assert block["says"] == [] and "jobs" not in block
    assert block["not_answered"].startswith("Kiln's ironing report for the queue was left out. ")


def test_a_queued_file_name_reaches_an_agent_marked_as_someone_elses_words(queue, monkeypatch):
    """A queued file keeps the name its author gave it, so the fleet report
    hands it to an agent as quoted data, in the notes and in the jobs not
    read."""
    from kiln import quoted_text

    monkeypatch.setattr("kiln.server._pro_api_call", _served({}))
    report = {"success": True, "queue_ironing": bridge.queue_ironing(queue)}
    shown = quoted_text.for_agent("fleet_analytics", report)["queue_ironing"]
    names = [row["file_name"] for row in (*shown["jobs"], *shown["not_read"])]
    assert len(names) == 3 and all(name.startswith(quoted_text.OPEN) for name in names)
