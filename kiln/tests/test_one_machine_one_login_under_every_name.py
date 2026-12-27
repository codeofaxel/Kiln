"""A machine saved under two names has one code, key or password.

Saving it again under another name gives every name of that machine the new
credential, says which other name it is saved under and how to remove one.
Nothing is refused, renamed or removed, and a printer that only looks like
the same one is left exactly as it was saved.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys

import pytest

from kiln import bridge_client, serve_siblings

from ._login_stand_ins import MAKES, SERIAL, stand_in, switched_off
from ._save_doors import DOORS, Doors

RIGHT, OLD = "right-one", "old-one"
OTHER_SERIAL = "01P00A999999999"


@pytest.fixture
def doors(monkeypatch, tmp_path) -> Doors:
    return Doors(monkeypatch, tmp_path)


def _identity(make: str) -> dict[str, str]:
    return {"serial": SERIAL} if make == "bambu" else {}


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("door", DOORS)
def test_the_right_credential_saved_under_a_new_name_reaches_the_old_one(door, make, doors, monkeypatch, tmp_path):
    with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        doors.put("garage", make, printer.host, OLD, nozzle_size=0.6, **_identity(make))
        before = copy.deepcopy(doors.saved()["garage"])
        said = doors.save(door, make, printer.host, RIGHT, name="shelf")
    assert doors.holds("shelf") == RIGHT and doors.holds("garage") == RIGHT, said.text
    # Nothing is removed, and the credential is all that changed.
    after = doors.saved()["garage"]
    kept = {key: value for key, value in before.items() if key not in ("access_code", "api_key")}
    assert {key: value for key, value in after.items() if key not in ("access_code", "api_key")} == kept
    assert "also saved as 'garage', which now has the same" in said.text
    assert "kiln remove garage" in said.text


@pytest.mark.parametrize("make", MAKES)
class TestWhatThePrinterAnsweredDecides:
    def test_a_credential_it_turned_down_is_never_copied_over_another(self, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            doors.put("garage", make, printer.host, RIGHT, **_identity(make))
            said = doors.save("auth --json", make, printer.host, OLD, name="shelf")
        assert doors.holds("shelf") == OLD and doors.holds("garage") == RIGHT
        assert said.fields["also_saved_as"] == ["garage"]
        assert "Kiln left the" in said.fields["also_saved_as_note"]

    def test_one_nobody_could_check_reaches_every_name(self, make, doors, monkeypatch):
        host = switched_off(make, monkeypatch)
        doors.put("garage", make, host, OLD, **_identity(make))
        said = doors.save("auth --json", make, host, RIGHT, name="shelf")
        assert doors.holds("garage") == RIGHT
        assert said.fields["login_check"]["answer"] == "unchecked"


class TestAnotherPrinterIsLeftAlone:
    """Each of these is a different printer, or may be one: its credential
    stays, and the reply does not claim it is the printer just saved."""

    def _save_beside(self, doors, monkeypatch, tmp_path, make, other, **stand) -> None:
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT, **stand) as printer:
            doors.put("neighbor", **{"make": make, "host": printer.host, "word": OLD, **other})
            before = copy.deepcopy(doors.saved()["neighbor"])
            said = doors.save("auth --json", make, printer.host, RIGHT, name="shelf")
        assert doors.holds("shelf") == RIGHT
        assert doors.saved()["neighbor"] == before
        assert "also_saved_as" not in said.fields and "neighbor" not in said.text

    def test_another_serial_at_the_same_address(self, doors, monkeypatch, tmp_path):
        self._save_beside(doors, monkeypatch, tmp_path, "bambu", {"serial": OTHER_SERIAL})

    def test_no_serial_at_the_same_address(self, doors, monkeypatch, tmp_path):
        self._save_beside(doors, monkeypatch, tmp_path, "bambu", {})

    @pytest.mark.parametrize(("make", "source"), [
        ("prusalink", "prusalink_info.serial"),
        ("duet", "rrf_object_model.boards[0].uniqueId"),
        ("moonraker", "moonraker_system_info.cpu_info.serial_number"),
    ])
    def test_another_id_read_off_the_machine_at_the_same_address(self, make, source, doors, monkeypatch, tmp_path):
        self._save_beside(
            doors, monkeypatch, tmp_path, make,
            {"machine_id": "BOARD-ONE", "machine_id_source": source}, identity="BOARD-TWO",
        )

    def test_another_make_at_the_same_address(self, doors, monkeypatch, tmp_path):
        self._save_beside(doors, monkeypatch, tmp_path, "moonraker", {"make": "octoprint"})

    @pytest.mark.parametrize("make", [make for make in MAKES if make != "bambu"])
    def test_the_same_make_at_another_address(self, make, doors, monkeypatch, tmp_path):
        self._save_beside(doors, monkeypatch, tmp_path, make, {"host": "http://127.0.0.1:9"})


def test_one_serial_saved_at_two_addresses_shares_the_code_and_says_so(doors, monkeypatch, tmp_path):
    with stand_in("bambu", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        doors.put("garage", "bambu", "10.0.0.8", OLD, serial=SERIAL)
        said = doors.save("auth --json", "bambu", printer.host, RIGHT, name="shelf")
    assert doors.holds("garage") == RIGHT
    assert doors.saved()["garage"]["host"] == "10.0.0.8"
    assert "saved at another address (10.0.0.8)" in said.fields["also_saved_as_note"]


def test_saving_the_same_name_again_mentions_no_other_name(doors, monkeypatch, tmp_path):
    with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        doors.put("shelf", "moonraker", printer.host, OLD)
        said = doors.save("auth --json", "moonraker", printer.host, RIGHT, name="shelf")
    assert doors.holds("shelf") == RIGHT and "also_saved_as" not in said.fields


def test_a_save_that_leaves_the_key_out_signs_in_with_the_saved_one(doors, monkeypatch, tmp_path):
    with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        doors.put("shelf", "moonraker", printer.host, RIGHT)
        said = doors.save("register_printer", "moonraker", printer.host, "", name="shelf")
    assert doors.holds("shelf") == RIGHT
    assert said.fields["login_check"]["answer"] == "accepted", said.text


class TestTheKilnThatIsRunning:
    @pytest.mark.parametrize("make", ["bambu", "moonraker", "creality"])
    def test_every_name_it_has_open_signs_in_with_the_new_credential(self, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            doors.save("register_printer", make, printer.host, RIGHT, name="garage")
            doors.save("register_printer", make, printer.host, RIGHT, name="shelf")
            assert doors.registry.get("garage") is doors.registry.get("shelf")
            assert doors.registry.get("garage").get_state().connected

    @pytest.mark.parametrize("make", ["bambu", "moonraker", "creality"])
    def test_a_name_that_works_still_works_after_a_refused_save(self, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            doors.save("register_printer", make, printer.host, RIGHT, name="garage")
            said = doors.save("register_printer", make, printer.host, OLD, name="shelf")
            assert said.fields["login_check"]["answer"] == "refused"
            assert doors.registry.get("garage").get_state().connected

    @pytest.mark.parametrize("too_old", [True, False])
    def test_only_one_too_old_to_follow_the_save_is_to_be_restarted(self, too_old, doors, monkeypatch, tmp_path):
        """A running Kiln says in its own note that it follows a save; one
        whose note does not say so keeps the login it started with."""
        bridge_state = tmp_path / "bridge.json"
        monkeypatch.setattr(bridge_client, "_state_path", lambda: str(bridge_state))
        monkeypatch.setattr(serve_siblings, "_notes_dir", lambda: tmp_path / "notes")
        bridge_client.write_bridge_state(connected=True)
        serve_siblings.note_this_server()
        with (
            subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as other,
            stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer,
        ):
            for note, moved in (
                (bridge_state, bridge_state),
                (tmp_path / "notes" / f"{os.getpid()}.json", tmp_path / "notes" / f"{other.pid}.json"),
            ):
                said = {**json.loads(note.read_text(encoding="utf-8")), "pid": other.pid}
                if too_old:
                    del said["takes_saved_logins"]
                moved.write_text(json.dumps(said), encoding="utf-8")
            monkeypatch.setattr(bridge_client, "read_bridge_state", lambda: json.loads(bridge_state.read_text(encoding="utf-8")))
            monkeypatch.setattr(serve_siblings, "check_serve_siblings", lambda: {"pids": [other.pid]})
            doors.put("shelf", "moonraker", printer.host, OLD)
            note = doors.save("auth --json", "moonraker", printer.host, RIGHT, name="shelf").fields.get("restart_note", "")
            again = doors.save("auth --json", "moonraker", printer.host, RIGHT, name="shelf")
        if too_old:
            assert "kiln bridge restart" in note and "restart Kiln" in note and "older Kiln" in note
        else:
            assert not note
        assert "restart_note" not in again.fields, "the same login saved again changes nothing for a running Kiln"
