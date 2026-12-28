"""A permission with an end, given for one printer, also starts its prints in
several colors, on a model whose color prints have finished through Kiln.

Each start goes through the registered tool, the relayed call or the printer's
own start step.  Whatever is left to a guess is asked about and nothing is sent.
"""

from __future__ import annotations

import copy
import time
from pathlib import Path
from typing import Any

import pytest

from kiln import bridge_client, consent_windows, plate_state, print_consent, print_signoff, server
from kiln.print_consent import (
    CHOICE_NEXT_TWO_HOURS,
    CHOICE_REST_OF_TODAY,
    CHOICE_THIS_PRINT,
    SCOPE_FLEET,
    DialogAnswer,
)
from kiln.several_filaments import APPROVAL_CODE, ATTENDED_CODE
from tests._approval_bench import PRINTER, open_shop, reset
from tests._tool_slot_prints import BLACK, EMPTY_SLOT, UNPICKED, WHITE, plate, report, starts
from tests.test_bambu_one_color_start_by_slot import (  # noqa: F401 -- fixtures
    _own_state,
    port,
    tls,
)
from tests.test_several_colors_from_tool_slots import _adapter, _finished, _push

H3C = {"model": "bambu_h3c", "serial": "32X00A000000001"}
#: The H3C's serial under the other model's saved name.
H3C_SAVED_AS_P3C = {"model": "bambu_p3c", "serial": "32X00A000000001"}


def _exact_colors_only(facts: dict[str, Any]) -> dict[str, Any]:
    """A stand-in for Kiln's servers that picks a slot only for a color it holds exactly."""
    held = {s["color"]: s["slot"] for s in facts["slots"] if s["color"]}
    chosen = [held.get(f["color"]) if f["used"] else None for f in facts["filaments"]]
    if any(f["used"] and n is None for f, n in zip(facts["filaments"], chosen, strict=True)):
        return {"success": True, "slots": None, "why": "no slot holds one of its colors"}
    return {"success": True, "slots": chosen, "why": ""}


class Bench:
    def __init__(self, monkeypatch, tmp_path: Path, *, finished: bool = True, **identity: Any) -> None:
        self.patch, self.folder = monkeypatch, tmp_path
        self.adapter = _adapter(report(), **identity)
        self.shop = open_shop(monkeypatch, tmp_path, **{PRINTER: self.adapter})
        self.asked: list[str] = []

        async def _person(_ctx, message, **_kw):
            self.asked.append(message)
            return DialogAnswer("decline", "", choice="")

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *_a, **_k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        if finished:
            _finished(self.adapter, grams=[2.0, 3.0])
        #: What Kiln's servers say, for a test to change: a reply, or the pick for the facts sent.
        self.servers: Any = _exact_colors_only
        self.told: list[dict[str, Any]] = []

        def _ask(tool: str, _timeout: float | None = None, _asked_by_user: bool = True, **facts: Any) -> dict[str, Any]:
            if tool != "unasked_spool_pick":
                return {"status": "error", "error": "no network in tests"}
            assert _asked_by_user is False
            self.told.append(facts)
            return self.servers(facts) if callable(self.servers) else self.servers

        monkeypatch.setattr(server, "_pro_api_call", _ask)
        monkeypatch.setattr("kiln.served_answer._service_down_until", 0.0)

    def window(self, scope: Any = (PRINTER,)) -> None:
        with self.patch.context() as here:
            here.setattr(consent_windows, "person_at_terminal", lambda: True)
            here.setattr(consent_windows, "_fleet_tier_allows", lambda: True)
            consent_windows.open_window(seconds=3600, scope=scope)

    def start(self, colors: list[str] | None = None, *, before: Any = None, **args: Any) -> dict[str, Any]:
        """One start through the tool; a person who is asked says no, so a start means nobody was."""
        path = str(plate(self.folder / "two.gcode.3mf", colors or [WHITE, BLACK]))
        self.shop.upload(path)
        if before is not None:
            _push(self.adapter, before)
        try:
            return self.shop.call("start_print", file_name=Path(path).name, preview_token=self.shop.token(path), **args)
        except RuntimeError as declined:
            return {"success": False, "declined": str(declined)}

    @property
    def sent(self) -> list[Any]:
        return [s["ams_mapping"] for s in starts(self.adapter)]


@pytest.fixture
def bench(port, monkeypatch, tmp_path):  # noqa: F811
    yield lambda **kw: Bench(monkeypatch, tmp_path, **kw)
    reset()


def test_a_window_for_this_printer_starts_a_second_color_print(bench) -> None:
    b = bench()
    b.window()
    done = b.start()
    assert done.get("success") is True, (done, b.asked)
    assert b.asked == [] and b.sent == [[133, 134]]


@pytest.mark.parametrize("case, before", [
    ("swapped", {"s3": {"tray_color": "2850E0FF"}}),
    ("missing", {"s3": EMPTY_SLOT}),
    ("no color set", {"s3": {"tray_color": UNPICKED + "FF"}}),
    ("wrong plastic", {"s3": {"tray_type": "PETG"}}),
    ("too little", {"s3": {"remain_g": 1}}),
])
def test_a_print_the_servers_name_no_slots_for_starts_nothing(bench, case, before) -> None:
    b = bench()
    b.window()
    done = b.start(before=report(**before))
    assert not done.get("success") and b.sent == [], (case, done)
    said = " ".join(b.asked) or done["error"]["message"]
    assert "slot" in said, said


def test_what_the_servers_say_is_the_question(bench) -> None:
    b = bench()
    b.window()
    b.servers = {"success": True, "slots": None, "why": "Kiln would like you to look at the spools."}
    b.start()
    assert "Kiln would like you to look at the spools, so Kiln is asking you" in b.asked[0] and b.sent == []


def test_a_slot_that_cannot_be_read_starts_nothing(bench) -> None:
    b = bench()
    b.window()
    unread = report()
    unread["ams"]["ams"][0]["tray"].pop(0)
    done = b.start(before=unread)
    assert not done.get("success") and b.sent == [], done


@pytest.mark.parametrize("scope", [SCOPE_FLEET, ("another",)])
def test_a_window_not_given_for_this_printer_is_not_enough(bench, scope) -> None:
    b = bench()
    b.window(scope)
    b.start()
    assert len(b.asked) == 1 and b.sent == []
    if scope == SCOPE_FLEET:
        assert "needs a permission given for this printer" in b.asked[0], b.asked


def test_a_window_that_ended_asks(bench, monkeypatch) -> None:
    b = bench()
    b.window()
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + 7200)
    b.start()
    assert len(b.asked) == 1 and b.sent == []


@pytest.mark.parametrize("slots", ["[133, 134]", "[133, 135]"])
def test_an_agent_that_names_the_slots_is_asked_instead(bench, slots) -> None:
    b = bench()
    b.window()
    b.start(ams_mapping=slots)
    assert len(b.asked) == 1 and "names the slots to print from" in b.asked[0], b.asked
    assert b.sent == []


@pytest.mark.parametrize("identity", [H3C, H3C_SAVED_AS_P3C], ids=["h3c", "h3c-saved-as-p3c"])
def test_a_model_not_finished_on_is_asked_about_every_time(bench, identity) -> None:
    b = bench(**identity)
    held = report()
    held["ams"]["ams"][0].update(id="34", info="150001007")
    binding, why = b.adapter._slots_with_nobody_asked(str(plate(b.folder / "x.gcode.3mf", [WHITE, BLACK])), 1)
    assert (binding, why) == (None, "")
    b.window()
    result = _at_the_start_step(b, _clearance_facts())
    assert not result.success and result.refused_before_send and b.sent == [], result


def test_the_first_color_print_on_a_printer_waits_for_a_person(bench) -> None:
    b = bench(finished=False)
    b.window()
    b.start()
    assert len(b.asked) == 1 and "hasn't finished a print in several colors" in b.asked[0], b.asked
    result = _at_the_start_step(b, _clearance_facts())
    assert result.code == ATTENDED_CODE and b.sent == [], result


# --- the printer's own start step -------------------------------------------


def _clearance_facts(**change: Any) -> dict[str, Any]:
    return {"source": "standing_window", "scope": (PRINTER,), "expires_at": time.time() + 600, "door": "stage", **change}


def _at_the_start_step(b: Bench, facts: dict[str, Any], **kwargs: Any) -> Any:
    from kiln.resume_provenance import file_sha256

    path = plate(b.folder / "step.gcode.3mf", [WHITE, BLACK])
    b.adapter._kiln_registered_name = PRINTER
    print_signoff.require_signoff(b.adapter)
    assert b.adapter.upload_file(str(path)).success
    facts.setdefault("preview_sha256", file_sha256(path))
    print_signoff.grant("test", path.name, PRINTER, **facts)
    try:
        return b.adapter.start_print(path.name, local_file_path=str(path), **kwargs)
    finally:
        print_signoff.clear()


@pytest.mark.parametrize("change", [
    {}, {"source": "hosted_delegation", "permission": "machine_window"},
])
def test_the_start_step_binds_the_spools_itself(bench, change) -> None:
    b = bench()
    result = _at_the_start_step(b, _clearance_facts(**change))
    assert result.success and b.sent == [[133, 134]], result


@pytest.mark.parametrize("change", [
    {"source": "always_allow", "expires_at": None}, {"source": "always_allow"},
    {"source": "hosted_delegation"}, {"source": "hosted_delegation", "permission": "delegation"},
    {"source": "hosted_delegation", "permission": "machine_always"},
    {"source": "hosted_delegation", "permission": "machine_window", "expires_at": None},
    {"source": "queued_job"}, {"source": "derived"}, {"from_record": True},
    {"scope": SCOPE_FLEET}, {"scope": None}, {"scope": ("another",)},
    {"expires_at": None}, {"expires_at": time.time() - 1}, {"expires_at": float("inf")}, {"expires_at": float("nan")},
])
def test_no_other_yes_rides_in_as_one(bench, change) -> None:
    b = bench()
    result = _at_the_start_step(b, _clearance_facts(**change))
    assert not result.success and result.refused_before_send and b.sent == [], result
    # A yes for another printer is no yes here at all; any other is said not to cover this plate.
    wanted = print_signoff.CODE_NOT_CONFIRMED if change.get("scope") == ("another",) else APPROVAL_CODE
    assert result.code == wanted and "sk Kiln to start" in result.message, result


def test_other_slots_than_kilns_own_pick_are_refused_at_the_start_step(bench) -> None:
    b = bench()
    result = _at_the_start_step(b, _clearance_facts(), ams_mapping=[133, 135])
    assert result.code == APPROVAL_CODE and "names other slots" in result.message and b.sent == [], result


def test_a_spool_changed_after_the_check_is_caught_before_sending(bench, monkeypatch) -> None:
    b = bench()
    real = b.adapter._ensure_mqtt

    def _swapped(*args: Any, **kwargs: Any) -> Any:
        if print_signoff.starting_tool_slot_approval():
            _push(b.adapter, report(s3={"tray_color": "2850E0FF"}))
        return real(*args, **kwargs)

    monkeypatch.setattr(b.adapter, "_ensure_mqtt", _swapped)
    result = _at_the_start_step(b, _clearance_facts())
    assert not result.success and b.sent == [], result


def _numbers_only(b: Bench, name: str = "toy.gcode.3mf", *, stated: dict[int, str] | None = None, source: str = "loaded") -> str:
    """A file that gives no color for its filaments (but those in *stated*), as the slice leaves it: each
    takes the color the slicing path reads for it, and the file says so."""
    import zipfile

    from kiln.slicer_filament import loaded_slot_colors

    stated = stated or {}
    loaded = [c.lstrip("#") for c in loaded_slot_colors(b.adapter)]
    colors = [stated.get(i, loaded[i]) for i in range(2)]
    path, marked = plate(b.folder / ("plain-" + name), colors), b.folder / name
    note = "; kiln_slot_colors = " + ",".join("file" if i in stated else source for i in range(2)) + "\n"
    with zipfile.ZipFile(path) as old, zipfile.ZipFile(marked, "w") as new:
        for member in old.namelist():
            data = old.read(member)
            new.writestr(member, note.encode() + data if member.endswith("_1.gcode") else data)
    return str(marked)


def _start_file(b: Bench, path: str) -> dict[str, Any]:
    b.shop.upload(path)
    try:
        return b.shop.call("start_print", file_name=Path(path).name, preview_token=b.shop.token(path))
    except RuntimeError as declined:
        return {"success": False, "declined": str(declined)}


def test_a_file_with_filament_numbers_only_starts_on_the_servers_pick(bench) -> None:
    b = bench()
    b.window()
    done = _start_file(b, _numbers_only(b))
    assert done.get("success") is True and b.asked == [] and b.sent == [[132, 133]], (done, b.asked)


@pytest.mark.parametrize("held_by", ["here", "account", "nobody", "every printer"])
def test_a_model_with_no_colors_goes_on_to_be_sliced_only_under_such_a_permission(bench, monkeypatch, held_by) -> None:
    from kiln import several_filaments
    from kiln.ams_routing import Filament

    b = bench()
    path = b.folder / "toy.3mf"
    path.write_bytes(b"model")
    monkeypatch.setattr(several_filaments, "job_of_model", lambda *_a: several_filaments.job_of_wanted(
        [Filament(None, "PLA"), Filament(None, "PLA")]))
    monkeypatch.setattr(server, "_read_the_account", lambda *_a: None if held_by != "account" else ("sha", (
        bridge_client.AccountAnswer(allowed=True, kind="machine_window", id="a", expires_at=time.time() + 60, printers=(PRINTER,)))))
    if held_by in ("here", "every printer"):
        b.window((PRINTER,) if held_by == "here" else SCOPE_FLEET)
    standing = server.consent_for(file_name=str(path), printer_name=PRINTER, aimed_at=PRINTER)
    ask = lambda **args: server._goes_on_to_the_slice(str(path), args, PRINTER, standing)  # noqa: E731
    assert ask() is (held_by in ("here", "account"))
    assert ask(ams_mapping=[132, 133]) is False


def _a_model_that_names_no_color(b: Bench) -> str:
    """Two boxes, one on each of two filaments, with every color statement taken out."""
    import trimesh

    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf
    from tests import _stated_files as files

    box = b.folder / "box.stl"
    trimesh.creation.box(extents=(20, 20, 6)).export(box)
    composed = b.folder / "composed.3mf"
    assert compose_multicolor_3mf(
        [ColorPart(stl_path=str(box), extruder=n + 1, name=f"part {n + 1}", color=files.STATED[n], x=80 + 60 * n, y=120)
         for n in range(2)], str(composed), printer_id="bambu_p3c",
    ).get("success")
    return str(files.without_any_color(composed, b.folder / "toy.3mf"))


def _slice_and_print(b: Bench, model: str) -> dict[str, Any]:
    return b.shop.call(
        "slice_and_print", input_path=model, printer_name=PRINTER, printer_id="bambu_p3c", material="PLA",
        preview_token=b.shop.token(model),
    )


def _needs_bambu_studio() -> None:
    import os

    from tests import _stated_files as files

    if not os.access(files.BAMBU_STUDIO, os.X_OK):
        pytest.skip("BambuStudio not installed: nothing to slice this printer's files with")


def test_a_model_with_no_colors_is_really_sliced_and_started(bench) -> None:
    """One call, a real slice, for a model that names no color, on an
    install that holds this printer's record."""
    from kiln.maker_slicer import maker_writes_whole_file
    from kiln.slicer_profiles import nozzle_record_of, resolve_slicer_profile

    _needs_bambu_studio()
    record = nozzle_record_of(resolve_slicer_profile("bambu_p3c"))
    if not maker_writes_whole_file(record, "bambu_studio", filaments=2):
        pytest.skip("no record for bambu_p3c here: public CI holds no real printer's profile")
    b = bench()
    b.window()
    done = _slice_and_print(b, _a_model_that_names_no_color(b))
    assert b.asked == [] and b.sent == [[132, 133]], done


def test_with_no_record_of_the_printer_nothing_is_sent_and_the_reply_says_what_brings_one(
    signed_out_install, bench,
) -> None:
    """The same call on an install that is signed out and holds no record of
    this printer: nothing is sent, nobody is asked, and the reply says why
    and what to do."""
    _needs_bambu_studio()
    b = bench()
    b.window()
    done = _slice_and_print(b, _a_model_that_names_no_color(b))
    assert b.asked == [] and b.sent == [], done
    assert done.get("success") is False and done["error"]["code"] == "NO_OWN_START_SEQUENCE", done
    said = done["error"]["message"]
    assert "Nothing was sent to the printer." in said
    # The reason is the one that holds on this install, and so is the step.
    assert "Kiln can't get this printer's record right now (Kiln is signed out)" in said
    assert "sign in and slice the part again (a free account is enough)" in said
    assert "With that record, and Bambu Studio installed and up to date" in said
    # What is said to an install that holds the record is not said here.
    assert "Slice the part again with Bambu Studio installed" not in said


# --- what is asked of Kiln's servers, and what their answer is held to ---------


def test_only_colors_plastics_and_slot_numbers_are_sent(bench) -> None:
    import json

    b = bench()
    b.window()
    assert b.start().get("success") is True
    facts = b.told[0]
    assert facts == {
        "printer": "bambu_p3c",
        "filaments": [{"used": True, "color": c, "color_from": "file", "plastic": "PLA"} for c in (WHITE, BLACK)],
        "slots": [{"slot": n + 1, "color": t["tray_color"][:6], "plastic": "PLA"}
                  for n, t in enumerate(report()["ams"]["ams"][0]["tray"][:5])],
    }
    said = json.dumps(b.told)
    assert b.adapter._serial not in said and "two.gcode" not in said and str(b.folder) not in said


def test_nothing_is_asked_of_the_servers_without_a_permission(bench) -> None:
    b = bench()
    b.start()
    assert len(b.asked) == 1 and b.told == []


#: Each way no answer comes, and the word the question carries for it.
MISSES = {
    "offline": ({"status": "error", "code": "SERVER_UNREACHABLE", "why": "offline", "error": "x"}, "offline"),
    "signed out": ({"status": "error", "code": "KILN_ACCOUNT_NOT_PAIRED", "why": "signed_out", "error": "x"}, "signed"),
    "no answer": ({"status": "error", "code": "SERVER_UNREACHABLE", "why": "unanswered", "error": "x"}, "answer"),
    "refused": ({"status": "error", "code": "RATE_LIMITED", "why": "refused", "error": "Too many asks."}, "Too many asks"),
    "an older server": ({"status": "error", "code": "TOOL_NOT_FOUND", "why": "refused", "error": "Not known here."}, ""),
    "nonsense": ({"success": True, "slots": "2,3"}, ""), "nothing": (None, ""), "too few": ({"success": True, "slots": [2]}, ""),
    "a slot not there": ({"success": True, "slots": [2, 9]}, ""), "not a number": ({"success": True, "slots": [2, True]}, ""),
}


@pytest.mark.parametrize("door", ["here", "chat"])
@pytest.mark.parametrize("miss", sorted(MISSES))
def test_with_no_answer_the_person_is_asked_and_nothing_starts(bench, miss, door) -> None:
    b = bench()
    b.window()
    b.servers, word = MISSES[miss]
    if door == "here":
        b.start()
        assert len(b.asked) == 1 and word in b.asked[0], b.asked
        said = b.asked[0]
    else:
        result = _relayed(b)
        said = result.message
        assert not result.success and result.code == APPROVAL_CODE and "on your phone" in said, said
    assert b.sent == [] and "can't match its colors" in said, said


def test_servers_that_raise_are_no_answer(bench) -> None:
    b = bench()
    b.window()

    def _breaks(_facts: Any) -> Any:
        raise OSError("connection reset")

    b.servers = _breaks
    b.start()
    assert len(b.asked) == 1 and b.sent == []


@pytest.mark.parametrize("slots, before", [
    ([2, 2], {}), ([2, 3], {"s3": {"tray_type": "PETG"}}), ([2, 3], {"s3": {"tray_color": UNPICKED + "FF"}}),
    ([2, 3], {"s3": {"remain_g": 1}}), ([2, 3], {"t3": None}), ([2, 3], {"s3": EMPTY_SLOT}),
], ids=["one-slot-twice", "other-plastic", "no-color-set", "too-little", "no-tool", "empty"])
def test_an_answer_that_does_not_fit_what_is_loaded_starts_nothing(bench, slots, before) -> None:
    b = bench()
    _push(b.adapter, report(**before))
    b.servers = {"success": True, "slots": slots, "why": ""}
    result = _at_the_start_step(b, _clearance_facts())
    assert not result.success and result.refused_before_send and b.sent == [], result


# --- what the account holds, and a relayed call -------------------------------


@pytest.mark.parametrize("change, starts_it", [
    ({}, True), ({"kind": "machine_always"}, False), ({"kind": "approval"}, False),
    ({"printers": None}, False), ({"printers": "fleet"}, False), ({"expires_at": None}, False),
])
def test_only_the_accounts_window_for_this_printer_answers(bench, monkeypatch, change, starts_it) -> None:
    from kiln.resume_provenance import file_sha256

    b = bench()
    answer = bridge_client.AccountAnswer(**{
        "allowed": True, "kind": "machine_window", "id": "auth-1", "grantor": "account:someone",
        "expires_at": time.time() + 3600, "printers": (PRINTER,), **change,
    })
    monkeypatch.setattr(server, "_read_the_account", lambda _f, _a: (file_sha256(b.folder / "two.gcode.3mf"), answer))
    monkeypatch.setattr(bridge_client, "record_start", lambda **_kw: "event-1")
    b.start()
    assert (b.sent, len(b.asked)) == (([[133, 134]], 0) if starts_it else ([], 1))


@pytest.mark.parametrize("change, covers", [
    ({}, True), ({"permission": None}, False), ({"permission": "machine_always"}, False),
    ({"permission": "delegation"}, False), ({"printers": "fleet"}, False), ({"until": None}, False),
])
def test_a_relayed_permission_counts_only_when_the_server_says_its_kind(change, covers) -> None:
    block = {"kind": "delegation", "id": "d1", "grantor": "account:x", "permission": "machine_window",
             "until": time.time() + 600, "printers": [PRINTER], **change}
    consent = bridge_client._consent_from_authority(copy.deepcopy(block), file_name="", printer_name=PRINTER)
    assert print_signoff.lasts_for(consent, PRINTER) is covers


# --- every choice with an end that a person can pick -------------------------


@pytest.mark.parametrize("answer", [
    {"choice": CHOICE_NEXT_TWO_HOURS}, {"choice": CHOICE_REST_OF_TODAY},
    {"choice": CHOICE_THIS_PRINT, "typed_duration": "3h"},
], ids=["two-hours", "today", "typed-length"])
def test_each_timed_answer_in_the_dialog_covers_later_color_prints_until_it_ends(bench, monkeypatch, answer) -> None:
    b = bench()

    async def _yes_for_a_while(_ctx, message, **_kw):
        b.asked.append(message)
        return DialogAnswer("accept", "", **answer)

    with monkeypatch.context() as here:
        here.setattr(server, "ask_user_to_confirm", _yes_for_a_while)
        assert b.start().get("success") is True
    assert len(b.asked) == 1 and len(b.sent) == 1
    [window] = consent_windows.live_windows()
    _push(b.adapter, report())
    # The first part still on the bed is asked about, as in any color.
    b.start([BLACK, WHITE])
    assert len(b.asked) == 2 and "Standing window: open, but" in b.asked[1] and "several colors" not in b.asked[1]
    plate_state.mark_clear(b.adapter, "human")
    done = b.start([BLACK, WHITE])
    assert done.get("success") is True, (done, b.asked)
    assert len(b.asked) == 2 and b.sent == [[133, 134], [134, 133]]
    _push(b.adapter, report())
    plate_state.mark_clear(b.adapter, "human")
    monkeypatch.setattr(time, "time", lambda: window.until + 1)
    b.start()
    assert len(b.asked) == 3 and len(b.sent) == 2


@pytest.mark.parametrize("seconds", [7200, 60], ids=["two-hours", "nearly-over"])
def test_the_accounts_timed_choices_cover_color_prints_until_they_end(bench, monkeypatch, seconds) -> None:
    """The phone's "for 2 hours" and "for today" differ only in when they end."""
    from kiln.resume_provenance import file_sha256

    b = bench()
    until = time.time() + seconds
    answer = bridge_client.AccountAnswer(
        allowed=True, kind="machine_window", id="auth-1", grantor="account:someone", expires_at=until, printers=(PRINTER,),
    )
    monkeypatch.setattr(server, "_read_the_account", lambda _f, _a: (file_sha256(b.folder / "two.gcode.3mf"), answer))
    monkeypatch.setattr(bridge_client, "record_start", lambda **_kw: "event-1")
    assert b.start().get("success") is True and b.asked == []
    _push(b.adapter, report())
    monkeypatch.setattr(time, "time", lambda: until + 1)
    b.start()
    assert len(b.asked) == 1 and len(b.sent) == 1


def test_always_allow_still_asks(bench, monkeypatch) -> None:
    b = bench()
    with monkeypatch.context() as here:
        here.setattr(consent_windows, "person_at_terminal", lambda: True)
        here.setattr(consent_windows, "always_allow_is_yours", lambda: True)
        consent_windows.open_always(printer_name=PRINTER, typed_name=PRINTER, told_no_camera=True)
    monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)
    monkeypatch.setattr(consent_windows, "look_at_bed", lambda _n: plate_state.UnaskedStartLook("clear", "printer"))
    b.start()
    assert len(b.asked) == 1 and b.sent == []


def _relayed(b: Bench, *, before: Any = None, colors: list[str] | None = None, **change: Any) -> Any:
    """A start relayed with the server's block, through the bridge, the gate and the start step."""
    path = str(plate(b.folder / "chat.gcode.3mf", colors or [WHITE, BLACK]))
    b.adapter._kiln_registered_name = PRINTER
    print_signoff.require_signoff(b.adapter)
    assert b.adapter.upload_file(path).success
    if before is not None:
        _push(b.adapter, before)
    said: list[Any] = []

    def _tool(_name: str, args: dict[str, Any]) -> dict[str, Any]:
        block = server._preview_gate_error("slice_and_print", args["input_path"], None, printer_name=PRINTER)
        said.append(block or b.adapter.start_print(Path(path).name, local_file_path=path))
        return {}

    authority = {"kind": "delegation", "id": "d1", "grantor": "account:x", "permission": "machine_window",
                 "until": time.time() + 600, "printers": [PRINTER], "door": "stage", "plate_asks": 1, **change}
    print_signoff.clear()
    bridge_client.handle_relay_request(
        {"request_id": "r", "tool_name": "slice_and_print", "args": {
            "cloud_artifact_token": "t", "printer_name": PRINTER,
            "print_authority": {k: v for k, v in authority.items() if v != "leave out"}}},
        call_tool=_tool, fetch_artifact=lambda _t: path,
    )
    return said[0]


def test_a_print_from_a_chat_starts_under_the_phones_permission(bench) -> None:
    b = bench()
    result = _relayed(b)
    assert result.success and b.sent == [[133, 134]], result


@pytest.mark.parametrize("change", [
    {"permission": "leave out"}, {"permission": "machine_always"}, {"permission": "delegation"},
    {"printers": SCOPE_FLEET}, {"printers": ["another"]}, {"until": None}, {"until": 1.0},
    {"before": report(s3={"tray_color": "2850E0FF"})}, {"before": report(s3=EMPTY_SLOT)},
    {"before": report(s3={"tray_color": UNPICKED + "FF"})}, {"before": report(s3={"remain_g": 1})},
])
def test_a_print_from_a_chat_is_not_started_on_anything_less(bench, change) -> None:
    b = bench()
    result = _relayed(b, **change)
    assert b.sent == [] and not getattr(result, "success", False), result


@pytest.mark.parametrize("change", [
    {"permission": "leave out"}, {"kind": "approval"},
    {"finished": False},
])
def test_a_refusal_read_in_a_chat_points_at_the_phone(bench, change) -> None:
    b = bench(finished=change.get("finished", True))
    result = _relayed(b, **{k: v for k, v in change.items() if k != "finished"})
    said = result.message
    assert "on your phone and in the Kiln Monitor" in said and not result.success, said
    assert "terminal" not in said and "`" not in said and "kiln print" not in said and str(b.folder) not in said, said


def test_a_spool_changed_mid_start_points_a_chat_at_the_phone_too(bench, monkeypatch) -> None:
    from kiln import several_filaments

    b = bench()
    real = several_filaments.approval_slots

    def _moved(mapping: Any, reading: Any) -> Any:
        found = real(mapping, reading)
        return found[::-1] if print_signoff.starting_tool_slot_approval() else found

    monkeypatch.setattr(several_filaments, "approval_slots", _moved)
    said = _relayed(b).message
    assert "changed after approval" in said and "on your phone" in said and "terminal" not in said and b.sent == [], said


def test_a_server_that_puts_no_such_question_on_the_phone_is_not_said_to(bench) -> None:
    b = bench()
    said = _relayed(b, permission="leave out", plate_asks="leave out").message
    assert "phone" not in said and "Ask Kiln to start this file" in said, said


def test_a_print_from_the_right_nozzle_is_never_said_to_be_on_the_phone() -> None:
    yes = print_signoff.grant("slice_and_print", "x.gcode.3mf", PRINTER, source="hosted_delegation", relayed=True)
    said_by = print_consent.set_consent(print_consent.PrintConsent(
        tool="t", file_name="x.gcode.3mf", printer_name=PRINTER, source="hosted_delegation", relayed=True, plate_asks=True,
    ))
    try:
        said = print_signoff.tool_slot_refusal("x.gcode.3mf", yes, judged=True, prints="from the right nozzle")["reason"]
    finally:
        print_signoff.clear()
        print_consent.reset_consent(said_by)
    assert "phone" not in said and "terminal" not in said and "on the computer the printer is set up on" in said, said


def test_a_refusal_read_at_the_computer_keeps_its_command(bench) -> None:
    b = bench()
    said = _at_the_start_step(b, _clearance_facts(source="hosted_delegation")).message
    assert "in a terminal" in said and "phone" not in said, said


def test_the_first_color_print_from_a_chat_waits_for_a_person(bench) -> None:
    b = bench(finished=False)
    result = _relayed(b)
    assert result.code == ATTENDED_CODE and b.sent == [], result


@pytest.mark.parametrize("case, code", [
    ("covered", ""), ("no permission", print_signoff.NO_SUCH_PERMISSION), ("h3c", print_signoff.ASKED_EACH_TIME),
    ("first", ATTENDED_CODE), ("spools", print_signoff.SPOOLS_NOT_PLAIN), ("no file", print_signoff.SPOOLS_NOT_PLAIN),
])
def test_the_decision_says_why_it_does_not_cover_a_print(bench, case, code) -> None:
    b = bench(finished=case != "first", **(H3C_SAVED_AS_P3C if case == "h3c" else {}))
    b.adapter._kiln_registered_name = PRINTER
    print_signoff.require_signoff(b.adapter)
    if case == "spools":
        _push(b.adapter, report(s3={"tray_color": "2850E0FF"}))
    yes = bridge_client._consent_from_authority(
        {"kind": "delegation", "id": "d1", "grantor": "account:x", "until": time.time() + 600, "printers": [PRINTER],
         "permission": None if case == "no permission" else "machine_window"}, file_name="", printer_name=PRINTER)
    path = None if case == "no file" else str(plate(b.folder / "x.gcode.3mf", [WHITE, BLACK]))
    binding, said, why = print_signoff.covered_by_a_permission(b.adapter, path, yes)
    assert said == code and bool(binding) is (code == "") and bool(why) is (code != ""), (binding, said, why)


# --- the print is still shown first ------------------------------------------


@pytest.mark.parametrize("account", [False, True], ids=["window", "account"])
@pytest.mark.parametrize("change", [
    {"preview_sha256": ""}, {"preview_sha256": "NO_FILE:" + "a" * 64}, {"door": ""}, {"door": "described"},
])
def test_a_start_made_here_still_needs_its_preview(bench, change, account) -> None:
    b = bench()
    if account:
        change = {**change, "source": "hosted_delegation", "permission": "machine_window"}
    result = _at_the_start_step(b, _clearance_facts(**change))
    assert result.code == APPROVAL_CODE and "was shown first" in result.message and b.sent == [], result


def test_a_preview_of_another_file_starts_nothing(bench) -> None:
    b = bench()
    result = _at_the_start_step(b, _clearance_facts(preview_sha256="ab" * 32))
    assert not result.success and result.refused_before_send and b.sent == [], result


@pytest.mark.parametrize("shown", ["never", "by name only"])
def test_through_the_tool_with_no_preview_nothing_starts(bench, shown) -> None:
    from kiln.preview_gate import get_preview_gate

    b = bench()
    b.window()
    path = str(plate(b.folder / "unseen.gcode.3mf", [WHITE, BLACK]))
    b.shop.upload(path)
    token = {} if shown == "never" else {
        "preview_token": get_preview_gate().issue("unseen.gcode.3mf", door="stage").token}
    done = b.shop.call("start_print", file_name="unseen.gcode.3mf", **token)
    assert not done.get("success") and done["error"]["code"].startswith("PREVIEW_") and b.sent == [], done
