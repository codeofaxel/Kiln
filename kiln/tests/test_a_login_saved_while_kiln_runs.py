"""A code, key or password saved while Kiln runs is the one the next call uses.

A Kiln that stays up (an AI app's own, or the web bridge) opened its printers
with the logins saved at its start.  When a save made elsewhere puts another
one in the file, the printer it has open signs in with that from the next
call, whichever name the call uses, and nothing holding the printer has to
let go of it.  A printer whose saved login did not change keeps its
connection.
"""

from __future__ import annotations

import logging

import pytest

from kiln import bridge_client, server
from kiln.cli.config import rename_printer

from ._login_stand_ins import MAKES, SERIAL, stand_in
from ._save_doors import MODEL, Doors

RIGHT, OLD = "right-one", "old-one"
NAMES = {"no name": None, "its name": "garage", "its other name": "shelf"}
#: What each long-running Kiln does between a save and the next call: an app's
#: looks when it is called, the bridge when it sees the file has changed.
KILNS = {"an app's Kiln": lambda: None, "the bridge": bridge_client._load_saved_printers}


class Running:
    """A Kiln that is already up, with one printer saved under two names."""

    def __init__(self, doors: Doors, make: str, printer, word: str, **more) -> None:
        self.doors, self.make, self.printer = doors, make, printer
        serial = {"serial": SERIAL} if make == "bambu" else {}
        for name in ("garage", "shelf"):
            doors.put(name, make, printer.host, word, **serial, **more)
        server._reload_env_config()
        server.register_configured_printers()

    def save(self, word: str, name: str = "garage") -> None:
        self.doors.save("auth", self.make, self.printer.host, word, name=name)

    def call(self, name: str | None) -> tuple[bool, set[str]]:
        """Whether the printer let the next call in, and what it was signed in to with."""
        self.printer.logins.clear()
        try:
            let_in = server._resolve_adapter(name).get_state().connected
        except Exception:  # noqa: BLE001 -- however a refusal is raised
            let_in = False
        return let_in, {word for word, _ in self.printer.logins if word}


@pytest.fixture
def doors(monkeypatch, tmp_path) -> Doors:
    found = Doors(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_runtime_config_resolved", True)
    for name in ("_PRINTER_HOST", "_PRINTER_API_KEY", "_PRINTER_TYPE", "_PRINTER_SERIAL", "_PRINTER_MODEL",
                 "_PRINTER_CONFIG_SOURCE"):
        monkeypatch.setattr(server, name, "")
    monkeypatch.delenv("KILN_PRINTER_CONFIG_IGNORE_YAML", raising=False)
    return found


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("kiln", KILNS)
class TestTheNextCall:
    @pytest.mark.parametrize("name", NAMES)
    def test_uses_the_right_one_after_a_refused_one(self, name, kiln, make, doors, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.DEBUG)
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            running = Running(doors, make, printer, OLD)
            assert running.call(NAMES[name])[0] is False
            running.save(RIGHT)
            KILNS[kiln]()
            assert running.call(NAMES[name]) == (True, {RIGHT})
        said = " ".join(record.getMessage() for record in caplog.records if record.name.startswith("kiln"))
        assert RIGHT not in said and OLD not in said

    def test_a_wrong_one_saved_over_it_never_takes_the_printer_away(self, kiln, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            running = Running(doors, make, printer, RIGHT)
            assert running.call(None)[0] is True
            running.save(OLD, name="garage")
            running.save(OLD, name="shelf")
            KILNS[kiln]()
            assert running.call(None)[0] is True
            assert running.call("garage")[0] is True

    def test_a_right_one_saved_after_a_wrong_one_is_used(self, kiln, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            running = Running(doors, make, printer, RIGHT)
            running.call(None)
            running.save(OLD, name="garage")
            running.save(OLD, name="shelf")
            KILNS[kiln]()
            assert running.call(None)[0] is True
            printer.takes = "newer-one"
            running.save("newer-one", name="garage")
            running.save("newer-one", name="shelf")
            KILNS[kiln]()
            assert running.call(None)[0] is True


@pytest.mark.parametrize("make", MAKES)
def test_trying_the_saved_login_leaves_the_connection_in_use_open(make, doors, monkeypatch, tmp_path):
    """A print watched, paused or stopped through it is never left without its printer."""
    with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        running = Running(doors, make, printer, RIGHT)
        running.call(None)
        held, dropped = server._resolve_adapter(None), []
        for name in ("disconnect", "update_credentials"):
            real = getattr(held, name)
            monkeypatch.setattr(held, name, lambda *a, _name=name, _real=real: (dropped.append(_name), _real(*a))[1])
        running.save(OLD, name="garage")
        running.save(OLD, name="shelf")
        assert running.call(None)[0] is True
        assert dropped == [] and server._resolve_adapter(None) is held


@pytest.mark.parametrize("make", MAKES)
def test_a_login_the_printer_takes_later_is_tried_again(make, doors, monkeypatch, tmp_path):
    with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        running = Running(doors, make, printer, RIGHT)
        running.call(None)
        running.save("newer-one", name="garage")
        running.save("newer-one", name="shelf")
        assert running.call(None)[0] is True
        printer.takes = "newer-one"
        monkeypatch.setitem(server._logins_seen, "again_at", 0.001)
        assert running.call(None)[0] is True


@pytest.mark.parametrize("make", MAKES)
def test_whatever_holds_the_printer_keeps_it_and_follows(make, doors, monkeypatch, tmp_path):
    with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        running = Running(doors, make, printer, RIGHT)
        running.call(None)
        held = server._resolve_adapter(None)
        printer.takes = "newer-one"
        running.save("newer-one")
        assert running.call("shelf")[0] is True
        assert server._resolve_adapter(None) is held and server._resolve_adapter("garage") is held
        assert held.get_state().connected


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("change", ["another printer", "a new name", "the same login again"])
def test_a_save_of_something_else_leaves_the_connection_as_it_was(change, make, doors, monkeypatch, tmp_path):
    with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        running = Running(doors, make, printer, RIGHT)
        assert running.call(None)[0] is True
        held = server._resolve_adapter(None)
        changed = []
        monkeypatch.setattr(type(held), "update_credentials", lambda *_a: changed.append(1), raising=False)
        if change == "another printer":
            doors.put("ender", "moonraker", "http://192.0.2.7", OLD)
        elif change == "a new name":
            rename_printer("shelf", "bench")
        else:
            running.save(RIGHT)
        bridge_client._load_saved_printers()
        let_in, words = running.call(None)
        assert let_in and server._resolve_adapter(None) is held and not changed
        # A Bambu printer and a Duet board are signed in to once, and stay so;
        # the others carry the key with every request.
        assert words == (set() if make in ("bambu", "duet") else {RIGHT})


class TestALoginThatIsNotThisPrinters:
    def _unchanged_by(self, change, make, doors, monkeypatch, tmp_path) -> None:
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            running = Running(doors, make, printer, RIGHT)
            assert running.call(None)[0] is True
            change(printer)
            bridge_client._load_saved_printers()
            let_in, words = running.call(None)
            assert let_in and words <= {RIGHT}

    def test_another_serial_saved_at_the_same_address(self, doors, monkeypatch, tmp_path):
        def change(printer) -> None:
            for name in ("garage", "shelf"):
                doors.put(name, "bambu", printer.host, OLD, serial="01P00A999999999")

        self._unchanged_by(change, "bambu", doors, monkeypatch, tmp_path)

    @pytest.mark.parametrize("make", MAKES)
    def test_an_address_that_changed_with_it(self, make, doors, monkeypatch, tmp_path):
        """The printer open here is still at the address before, and the new
        login belongs to the printer at the new one."""

        def change(_printer) -> None:
            for name in ("garage", "shelf"):
                doors.put(name, make, "http://127.0.0.1:9", OLD, **({"serial": SERIAL} if make == "bambu" else {}))

        self._unchanged_by(change, make, doors, monkeypatch, tmp_path)

    def test_a_printer_registered_for_this_session_only(self, doors, monkeypatch, tmp_path):
        with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            running = Running(doors, "moonraker", printer, OLD)
            monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
            server.register_printer(
                name="visitor", printer_type="moonraker", host=printer.host, api_key=RIGHT,
                printer_model=MODEL["moonraker"], persist=False, verify_connection=False,
            )
            doors.put("ender", "moonraker", "http://192.0.2.7", OLD)
            assert running.call("visitor") == (True, {RIGHT})

    def test_a_printer_the_environment_names_over_the_file(self, doors, monkeypatch, tmp_path):
        with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            monkeypatch.setenv("KILN_PRINTER_CONFIG_IGNORE_YAML", "1")
            monkeypatch.setenv("KILN_PRINTER_HOST", printer.host)
            monkeypatch.setenv("KILN_PRINTER_TYPE", "moonraker")
            monkeypatch.setenv("KILN_PRINTER_API_KEY", RIGHT)
            running = Running(doors, "moonraker", printer, OLD)
            assert running.call(None) == (True, {RIGHT})
            doors.put("ender", "moonraker", "http://192.0.2.7", OLD)
            assert running.call(None) == (True, {RIGHT})


def test_the_file_is_read_again_only_when_it_has_changed(doors, monkeypatch, tmp_path):
    with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        running = Running(doors, "moonraker", printer, RIGHT)
        running.call("garage")
        reads = []
        real = server._read_config_printers
        monkeypatch.setattr(server, "_read_config_printers", lambda: reads.append(1) or real())
        for _ in range(3):
            assert running.call("garage")[0] is True
        assert not reads
