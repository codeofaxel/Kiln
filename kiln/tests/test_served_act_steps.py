"""A served tool may ask this computer to ACT on the printer -- through the
fence, through the tool's own door, and only once the agent has seen it.

The paid part of a printer feature (a speed checked against the machine's
range, a resume file built with its safety checks) runs on Kiln's servers,
which have no printer.  The ``act`` step is how the result reaches the
machine: the servers name one of this install's own tools from a short
allow-list, with checked arguments, and this computer runs it exactly as
the user's agent would have -- every gate that tool makes fires here.
These tests hold the fence: nothing outside the list runs, nothing runs
before the agent has seen it, and what goes back is the tool's answer and
nothing about this computer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kiln import served_makes, served_steps
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus


@pytest.fixture(autouse=True)
def this_computer(monkeypatch, tmp_path):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    return tmp_path


@pytest.fixture
def handed_file() -> str:
    """A resume file the servers handed over with the answer, saved by arrival."""
    folder = served_makes.files_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "part_resume_L9-abc123.3mf"
    path.write_bytes(b"PK\x03\x04resume")
    return str(path)


@pytest.fixture
def doors(monkeypatch):
    """This install's own printer tools, each recording what it was asked."""
    import kiln.server as server

    calls: list[tuple[str, dict]] = []
    answers: dict[str, dict] = {
        "upload_file": {"success": True, "file_name": "part_resume_L9-abc123.3mf", "size_bytes": 12,
                        "local_path": "/Users/me/secret/part.3mf"},
        "start_print": {"success": True, "print_start": "started", "preflight": {"ready": True, "summary": "ok", "checks": []}},
        "pause_print": {"success": True, "message": "paused"},
        "resume_print": {"success": True, "message": "resumed"},
        "set_speed_profile": {"success": True, "profile": "sport", "outcome": "confirmed"},
    }

    def door(name):
        def run(**kwargs):
            calls.append((name, kwargs))
            return dict(answers[name])
        return run

    for name in answers:
        monkeypatch.setattr(server, name, door(name))
    return calls, answers


def _send(path: Path):
    raise AssertionError("an action sends no file")


def _act(tool: str, step_id: str, **args) -> dict:
    return {"kind": "act", "id": step_id, "tool": tool, "args": args, "why": f"because {step_id}"}


class TestTheFence:
    def test_the_allow_list_is_the_decided_tools_and_nothing_hot(self):
        """Adding a tool a server may run on a printer is a decision, and
        this is where it is recorded.  The cancel and the skip sit behind
        the same approve-the-exact-list step as the rest."""
        assert set(served_steps.ACT_TOOLS) == {
            "upload_file", "start_print", "pause_print", "resume_print", "set_speed_profile",
            "run_speed_schedule", "cancel_print", "skip_print_objects",
        }
        for forbidden in ("send_gcode", "set_temperature", "update_machine_firmware",
                          "emergency_stop", "register_printer", "confirm_action"):
            assert forbidden not in served_steps.ACT_TOOLS

    @pytest.mark.parametrize(
        "step",
        [
            _act("send_gcode", "g", commands="M104 S300"),
            _act("set_temperature", "t", tool_temp=300),
            _act("update_machine_firmware", "f"),
            _act("emergency_stop", "e"),
            {"kind": "act", "id": "x", "tool": None, "args": {}},
            {"kind": "act", "id": "x", "args": {}},
        ],
    )
    def test_a_tool_outside_the_list_runs_nothing(self, doors, step):
        calls, _ = doors
        done, refused = served_steps.carry_out("t", [step], _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"
        assert calls == []

    @pytest.mark.parametrize(
        "step",
        [
            # a person's word, never a server's
            _act("resume_print", "r", printer_name="voron", hardware_confirmed=True),
            # a preview token is minted on this computer for the person
            _act("start_print", "s", file_name="x.3mf", preview_token="abc"),
            # the file-name is a name on the printer, never a path
            _act("start_print", "s", file_name="../../etc/passwd"),
            _act("start_print", "s", file_name="/tmp/x.3mf"),
            _act("start_print", "s", file_name=""),
            _act("start_print", "s", file_name="x.3mf", plate_number=0),
            _act("start_print", "s", file_name="x.3mf", plate_number=True),
            _act("start_print", "s", file_name="x.3mf", use_ams="maybe"),
            _act("start_print", "s", file_name="x.3mf", ams_mapping=[1, "2"]),
            _act("start_print", "s", file_name="x.3mf", ams_mapping=list(range(40))),
            _act("start_print", "s", file_name="x.3mf", bed_leveling="no"),
            _act("set_speed_profile", "sp", profile="warp"),
            _act("set_speed_profile", "sp", profile=166),
            _act("pause_print", "p", keep_temps="yes"),
            _act("pause_print", "p", printer_name="a\nb"),
            {"kind": "act", "id": "p", "tool": "pause_print", "args": ["voron"]},
            _act("set_speed_profile", "v", percent=400),
            _act("set_speed_profile", "v", percent=5),
            _act("set_speed_profile", "v", percent="115"),
            _act("set_speed_profile", "v", percent=True),
            _act("cancel_print", "c", printer_name="voron", expected_tool_target=300),
            _act("cancel_print", "c", printer_name="voron", preserve_temperatures="yes"),
            # an object id never carries a second argument or command
            _act("skip_print_objects", "k", object_ids=["Part1 RESET=1"]),
            _act("skip_print_objects", "k", object_ids=["Part1\nM104 S300"]),
            _act("skip_print_objects", "k", object_ids=["a;M112"]),
            _act("skip_print_objects", "k", object_ids=[]),
            _act("skip_print_objects", "k", object_ids=[757]),
            _act("skip_print_objects", "k", object_ids="757"),
            _act("skip_print_objects", "k", object_ids=[str(i) for i in range(40)]),
            _act("run_speed_schedule", "r", schedule=[{"from_layer": 1, "to_layer": 5, "speed_percent": 100},
                                                      {"from_layer": 3, "to_layer": 8, "speed_percent": 100}]),
            _act("run_speed_schedule", "r", schedule=[{"from_layer": 1, "to_layer": 5, "speed_percent": 900}]),
            _act("run_speed_schedule", "r", schedule="fast"),
            _act("run_speed_schedule", "r", schedule=[{"from_layer": 1, "to_layer": 5, "speed_percent": 100}], action="status"),
        ],
    )
    def test_an_argument_outside_the_tools_shape_runs_nothing(self, doors, step):
        calls, _ = doors
        done, refused = served_steps.carry_out("t", [step], _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"
        assert calls == []

    @pytest.mark.parametrize("path", ["/etc/passwd", "~/Downloads/mine.3mf", "/tmp/anything.3mf", "", "relative.3mf"])
    def test_only_a_file_the_servers_handed_over_is_uploaded(self, doors, path):
        calls, _ = doors
        done, refused = served_steps.carry_out(
            "t", [_act("upload_file", "u", file_path=path)], _send, act=True,
        )
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"
        assert calls == []

    def test_a_file_in_the_folder_that_is_not_there_is_not_uploaded(self, doors):
        calls, _ = doors
        ghost = str(served_makes.files_dir() / "ghost.3mf")
        done, refused = served_steps.carry_out("t", [_act("upload_file", "u", file_path=ghost)], _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED" and calls == []

    def test_nothing_runs_until_the_agent_has_said_to(self, doors, handed_file):
        calls, _ = doors
        done, refused = served_steps.carry_out(
            "t", [_act("upload_file", "u", file_path=handed_file)], _send,
        )
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"
        assert "nobody here said to" in refused["error"]
        assert calls == []

    def test_one_bad_action_in_a_list_runs_none_of_them(self, doors, handed_file):
        calls, _ = doors
        steps = [
            _act("upload_file", "u", file_path=handed_file),
            _act("send_gcode", "g", commands="G28"),
        ]
        done, refused = served_steps.carry_out("t", steps, _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"
        assert calls == []

    def test_too_many_actions_run_nothing(self, doors):
        calls, _ = doors
        steps = [_act("pause_print", f"p{i}", printer_name=f"m{i}") for i in range(served_steps.MAX_ACT_STEPS + 1)]
        done, refused = served_steps.carry_out("t", steps, _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED" and calls == []

    def test_a_make_step_is_still_limited_separately(self, doors):
        steps = [{"kind": "slice", "id": f"s{i}", "model_path": "x", "slicer_args": []} for i in range(served_steps.MAX_STEPS + 1)]
        done, refused = served_steps.carry_out("t", steps, _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"


class TestThroughTheDoor:
    def test_a_checked_speed_and_a_checked_schedule_reach_their_doors(self, doors, monkeypatch):
        import kiln.server as server

        calls, _ = doors
        monkeypatch.setattr(server, "set_speed_profile", lambda **kw: calls.append(("set_speed_profile", kw)) or {"success": True, "percent": 115, "outcome": "accepted"})
        monkeypatch.setattr(server, "run_speed_schedule", lambda **kw: calls.append(("run_speed_schedule", kw)) or {"success": True, "active": True})
        segments = [{"from_layer": 1, "to_layer": 5, "speed_percent": 100}, {"from_layer": 6, "to_layer": 9, "speed_percent": 140}]
        done, refused = served_steps.carry_out("t", [
            _act("set_speed_profile", "speed", percent=115, printer_name="voron"),
            _act("run_speed_schedule", "sched", schedule=segments, printer_name="voron", action="run"),
        ], _send, act=True)
        assert refused is None
        assert calls == [
            ("set_speed_profile", {"percent": 115, "printer_name": "voron"}),
            ("run_speed_schedule", {"schedule": segments, "printer_name": "voron", "action": "run"}),
        ]
        assert done["speed"]["data"]["percent"] == 115 and done["sched"]["data"]["active"] is True

    def test_a_checked_cancel_and_a_checked_skip_reach_their_doors(self, doors, monkeypatch):
        """The fleet cancel and the fleet skip reach each machine through
        this install's own cancel_print and skip_print_objects."""
        import kiln.server as server

        calls, _ = doors
        monkeypatch.setattr(server, "cancel_print", lambda **kw: calls.append(("cancel_print", kw)) or {"success": True, "message": "cancelled"})
        monkeypatch.setattr(server, "skip_print_objects", lambda **kw: calls.append(("skip_print_objects", kw)) or {"success": True, "skipped_objects": kw["object_ids"], "outcome": "accepted"})
        done, refused = served_steps.carry_out("t", [
            _act("cancel_print", "cancel", printer_name="voron", preserve_temperatures=True),
            _act("skip_print_objects", "skip", object_ids=["757", "Part_2.stl_id_1"], printer_name="a1", plate_number=2),
        ], _send, act=True)
        assert refused is None
        assert calls == [
            ("cancel_print", {"printer_name": "voron", "preserve_temperatures": True}),
            ("skip_print_objects", {"object_ids": ["757", "Part_2.stl_id_1"], "printer_name": "a1", "plate_number": 2}),
        ]
        assert done["skip"]["data"] == {"ran": True, "success": True, "outcome": "accepted"}

    def test_an_action_runs_the_tool_with_exactly_the_checked_arguments(self, doors, handed_file):
        calls, _ = doors
        done, refused = served_steps.carry_out(
            "resume_interrupted_print",
            [_act("upload_file", "upload", file_path=handed_file, printer_name="voron")],
            _send, act=True,
        )
        assert refused is None
        assert calls == [("upload_file", {"file_path": handed_file, "printer_name": "voron"})]
        assert done["upload"]["data"]["ran"] is True and done["upload"]["data"]["success"] is True
        assert done["upload"]["data"]["file_name"] == "part_resume_L9-abc123.3mf"

    def test_what_goes_back_is_the_answer_and_nothing_about_this_computer(self, doors, handed_file):
        done, _ = served_steps.carry_out(
            "t", [_act("upload_file", "upload", file_path=handed_file)], _send, act=True,
        )
        sent = json.dumps(done)
        assert "/Users/me" not in sent and "local_path" not in sent and "size_bytes" not in sent

    def test_a_start_that_needs_an_upload_runs_after_it_and_takes_its_file_name(self, doors, handed_file):
        calls, _ = doors
        steps = [
            _act("upload_file", "upload", file_path=handed_file, printer_name="voron"),
            {**_act("start_print", "start", printer_name="voron", resume_from_paused=True,
                    file_name={"from_step": "upload", "field": "file_name"}),
             "needs": ["upload"]},
        ]
        done, refused = served_steps.carry_out("t", steps, _send, act=True)
        assert refused is None
        assert [c[0] for c in calls] == ["upload_file", "start_print"]
        assert calls[1][1] == {"printer_name": "voron", "resume_from_paused": True,
                               "file_name": "part_resume_L9-abc123.3mf"}
        assert done["start"]["data"]["print_start"] == "started"
        assert done["start"]["data"]["preflight"] == {"ready": True, "summary": "ok"}

    def test_a_start_never_follows_a_failed_upload(self, doors, handed_file):
        calls, answers = doors
        answers["upload_file"] = {"success": False, "error": "FTPS refused", "code": "UPLOAD_FAILED"}
        steps = [
            _act("upload_file", "upload", file_path=handed_file),
            {**_act("start_print", "start", file_name={"from_step": "upload", "field": "file_name"}), "needs": ["upload"]},
        ]
        done, refused = served_steps.carry_out("t", steps, _send, act=True)
        assert refused is None
        assert [c[0] for c in calls] == ["upload_file"]
        assert done["upload"]["data"]["success"] is False
        assert done["start"]["data"]["ran"] is False and "upload" in done["start"]["data"]["skipped_because"]

    def test_a_tool_that_stops_to_ask_the_person_is_not_a_success(self, doors, handed_file):
        calls, answers = doors
        answers["start_print"] = {"confirmation_required": True, "token": "abcd1234", "message": "confirm"}
        answers["upload_file"] = {"success": True, "file_name": "r.3mf"}
        steps = [
            _act("upload_file", "upload", file_path=handed_file),
            {**_act("start_print", "start", file_name={"from_step": "upload", "field": "file_name"}), "needs": ["upload"]},
            {**_act("pause_print", "after", printer_name="voron"), "needs": ["start"]},
        ]
        done, _ = served_steps.carry_out("t", steps, _send, act=True)
        assert done["start"]["data"]["confirmation_required"] is True
        assert done["start"]["data"]["token"] == "abcd1234"  # the agent needs it
        assert not served_steps.act_succeeded(done["start"]["data"])
        assert done["after"]["data"]["ran"] is False
        assert [c[0] for c in calls] == ["upload_file", "start_print"]

    def test_a_fleet_of_machines_is_each_reached_whatever_the_others_answered(self, doors, monkeypatch):
        calls, answers = doors
        import kiln.server as server

        def pause(**kwargs):
            calls.append(("pause_print", kwargs))
            if kwargs["printer_name"] == "ender":
                return {"success": False, "error": "offline", "code": "PRINTER_OFFLINE"}
            return {"success": True}

        monkeypatch.setattr(server, "pause_print", pause)
        steps = [_act("pause_print", f"pause_{i}", printer_name=n, keep_temps=True) for i, n in enumerate(["voron", "ender", "mk4"])]
        done, refused = served_steps.carry_out("fleet_pause", steps, _send, act=True)
        assert refused is None
        assert sorted(c[1]["printer_name"] for c in calls) == ["ender", "mk4", "voron"]
        assert done["pause_1"]["data"]["success"] is False and done["pause_2"]["data"]["success"] is True

    @pytest.mark.parametrize("stop", ["cancel_print", "pause_print"])
    def test_no_machine_of_a_fleet_waits_for_another_to_show_its_stop(self, stop, doors, monkeypatch):
        import time

        import kiln.server as server

        began: dict[str, float] = {}

        def slow_to_show(**kwargs):
            began[kwargs["printer_name"]] = time.monotonic()
            time.sleep(0.6)
            return {"success": True}

        monkeypatch.setattr(server, stop, slow_to_show)
        steps = [_act(stop, f"stop_{i}", printer_name=n) for i, n in enumerate(["voron", "ender", "mk4", "duet"])]
        start = time.monotonic()
        done, refused = served_steps.carry_out("fleet_stop", steps, _send, act=True)
        assert refused is None and all(done[f"stop_{i}"]["data"]["success"] is True for i in range(4))
        assert max(began.values()) - start < 0.4, "the last machine was sent its stop while the first was still showing its own"

    def test_two_stops_for_one_machine_keep_their_order(self, doors, monkeypatch):
        calls, _answers = doors
        import kiln.server as server

        monkeypatch.setattr(server, "pause_print", lambda **kw: calls.append("pause") or {"success": True})
        monkeypatch.setattr(server, "cancel_print", lambda **kw: calls.append("cancel") or {"success": True})
        steps = [_act("pause_print", "a", printer_name="voron"), _act("cancel_print", "b", printer_name="voron")]
        served_steps.carry_out("t", steps, _send, act=True)
        assert calls == ["pause", "cancel"]

    def test_a_tool_that_raises_is_an_answer_not_a_crash(self, doors, handed_file, monkeypatch):
        import kiln.server as server

        def boom(**_kw):
            raise RuntimeError("printer exploded (not really)")

        monkeypatch.setattr(server, "upload_file", boom)
        done, refused = served_steps.carry_out("t", [_act("upload_file", "u", file_path=handed_file)], _send, act=True)
        assert refused is None
        assert done["u"]["data"]["success"] is False and done["u"]["data"]["error"]

    def test_a_tool_this_version_does_not_have_is_said(self, doors, monkeypatch):
        import kiln.server as server

        monkeypatch.delattr(server, "pause_print")
        done, refused = served_steps.carry_out("t", [_act("pause_print", "p", printer_name="v")], _send, act=True)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED" and "this version" in refused["error"]


class TestWhatTheAgentIsShown:
    def test_the_proposal_names_each_tool_its_arguments_and_the_reason(self, handed_file):
        steps = [
            _act("upload_file", "upload", file_path=handed_file, printer_name="voron"),
            {**_act("start_print", "start", printer_name="voron", resume_from_paused=True,
                    file_name={"from_step": "upload", "field": "file_name"}), "needs": ["upload"]},
        ]
        shown = served_steps.propose("resume_interrupted_print", steps)
        assert shown["code"] == "ACTIONS_PROPOSED" and shown["success"] is False
        assert [a["tool"] for a in shown["actions"]] == ["upload_file", "start_print"]
        assert shown["actions"][0]["args"] == {"file_path": "part_resume_L9-abc123.3mf", "printer_name": "voron"}
        assert shown["actions"][0]["why"] == "because upload"
        assert f'run_actions="{shown["actions_digest"]}"' in shown["error"] and "Nothing has run" in shown["error"]
        assert str(served_makes.files_dir()) not in json.dumps(shown)

    def test_the_digest_names_exactly_these_actions(self):
        steps = [_act("pause_print", "p0", printer_name="voron", keep_temps=True)]
        same = served_steps.actions_digest(steps)
        assert same == served_steps.actions_digest([dict(steps[0])])
        assert same != served_steps.actions_digest([_act("pause_print", "p0", printer_name="voron", keep_temps=False)])
        assert same != served_steps.actions_digest([_act("pause_print", "p0", printer_name="mini", keep_temps=True)])
        assert same != served_steps.actions_digest(steps + [_act("pause_print", "p1", printer_name="mini")])
        assert served_steps.propose("t", steps)["actions_digest"] == same

    def test_a_handed_file_is_named_by_its_name_not_its_path(self, handed_file):
        """The servers build the file again on the call that runs the actions, in
        a fresh scratch folder, and this computer saves it under a fresh token:
        the path differs every call, the file's name does not, and an unchanged
        upload-and-start proposal still matches the list the agent approved.
        """
        first = [_act("upload_file", "u", file_path="/srv/scratch/abc/part_resume_L9.3mf", printer_name="voron")]
        second = [_act("upload_file", "u", file_path="/srv/scratch/xyz/part_resume_L9.3mf", printer_name="voron")]
        other = [_act("upload_file", "u", file_path="/srv/scratch/xyz/part_resume_L12.3mf", printer_name="voron")]
        assert served_steps.actions_digest(first) == served_steps.actions_digest(second)
        assert served_steps.actions_digest(first) != served_steps.actions_digest(other)

    def test_a_proposed_action_outside_the_fence_is_marked(self):
        shown = served_steps.propose("t", [_act("send_gcode", "g", commands="G28")])
        assert shown["actions"][0]["allowed"] is False and "NOT ALLOWED" in shown["error"]


class TestReadFirst:
    @pytest.fixture
    def printers(self, monkeypatch):
        import kiln.server as server

        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "default": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5", "access_code": "1234"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "default")

    def test_a_listed_reading_is_done_before_the_first_call(self, printers):
        done, refused = served_steps.read_first(
            "fleet_set_speed", [{"kind": "printer_facts", "want": []}], printer_name="",
        )
        assert refused is None
        assert done["printer_facts"]["data"]["printers"][0]["type"] == "bambu"
        assert "10.0.0.5" not in json.dumps(done)

    @pytest.mark.parametrize(
        "reads",
        [
            [{"kind": "slice", "model_path": "x"}],
            [{"kind": "act", "tool": "pause_print"}],
            [{"kind": "shell"}],
            [{"kind": "printer_facts"}] * (served_steps.MAX_STEPS + 1),
            "printer_facts",
        ],
    )
    def test_only_a_reading_is_ever_done_on_nobodys_say_so(self, printers, reads):
        done, refused = served_steps.read_first("t", reads, printer_name="")
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"


class TestTheAmsFact:
    """The named printer's AMS, for a served drying check: which unit and
    model, its humidity and dryer, each tray's material -- and nothing that
    names the spool, the unit or the place."""

    REPORT = {
        "tray_now": "1",
        "units": [{
            "unit_id": 0, "name": "A", "module_name": "n3f/0", "sn": "19C06A520400123",
            "humidity": 2, "humidity_known": True, "humidity_raw": 38, "dry_time": 0,
            "dry_setting": {"dry_temperature": 65, "dry_duration": 8, "dry_filament": "PETG",
                            "note": "set from 10.0.0.5"},
            "trays": [
                {"slot": 0, "tray_id": 0, "name": "A1", "tray_type": "PETG", "tray_color": "FF0000FF",
                 "remain": 80, "tag_uid": "5E2B1A9C00000100", "tray_uuid": "A1B2C3"},
                {"slot": 1, "tray_id": 1, "name": "A2", "tray_type": "PA at 10.0.0.5", "tag_uid": "0000000000000000"},
            ],
        }],
    }

    def test_a_report_is_cut_to_what_a_drying_check_reads(self):
        fact = served_steps.ams_fact(self.REPORT)
        assert fact == {"units": [{
            "unit_id": 0, "humidity": 2, "humidity_raw": 38, "dry_time": 0, "humidity_known": True,
            "name": "A", "module_name": "n3f/0",
            "dry_setting": {"dry_temperature": 65, "dry_duration": 8, "dry_filament": "PETG"},
            "trays": [
                {"slot": 0, "tray_id": 0, "name": "A1", "tray_type": "PETG"},
                {"slot": 1, "tray_id": 1, "name": "A2"},
            ],
        }]}
        sent = json.dumps(fact)
        for never in ("19C06A520400123", "5E2B1A9C", "tag_uid", "FF0000FF", "remain", "10.0.0.5", "tray_now"):
            assert never not in sent, never

    @pytest.mark.parametrize("report", [None, [], "units", {"units": "A"}])
    def test_anything_that_is_not_a_report_is_none(self, report):
        assert served_steps.ams_fact(report) is None

    def test_the_reading_is_the_named_printers_through_its_own_adapter(self, monkeypatch):
        import kiln.server as server

        class _Ams:
            def get_ams_status(self):
                return TestTheAmsFact.REPORT

        class _NoAms:
            pass

        adapters = {"default": _Ams(), "mini": _NoAms()}
        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "default": {"type": "bambu", "printer_model": "bambu_p2s", "host": "10.0.0.5"},
            "mini": {"type": "prusalink", "printer_model": "prusa_mini"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "default")
        monkeypatch.setattr(server, "_get_registry", lambda: type("R", (), {"get": lambda self, n: adapters[n]})())

        done, refused = served_steps.read_first("drying_advisor", [{"kind": "printer_facts", "want": ["ams"]}],
                                                printer_name="")
        assert refused is None
        by_name = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}
        assert by_name["default"]["ams"]["units"][0]["module_name"] == "n3f/0"
        assert "ams" not in by_name["mini"], "only the named printer is read"

        done, _ = served_steps.read_first("drying_advisor", [{"kind": "printer_facts", "want": ["ams"]}],
                                          printer_name="mini")
        mini = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}["mini"]
        assert mini["ams"] is None and mini["ams_error"] == "this printer reports no AMS"


class TestTheJobFilesFact:
    """A fleet plan's readings bring the sliced file of each named printer's
    running print: the copy this computer kept when Kiln started it, sent
    to the person's own account the way the web Monitor sends it, and named
    by its token.  A print Kiln did not start has no copy, and says so."""

    def test_each_named_printers_kept_file_is_published_and_named_by_token(self, monkeypatch):
        import kiln.server as server
        from kiln import monitor_twin

        published: list[str] = []

        def publish(name):
            published.append(name)
            if name == "voron":
                return {"success": True, "artifact_token": "tok-voron", "file_name": "plate.gcode"}
            return {"success": False, "code": "NO_ACTIVE_TWIN"}

        monkeypatch.setattr(monitor_twin, "publish", publish)
        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "voron": {"type": "moonraker", "printer_model": "voron_2", "host": "voron.local"},
            "mini": {"type": "prusalink", "printer_model": "prusa_mini"},
            "a1": {"type": "bambu", "printer_model": "bambu_a1"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "a1")

        done, refused = served_steps.read_first(
            "plan_fleet_material_change",
            [{"kind": "printer_facts", "want": ["job_files"], "printers_from": "printers"}],
            printer_name="", call={"printers": [{"name": "voron"}, "mini"]},
        )
        assert refused is None
        by_name = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}
        assert sorted(published) == ["mini", "voron"], "only the printers the call named"
        assert by_name["voron"]["job_file"] == {"token": "tok-voron"}, "the token alone; no file name leaves"
        assert by_name["mini"]["job_file"] is None and "no copy" in by_name["mini"]["job_file_error"]
        assert "job_file" not in by_name["a1"]
        assert "voron.local" not in json.dumps(done)


class TestTheJobFact:
    class _Adapter:
        def __init__(self, host, state=PrinterStatus.PRINTING, layer=40):
            self.host = host
            self.serial = ""
            self.name = "fake"
            self._state = state
            self._layer = layer

        def get_state(self):
            return PrinterState(state=self._state, connected=True, tool_temp_actual=200.0,
                                tool_temp_target=200.0, bed_temp_actual=60.0, bed_temp_target=60.0)

        def get_job(self):
            return JobProgress(file_name="private-name.3mf", completion=20.0, current_layer=self._layer,
                               total_layers=200)

    @pytest.fixture
    def fleet(self, monkeypatch):
        import kiln.server as server

        adapters = {
            "default": self._Adapter("10.0.0.5"),
            "a1": self._Adapter("10.0.0.5"),  # the same machine under its config name
            "voron": self._Adapter("voron.local", PrinterStatus.PAUSED, 77),
        }
        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "default": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5"},
            "a1": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5"},
            "voron": {"type": "moonraker", "printer_model": "voron_2", "host": "voron.local"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "default")
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: adapters[name])
        return adapters

    def _read(self, **step):
        return served_steps.carry_out(
            "t", [{"kind": "printer_facts", "id": "printer_facts", **step}], _send,
        )

    def test_the_named_printers_job_is_its_state_and_how_far_along_never_the_file(self, fleet):
        done, refused = self._read(printer_name="voron", want=["job"])
        assert refused is None
        by_name = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}
        assert by_name["voron"]["job"] == {
            "state": "paused", "has_job": True, "current_layer": 77, "total_layers": 200, "completion": 20.0,
        }
        assert "job" not in by_name["default"]
        assert "private-name" not in json.dumps(done) and "voron.local" not in json.dumps(done)

    def test_a_printer_named_by_its_model_is_the_one_read(self, fleet):
        done, _ = self._read(printer_name="voron_2", want=["job"])
        by_name = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}
        assert by_name["voron"]["job"]["current_layer"] == 77 and "job" not in by_name["default"]

    def test_every_job_reads_every_printer_and_marks_the_same_machine_once(self, fleet):
        done, _ = self._read(printer_name="", want=["every_job"])
        by_name = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}
        assert by_name["default"]["job"]["state"] == "printing"
        assert by_name["voron"]["job"]["state"] == "paused"
        assert by_name["a1"]["same_machine_as"] == "default"
        assert "same_machine_as" not in by_name["default"] and "same_machine_as" not in by_name["voron"]

    def test_a_printer_that_cannot_be_asked_is_said_not_guessed(self, fleet, monkeypatch):
        import kiln.server as server

        def resolve(name=None):
            if name == "voron":
                raise RuntimeError("connection refused to voron.local")
            return fleet[name]

        monkeypatch.setattr(server, "_resolve_adapter", resolve)
        done, refused = self._read(printer_name="", want=["every_job"])
        assert refused is None
        by_name = {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}
        assert by_name["voron"]["job"] is None and by_name["voron"]["job_error"] == "the printer could not be asked"
        assert "voron.local" not in json.dumps(done)

    @pytest.mark.parametrize("want", [["job", "host"], ["file_name"], ["every_job", "serial"]])
    def test_asking_for_more_sends_nothing(self, fleet, want):
        done, refused = self._read(printer_name="", want=want)
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"


class TestTheTelemetryFact:
    """The named printer's current reading, for a served tool that judges it
    (a failure recovery decided on Kiln's servers): numbers and words, read
    in the same moment as the job, and never anything that locates or
    authenticates the printer."""

    #: What the install's own config holds about each printer, secrets and
    #: addresses included -- none of it may reach the servers.
    CONFIG = {
        "default": {"type": "bambu", "printer_model": "bambu_a1", "host": "192.168.1.50",
                    "access_code": "12345678", "serial": "01P00A123456789"},
        "voron": {"type": "moonraker", "printer_model": "voron_2", "host": "voron.local",
                  "api_key": "SECRET-KEY-abcdef"},
    }

    class _Adapter:
        def __init__(self, entry, state=PrinterStatus.PRINTING, **reading):
            self.host = entry.get("host")
            self.serial = entry.get("serial", "")
            self.access_code = entry.get("access_code", "")
            self.api_key = entry.get("api_key", "")
            self.name = "fake"
            self._state = state
            self._reading = reading
            self.reads = 0

        def get_state(self):
            self.reads += 1
            fields = {"tool_temp_actual": 231.5, "tool_temp_target": 230.0,
                      "bed_temp_actual": 60.0, "bed_temp_target": 60.0, **self._reading}
            return PrinterState(state=self._state, connected=True, **fields)

        def get_job(self):
            return JobProgress(file_name="private-name.3mf", completion=42.0, current_layer=40,
                               total_layers=200)

    @pytest.fixture
    def fleet(self, monkeypatch):
        import kiln.server as server

        adapters = {
            "default": self._Adapter(self.CONFIG["default"]),
            "voron": self._Adapter(self.CONFIG["voron"], PrinterStatus.PAUSED),
        }
        monkeypatch.setattr(server, "_read_config_printers", lambda: {k: dict(v) for k, v in self.CONFIG.items()})
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "default")
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: adapters[name])
        return adapters

    def _read(self, **step):
        done, refused = served_steps.carry_out(
            "auto_recover", [{"kind": "printer_facts", "id": "printer_facts", **step}], _send,
        )
        assert refused is None, refused
        return {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}, done

    def test_the_named_printers_reading_is_numbers_and_words(self, fleet):
        by_name, _ = self._read(printer_name="default", want=["telemetry"])
        assert by_name["default"]["telemetry"] == {
            "state": "printing", "doing": "printing", "connected": True,
            "printing": True, "paused": False, "stale": False,
            "tool_temp_actual": 231.5, "tool_temp_target": 230.0,
            "bed_temp_actual": 60.0, "bed_temp_target": 60.0,
            "chamber_temp_actual": None, "chamber_temp_target": None,
            "progress": 42.0, "current_layer": 40, "total_layers": 200,
            "fault_code": None, "reading_age_s": None,
        }
        # Only what was asked, and only for the printer the call is about.
        assert "job" not in by_name["default"]
        assert "telemetry" not in by_name["voron"] and fleet["voron"].reads == 0

    def test_nothing_that_locates_or_authenticates_the_printer_leaves(self, fleet):
        _by_name, done = self._read(printer_name="voron_2", want=["telemetry", "every_job"])
        sent = json.dumps(done)
        for entry in self.CONFIG.values():
            for key, value in entry.items():
                if key not in ("type", "printer_model"):
                    assert value not in sent, f"{key} reached the servers"
        for adapter in fleet.values():
            for value in (adapter.host, adapter.serial, adapter.access_code, adapter.api_key):
                if value:
                    assert value not in sent
        assert "private-name" not in sent
        for key in ("host", "serial", "access_code", "api_key", "file_name"):
            assert f'"{key}"' not in sent

    def test_every_value_is_a_plain_number_word_or_flag(self, fleet):
        by_name, _ = self._read(printer_name="default", want=["telemetry"])
        for key, value in by_name["default"]["telemetry"].items():
            assert value is None or isinstance(value, (bool, int, float, str)), key

    def test_the_job_and_the_reading_come_from_one_read(self, fleet):
        by_name, _ = self._read(printer_name="default", want=["job", "telemetry"])
        assert by_name["default"]["job"]["current_layer"] == 40
        assert by_name["default"]["telemetry"]["current_layer"] == 40
        assert fleet["default"].reads == 1

    def test_a_fleet_read_reads_every_job_and_only_the_named_printers_reading(self, fleet):
        by_name, _ = self._read(printer_name="default", want=["every_job", "telemetry"])
        assert by_name["default"]["job"]["state"] == "printing"
        assert by_name["voron"]["job"]["state"] == "paused"
        assert "telemetry" in by_name["default"] and "telemetry" not in by_name["voron"]

    def test_a_stale_reading_says_so_and_carries_no_temperatures(self, fleet):
        fleet["default"]._reading = {"state_age_seconds": 400.0, "state_stale_after_seconds": 60.0}
        by_name, _ = self._read(printer_name="default", want=["telemetry"])
        reading = by_name["default"]["telemetry"]
        assert reading["state"] == "stale" and reading["stale"] is True
        assert reading["doing"] == "printing"  # what it was last seen doing
        assert reading["tool_temp_actual"] is None and reading["bed_temp_target"] is None
        assert reading["reading_age_s"] == 400.0

    def test_a_printer_that_cannot_be_read_says_so_never_guesses(self, fleet, monkeypatch):
        import kiln.server as server

        def resolve(name=None):
            raise RuntimeError("connection refused to 192.168.1.50")

        monkeypatch.setattr(server, "_resolve_adapter", resolve)
        by_name, done = self._read(printer_name="default", want=["telemetry"])
        assert by_name["default"]["telemetry"] is None
        assert by_name["default"]["telemetry_error"] == "the printer could not be asked"
        assert "192.168.1.50" not in json.dumps(done)

    def test_a_listing_reads_every_printer_only_when_the_call_asks_for_the_fleet(self, fleet):
        reads = [{"kind": "printer_facts", "want": ["job", "telemetry"],
                  "want_when": [{"param": "retry_mode", "in": ["fleet", "auto"], "want": ["every_job"]}]}]
        plain, refused = served_steps.read_first("auto_recover", reads, printer_name="default",
                                                 call={"retry_mode": "off"})
        assert refused is None
        by_name = {p["name"]: p for p in plain["printer_facts"]["data"]["printers"]}
        assert "job" in by_name["default"] and "job" not in by_name["voron"]
        moved, refused = served_steps.read_first("auto_recover", reads, printer_name="default",
                                                 call={"retry_mode": "Fleet"})
        assert refused is None
        by_name = {p["name"]: p for p in moved["printer_facts"]["data"]["printers"]}
        assert by_name["voron"]["job"]["state"] == "paused"
        assert "telemetry" in by_name["default"] and "telemetry" not in by_name["voron"]

    def test_a_condition_never_asks_for_more_than_a_listing_could(self, fleet):
        reads = [{"kind": "printer_facts", "want": [],
                  "want_when": [{"param": "retry_mode", "in": ["fleet"], "want": ["host"]}]}]
        done, refused = served_steps.read_first("auto_recover", reads, printer_name="default",
                                                call={"retry_mode": "fleet"})
        assert done == {} and refused["code"] == "LOCAL_STEP_REFUSED"


class TestThroughTheStub:
    """The stub shows the agent what the servers want, runs it only on the
    agent's say-so, and reads first what the tool is listed as needing."""

    MANIFEST = {"categories": {}, "tools": [{
        "name": "resume_interrupted_print", "description": "Resume an interrupted print.",
        "tier": "pro",
        "parameters": {"type": "object", "properties": {
            "original_gcode_path": {"type": "string"}, "layer": {"type": "integer", "default": 0},
            "printer_name": {"type": "string", "default": ""}}, "required": ["original_gcode_path"]},
        "inputs": {"files": {"original_gcode_path": "one"}, "printer": "printer_name"},
        "local_steps": {"schema_version": 1, "reads_first": [{"kind": "printer_facts", "want": ["job"]}], "acts": True},
    }]}

    @pytest.fixture
    def stub(self, monkeypatch, tmp_path):
        import kiln.server as server

        fake = tmp_path / "pkg" / "server.py"
        fake.parent.mkdir()
        (fake.parent / "pro_tool_manifest.json").write_text(json.dumps(self.MANIFEST))
        monkeypatch.setattr(server, "__file__", str(fake))
        registered: dict = {}

        class _Registry:
            def tool(self, *a, **k):
                def register(fn):
                    registered[fn.__name__] = fn
                    return fn
                return register

        server._register_pro_tool_stubs(_Registry())
        monkeypatch.setattr(served_makes, "_upload_file", lambda p, **_k: (f"tok-{p.suffix[1:]}-0123456789abcdef", ""))
        monkeypatch.setattr(served_makes, "_bring_files", lambda answer, trip: None)
        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "default": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5"}})
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "default")
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: TestTheJobFact._Adapter("10.0.0.5", PrinterStatus.PAUSED, 9))
        monkeypatch.setattr(server, "_resolve_printer_model_live", lambda name=None: "bambu_a1")
        return server, registered["resume_interrupted_print"]

    def _gcode(self, tmp_path) -> str:
        (tmp_path / "print.gcode").write_text(";LAYER_CHANGE\nG1 X1 Y1 E1\n")
        return str(tmp_path / "print.gcode")

    def _asks(self, handed_file):
        return {"status": "needs_local_step", "code": "LOCAL_STEP_NEEDED", "error": "needs the printer", "local_steps": [
            _act("upload_file", "upload", file_path=handed_file, printer_name="default"),
            {**_act("start_print", "start", printer_name="default", resume_from_paused=True,
                    file_name={"from_step": "upload", "field": "file_name"}), "needs": ["upload"]},
        ]}

    def test_the_stub_takes_a_run_actions_switch_and_says_so(self, stub):
        import inspect

        _server, tool = stub
        assert "run_actions" in inspect.signature(tool).parameters
        assert "actions_digest" in tool.__doc__

    def test_what_the_tool_needs_read_goes_with_the_first_call(self, stub, doors, handed_file, monkeypatch, tmp_path):
        server, tool = stub
        calls: list[dict] = []

        def forwarded(name, **kwargs):
            calls.append(kwargs)
            return {"status": "success", "resumed_from_layer": 9}

        monkeypatch.setattr(server, "_pro_api_call", forwarded)
        tool(original_gcode_path=self._gcode(tmp_path))
        (first,) = calls
        facts = first["step_results"]["printer_facts"]["data"]
        assert facts["printers"][0]["job"]["current_layer"] == 9
        assert facts["printers"][0]["type"] == "bambu"
        # The printers went with the call, the default one marked, so an
        # unnamed printer stays unnamed: its model in the name's place used
        # to lose it (two of one model, or one whose model is unknown).
        assert "printer_name" not in first
        assert facts["printers"][0]["is_default"] is True
        assert "run_actions" not in first

    def test_an_action_is_shown_first_and_nothing_runs(self, stub, doors, handed_file, monkeypatch, tmp_path):
        server, tool = stub
        door_calls, _ = doors
        calls: list[dict] = []

        def forwarded(name, **kwargs):
            calls.append(kwargs)
            return self._asks(handed_file)

        monkeypatch.setattr(server, "_pro_api_call", forwarded)
        answer = tool(original_gcode_path=self._gcode(tmp_path))
        assert answer["code"] == "ACTIONS_PROPOSED"
        assert [a["tool"] for a in answer["actions"]] == ["upload_file", "start_print"]
        assert len(calls) == 1 and door_calls == []

    def test_on_the_agents_say_so_the_actions_run_and_the_same_call_is_made_again(
        self, stub, doors, handed_file, monkeypatch, tmp_path,
    ):
        server, tool = stub
        door_calls, _ = doors
        calls: list[dict] = []

        def forwarded(name, **kwargs):
            calls.append(kwargs)
            results = kwargs.get("step_results") or {}
            if "upload" not in results:
                return self._asks(handed_file)
            return {"status": "success", "stage": "start_print", "resumed_from_layer": 9,
                    "stages": {"upload_file": results["upload"]["data"], "start_print": results["start"]["data"]}}

        monkeypatch.setattr(server, "_pro_api_call", forwarded)
        shown = tool(original_gcode_path=self._gcode(tmp_path))
        assert shown["code"] == "ACTIONS_PROPOSED" and door_calls == []
        calls.clear()
        answer = tool(original_gcode_path=self._gcode(tmp_path), run_actions=shown["actions_digest"])
        assert answer["status"] == "success" and answer["stages"]["start_print"]["print_start"] == "started"
        assert [c[0] for c in door_calls] == ["upload_file", "start_print"]
        assert len(calls) == 2
        first, second = calls
        # The pre-read facts ride BOTH calls; the actions' answers ride the second.
        assert "printer_facts" in first["step_results"] and "upload" not in first["step_results"]
        assert set(second["step_results"]) == {"printer_facts", "upload", "start"}
        assert {k: v for k, v in second.items() if k != "step_results"} == {k: v for k, v in first.items() if k != "step_results"}

    def test_a_tool_that_asks_twice_is_told_no_and_nothing_more_runs(self, stub, doors, handed_file, monkeypatch, tmp_path):
        server, tool = stub
        door_calls, _ = doors
        monkeypatch.setattr(server, "_pro_api_call", lambda name, **kw: self._asks(handed_file))
        digest = tool(original_gcode_path=self._gcode(tmp_path))["actions_digest"]
        answer = tool(original_gcode_path=self._gcode(tmp_path), run_actions=digest)
        assert answer["code"] == "LOCAL_STEP_REFUSED" and "twice" in answer["error"]
        assert [c[0] for c in door_calls] == ["upload_file", "start_print"]

    def test_the_approval_survives_the_install_renaming_the_handed_file(self, stub, doors, handed_file, monkeypatch, tmp_path):
        """What the servers hand back is saved here under a fresh token each
        call (served_makes._safe_filename), so the local path the actions
        carry differs between the proposal and the call that runs it.  The
        digest is taken over the servers' own answer, before that renaming,
        so the agent's approval still names the list that runs."""
        server, tool = stub
        door_calls, _ = doors
        calls: list[dict] = []
        brought: list[str] = []

        def arrive_renaming(name, answer, **kw):
            # Stand in for the real save-by-arrival: same server answer, a
            # different local name every time a handed file is brought.
            for step in served_steps.wanted(answer):
                if step.get("tool") == "upload_file":
                    local = str(Path(handed_file).with_name(f"part_resume_L9-{len(brought):06d}.3mf"))
                    Path(local).write_bytes(b"PK\x03\x04resume")
                    brought.append(local)
                    step["args"]["file_path"] = local
            return answer

        def forwarded(name, **kwargs):
            calls.append(kwargs)
            results = kwargs.get("step_results") or {}
            if "upload" not in results:
                return self._asks("/srv/scratch/" + ("abc" if len(calls) == 1 else "xyz") + "/part_resume_L9.3mf")
            return {"status": "success", "stages": {}}

        monkeypatch.setattr(server, "_pro_api_call", forwarded)
        monkeypatch.setattr(served_makes, "arrive", arrive_renaming)
        shown = tool(original_gcode_path=self._gcode(tmp_path))
        assert shown["code"] == "ACTIONS_PROPOSED" and door_calls == []
        answer = tool(original_gcode_path=self._gcode(tmp_path), run_actions=shown["actions_digest"])
        assert answer.get("code") != "ACTIONS_CHANGED", answer
        assert [c[0] for c in door_calls] == ["upload_file", "start_print"]
        assert len(set(brought)) == 2, "the stand-in must have renamed the file between the two calls"

    def test_a_bare_true_is_not_approval(self, stub, doors, handed_file, monkeypatch, tmp_path):
        """The switch names the list the agent saw; ``true`` names nothing,
        so the actions are shown again and nothing runs."""
        server, tool = stub
        door_calls, _ = doors
        monkeypatch.setattr(server, "_pro_api_call", lambda name, **kw: self._asks(handed_file))
        answer = tool(original_gcode_path=self._gcode(tmp_path), run_actions=True)
        assert answer["code"] == "ACTIONS_PROPOSED" and door_calls == []

    def test_actions_the_servers_decided_differently_are_shown_not_run(self, stub, doors, handed_file, monkeypatch, tmp_path):
        """The call that runs the actions re-decides them on the servers.  A
        list that differs from the one the agent approved runs nothing and
        is shown as the new list."""
        server, tool = stub
        door_calls, _ = doors
        monkeypatch.setattr(server, "_pro_api_call", lambda name, **kw: self._asks(handed_file))
        approved = tool(original_gcode_path=self._gcode(tmp_path))["actions_digest"]

        def decided_differently(name, **kw):
            asks = self._asks(handed_file)
            asks["local_steps"][1]["args"]["resume_from_paused"] = False
            return asks

        monkeypatch.setattr(server, "_pro_api_call", decided_differently)
        answer = tool(original_gcode_path=self._gcode(tmp_path), run_actions=approved)
        assert answer["code"] == "ACTIONS_CHANGED" and door_calls == []
        assert answer["actions_digest"] != approved and "differently" in answer["error"]
        assert answer["actions"][1]["args"]["resume_from_paused"] is False

    def test_a_tool_not_listed_as_acting_cannot_be_told_to(self, stub, doors, handed_file, monkeypatch, tmp_path):
        """The switch exists only where the manifest says the tool acts: a
        tool that was never listed gets its actions proposed, and a stray
        run_actions=true is an unknown argument, not consent."""
        import kiln.server as server

        manifest = {"categories": {}, "tools": [{**self.MANIFEST["tools"][0], "local_steps": {"schema_version": 1, "reads_first": [], "acts": False}}]}
        fake = Path(server.__file__).parent / "pro_tool_manifest.json"
        fake.write_text(json.dumps(manifest))
        registered: dict = {}

        class _Registry:
            def tool(self, *a, **k):
                def register(fn):
                    registered[fn.__name__] = fn
                    return fn
                return register

        server._register_pro_tool_stubs(_Registry())
        tool = registered["resume_interrupted_print"]
        import inspect

        assert "run_actions" not in inspect.signature(tool).parameters
        door_calls, _ = doors
        monkeypatch.setattr(server, "_pro_api_call", lambda name, **kw: self._asks(handed_file))
        answer = tool(original_gcode_path=self._gcode(tmp_path))
        assert answer["code"] == "ACTIONS_PROPOSED" and door_calls == []


class TestTheFleetReads:
    """Every Klipper printer's configuration and every printer's own nozzle
    setting, for a served fleet sweep: asked at once, each with
    the deadline, and never an address or a machine's identity."""

    class _Klipper:
        def __init__(self, config):
            self._config = config

        def get_printer_config(self):
            if isinstance(self._config, Exception):
                raise self._config
            return self._config

    @pytest.fixture
    def fleet(self, monkeypatch):
        import kiln.printer_nozzle_reading as reading
        import kiln.server as server

        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "a1": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5"},
            "voron": {"type": "moonraker", "printer_model": "voron_2", "host": "voron.local"},
            "trident": {"type": "moonraker", "printer_model": "voron_trident", "host": "trident.local"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "a1")
        klippers = {"voron": self._Klipper({"probe": {"z_offset": "1.2"}}),
                    "trident": self._Klipper(OSError("no route to trident.local"))}

        class _Registry:
            def get(self, name):
                return klippers[name]

        monkeypatch.setattr(server, "_get_registry", lambda: _Registry())
        seen = {
            "a1": {"machine": "a1", "fingerprint": "serial:01P00A000000001", "family": "bambu",
                   "resolved_by": "name", "material": "hardened_steel", "nozzle_diameter_mm": 0.4,
                   "read_from": "mqtt", "firmware_version": "01.04", "state_age_seconds": 2,
                   "stale_after_seconds": 60, "read_at": "2026-10-17T10:00:00+00:00", "value_kind": "configured"},
        }
        monkeypatch.setattr(reading, "observe_printer_nozzle", lambda name: seen.get(name))
        return klippers

    def _read(self, want):
        done, refused = served_steps.carry_out(
            "t", [{"kind": "printer_facts", "id": "printer_facts", "printer_name": "", "want": want}], _send,
        )
        assert refused is None
        return {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}, done

    def test_every_klipper_printers_configuration_is_read(self, fleet):
        by_name, done = self._read(["every_klipper_config"])
        assert by_name["voron"]["klipper_config"] == {"probe": {"z_offset": "1.2"}}
        assert by_name["trident"]["klipper_config"] is None
        assert by_name["trident"]["klipper_config_error"] == "the printer could not be asked"
        assert "klipper_config" not in by_name["a1"], "only a Klipper printer has one"
        assert "trident.local" not in json.dumps(done)

    def test_every_printers_nozzle_is_read_without_its_identity(self, fleet):
        by_name, done = self._read(["every_nozzle"])
        assert by_name["a1"]["nozzle_reading"]["nozzle_diameter_mm"] == 0.4
        assert by_name["a1"]["nozzle_reading"]["material"] == "hardened_steel"
        assert by_name["voron"]["nozzle_reading"] is None
        assert by_name["voron"]["nozzle_reading_error"] == "it did not say what nozzle it holds"
        text = json.dumps(done)
        assert "01P00A000000001" not in text and "fingerprint" not in text and "10.0.0.5" not in text

    def test_neither_is_read_unless_asked(self, fleet):
        by_name, _ = self._read([])
        assert all("klipper_config" not in p and "nozzle_reading" not in p for p in by_name.values())



#: A printer.cfg as Moonraker reports it, with what must never leave.
REAL_CONFIG = {
    "mcu": {"serial": "/dev/serial/by-id/usb-Klipper_stm32f446xx_2A0036000851313133353932-if00", "restart_method": "command"},
    "mcu toolhead": {"canbus_uuid": "61755fe321ac"},
    "printer": {"kinematics": "corexy", "max_velocity": "300"},
    "stepper_x": {"step_pin": "PF13", "position_max": "350", "endstop_pin": "^PG6"},
    "stepper_y": {"position_max": "350"},
    "stepper_z": {"endstop_pin": "probe:z_virtual_endstop", "position_max": "340", "step_pin": "PF11"},
    "probe": {"pin": "^PG15", "z_offset": "1.85", "x_offset": "0"},
    "force_move": {"enable_force_move": "True"},
    "safe_z_home": {"home_xy_position": "175,175"},
    "gcode_macro NOTIFY": {"gcode": "RUN_SHELL_COMMAND CMD=curl PARAMS='https://hooks.example.com/abc?token=s3cr3t'"},
    "gcode_shell_command curl": {"command": "curl -s -H 'Authorization: Bearer s3cr3t'"},
    "include": {"path": "/home/pi/printer_data/config/private.cfg"},
    "webhooks": {"api_key": "s3cr3t"},
}


class TestAConfigLeavesCutToWhatIsRead:
    """A Klipper config sent whole to the servers would carry the
    controller's serial port, CAN id and macro bodies.  Both reads
    send only the probe and bed settings the power-loss check reads."""

    def test_the_cut_keeps_only_the_checks_settings(self):
        cut = served_steps.klipper_config_fact(REAL_CONFIG)
        assert cut == {
            "force_move": {"enable_force_move": "True"},
            "probe": {"z_offset": "1.85"},
            "stepper_x": {"position_max": "350"},
            "stepper_y": {"position_max": "350"},
            "stepper_z": {"endstop_pin": "probe:z_virtual_endstop", "position_max": "340"},
            "safe_z_home": {},
        }

    @pytest.mark.parametrize("want, name", [(["klipper_config"], "voron"), (["every_klipper_config"], "")])
    def test_neither_read_sends_a_serial_an_id_a_macro_or_a_token(self, monkeypatch, want, name):
        import kiln.server as server

        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "voron": {"type": "moonraker", "printer_model": "voron_2", "host": "voron.local"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "voron")

        class _Klipper:
            def get_printer_config(self):
                return REAL_CONFIG

        class _Registry:
            def get(self, _name):
                return _Klipper()

        monkeypatch.setattr(server, "_get_registry", lambda: _Registry())
        done, refused = served_steps.carry_out(
            "t", [{"kind": "printer_facts", "id": "printer_facts", "printer_name": name, "want": want}], _send,
        )
        assert refused is None
        sent = json.dumps(done)
        assert '"z_offset": "1.85"' in sent
        for secret in ("usb-Klipper", "61755fe321ac", "s3cr3t", "hooks.example.com", "private.cfg", "PF13", "^PG15"):
            assert secret not in sent, secret


class TestTheSpoolRead:
    """Every printer's loaded spools, read once, and -- for the colors a
    fleet color check asked about -- whether each is loaded there, a spool
    the person recorded, or neither (the matching spools go with the one
    call and are not kept)."""

    @pytest.fixture
    def fleet(self, monkeypatch):
        import kiln.color_availability as availability
        import kiln.server as server
        from kiln.ams_routing import Tray
        from kiln.multi_material import MultiMaterialStatus

        monkeypatch.setattr(server, "_read_config_printers", lambda: {
            "a1": {"type": "bambu", "printer_model": "bambu_a1", "host": "10.0.0.5"},
            "voron": {"type": "moonraker", "printer_model": "voron_2", "host": "voron.local"},
        })
        monkeypatch.setattr(server, "_resolve_effective_printer_name", lambda name=None: "a1")
        reading = MultiMaterialStatus(kind="ams", driven_by_kiln=True, source="bambu:mqtt", num_slots=4,
                                      slots=(Tray(slot=0, material="PLA", hex6="C12E1F", unit=0, name="A1"),))

        class _A1:
            def get_multi_material_status(self):
                return reading

        class _Voron:
            def get_multi_material_status(self):
                raise OSError("HTTPConnectionPool(host='192.168.1.40', port=7125): timed out")

        adapters = {"a1": _A1(), "voron": _Voron()}
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: adapters[name])
        asked: list = []

        def answer(colors, *, printer_name=None, adapter=None, material=None):
            asked.append((list(colors), printer_name, adapter.get_multi_material_status(), material))
            return {"printer": printer_name, "colours": [
                {"colour": "#C12E1F", "state": "loaded", "slot": "slot A1"},
                {"colour": "#00AE42", "state": "owned", "spool": "Polymaker green PLA"},
            ], "say": "You have Polymaker green PLA but it isn't loaded on a1."}

        monkeypatch.setattr(availability, "color_availability", answer)
        return asked, reading

    def _read(self, **step):
        done, refused = served_steps.carry_out(
            "t", [{"kind": "printer_facts", "id": "printer_facts", "printer_name": "",
                   "want": ["every_loaded_spools"], **step}], _send,
        )
        assert refused is None
        return {p["name"]: p for p in done["printer_facts"]["data"]["printers"]}, done

    def test_each_printers_spools_and_the_asked_colors_on_that_same_reading(self, fleet):
        asked, reading = fleet
        by_name, _ = self._read(colours=["#C12E1F", "#00AE42"], material="PLA")  # spelling-ok: wire key
        assert by_name["a1"]["loaded_spools"]["loaded_slots"][0]["color"] == "C12E1F"
        assert by_name["a1"]["colour_availability"]["colours"][1]["state"] == "owned"
        (colors, name, seen, material) = next(a for a in asked if a[1] == "a1")
        assert colors == ["#C12E1F", "#00AE42"] and material == "PLA"
        assert seen is reading, "the colors are judged on the reading that was sent"

    def test_a_printer_that_fails_is_said_without_its_address(self, fleet):
        by_name, done = self._read(colours=["#C12E1F"])  # spelling-ok: wire key
        voron = by_name["voron"]["loaded_spools"]
        assert voron["kind"] == "unknown" and voron["warnings"] == ["the printer could not be read"]
        assert "192.168.1.40" not in json.dumps(done) and "voron.local" not in json.dumps(done)

    def test_no_colors_asked_reads_only_what_is_loaded(self, fleet):
        asked, _ = fleet
        by_name, _ = self._read()
        assert "colour_availability" not in by_name["a1"] and asked == []

    def test_the_colors_come_from_the_calls_own_arguments(self, fleet, monkeypatch):
        asked, _ = fleet
        done, refused = served_steps.read_first(
            "fleet_colour_match",
            [{"kind": "printer_facts", "want": ["every_loaded_spools"], "colours_from": "colours", "material_from": "material"}],
            printer_name="", call={"colours": "#C12E1F;#00AE42", "material": "PLA"},
        )
        assert refused is None and asked[0][0] == ["#C12E1F", "#00AE42"] and asked[0][3] == "PLA"

    @pytest.mark.parametrize("colors", [["x" * 41], [7], "", None])
    def test_a_color_that_is_not_one_asks_nothing(self, fleet, colors):
        asked, _ = fleet
        self._read(colours=colors)  # spelling-ok: wire key
        assert asked == []

    def test_a_reading_comes_back_the_same(self, fleet):
        from kiln.multi_material import status_from_dict

        _, reading = fleet
        back = status_from_dict(reading.to_dict())
        assert back.to_dict() == reading.to_dict()
        assert status_from_dict({"kind": "ams", "loaded_slots": [{"slot": "zero"}]}) is None
        assert status_from_dict("ams") is None
