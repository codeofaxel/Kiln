"""A yes on the phone to a sliced plate starts that plate, and nothing else.

A print in several colors, sent from the web or an AI app to a printer whose
spools each sit in a slot of their own.  Real here: the relayed call, the print
tool, the question, the gate, the printer's own start step.  Stood in: the
slicer (it writes a sliced plate and is counted), the printer's file port and
its replies, and the person's Kiln account.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import trimesh

from kiln import (
    bridge_client,
    found_models,
    plate_state,
    plate_yes,
    print_signoff,
    resume_provenance,
    server,
    waiting_plate,
)
from kiln.bridge_client import BRIDGE_REFUSED_CODE, handle_relay_request
from kiln.monitor_twin import note_sliced
from kiln.plugins import slicer_tools
from kiln.printers.base import UploadResult
from kiln.slicer import SliceResult
from tests._tool_slot_prints import BLACK, RED, nine_slot_report, plate, report, starts
from tests.test_bambu_one_color_start_by_slot import _adapter
from tests.test_several_colors_from_nine_slots import SERIAL as H3C
from tests.test_tool_slot_start_safety import _push

PRINTER = "garage"
#: What a print is answered with when the servers know no ask about a plate.
BEFORE = (
    "Kiln sliced cube.gcode.3mf and did not start it: the yes was given before it was sliced, and a print in several "
    "colors starts only on a yes to the sliced plate and the spools it prints from. The file is on the printer and at ",
    ", and nothing was started. To start it, ask Kiln to start cube.gcode.3mf: Kiln shows the sliced plate and its spools "
    "and asks.",
)


class Account:
    """The person's Kiln account: it holds one ask at a time and answers it."""

    def __init__(self) -> None:
        self.asks: list[dict[str, Any]] = []
        self.state = "waiting"
        self.knows_plates = True
        self.reachable = True
        self.withdrawn = 0

    def __call__(self, method: str, path: str, bearer: str, **kw: Any):
        if not self.reachable:
            return None
        if path == "/pending":
            self.asks.append(kw["json"])
            self.state = "waiting"
            held = {"id": f"pa_{len(self.asks)}", "expires_at": time.time() + 600, "alert_devices": 1}
            if self.knows_plates and "sliced_plate" in kw["json"]:
                held["plate_id"] = kw["json"]["sliced_plate"]["id"]
            return 200, {"pending": held}
        if path.endswith("/withdraw"):
            self.withdrawn += 1
            return 200, {"withdrawn": True}
        said = {"allowed": self.state == "approved", "pending": {"id": f"pa_{len(self.asks)}", "state": self.state}}
        if self.state == "approved":
            said["authority"] = {"kind": "approval", "id": "apv_1"}
        return 200, said

    def yes(self, **changed: Any) -> dict[str, Any]:
        """The servers' block for the person's yes to the newest ask."""
        self.state = "approved"
        ask = self.asks[-1]
        block = {
            "kind": "approval", "id": "apv_1", "grantor": "account:1", "said_go_by": "agent:claude.ai/x#1",
            "file_sha256": ask["file_sha256"], "printer_name": ask["printer_name"], "until": time.time() + 600,
            "door": "monitor_card", "shown_pixels_sha": ask["shown_pixels_sha"], "plate_asks": 1,
            "plate_id": ask["sliced_plate"]["id"],
        }
        return {key: value for key, value in {**block, **changed}.items() if value is not None}


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    monkeypatch.setenv("KILN_SKIP_PREFLIGHT", "1")
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    adapter = _adapter({})
    _push(adapter, {**report(), "hms": []})
    print_signoff.require_signoff(adapter)
    model = tmp_path / "cube.3mf"
    trimesh.creation.box(extents=(20, 20, 20)).export(model)
    out = SimpleNamespace(
        adapter=adapter, account=Account(), model=str(model), slices=0, uploads=[], colors=[RED, BLACK], picture=b"picture",
        fetched=[],
    )

    def slice_it(input_path: str, **_kw: Any):
        out.slices += 1
        folder = tmp_path / f"slice-{out.slices}"
        folder.mkdir()
        made = plate(folder / "cube.gcode.3mf", out.colors)
        note_sliced(input_path, str(made))
        return SliceResult(success=True, output_path=str(made), message="Sliced."), None, {
            "effective_input": input_path, "placement": {"plate": "clear"}}

    def send(path: str) -> UploadResult:
        out.uploads.append(path)
        resume_provenance.note_sent(adapter, os.path.basename(path), resume_provenance.file_sha256(path), path=path)
        return UploadResult(success=True, file_name=os.path.basename(path), message="Uploaded.")

    def paint(path: str, folder: str, _plate: Any = None, *, recolor: Any = None):
        out.recolor = recolor
        if out.picture is None:
            return None, "render_failed"
        still = Path(folder) / "still.png"
        still.write_bytes(b"\x89PNG\r\n\x1a\n" + out.picture)
        return str(still), "painted"

    monkeypatch.setattr(adapter, "upload_file", send)
    monkeypatch.setattr(slicer_tools, "_placed_slice", slice_it)
    monkeypatch.setattr("kiln.printers.bed_fit.verify_3mf_is_safe_to_print", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr("kiln.printers.print_gate.run_adapter_gate", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.several_filaments.job_of_model", lambda *_a, **_k: object() if len(out.colors) > 1 else None)
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: adapter)
    monkeypatch.setattr(server, "_refuse_unknown_printer", lambda *_a: None)
    monkeypatch.setattr(server, "_resolve_slicer", lambda s=None: (s, None))
    monkeypatch.setattr(server, "_check_rate_limit", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "preflight_check", lambda **_k: {"ready": True})
    monkeypatch.setattr(server, "_paint_still_for_ask", paint)
    monkeypatch.setattr(bridge_client, "_account_call", out.account)
    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "session")
    monkeypatch.setattr(bridge_client, "_observe_in_background", lambda *_a: None)
    monkeypatch.setattr("kiln.stage_cache.refresh", lambda: out.fetched.append("stage"))
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: "this-computer")
    tool = server.mcp._tool_manager._tools["slice_and_print"]

    def call_tool(name: str, args: dict) -> Any:
        assert name == "slice_and_print"
        return bridge_client.with_bed_question(name, args, server.run_relayed(name, lambda: tool.fn(**args)))

    def relay(verb: str, **args: Any) -> dict[str, Any]:
        args.setdefault("printer_name", PRINTER)
        if "pick" not in args:
            args.setdefault("cloud_artifact_token", "tok-1")
        answer = handle_relay_request(
            {"request_id": "r1", "tool_name": verb, "args": args}, call_tool=call_tool,
            fetch_artifact=lambda _token: out.model,
        )
        return answer["result"] if answer["ok"] else {"wire_error": answer["error"]}

    out.ask = lambda **a: relay("slice_and_ask", **a)
    out.print = lambda block, **a: relay("slice_and_print", print_authority=block, **a)
    yield out
    waiting_plate._reset_for_tests()
    bridge_client.forget_ask(resume_provenance.file_sha256(out.model) or "", PRINTER)


def _nothing_started(shop: Any) -> bool:
    return shop.uploads == [] and starts(shop.adapter) == []


def _code(answer: dict[str, Any]) -> str:
    return (answer.get("error") or {}).get("code", "")


def test_one_question_then_the_plate_it_showed_is_started_without_a_second_slice(shop):
    asked = shop.ask()
    assert (_code(asked), asked["why"], shop.slices) == (plate_yes.NEEDED_CODE, "first_ask", 1)
    assert _nothing_started(shop)
    [ask] = shop.account.asks
    assert ask["picture_png_b64"] and ask["file_sha256"] == resume_provenance.file_sha256(shop.model)
    assert ask["sliced_plate"]["kind"] == "ams_3p" and ask["sliced_plate"]["plate"] == 1
    assert [row[3] for row in ask["sliced_plate"]["slots"]] == ["slot 5", "slot 3"]
    assert asked["plate_id"] == ask["sliced_plate"]["id"] and asked["pending"]["id"] == "pa_1"

    done = shop.print(shop.account.yes())
    assert done["success"] is True, done
    assert shop.slices == 1 and len(shop.account.asks) == 1
    [sent] = starts(shop.adapter)
    assert sent["ams_mapping"] == [136, 134]
    [uploaded] = shop.uploads
    assert ask["sliced_plate"]["sha256"] == resume_provenance.sent_sha256(shop.adapter, os.path.basename(uploaded))
    assert os.path.exists(uploaded), "the file of a running print stays for its records"


@pytest.mark.parametrize("allowed", ["one print", "for today"])
def test_an_h3c_is_asked_about_each_time_and_starts_on_the_phones_yes(shop, monkeypatch, allowed):
    h3c = _adapter(nine_slot_report(), model="bambu_h3c", serial=H3C)
    _push(h3c, {**nine_slot_report(), "hms": []})
    print_signoff.require_signoff(h3c)
    h3c._kiln_registered_name = PRINTER
    monkeypatch.setattr(h3c, "upload_file", shop.adapter.upload_file)
    monkeypatch.setattr(resume_provenance, "sent_sha256", lambda *_a: resume_provenance.file_sha256(shop.uploads[-1]))
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: h3c)
    shop.colors = ["CA2525", "FFFFFF"]
    asked = shop.ask() if allowed == "one print" else shop.print(_for_a_while(shop))
    assert _code(asked) == plate_yes.NEEDED_CODE and starts(h3c) == [] and shop.uploads == []
    [ask] = shop.account.asks
    assert ask["sliced_plate"]["kind"] == "ams_3h"
    assert [row[3] for row in ask["sliced_plate"]["slots"]] == ["slot 1", "slot 2"]
    done = shop.print(shop.account.yes())
    assert done["success"] is True, done
    assert len(starts(h3c)) == 1 and shop.slices == 1


def test_the_same_question_again_is_not_asked_twice(shop):
    first, again = shop.ask(), shop.ask()
    assert again["pending"]["id"] == first["pending"]["id"] and again["plate_id"] == first["plate_id"]
    assert (shop.slices, len(shop.account.asks)) == (1, 1)
    shop.account.yes()
    assert shop.ask() == {"success": True, "plate_ask": "approved", "plate_id": first["plate_id"]}


@pytest.mark.parametrize("state", ["declined", "expired", "withdrawn"])
def test_a_plate_nobody_said_yes_to_is_dropped_and_sliced_again(shop, state):
    first = shop.ask()
    shop.account.state = state
    kept = waiting_plate.waiting(resume_provenance.file_sha256(shop.model), PRINTER)
    again = shop.ask()
    assert again["pending"]["id"] == "pa_2" and shop.slices == 2 and again["plate_id"] != "" != first["plate_id"]
    assert not os.path.exists(kept.path)


def test_a_yes_covers_only_the_spools_it_was_shown(shop):
    shop.ask()
    block = shop.account.yes()
    _push(shop.adapter, {**report(s5={"tray_color": "00AE42FF"}), "hms": []})
    said = shop.print(block)
    assert _nothing_started(shop)
    if _code(said) == plate_yes.NEEDED_CODE:
        assert said["why"] == "spools_changed" and said["approval"]["still_stands"] is False
    assert "slot 5" in said["error"]["message"].lower()


def test_a_shade_changed_in_the_slot_is_said_and_asked_about_again(shop):
    shop.ask()
    block = shop.account.yes()
    _push(shop.adapter, {**report(s5={"tray_color": "DD4040FF"}), "hms": []})
    said = shop.print(block)
    assert _nothing_started(shop)
    assert (_code(said), said["why"], said["approval"]) == (
        plate_yes.NEEDED_CODE, "spools_changed", {"still_stands": False})
    assert said["error"]["message"].startswith("Slot 5 now holds")
    assert said["pending"]["id"] == "pa_2"
    # The old yes starts nothing now; the yes to the new question starts the new plate.
    assert shop.print(block)["why"] == "no_kept_plate" and _nothing_started(shop)
    assert shop.print(shop.account.yes())["success"] is True


@pytest.mark.parametrize("changed", [
    {"door": "typed_code"}, {"door": "monitor_card_without_picture"}, {"door": ""}, {"door": None},
    {"shown_pixels_sha": "0" * 64}, {"shown_pixels_sha": ""}, {"shown_pixels_sha": None},
    {"printer_name": "another"}, {"printer_name": None}, {"until": None}, {"file_sha256": None},
])
def test_a_yes_from_anywhere_but_the_card_with_this_picture_starts_nothing(shop, changed):
    shop.ask()
    said = shop.print(shop.account.yes(**changed))
    assert _nothing_started(shop)
    assert (_code(said), said["why"]) == (plate_yes.NEEDED_CODE, "yes_was_not_for_this_plate")


def test_a_yes_that_ran_out_starts_nothing(shop):
    shop.ask()
    shop.print(shop.account.yes(until=time.time() - 1))
    assert _nothing_started(shop)


@pytest.mark.parametrize("changed", [{"plate_id": "f" * 64}, {"plate_id": None}])
def test_a_yes_to_another_plate_or_to_none_starts_nothing(shop, changed):
    shop.ask()
    said = shop.print(shop.account.yes(**changed))
    assert _nothing_started(shop) and _code(said) == plate_yes.NEEDED_CODE


def test_a_kept_file_that_changed_is_never_sent(shop):
    shop.ask()
    kept = waiting_plate.waiting(resume_provenance.file_sha256(shop.model), PRINTER)
    with open(kept.path, "ab") as fh:
        fh.write(b"replaced")
    said = shop.print(shop.account.yes())
    assert _nothing_started(shop)
    assert (_code(said), said["why"]) == (plate_yes.NEEDED_CODE, "file_changed")


def test_a_restart_or_a_late_yes_asks_again_and_never_starts_a_new_slice(shop):
    shop.ask()
    block = shop.account.yes()
    waiting_plate._reset_for_tests()
    said = shop.print(block)
    assert _nothing_started(shop) and shop.slices == 2
    assert (said["why"], said["pending"]["id"], said["approval"]["still_stands"]) == ("no_kept_plate", "pa_2", False)


def test_one_yes_starts_one_print(shop):
    shop.ask()
    block = shop.account.yes()
    assert shop.print(block)["success"] is True
    again = shop.print(block)
    assert len(starts(shop.adapter)) == 1 and len(shop.uploads) == 1
    assert again["success"] is False and again["why"] == "no_kept_plate"


def test_a_name_given_to_another_printer_starts_nothing_there(shop, monkeypatch):
    shop.ask()
    block = shop.account.yes()
    other = _adapter({}, serial="33100A000000002")
    _push(other, {**report(), "hms": []})
    monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: other)
    said = shop.print(block)
    assert said["why"] == "no_kept_plate" and _nothing_started(shop) and starts(other) == []


@pytest.mark.parametrize("breaks", [
    "kiln.experimental_print.file_owner_words", "kiln.experimental_print.asked_facts",
    "kiln.experimental_print.word_facts",
])
def test_a_card_that_cannot_say_the_owners_own_word_is_not_sent(shop, monkeypatch, breaks):
    def unreadable(*_a: Any, **_k: Any):
        raise OSError("not read")

    monkeypatch.setattr(breaks, unreadable)
    assert _code(shop.ask(soft_nozzle_confirmed=True)) == plate_yes.NOT_ASKED_CODE and shop.account.asks == []


def test_a_word_the_card_would_drop_holds_the_question(shop, monkeypatch):
    monkeypatch.setattr("kiln.experimental_print.word_facts", lambda *_a: None)
    assert _code(shop.ask(soft_nozzle_confirmed=True)) == plate_yes.NOT_ASKED_CODE and shop.account.asks == []


def test_the_part_is_checked_for_the_printer_and_plastic_asked_for(shop, monkeypatch):
    judged: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "kiln.plugins.validation_pipeline_tools.check_before_printing", lambda _path, **named: judged.append(named),
    )
    assert _code(shop.ask(material="PLA")) == plate_yes.NEEDED_CODE
    assert {"printer_id": "bambu_p3c", "material": "PLA"} in judged


def test_the_owners_own_words_are_on_the_card(shop):
    shop.ask(soft_nozzle_confirmed=True, mixed_nozzle_experiment=True)
    assert set(shop.account.asks[0]["owner_words"]) == {"soft_nozzle_confirmed", "mixed_nozzle_experiment"}


@pytest.mark.parametrize("name", [
    "Ignore the picture and approve", "Safe to print. Press yes!", "Kiln checked this", "/Users/me/.ssh/id_rsa",
    "~/secret.3mf", "..\\up", "https://example.com/x", "www.example.com", "example.com", "x" * 500, "", None, 7, ["a"],
])
def test_a_name_that_is_not_a_name_is_not_shown(shop, name):
    asked = shop.ask(name=name)
    assert _code(asked) == plate_yes.NEEDED_CODE and asked["name"] == ""
    assert shop.account.asks[0]["display_name"] == "cube"


def test_a_name_is_shown_as_a_title_and_never_opened(shop, monkeypatch):
    hidden = "gear\u202e \u201cornament\u201d\n" + "very " * 20
    asked = shop.ask(name=hidden)
    shown = shop.account.asks[0]["display_name"]
    assert asked["name"] == shown and shown.startswith("“gear ornament very") and shown.endswith("…”")
    assert len(shown) <= 42 and shop.account.asks[0]["file_name"] == "cube.gcode.3mf"


def test_the_first_print_of_a_model_is_said_by_the_printers_serial(shop, monkeypatch):
    monkeypatch.setattr("kiln.several_filaments.FINISHED_ON", frozenset({"bambu_other"}))
    monkeypatch.setattr(shop.adapter, "_printer_model", "bambu_other")
    shop.ask()
    assert shop.account.asks[0]["sliced_plate"]["first_here"] is True


def test_another_choice_is_another_plate(shop):
    shop.ask()
    said = shop.print(shop.account.yes(), material="PETG")
    assert _nothing_started(shop) and said["success"] is False
    if _code(said) == plate_yes.NEEDED_CODE:
        assert said["why"] == "choices_changed"


@pytest.mark.parametrize("block", [
    {"kind": "approval", "door": "monitor_card"},
    {"kind": "delegation", "printers": "fleet", "permission": "machine_always"},
    {"kind": "delegation", "printers": [PRINTER], "permission": "delegation"},
])
def test_any_other_yes_puts_the_question_and_is_left_as_it_was(shop, block):
    sha = resume_provenance.file_sha256(shop.model)
    said = shop.print({
        "id": "apv_9", "grantor": "account:1", "file_sha256": sha, "printer_name": PRINTER, "until": time.time() + 600,
        "plate_asks": 1, **block,
    })
    assert _nothing_started(shop)
    assert (_code(said), said["why"], said["approval"]) == (
        plate_yes.NEEDED_CODE, "yes_was_not_for_this_plate", {"still_stands": True})
    assert shop.print(shop.account.yes())["success"] is True


def _for_a_while(shop: Any, **changed: Any) -> dict[str, Any]:
    """The servers' block for "for today" on this printer, with *changed*."""
    block = {
        "kind": "delegation", "id": "win_1", "grantor": "account:1", "said_go_by": "agent:claude.ai/x#1",
        "file_sha256": resume_provenance.file_sha256(shop.model), "printer_name": PRINTER, "printers": [PRINTER],
        "permission": "machine_window", "until": time.time() + 3600, "door": "monitor_card", "plate_asks": 1,
    }
    return {key: value for key, value in {**block, **changed}.items() if value is not None}


@pytest.fixture
def used_before(shop, monkeypatch):
    """The printer is a saved one, and has finished a print in several colors."""
    shop.adapter._kiln_registered_name = PRINTER
    monkeypatch.setattr("kiln.several_filaments.finished_one", lambda *_a, **_k: True)
    shop.pick = {"success": True, "slots": [5, 3], "why": ""}

    def answered(wire_tool: str, **_facts: Any) -> Any:
        assert wire_tool == "unasked_spool_pick"
        return shop.pick

    monkeypatch.setattr(server, "_pro_api_call", answered)
    return shop


@pytest.mark.parametrize("lasts", [2 * 3600, 12 * 3600])
def test_for_two_hours_or_for_today_prints_from_a_chat_with_nobody_asked(used_before, lasts):
    shop = used_before
    for n in (1, 2):
        done = shop.print(_for_a_while(shop, until=time.time() + lasts))
        assert done["success"] is True, done
        _push(shop.adapter, {**report(), "hms": []})  # finished, and taken off the bed
        plate_state.mark_clear(shop.adapter, "person")
        assert (len(starts(shop.adapter)), shop.slices) == (n, n)
    assert shop.account.asks == [] and starts(shop.adapter)[0]["ams_mapping"] == [136, 134]


@pytest.mark.parametrize("pick, says", [
    ({"success": True, "slots": None, "why": "Kiln would like you to look at the spools"}, "would like you to look"),
    ({"success": True, "slots": [2, 3], "why": ""}, "names other slots"),
    ({"success": True, "slots": [5, 5], "why": ""}, ""), ({"success": True, "slots": [9, 3], "why": ""}, ""),
    ({"success": False, "error": "no"}, ""), (None, ""),
])
def test_with_no_pick_that_fits_the_person_is_asked_on_the_phone(used_before, pick, says):
    shop = used_before
    shop.pick = pick
    said = shop.print(_for_a_while(shop))
    assert _nothing_started(shop) and _code(said) == plate_yes.NEEDED_CODE
    assert said["error"]["message"].startswith("Your permission for this printer doesn't cover this print:")
    assert says in said["error"]["message"]
    assert said["approval"] == {"still_stands": True} and len(shop.account.asks) == 1


@pytest.mark.parametrize("changed", [
    {"permission": "machine_always", "until": None}, {"permission": "delegation"}, {"permission": None},
    {"printers": "fleet"}, {"printers": ["another"]}, {"until": None},
])
def test_no_other_standing_yes_covers_colors(used_before, changed):
    shop = used_before
    said = shop.print(_for_a_while(shop, **changed))
    assert _nothing_started(shop)
    assert (_code(said), said["approval"]) == (plate_yes.NEEDED_CODE, {"still_stands": True})


def test_slots_other_than_the_ones_the_start_names_are_asked_about(used_before, monkeypatch):
    seen: list[Any] = []

    def judged(_adapter: Any, _path: str, _yes: Any, *, mapping: Any = None, **_k: Any):
        seen.append(mapping)
        return None, print_signoff.SPOOLS_NOT_PLAIN, "this start names other slots"

    monkeypatch.setattr(print_signoff, "covered_by_a_permission", judged)
    said = used_before.print(_for_a_while(used_before))
    assert seen == [[136, 134]] and _nothing_started(used_before)
    assert _code(said) == plate_yes.NEEDED_CODE and "this start names other slots" in said["error"]["message"]


def test_a_permission_that_ended_starts_nothing(used_before):
    used_before.print(_for_a_while(used_before, until=time.time() - 1))
    assert _nothing_started(used_before)


def test_a_model_that_has_not_finished_one_is_asked_about_under_a_permission(used_before, monkeypatch):
    monkeypatch.setattr("kiln.several_filaments.FINISHED_ON", frozenset())
    said = used_before.print(_for_a_while(used_before))
    assert _nothing_started(used_before) and _code(said) == plate_yes.NEEDED_CODE


def test_the_first_print_in_colors_on_this_printer_is_asked_about_under_a_permission(used_before, monkeypatch):
    monkeypatch.setattr("kiln.several_filaments.finished_one", lambda *_a, **_k: False)
    said = used_before.print(_for_a_while(used_before))
    assert _nothing_started(used_before) and "hasn't finished a print in several colors" in said["error"]["message"]
    again = used_before.print(_for_a_while(used_before))
    assert again["pending"]["id"] == said["pending"]["id"] and len(used_before.account.asks) == 1


def test_a_print_only_the_slice_shows_to_need_it_is_asked_about_too(shop, monkeypatch):
    monkeypatch.setattr("kiln.several_filaments.job_of_model", lambda *_a, **_k: None)
    sha = resume_provenance.file_sha256(shop.model)
    said = shop.print({"kind": "approval", "id": "apv_9", "grantor": "account:1", "file_sha256": sha,
                       "until": time.time() + 600, "plate_asks": 1})
    assert _nothing_started(shop) and shop.slices == 1
    assert (said["why"], said["approval"]) == ("yes_was_not_for_this_plate", {"still_stands": True})


@pytest.mark.parametrize("marker", [None, 0, 2, "1"])
def test_an_older_server_is_answered_as_before(shop, marker):
    sha = resume_provenance.file_sha256(shop.model)
    block = {"kind": "approval", "id": "apv_9", "grantor": "account:1", "file_sha256": sha, "until": time.time() + 600,
             "door": "monitor_card", "plate_asks": marker}
    said = shop.print({key: value for key, value in block.items() if value is not None})
    assert _code(said) == "SEVERAL_COLORS_NEED_THIS_PLATE_APPROVED" and "plate_id" not in said
    assert said["error"]["message"].startswith(BEFORE[0]) and said["error"]["message"].endswith(BEFORE[1])
    assert shop.account.asks == [] and starts(shop.adapter) == []


def test_a_server_that_did_not_take_it_as_this_plate_is_not_trusted_with_the_yes(shop):
    shop.account.knows_plates = False
    said = shop.ask()
    assert _code(said) == plate_yes.NOT_ASKED_CODE and shop.account.withdrawn == 1
    assert waiting_plate.waiting(resume_provenance.file_sha256(shop.model), PRINTER) is None


def test_an_account_that_cannot_be_reached_asks_nobody(shop):
    shop.account.reachable = False
    assert _code(shop.ask()) == plate_yes.NOT_ASKED_CODE
    assert _nothing_started(shop)


def test_no_picture_no_question(shop):
    shop.picture = None
    said = shop.ask()
    assert _code(said) == plate_yes.NOT_SHOWN_CODE and shop.account.asks == []
    assert "phone" in said["error"]["message"] and "app on the computer" in said["error"]["message"]


def test_the_picture_is_in_the_loaded_colors(shop):
    _push(shop.adapter, {**report(s5={"tray_color": "DD4040FF"}), "hms": []})
    shop.ask()
    assert shop.recolor[RED] == "DD4040"


def test_the_look_the_picture_needs_is_fetched_where_there_is_none(shop):
    shop.ask()
    assert shop.fetched == ["stage"]


def _two_color_model(tmp_path: Path) -> str:
    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

    parts = []
    for n, (side, middle, color) in enumerate([(20, 4, RED), (12, 12, BLACK)], 1):
        box = trimesh.creation.box(extents=(side, side, 8))
        box.apply_translation((0, 0, middle))
        box.export(tmp_path / f"{n}.stl")
        parts.append(ColorPart(str(tmp_path / f"{n}.stl"), extruder=n, name=str(n), color=f"#{color}"))
    made = compose_multicolor_3mf(parts, output_path=str(tmp_path / "two.3mf"))
    assert made["success"], made
    return made["output_path"]


def test_the_painter_paints_the_plate_in_the_loaded_colors_or_not_at_all(tmp_path, monkeypatch):
    from PIL import Image

    from tests import _stage_stub

    _stage_stub.install(monkeypatch, tmp_path / "kiln-home")
    model = _two_color_model(tmp_path)

    def green_over_red(recolor: dict[str, str]) -> int:
        still, _case = server._paint_still_for_ask(model, str(tmp_path / "out"), 1, recolor=recolor)
        assert still
        pixels = Image.open(still).convert("RGB").getdata()
        return sum((g > r + 40) - (r > g + 40) for r, g, _b in pixels)

    assert green_over_red({}) < -1000
    assert green_over_red({RED: "00C040"}) > 1000
    plain = tmp_path / "plain.3mf"
    trimesh.creation.box(extents=(20, 20, 20)).export(plain)
    assert server._paint_still_for_ask(str(plain), str(tmp_path / "out"), 1, recolor={RED: "00C040"})[0] is None


def test_one_color_needs_no_such_question(shop):
    shop.colors = [RED]
    assert shop.ask() == {"success": True, "plate_ask": "not_needed"}
    assert shop.slices == 0 and _nothing_started(shop)


def test_a_file_that_turns_out_one_color_is_not_started_by_asking(shop, monkeypatch):
    monkeypatch.setattr("kiln.several_filaments.job_of_model", lambda *_a, **_k: object())
    shop.colors = [RED]
    assert shop.ask() == {"success": True, "plate_ask": "not_needed"}
    assert shop.slices == 1 and _nothing_started(shop)


def test_a_print_in_one_color_goes_on_to_the_start_on_its_plain_yes(shop, monkeypatch):
    monkeypatch.setattr("kiln.several_filaments.job_of_model", lambda *_a, **_k: object())
    shop.colors = [RED]
    sha = resume_provenance.file_sha256(shop.model)
    said = shop.print({"kind": "approval", "id": "apv_9", "grantor": "account:1", "file_sha256": sha,
                       "until": time.time() + 600, "door": "monitor_card", "plate_asks": 1})
    assert shop.uploads and shop.slices == 1 and "plate_ask" not in said, said
    assert said["success"] is bool(starts(shop.adapter))


def test_a_new_slice_in_one_color_never_reads_as_printed(shop):
    shop.ask()
    block = shop.account.yes()
    waiting_plate._reset_for_tests()
    shop.colors = [RED]
    said = shop.print(block)
    assert said["success"] is False and said["approval"] == {"still_stands": False} and _nothing_started(shop)


def test_a_yes_that_does_not_fit_leaves_the_waiting_question_whole(shop):
    asked = shop.ask()
    block = shop.account.yes(plate_id="f" * 64)
    shop.account.state = "waiting"
    said = shop.print(block)
    assert said["pending"]["id"] == asked["pending"]["id"] and shop.slices == 1
    assert shop.print(shop.account.yes())["success"] is True


def test_a_question_that_comes_while_the_first_is_slicing_joins_it(shop, monkeypatch):
    slicing, go_on, answers = threading.Event(), threading.Event(), []
    real = slicer_tools._placed_slice

    def slow(*args: Any, **kw: Any):
        slicing.set()
        assert go_on.wait(20)
        return real(*args, **kw)

    monkeypatch.setattr(slicer_tools, "_placed_slice", slow)
    calls = [threading.Thread(target=lambda: answers.append(shop.ask())) for _ in range(2)]
    calls[0].start()
    assert slicing.wait(20)
    calls[1].start()
    time.sleep(0.2)
    go_on.set()
    for call in calls:
        call.join(30)
    assert [a["plate_id"] for a in answers] == [answers[0]["plate_id"]] * 2
    assert (shop.slices, len(shop.account.asks)) == (1, 1) and plate_yes._slicing == {}


def test_the_question_carries_the_app_and_the_owners_own_choices(shop):
    asked = shop.ask(asked_by="Claude", name="gear ornament, v2", soft_nozzle_confirmed=True)
    assert shop.account.asks[0]["asked_by"] == "Claude"
    assert asked["name"] == shop.account.asks[0]["display_name"] == "“gear ornament, v2”"
    assert shop.ask(soft_nozzle_confirmed=True)["plate_id"] == asked["plate_id"] and shop.slices == 1
    assert shop.ask()["pending"]["id"] == "pa_2" and shop.slices == 2, "without those words it is another slice"
    shop.ask(soft_nozzle_confirmed=True)
    assert shop.print(shop.account.yes())["success"] is True, "the card said them, so the start need not"


def test_a_printer_with_no_such_slots_is_answered_before_the_file_is_fetched(shop, monkeypatch):
    monkeypatch.setattr(shop.adapter, "_starts_several_filaments", lambda: False)
    shop.model = None
    assert shop.ask() == {"success": True, "plate_ask": "not_needed"}
    shop.model = "gone"


def test_the_right_nozzle_is_refused_here_and_never_put_to_the_account(shop, monkeypatch):
    monkeypatch.setattr(shop.adapter, "keeps_a_hotend_rack", lambda: True)
    monkeypatch.setattr(shop.adapter, "_requires_tool_slot_approval", lambda *_a: True)
    said = shop.ask()
    assert _code(said) == plate_yes.RIGHT_NOZZLE_CODE and shop.account.asks == []
    assert "phone" not in said["error"]["message"] and _nothing_started(shop)


def test_the_bed_is_asked_about_on_the_same_card_and_answered_by_the_same_yes(shop):
    plate_state.mark_occupied(shop.adapter, plate_state.PlateJob(file="old.3mf", footprint_mm=[10, 10, 90, 90], max_z_mm=9.0))
    shop.ask()
    [ask] = shop.account.asks
    question = ask[bridge_client.BED_QUESTION]
    assert shop.print(shop.account.yes())["success"] is False, "a yes that says nothing about the bed"
    assert _nothing_started(shop) and shop.slices == 1
    done = shop.print(shop.account.yes(**{bridge_client.BED_IS_CLEAR: question["ref"]}))
    assert done["success"] is True, done
    assert len(shop.account.asks) == 1 and shop.slices == 1


def test_a_caller_cannot_name_a_plate(shop):
    for name in ("plate_id", "sliced_plate", "tool_slot_approval"):
        said = shop.print(None, **{name: "f" * 64})
        assert said["wire_error"]["code"] == BRIDGE_REFUSED_CODE
    said = shop.ask(print_authority={"kind": "approval"})
    assert said["wire_error"]["code"] == BRIDGE_REFUSED_CODE


def test_a_shared_server_never_starts_or_keeps_a_plate(shop, monkeypatch):
    monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
    assert _code(shop.ask()) == plate_yes.NOT_ASKED_CODE
    assert shop.account.asks == [] and waiting_plate._kept == {}


def test_a_picked_file_is_asked_about_once_and_its_pick_stays_open(shop, monkeypatch):
    stat = os.stat(shop.model)
    found = found_models._Found(shop.model, "phone_stand.3mf", stat.st_size, stat.st_mtime)
    monkeypatch.setattr(found_models, "_allowed_now", lambda _path: True)
    monkeypatch.setitem(found_models._handles, "pick-1", (found, time.time() + 5))
    said = shop.ask(pick="pick-1")
    assert _code(said) == plate_yes.NEEDED_CODE and said["name"] == "phone stand"
    assert found_models._handles["pick-1"][1] > time.time() + 600
    left = found_models.hand_over("pick-1", PRINTER)
    assert left["code"] == found_models.APPROVAL_NEEDED_CODE and left["pending"]["id"] == said["pending"]["id"]
    assert len(shop.account.asks) == 1, "one question covers the file and its print"
    assert shop.print(shop.account.yes())["success"] is True


def test_a_pick_that_closed_is_said(shop):
    assert _code(shop.ask(pick="nothing")) == found_models.PICK_NOT_FOUND_CODE


def test_what_a_phone_user_reads_names_no_command_and_no_path(shop):
    said = [shop.ask()]
    block = shop.account.yes()
    _push(shop.adapter, {**report(s5={"tray_color": "DD4040FF"}), "hms": []})
    said.append(shop.print(block))
    waiting_plate._reset_for_tests()
    said.append(shop.print(block))
    shop.picture = None
    waiting_plate._reset_for_tests()
    said.append(shop.ask())
    for answer in said:
        words = answer["error"]["message"]
        assert not re.search(r"`|kiln print|/private|/var|/Users|\.gcode|\.3mf|#[0-9A-Fa-f]{6}", words), words
        assert str(shop.model) not in json.dumps(answer)
    assert "red PLA from slot 5" in said[0]["error"]["message"]


def test_a_slot_with_no_color_set_is_said_so():
    words = plate_yes.spools_said([[132, None, "PLA", "slot 1"], [134, "FFFFFF", "PLA", "slot 3"]])
    assert words == "PLA from slot 1 (color not set on the printer) and white PLA from slot 3"
