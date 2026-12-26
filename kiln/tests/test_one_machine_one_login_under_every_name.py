"""A machine saved under two names has one code, key or password.

Saving it again under another name gives every name of that machine the new
credential, says which other name it is saved under and how to remove one.
Nothing is refused, renamed or removed, and a printer that only looks like
the same one is left exactly as it was saved.
"""

from __future__ import annotations

import copy

import pytest

from kiln import saved_login
from kiln.printers.base import PrinterError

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

    def test_one_started_before_the_save_keeps_the_old_credential_so_the_reply_says_restart(
        self, doors, monkeypatch, tmp_path
    ):
        """A Kiln that is already up opened the printer with the credential it
        read at its start, and looking at the saved printers again does not
        open it a second time.  That is why the reply names it."""
        from kiln import server

        monkeypatch.setattr(server, "_runtime_config_resolved", False)
        with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            doors.put("garage", "moonraker", printer.host, OLD)
            server._reload_env_config()
            server.register_configured_printers()
            running = doors.registry.get("garage")
            monkeypatch.setattr(saved_login, "_running_kilns", lambda: (True, True))
            said = doors.save("auth --json", "moonraker", printer.host, RIGHT, name="shelf")
            server.refresh_configured_printers()
            assert doors.registry.get("garage") is running and doors.registry.get("shelf") is running
            printer.logins.clear()
            with pytest.raises(PrinterError):
                running.get_state()
            assert {word for word, _ in printer.logins} == {OLD}
        note = said.fields["restart_note"]
        assert "kiln bridge restart" in note and "restart Kiln" in note

    def test_nothing_is_said_about_a_restart_when_no_credential_changed(self, doors, monkeypatch, tmp_path):
        monkeypatch.setattr(saved_login, "_running_kilns", lambda: (True, True))
        with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            doors.put("shelf", "moonraker", printer.host, RIGHT)
            said = doors.save("auth --json", "moonraker", printer.host, RIGHT, name="shelf")
        assert "restart_note" not in said.fields
