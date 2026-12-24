"""The only saved printer, saved as ``default``, is given a name of its own at start.

WHAT THIS PINS
--------------
* signed in to a Kiln account that answers, with nothing that names the
  printer left to turn off, Kiln names it through the rename door at start:
  its history, what is loaded in it, its queued jobs and the always allow
  turned on for it at a terminal are all under the new name afterwards, the
  account's own records are told to follow, and the word still reaches it;
* a store that fails part way leaves the old name exactly as it was, on this
  computer and on the account;
* nothing is renamed, and nothing is turned off, while always allow or a
  delegation on the account names it, while a standing window that names it
  is open, signed out, or with an account that does not answer;
* held for always allow on the account, every list of printers says so with
  one sentence; held for anything else, nothing is said and the next start
  asks again.

The real start, the real door and the real files.  The printer is a saved
entry at an address nothing answers on, the account is answered here, and
every connection anything tries is checked to stay on this computer.
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests._account_bench import NOWHERE, signed_in
from tests.test_a_printer_saved_as_default import ALONE, WORD, _rows, _save, _status, home  # noqa: F401

NEW = "creality-ender3"
ROUTE = "/api/print-authority"
KEPT = (
    f"Your Creality Ender 3 / Ender 3 Pro is saved here under the name `default`. {WORD}, so this printer needs a "
    "name of its own. Kiln did not rename it for you, because always allow is on for it on your Kiln account and "
    "renaming it turns that off; you can turn it on again for the new name on your account page. To rename it, run "
    "`kiln rename-printer default creality-ender3`, with any name you like in place of the last word."
)


class _Answer:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body = status, body

    def json(self) -> dict[str, Any]:
        return self._body


class Account:
    """Kiln's servers, as this computer's account calls reach them."""

    def __init__(self) -> None:
        from kiln.device import get_device_fingerprint

        self.computer = f"machine:{str(get_device_fingerprint()).lower()}"
        self.delegations: list[dict[str, Any]] = []
        self.renames: list[tuple[str, str]] = []
        self.revoked: list[tuple[str, str]] = []
        self.answers = True
        self.asked: list[str] = []
        #: Whether the account knows how to be told which printer always
        #: allow is for, and that the printer was renamed.
        self.carries = False
        #: A refusal it gives a rename, in its own word.
        self.refuses_the_rename = ""
        self.said: list[tuple[str, dict[str, Any]]] = []

    def always_allow(self, printer: str, grant: str = "dlg_1") -> None:
        self.delegations.append({
            "id": grant, "always": True, "live": True, "grantee": self.computer, "printers": [printer],
            "grantor": "account:me", "issued_at_epoch": 1.0, "machine_code": "", "renames": [],
        })

    def _carry(self, path: str, body: dict[str, Any]) -> _Answer:
        grant = next((d for d in self.delegations if f"/delegations/{d['id']}/" in path and d["always"]), None)
        if grant is None or not grant["live"]:
            return _Answer(404, {"success": False, "error": "delegation_unknown"})
        self.said.append((path.rsplit("/", 1)[-1], dict(body)))
        if path.endswith("/bind"):
            if grant["machine_code"] not in ("", body["machine_code"]):
                return _Answer(409, {"success": False, "error": "bound_to_another"})
            grant["machine_code"] = body["machine_code"]
            return _Answer(200, {"success": True, "delegation": dict(grant)})
        if self.refuses_the_rename:
            return _Answer(409, {"success": False, "error": self.refuses_the_rename})
        if (
            grant["machine_code"] != body["machine_code"] or body["seq"] != len(grant["renames"])
            or body["old_name"].lower() != grant["printers"][0].lower()
        ):
            return _Answer(409, {"success": False, "error": "stale"})
        grant["printers"] = [body["new_name"]]
        grant["renames"] = [*grant["renames"], {"old_name": body["old_name"], "new_name": body["new_name"]}]
        grant["answers_to_default"] = True
        return _Answer(200, {"success": True, "delegation": dict(grant)})

    def delegation(self, printer: str) -> None:
        self.delegations.append({
            "id": "dlg_agent", "always": False, "live": True, "grantee": "agent:claude/laptop#1",
            "grantee_label": "Claude on the laptop", "printers": [printer], "until_epoch": time.time() + 3600,
        })

    def request(self, method: str, url: str, **kw: Any) -> _Answer:
        assert url.startswith(NOWHERE), url
        path = url.removeprefix(NOWHERE)
        self.asked.append(f"{method} {path}")
        if not self.answers:
            raise ConnectionError("nobody is there")
        if (method, path) == ("GET", f"{ROUTE}/delegations"):
            return _Answer(200, {"success": True, "delegations": list(self.delegations)})
        if method == "POST" and path.startswith(f"{ROUTE}/delegations/") and path.endswith("/revoke"):
            self.revoked.append((path.split("/")[-2], str((kw.get("json") or {}).get("reason") or "")))
            return _Answer(200, {"success": True})
        if (method, path) == ("POST", "/api/printers/rename"):
            body = kw["json"]
            self.renames.append((body["old_name"], body["new_name"]))
            return _Answer(200, {"success": True})
        if self.carries and method == "POST" and path.endswith(("/bind", "/renamed")):
            return self._carry(path, kw["json"])
        if (method, path) == ("GET", f"{ROUTE}/may-i-print"):
            asked = kw["params"]
            grant = next((
                d for d in self.delegations
                if d["always"] and d["live"] and d.get("machine_code") in ("", asked.get("machine_code"))
                and asked["printer_name"].lower() in (
                    d["printers"][0].lower(), "default" if d.get("answers_to_default") else d["printers"][0].lower(),
                )
            ), None)
            authority = {"kind": "machine_always", "id": grant["id"], "grantor": "account:me"} if grant else None
            return _Answer(200, {"success": True, "allowed": grant is not None, "authority": authority})
        raise ConnectionError(f"nothing here answers {method} {path}")

    def post(self, url: str, **kw: Any) -> _Answer:
        return self.request("POST", url, **kw)


@pytest.fixture
def here(home, monkeypatch):  # noqa: F811
    """This computer signed in, its only printer saved as ``default`` with
    records of its own, and the account its calls reach."""
    import requests

    import kiln.server as srv
    from kiln import consent_windows, emergency, monitor_twin, persistence
    from kiln.queue import PrintQueue

    reached: list[Any] = []
    real_connect = socket.socket.connect

    def _connect(sock, address):
        reached.append(address)
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", _connect)
    signed_in(monkeypatch, home)
    account = Account()
    monkeypatch.setattr(requests, "request", account.request)
    monkeypatch.setattr(requests, "post", account.post)
    monkeypatch.setenv("KILN_HOME", str(home / ".kiln"))
    monkeypatch.setenv("KILN_DB_PATH", str(home / ".kiln" / "kiln.db"))
    monkeypatch.setattr(emergency, "_coordinator", None)
    twin = home / ".kiln" / "monitor_twin"
    twin.mkdir()
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", twin)
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", twin / "active.json")
    consent_windows._reset_for_tests()

    path = _save(home, ALONE, monkeypatch)
    db = persistence.get_db()
    assert db._db_path == str(home / ".kiln" / "kiln.db")
    now = time.time()
    db._conn.execute(
        "INSERT INTO print_outcomes (job_id, printer_name, file_name, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
        ("j1", "default", "bracket.gcode", "success", now),
    )
    db._conn.execute(
        "INSERT INTO print_history (job_id, printer_name, file_name, status, created_at) VALUES (?, ?, ?, ?, ?)",
        ("j1", "default", "bracket.gcode", "completed", now),
    )
    db._conn.execute(
        "INSERT INTO printer_materials (printer_name, tool_index, material_type, loaded_at) VALUES (?, 0, 'PLA', ?)",
        ("default", now),
    )
    db._conn.commit()
    queue = PrintQueue(db_path=str(home / ".kiln" / "queue.db"))
    queue.submit("next.gcode", printer_name="default")
    monkeypatch.setattr(srv, "_get_queue", lambda: queue)
    yield {"home": home, "path": path, "db": db, "queue": queue, "account": account}
    away = [a for a in reached if not (isinstance(a, tuple) and a[0] in ("127.0.0.1", "::1", "localhost"))]
    assert not away, f"a connection left this computer: {away}"


def _start() -> None:
    import kiln.server as srv

    srv.register_configured_printers()


def _records(here: dict[str, Any], name: str) -> dict[str, Any]:
    rows = here["db"].rows_under_printer_name(name)
    return {
        "history": rows["print_history"], "outcomes": rows["print_outcomes"], "loaded": rows["printer_materials"],
        "queued": sorted(j.file_name for j in here["queue"]._jobs.values() if j.printer_name == name),
    }


EVERYTHING = {"history": 1, "outcomes": 1, "loaded": 1, "queued": ["next.gcode"]}
NOTHING = {"history": 0, "outcomes": 0, "loaded": 0, "queued": []}


def _always_at_the_terminal(window_id: str = "w_always", machine: str | None = None) -> None:
    from kiln import consent_windows
    from kiln.consent_windows import SOURCE_TERMINAL, Window

    consent_windows._write([
        *consent_windows.all_windows(),
        Window(
            id=window_id, set_by="os_user:me", set_at=time.time(), until=None, scope=("default",),
            source=SOURCE_TERMINAL, always=True, machine=machine or consent_windows.machine_under("default"),
        ),
    ])


def _window(until: float, window_id: str = "w_timed") -> None:
    from kiln import consent_windows
    from kiln.consent_windows import SOURCE_TERMINAL, Window

    consent_windows._write([
        *consent_windows.all_windows(),
        Window(id=window_id, set_by="os_user:me", set_at=time.time() - 60, until=until, scope=("default",),
               source=SOURCE_TERMINAL),
    ])


def _copy_of_the_accounts(grant: str = "dlg_1", machine: str | None = None) -> None:
    from kiln import consent_windows
    from kiln.consent_windows import SOURCE_WEB, Window

    machine = machine or consent_windows.machine_under("default")
    assert machine
    consent_windows._write([
        *consent_windows.all_windows(),
        Window(
            id="w_copy", set_by="account:me", set_at=time.time(), until=None, scope=("default",), source=SOURCE_WEB,
            always=True, machine=machine, account_grant=grant,
        ),
    ])


def _left_as_it_was(here: dict[str, Any], before: bytes) -> None:
    import kiln.server as srv

    assert here["path"].read_bytes() == before, "the saved printers are left byte for byte"
    assert _records(here, "default") == EVERYTHING and _records(here, NEW) == NOTHING
    assert srv._get_registry().list_machines() == ["default"]
    assert here["account"].revoked == [], "nothing on the account was turned off"


class TestItIsNamedWhenNothingIsLeftBehind:
    def test_everything_filed_under_the_word_is_under_its_new_name(self, here, monkeypatch):
        import kiln.server as srv
        from kiln import consent_windows

        monkeypatch.setattr("kiln.consent_windows.always_allow_is_yours", lambda: True)
        _always_at_the_terminal()
        _start()

        saved = yaml.safe_load(here["path"].read_text())
        assert list(saved["printers"]) == [NEW] and saved["active_printer"] == NEW
        assert saved["printers"][NEW] == ALONE["printers"]["default"]
        assert _records(here, NEW) == EVERYTHING and _records(here, "default") == NOTHING
        assert here["db"].printer_renames(NEW)[0]["old_name"] == "default"
        assert here["account"].renames == [("default", NEW)], "the account's own records are told to follow"
        assert here["account"].revoked == []

        # The always allow turned on at a terminal names the new name, is
        # still on, and covers the same machine whichever way it is reached.
        [entry] = consent_windows.live_windows()
        assert entry.id == "w_always" and entry.scope == (NEW,) and entry.revoked_at is None
        assert consent_windows.always_for(NEW).id == "w_always" and consent_windows.always_for("default").id == "w_always"

        # The word still reaches the printer, and a call that names none is about it.
        registry = srv._get_registry()
        assert registry.list_machines() == [NEW]
        assert srv._resolve_adapter("default") is srv._resolve_adapter(NEW)
        assert srv._resolve_effective_printer_name(None) == "default"

        rows = _rows(_status())
        assert set(rows) == {NEW} and "needs_a_name" not in rows[NEW]
        assert rows[NEW]["note"] == (
            "Kiln gave your Creality Ender 3 / Ender 3 Pro, which was saved under the name `default`, a name of its "
            f"own: `{NEW}`. {WORD}. To give it another name, run `kiln rename-printer {NEW} NEW-NAME`."
        )
        assert all("note" not in row for row in _rows(_status()).values()), "said once"

    def test_the_next_start_finds_nothing_to_name(self, here):
        import importlib

        _start()
        asked = len(here["account"].asked)
        importlib.import_module("kiln.saved_as_default")._asked_here.clear()
        _start()
        assert list(yaml.safe_load(here["path"].read_text())["printers"]) == [NEW]
        assert len(here["account"].asked) == asked, "a printer with a name of its own asks the account nothing"

    @pytest.mark.parametrize("store", ["queue", "retained_print", "nozzle_milestone", "standing permissions"])
    def test_a_store_that_fails_part_way_leaves_the_old_name_exactly_as_it_was(self, here, monkeypatch, store):
        from kiln import consent_windows

        monkeypatch.setattr("kiln.consent_windows.always_allow_is_yours", lambda: True)
        _always_at_the_terminal()
        _window(time.time() - 5, "w_ran_out")
        windows_before = consent_windows._path().read_bytes()
        before = here["path"].read_bytes()

        def _broken(*_a: Any, **_k: Any) -> Any:
            raise OSError("disk full")

        target = {
            "queue": "kiln.printer_rename._carry_queue",
            "retained_print": "kiln.printer_rename._carry_twin",
            "nozzle_milestone": "kiln.printer_rename._carry_milestone",
            "standing permissions": "kiln.consent_windows.rename_printer",
        }[store]
        monkeypatch.setattr(target, _broken)
        _start()

        _left_as_it_was(here, before)
        assert consent_windows._path().read_bytes() == windows_before
        assert here["db"].printer_renames("default") == [] and here["db"].printer_renames(NEW) == []
        told = here["account"].renames
        assert told in ([], [("default", NEW), (NEW, "default")]), "the account is told back whatever it was told"
        assert not (here["path"].parent / "printer_named.json").exists()
        rows = _rows(_status())
        assert set(rows) == {"default"} and "note" not in rows["default"] and "needs_a_name" not in rows["default"]


class TestItKeepsTheWordWhileAnythingWouldBeTurnedOff:
    def test_always_allow_on_the_account_holds_it_and_every_list_says_why(self, here):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        here["account"].always_allow("default")
        before = here["path"].read_bytes()
        _start()
        _left_as_it_was(here, before)
        assert here["account"].renames == []
        for _ in range(2):  # every time, until it has a name
            rows = _rows(_status())
            assert set(rows) == {"default"}
            assert rows["default"]["needs_a_name"] is True and rows["default"]["note"] == KEPT
            assert rows["default"]["printer_model"] == "ender3"
        listed = CliRunner().invoke(cli, ["printers"])
        assert listed.exit_code == 0 and KEPT in listed.output

    def test_the_accounts_copy_on_this_computer_holds_it_and_stays_on(self, here):
        from kiln import consent_windows

        here["account"].always_allow("default")
        _copy_of_the_accounts()
        before = here["path"].read_bytes()
        _start()
        _left_as_it_was(here, before)
        [copy] = consent_windows.live_windows()
        assert copy.id == "w_copy" and copy.scope == ("default",) and copy.revoked_at is None
        assert _rows(_status())["default"]["note"] == KEPT

    def test_once_it_is_off_on_the_account_the_next_start_names_it(self, here):
        import importlib

        here["account"].always_allow("default")
        _start()
        assert _rows(_status())["default"]["needs_a_name"] is True
        here["account"].delegations.clear()
        importlib.import_module("kiln.saved_as_default")._asked_here.clear()
        _start()
        assert list(yaml.safe_load(here["path"].read_text())["printers"]) == [NEW]
        rows = _rows(_status())
        assert set(rows) == {NEW} and "needs_a_name" not in rows[NEW]

    @pytest.mark.parametrize("held_by", [
        "a delegation on the account", "a standing window", "always allow for another machine", "a stop",
    ])
    def test_anything_else_holds_it_and_nothing_is_said(self, here, monkeypatch, held_by):
        from kiln import consent_windows

        if held_by == "a delegation on the account":
            here["account"].delegation("Default")
        elif held_by == "a standing window":
            _window(time.time() + 3600)
        elif held_by == "always allow for another machine":
            _always_at_the_terminal(machine="octoprint:serial:zzz999")
        else:
            from kiln.emergency import EmergencyCoordinator

            monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "1")
            theirs = EmergencyCoordinator()
            theirs._send_emergency_gcode = lambda printer_id: ([], [])  # type: ignore[method-assign]
            theirs.emergency_stop("default")
        windows_before = consent_windows._path().read_bytes() if consent_windows._path().exists() else b""
        before = here["path"].read_bytes()
        _start()
        _left_as_it_was(here, before)
        assert (consent_windows._path().read_bytes() if consent_windows._path().exists() else b"") == windows_before
        assert all(w.revoked_at is None for w in consent_windows.all_windows())
        rows = _rows(_status())
        assert set(rows) == {"default"} and "note" not in rows["default"] and "needs_a_name" not in rows["default"]

    def test_a_window_that_ran_out_no_longer_holds_it(self, here):
        _window(time.time() - 5)
        _start()
        assert list(yaml.safe_load(here["path"].read_text())["printers"]) == [NEW]
        assert _records(here, NEW) == EVERYTHING

    def test_a_permission_turned_on_while_the_door_works_is_not_turned_off(self, here, monkeypatch):
        """The door looks again where the closing is done."""
        from kiln import consent_windows, printer_rename

        before = here["path"].read_bytes()
        real = printer_rename._carry_milestone
        machine = consent_windows.machine_under("default")

        def _meanwhile(old: str, new: str) -> Any:
            _copy_of_the_accounts(machine=machine)
            return real(old, new)

        monkeypatch.setattr(printer_rename, "_carry_milestone", _meanwhile)
        _start()
        assert here["path"].read_bytes() == before
        assert _records(here, "default") == EVERYTHING and _records(here, NEW) == NOTHING
        [copy] = consent_windows.live_windows()
        assert copy.id == "w_copy" and copy.revoked_at is None and here["account"].revoked == []
        assert here["account"].renames == [("default", NEW), (NEW, "default")]


class TestAlwaysAllowOnTheAccountComesWithIt:
    """With an account that carries its own always allow to the printer's
    new name, the printer is named and always allow stays on."""

    @pytest.mark.parametrize("copy_here", [True, False], ids=["its copy is here", "no copy here yet"])
    def test_the_account_carries_it_and_the_printer_is_named(self, here, copy_here):
        import kiln.server as srv
        from kiln import bridge_client, consent_windows
        from kiln.outbound_guard import machine_code

        account = here["account"]
        account.carries = True
        account.always_allow("default")
        machine = consent_windows.machine_under("default")
        if copy_here:
            _copy_of_the_accounts()
        _start()

        assert list(yaml.safe_load(here["path"].read_text())["printers"]) == [NEW]
        assert _records(here, NEW) == EVERYTHING and _records(here, "default") == NOTHING
        [grant] = account.delegations
        assert grant["live"] is True and grant["printers"] == [NEW] and account.revoked == []
        assert grant["machine_code"] == machine_code(machine)
        assert [kind for kind, _body in account.said] == ["bind", "renamed"]
        assert account.said[-1][1] == {
            "machine_code": machine_code(machine), "old_name": "default", "new_name": NEW, "seq": 0,
        }
        [copy] = consent_windows.live_windows()
        assert copy.account_grant == "dlg_1" and copy.scope == (NEW,) and copy.machine == machine
        # A print that names no printer is aimed at the word, and one that
        # names the printer at its name: both are still covered, on this machine.
        assert srv._resolve_effective_printer_name(None) == "default"
        for aimed in ("default", NEW):
            assert consent_windows._always_stands(copy, aimed), aimed
            assert consent_windows.account_confirms(copy, aimed), aimed
            assert bridge_client.read_always_allow(aimed).id == "dlg_1"
        rows = _rows(_status())
        assert set(rows) == {NEW} and "needs_a_name" not in rows[NEW]

    def test_an_account_that_refuses_at_the_last_step_leaves_everything_as_it_was(self, here):
        from kiln import consent_windows

        account = here["account"]
        account.carries, account.refuses_the_rename = True, "name_taken"
        account.always_allow("default")
        _copy_of_the_accounts()
        before = here["path"].read_bytes()
        _start()
        _left_as_it_was(here, before)
        [copy] = consent_windows.live_windows()
        assert copy.scope == ("default",) and copy.revoked_at is None
        assert account.delegations[0]["printers"] == ["default"] and account.delegations[0]["live"] is True
        assert account.renames in ([], [("default", NEW), (NEW, "default")])
        assert _rows(_status())["default"]["note"] == KEPT

    def test_a_copy_for_another_machine_is_never_carried(self, here):
        from kiln import consent_windows

        account = here["account"]
        account.carries = True
        account.always_allow("default")
        _copy_of_the_accounts(machine="octoprint:serial:zzz999")
        before = here["path"].read_bytes()
        _start()
        assert here["path"].read_bytes() == before and account.said == []
        assert account.delegations[0]["printers"] == ["default"]
        assert all(w.scope == ("default",) for w in consent_windows.all_windows())


class TestItKeepsTheWordWhenTheAccountCannotBeRead:
    def test_signed_out_nothing_is_asked_and_nothing_changes(self, here, monkeypatch):
        asked: list[Any] = []
        monkeypatch.setattr("kiln.printers.routine_ledger.machine_is_printing", lambda adapter: asked.append(adapter) or False)
        (here["home"] / ".kiln" / "auth_tokens.json").unlink()
        before = here["path"].read_bytes()
        _start()
        _left_as_it_was(here, before)
        assert here["account"].asked == [] and asked == [], "neither the account nor the printer is asked"
        rows = _rows(_status())
        assert set(rows) == {"default"} and "note" not in rows["default"] and "needs_a_name" not in rows["default"]

    def test_an_account_that_does_not_answer_changes_nothing_and_the_printer_is_not_asked(self, here, monkeypatch):
        asked: list[Any] = []
        monkeypatch.setattr("kiln.printers.routine_ledger.machine_is_printing", lambda adapter: asked.append(adapter) or False)
        here["account"].answers = False
        before = here["path"].read_bytes()
        _start()
        _left_as_it_was(here, before)
        assert asked == [] and here["account"].asked == [f"GET {ROUTE}/delegations"]
        rows = _rows(_status())
        assert "note" not in rows["default"] and "needs_a_name" not in rows["default"]

    def test_never_on_kilns_servers(self, here, monkeypatch):
        from kiln import saved_as_default

        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        assert saved_as_default.alone() is None and saved_as_default.name_it_at_start() is None
        assert here["account"].asked == []


class TestTheDoorAskedToTurnOffNothing:
    """``closes_nothing`` at the door itself, as the start asks it."""

    def test_a_person_who_asks_is_still_renamed_with_the_permission_closed_as_before(self, here):
        from kiln import consent_windows
        from kiln.printer_rename import rename_printer

        here["account"].always_allow("default")
        _copy_of_the_accounts()
        report = rename_printer("default", "garage", config_path=here["path"])
        assert report["success"] is True and report["permissions"]["closed"] == ["w_copy"]
        assert here["account"].revoked == [("dlg_1", "printer_renamed")]
        assert consent_windows.live_windows() == []

    def test_asked_to_turn_off_nothing_it_refuses_before_anything_moves_and_names_each_kind(self, here):
        from kiln.printer_rename import RenameRefused, rename_printer

        here["account"].always_allow("default")
        here["account"].delegation("default")
        _window(time.time() + 3600)
        before = here["path"].read_bytes()
        with pytest.raises(RenameRefused) as caught:
            rename_printer("default", "garage", source="agent", config_path=here["path"], closes_nothing=True)
        assert caught.value.code == "WOULD_TURN_OFF"
        assert caught.value.extra["at_stake"] == ["standing_window", "account_always_allow", "account_delegation"]
        assert caught.value.message == (
            "Renaming 'default' would turn off or leave behind a standing window that is still open, always allow "
            "turned on from your Kiln account page and a delegation to Claude on the laptop, so Kiln did not rename "
            "it without being asked."
        )
        _left_as_it_was(here, before)
        assert here["account"].renames == []


def test_the_note_that_it_keeps_the_word_holds_nothing_of_the_printer(here):
    here["account"].always_allow("default")
    _start()
    kept = json.loads((here["path"].parent / "printer_keeps_default.json").read_text())
    assert kept == {"why": "account_always_allow"}
