"""Kiln says when another slicer here would do this job better, and never
switches for the person.

A slice made with the slicer a person named, or set as their default, asks
Kiln's servers once when there is another one on the computer, and says the
one sentence it gets back.  These tests pin what is asked and what is never
sent, that a call with no answer leaves the slice alone, that a sentence
about the printer is said once and one about the file each time, and what
Kiln reads in a project file.
"""

from __future__ import annotations

import json
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import kiln.server as srv
from kiln import _pro_slicer_advice_bridge as bridge
from kiln import served_answer, slicer_choice
from kiln.slicer import SliceResult, SlicerInfo, slice_file
from kiln.slicer_profiles import resolve_slicer_profile

APPS = {
    "prusaslicer": "PrusaSlicer", "orcaslicer": "OrcaSlicer", "bambustudio": "BambuStudio",
    "crealityprint": "CrealityPrint",
}
SAYS = "This print leaves out the raft it was asked for; PrusaSlicer, also on this computer, would keep it: say to slice it with PrusaSlicer."
FOR_GOOD = "To have this printer's own time-lapse step on every print, say to make Bambu Studio your default slicer."


@pytest.fixture(autouse=True)
def person(monkeypatch, tmp_path):
    """A person with a home of their own and two slicers."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(served_answer, "_service_down_until", 0.0)
    _on_this_computer(monkeypatch, "prusaslicer", "orcaslicer")


def _on_this_computer(monkeypatch, *names):
    infos = [SlicerInfo(path=f"/apps/{APPS[name]}", name=APPS[name]) for name in names]
    monkeypatch.setattr(slicer_choice, "installed", lambda: infos)


@pytest.fixture
def servers(monkeypatch):
    """Kiln's servers: ``answer`` is what they say, ``asked`` what they were sent."""
    here = SimpleNamespace(answer={"success": True, "suggestion": None}, asked=[])

    def call(tool, _timeout=None, _asked_by_user=True, **job):
        here.asked.append((tool, _asked_by_user, _timeout, job))
        if isinstance(here.answer, Exception):
            raise here.answer
        return here.answer

    monkeypatch.setattr(srv, "_pro_api_call", call)
    return here


def _suggests(slicer="prusaslicer", says=SAYS, about="job"):
    return {"success": True, "suggestion": {"slicer": slicer, "says": says, "about": about}}


def _slice(tmp_path, *, why="named", slicer="orcaslicer", profile=None, source="secret_client_part.stl", **extra):
    gcode = tmp_path / "out.gcode"
    gcode.write_text("G1 X0 Y0\n; fuzzy_skin = none\n; layer_height = 0.2\n")
    result = SliceResult(success=True, output_path=str(gcode), slicer=APPS[slicer], message="Sliced it")
    result.slicer_choice = {"slicer": slicer, "name": slicer_choice.SLICERS[slicer], "why": why}
    for name, value in extra.items():
        setattr(result, name, value)
    bridge.note_slicer(result, str(tmp_path / source), profile)
    return result


# --- asked, and not asked ---


@pytest.mark.parametrize("why", ["named", "default"])
def test_a_slicer_the_person_chose_is_asked_about_and_the_sentence_is_said(tmp_path, servers, why):
    servers.answer = _suggests()
    result = _slice(tmp_path, why=why)
    assert result.message == f"Sliced it. {SAYS}"
    assert result.slicer_advice == {"slicer": "prusaslicer", "name": "PrusaSlicer", "says": SAYS, "about": "job"}
    assert result.to_dict()["slicer_advice"] == result.slicer_advice
    assert result.slicer_choice["slicer"] == "orcaslicer", "the person's choice stands"
    ((tool, asked_by_user, wait, _job),) = servers.asked
    assert tool == "slicer_advice" and asked_by_user is False and wait <= 5


@pytest.mark.parametrize("why", ["picked", "stood_in"])
def test_a_slicer_nobody_chose_is_not_asked_about(tmp_path, servers, why):
    servers.answer = _suggests()
    result = _slice(tmp_path, why=why)
    assert servers.asked == [] and result.message == "Sliced it" and result.slicer_advice is None


def test_with_one_slicer_there_is_nothing_to_ask(tmp_path, servers, monkeypatch):
    _on_this_computer(monkeypatch, "orcaslicer")
    assert _slice(tmp_path).slicer_advice is None and servers.asked == []


def test_kilns_own_servers_never_ask_about_the_slicers_they_run(tmp_path, servers, monkeypatch):
    monkeypatch.setattr("kiln.maker_slicer_notes._hosted", lambda: True)
    assert _slice(tmp_path).slicer_advice is None and servers.asked == []


def test_colors_printed_together_are_said_once_by_the_slice_itself(tmp_path, servers):
    servers.answer = _suggests("orcaslicer")
    result = _slice(tmp_path, slicer="prusaslicer", multicolor_flattened={"colors_flattened": True})
    assert servers.asked == [] and result.message == "Sliced it"


def test_nothing_better_says_nothing(tmp_path, servers):
    result = _slice(tmp_path)
    assert len(servers.asked) == 1 and result.message == "Sliced it" and "slicer_advice" not in result.to_dict()


@pytest.mark.parametrize("answer", [
    _suggests("bambustudio"), _suggests("orcaslicer"), _suggests("nobody"), _suggests(says=""), _suggests(says=None),
    {"success": True, "suggestion": "PrusaSlicer"}, {"success": True},
], ids=["not-here", "the-one-used", "unknown", "empty", "no-words", "not-a-suggestion", "none"])
def test_an_answer_naming_no_other_slicer_here_is_not_said(tmp_path, servers, answer):
    servers.answer = answer
    result = _slice(tmp_path)
    assert result.message == "Sliced it" and result.slicer_advice is None


# --- what is sent ---


def test_what_is_sent_describes_the_job_and_never_names_the_file(tmp_path, servers):
    profile = resolve_slicer_profile(
        "bambu_p1s", overrides={"fuzzy_skin": "external", "layer_height": "0.2", "output_filename_format": "/Users/x/a.gcode"},
    )
    servers.asked.clear()
    _slice(tmp_path, profile=profile, supports=SimpleNamespace(enabled=True), brim={"drawn": False})
    ((_tool, _by, _wait, job),) = servers.asked
    assert job["slicers"] == ["prusaslicer", "orcaslicer"] and (job["used"], job["why"]) == ("orcaslicer", "named")
    assert (job["printer"], job["file"], job["filaments"], job["parts"]) == ("bambu_p1s", "stl", 1, 1)
    assert job["supports"] is True and job["brim"] == "left_out"
    assert job["settings_left_out"] == {"fuzzy_skin": "external"} and job["settings_carried"] == ["layer_height"]
    text = json.dumps(job)
    assert "secret_client_part" not in text and str(tmp_path) not in text and "/" not in text and "out.gcode" not in text
    from kiln.outbound_guard import scrub

    assert scrub(job) == job, "the guard on what leaves would have changed it"


@pytest.mark.parametrize(("setting", "value"), [
    ("output_filename_format", "secretwidget"), ("printer_notes", "for the client in the den"), ("notes", "none"),
    ("printhost_apikey", "abcd1234"), ("printhost_password", "12345678"), ("print_host", "192.168.1.9"),
    ("print_settings_id", "ClientWidget v2"), ("filament_vendor", "Acme"),
])
def test_what_a_person_writes_for_themselves_in_a_setting_is_never_sent(tmp_path, servers, setting, value):
    profile = resolve_slicer_profile("bambu_p1s", overrides={setting: value, "raft_layers": "3"})
    servers.asked.clear()
    _slice(tmp_path, profile=profile)
    ((_tool, _by, _wait, job),) = servers.asked
    assert job["settings_left_out"] == {"raft_layers": "3"} and job["settings_carried"] == []
    assert setting not in json.dumps(job) and value not in json.dumps({**job, "brim": ""})


def test_a_setting_given_once_for_each_filament_is_told_once(tmp_path, servers):
    profile = resolve_slicer_profile("bambu_p1s", overrides={"slowdown_below_layer_time": "9,9", "cooling": "0,1"})
    servers.asked.clear()
    _slice(tmp_path, profile=profile)
    ((_tool, _by, _wait, job),) = servers.asked
    assert job["settings_left_out"] == {"slowdown_below_layer_time": "9"}


# --- the four misses ---


@pytest.mark.parametrize(("answer", "why"), [
    (OSError("[Errno 8] nodename nor servname provided, or not known"), None),
    (TimeoutError("timed out"), "unanswered"),
    ({"success": False, "code": "ACCOUNT_REQUIRED", "error": "Sign in."}, "signed_out"),
    ({"success": False, "code": "NOT_ALLOWED", "error": "Kiln says no."}, "refused"),
])
def test_no_answer_leaves_the_slice_and_its_message_alone_and_is_recorded(tmp_path, servers, answer, why):
    servers.answer = answer
    result = _slice(tmp_path)
    assert result.success and result.message == "Sliced it"
    noted = result.slicer_advice
    assert noted["why"] in ("offline", "unanswered") if why is None else noted["why"] == why
    assert noted["not_read"].startswith("Kiln didn't check whether another slicer here suits this job better, because ")
    assert noted["not_read"].endswith(".") and "says" not in noted


def test_a_silent_server_is_left_alone_for_a_while(tmp_path, servers):
    servers.answer = TimeoutError("timed out")
    _slice(tmp_path)
    again = _slice(tmp_path)
    assert len(servers.asked) == 1 and again.slicer_advice["retry_after_s"] > 0


def test_a_suggestion_that_goes_wrong_never_fails_a_slice(tmp_path, servers, monkeypatch):
    monkeypatch.setattr(bridge, "_job_of", lambda *_a: 1 / 0)
    assert _slice(tmp_path).message == "Sliced it"


# --- once for the printer, each time for the file ---


def test_a_sentence_about_the_printer_is_said_once_and_one_about_the_file_each_time(tmp_path, servers, monkeypatch):
    _on_this_computer(monkeypatch, "prusaslicer", "orcaslicer", "bambustudio")
    servers.answer = _suggests("bambustudio", FOR_GOOD, "printer")
    first = resolve_slicer_profile("bambu_p1s", overrides={"layer_height": "0.2"})
    other = resolve_slicer_profile("bambu_a1", overrides={"layer_height": "0.2"})
    said = [_slice(tmp_path, why="default", profile=p).message for p in (first, first, other, other)]
    assert said == [f"Sliced it. {FOR_GOOD}", "Sliced it", f"Sliced it. {FOR_GOOD}", "Sliced it"]
    servers.answer = _suggests()
    assert [_slice(tmp_path, profile=first).message for _ in range(2)] == [f"Sliced it. {SAYS}"] * 2


# --- what a project file holds ---

_MODEL = (
    '<?xml version="1.0"?><model unit="millimeter"><metadata name="Application">{app}</metadata><resources>'
    '<object id="1"><mesh><vertices/><triangles><triangle v1="0" v2="1" v3="2"{paint}/></triangles></mesh></object>'
    '</resources><build><item objectid="1"/><item objectid="1" printable="0"/><item objectid="1"/></build></model>'
)


def _project(path, app, *, paint="", **files):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", _MODEL.format(app=app, paint=paint))
        for name, body in files.items():
            zf.writestr({
                "prusa": "Metadata/Slic3r_PE_model.config", "prusa_settings": "Metadata/Slic3r_PE.config",
                "bambu": "Metadata/model_settings.config", "bambu_settings": "Metadata/project_settings.config",
                "prusa_ranges": "Metadata/Prusa_Slicer_layer_config_ranges.xml",
                "bambu_ranges": "Metadata/layer_config_ranges.xml",
                "heights": "Metadata/Slic3r_PE_layer_heights_profile.txt",
            }[name], body)
    return str(path)


def test_a_prusaslicer_project_says_what_it_holds(tmp_path):
    path = _project(
        tmp_path / "a.3mf", "PrusaSlicer-2.9.4", paint=' slic3rpe:custom_supports="4" slic3rpe:custom_seam="8"',
        prusa=(
            '<config><object id="1"><metadata type="object" key="name" value="x"/>'
            '<metadata type="object" key="perimeters" value="8"/><volume firstid="0" lastid="1">'
            '<metadata type="volume" key="volume_type" value="ParameterModifier"/></volume></object></config>'
        ),
        prusa_settings="; generated by PrusaSlicer\n\n; perimeters = 3\n; name = x\n",
        prusa_ranges='<objects><object id="1"><range min_z="5" max_z="15"/></object></objects>',
        heights="object_id=1|0.0;0.2;5.0;0.2;6.0;0.1",
    )
    assert bridge.in_the_project(path) == (
        "PrusaSlicer-2.9.4",
        ["height_ranges", "layer_heights", "object_settings", "painted_seam", "painted_supports", "zones"], 2,
    )


@pytest.mark.parametrize("app", ["BambuStudio-02.09.01.70", "BambuStudio-2.3.2", "Creality_Print V6.2.0"])
def test_an_orca_family_project_says_what_it_holds_and_who_saved_it(tmp_path, app):
    path = _project(
        tmp_path / "b.3mf", app, paint=' paint_supports="4"',
        bambu=(
            '<config><object id="1"><metadata key="name" value="x"/><metadata key="extruder" value="1"/>'
            '<metadata key="wall_loops" value="8"/><part id="1" subtype="normal_part"/>'
            '<part id="2" subtype="support_blocker"/></object></config>'
        ),
        bambu_settings='{"wall_loops": "2", "name": "project_settings", "extruder": "1"}',
        bambu_ranges="<objects/>",
    )
    assert bridge.in_the_project(path) == (app, ["object_settings", "painted_supports", "support_marks"], 2)


@pytest.mark.parametrize(("app", "told"), [
    ("PrusaSlicer-2.9.4+MacOS-arm64", "PrusaSlicer-2.9.4"), ("PrusaSlicer-2.9.4 for Jane, key 1234", "PrusaSlicer-2.9.4"),
    ("Jane's own program 4", ""), ("OrcaSlicer", ""), ("Kiln", ""),
])
def test_only_a_slicers_own_name_and_version_are_told_of_who_saved_it(tmp_path, app, told):
    assert bridge.in_the_project(_project(tmp_path / "a.3mf", app))[0] == told


def test_a_file_made_to_be_slow_to_look_through_is_not(tmp_path):
    """Half-open tags by the million, and a settings part that unpacks past
    what Kiln reads: neither holds up a slice that is already made."""
    path = tmp_path / "slow.3mf"
    half_open = '<metadata name="Application" ' * 40_000 + "<item " * 400_000 + "<item" + " a" * 1_000_000
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", half_open)
    began = time.monotonic()
    assert bridge.in_the_project(str(path)) == ("", [], 1)
    assert time.monotonic() - began < 5

    large = _project(tmp_path / "large.3mf", "PrusaSlicer-2.9.4", paint=' slic3rpe:custom_seam="8"')
    assert bridge.in_the_project(large)[1] == ["painted_seam"]
    with zipfile.ZipFile(large, "a", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/Slic3r_PE_layer_heights_profile.txt", "0" * (bridge._MOST_BESIDE + 1))
    assert bridge.in_the_project(large) == ("", [], 1), "a project read in part would be judged on that part"


def test_a_project_larger_than_kiln_looks_through_says_nothing(tmp_path, monkeypatch):
    path = _project(tmp_path / "a.3mf", "PrusaSlicer-2.9.4", paint=' slic3rpe:custom_seam="8"')
    monkeypatch.setattr(bridge, "_MOST_SHAPES", 100)
    assert bridge.in_the_project(path) == ("", [], 1)


def test_a_plain_file_holds_nothing_and_an_unreadable_one_is_not_guessed_at(tmp_path):
    plain = _project(tmp_path / "c.3mf", "Kiln", heights="object_id=1|0.0;0.2;5.0;0.2")
    broken = tmp_path / "d.3mf"
    broken.write_bytes(b"not a zip")
    assert bridge.in_the_project(plain) == ("", [], 2)
    assert bridge.in_the_project(str(broken)) == ("", [], 1) == bridge.in_the_project(str(tmp_path / "e.stl"))


@pytest.mark.parametrize("name", [
    "other_programs/prusaslicer_saved_box.3mf", "paused_projects/orcaslicer_saved_pause_at_3mm.3mf",
    "paused_projects/bambu_studio_saved_pause_at_3mm.3mf",
])
def test_a_project_each_program_really_saved_holds_nothing_nobody_put_there(name):
    from pathlib import Path

    saved_by, holds, parts = bridge.in_the_project(str(Path(__file__).parent / "data" / name))
    assert saved_by.startswith(("PrusaSlicer-2.", "BambuStudio-")) and holds == [] and parts == 1


# --- a real slice, with a server standing in ---


@pytest.fixture
def loopback(monkeypatch):
    """Kiln's servers as a real one on this computer, asked over the wire by
    a signed-in install: ``asked`` is each request's door and body."""
    asked = []

    class Door(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 -- the name the library calls
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            asked.append((self.path, body))
            answer = json.dumps(_suggests() if self.path == "/api/tools/slicer_advice" else {"success": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Door)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("KILN_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(srv, "_served_bearer", lambda: ("a-test-sign-in", None))
    yield asked
    server.shutdown()
    server.server_close()


def test_a_real_slice_that_loses_a_setting_ends_with_the_sentence(tmp_path, loopback):
    from kiln import slicer as sl

    here = {slicer_choice.which(SlicerInfo(path=p, name=sl.slicer_name(p))): p for p in sl.installed_slicer_paths()}
    if "orcaslicer" not in here:
        pytest.skip("OrcaSlicer is not installed")
    corners = [(x, y, z) for z in (0, 10) for x, y in ((0, 0), (20, 0), (20, 20), (0, 20))]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    stl = tmp_path / "block.stl"
    stl.write_text("solid b\n" + "".join(
        "facet normal 0 0 0\nouter loop\n" + "".join("vertex {} {} {}\n".format(*corners[i]) for i in face)
        + "endloop\nendfacet\n" for face in faces
    ) + "endsolid b\n")
    result = slice_file(
        str(stl), output_dir=str(tmp_path / "out"), slicer_path=here["orcaslicer"],
        profile=resolve_slicer_profile("bambu_p1s", overrides={"raft_layers": "3"}),
    )
    assert result.success and result.message.endswith(SAYS) and result.message.count(SAYS) == 1
    assert result.slicer_choice["slicer"] == "orcaslicer"
    [job] = [body for door, body in loopback if door == "/api/tools/slicer_advice"]
    assert job["settings_left_out"] == {"raft_layers": "3"} and job["used"] == "orcaslicer"
    assert "block" not in json.dumps(job) and str(tmp_path) not in json.dumps(job)
