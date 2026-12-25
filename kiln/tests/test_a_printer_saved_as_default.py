"""``default`` is Kiln's word for the active printer, never a printer's own name.

WHAT THIS PINS
--------------
* no door that saves a new printer takes the name ``default``, in any case,
  and each refuses it with the rename door's sentence and code; a printer
  already saved under it is still loaded and updated;
* a printer saved as ``default`` beside another, active printer is a
  different machine from the one the word reaches.  At start Kiln gives it
  a name of its own through the rename door, under a lock one process holds,
  and says so once on each surface that lists printers;
* when the door refuses, nothing is changed, and every list of printers
  shows it, marked as needing a name, with the sentence that says how;
* a call that names ``default`` there is about the active printer, and the
  model read for it is the active printer's;
* a printer saved as ``default`` that is the only one is left as it is while
  nobody is signed in, and every list asks what to call it (signed in:
  ``test_the_only_printer_saved_as_default``);
* the summary an agent reads at start counts printers, never their names.

Printers here are saved entries at addresses nothing answers on; nothing
talks to a printer or the network.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

RESERVED = "'default' is the name Kiln uses for whichever printer is active; pick a name of your own."
WORD = "`default` is Kiln's word for whichever printer is active"


def _entry(port: int, model: str) -> dict[str, Any]:
    return {"type": "octoprint", "host": f"http://127.0.0.1:{port}", "api_key": "k", "printer_model": model}


BESIDE_ANOTHER = {
    "active_printer": "x",
    "printers": {"default": _entry(9, "ender3"), "x": _entry(19, "prusa_mk4")},
}
ALONE = {"printers": {"default": _entry(9, "ender3")}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A computer of its own: a home, a registry and no printer open."""
    import importlib

    import kiln.server as srv
    from kiln import printer_model_resolver
    from kiln.registry import PrinterRegistry

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_CLI", "kiln")
    (tmp_path / ".kiln").mkdir(mode=0o700)
    registry = PrinterRegistry()
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_adapter", None)
    monkeypatch.setattr(srv, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(printer_model_resolver, "_CONFIG_PATH", tmp_path / ".kiln" / "config.yaml")
    monkeypatch.setattr("kiln.printers.routine_ledger.machine_is_printing", lambda adapter: False)
    # A start asks the rename door once for each process; each test is a start of its own.
    asked = getattr(importlib.import_module("kiln.saved_as_default"), "_asked_here", set()) if (
        importlib.util.find_spec("kiln.saved_as_default")
    ) else set()
    asked.clear()
    printer_model_resolver.invalidate_cache()
    yield tmp_path
    asked.clear()
    printer_model_resolver.invalidate_cache()


def _save(home: Path, config: dict[str, Any], monkeypatch) -> Path:
    """Write *config* as this computer's saved printers, with its active
    printer the one the settings resolve."""
    import kiln.server as srv
    from kiln import printer_model_resolver

    path = home / ".kiln" / "config.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    path.chmod(0o600)
    active = config["printers"][config.get("active_printer") or "default"]
    monkeypatch.setattr(srv, "_PRINTER_HOST", active["host"])
    monkeypatch.setattr(srv, "_PRINTER_TYPE", active["type"])
    monkeypatch.setattr(srv, "_PRINTER_API_KEY", active["api_key"])
    monkeypatch.setattr(srv, "_PRINTER_MODEL", active["printer_model"])
    printer_model_resolver.invalidate_cache()
    return path


def _door_refuses(monkeypatch) -> None:
    """Signed in, and the account cannot be read: the rename door moves nothing."""
    monkeypatch.setattr("kiln.printer_rename._signed_out", lambda: False)
    monkeypatch.setattr("kiln.printer_rename._account_delegations", lambda name: None)
    monkeypatch.setattr("kiln.printer_rename._account_always_allow", lambda name: None)


def _status(**args: Any) -> dict[str, Any]:
    """``printer_status`` through the registered tool, as a connected app calls it."""
    import kiln.server as srv
    from tests._approval_bench import answer

    return answer(
        asyncio.run(srv.mcp._tool_manager.call_tool("printer_status", args, context=object(), convert_result=True))
    )


def _rows(reply: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(row.get("name")): row for row in reply["known_printers"]}


class TestNoNewPrinterTakesTheWord:
    @pytest.mark.parametrize("name", ["default", "Default", " DEFAULT "])
    def test_the_save_itself_refuses_it_before_anything_is_written(self, home, name):
        from kiln.cli.config import PrinterNameReserved, save_printer

        path = home / ".kiln" / "config.yaml"
        with pytest.raises(PrinterNameReserved) as caught:
            save_printer(name.strip(), "octoprint", "http://127.0.0.1:9", api_key="k", config_path=path, probe=False)
        assert str(caught.value) == RESERVED and caught.value.code == "NAME_RESERVED"
        assert not path.exists()

    @pytest.mark.parametrize("name", ["default", "Default"])
    def test_the_terminal_refuses_it(self, home, name):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        res = CliRunner().invoke(cli, [
            "auth", "--name", name, "--host", "http://127.0.0.1:9", "--type", "octoprint", "--api-key", "k",
            "--printer-model", "ender3",
        ])
        assert res.exit_code != 0 and f"{RESERVED} Nothing was saved." in res.output
        assert not (home / ".kiln" / "config.yaml").exists()

    @pytest.mark.parametrize("name", ["default", "Default"])
    def test_the_register_tool_refuses_it_with_keep_name_too(self, home, name):
        import kiln.server as srv

        reply = srv.register_printer(
            name=name, printer_type="octoprint", host="http://127.0.0.1:9", api_key="k", printer_model="ender3",
            keep_name=True,
        )
        assert reply["success"] is False and reply["error"]["code"] == "NAME_RESERVED"
        assert reply["error"]["message"] == f"{RESERVED} Nothing was saved."
        assert "default" not in srv._get_registry() and not (home / ".kiln" / "config.yaml").exists()

    def test_a_name_kiln_offers_is_never_the_word_and_the_rename_door_says_the_same_sentence(self, home, monkeypatch):
        from kiln.printer_names import default_printer_name
        from kiln.printer_rename import RenameRefused, rename_printer

        assert default_printer_name("default", printer_type="bambu", printer_model="A1") == "bambu-a1"
        assert default_printer_name("Default", printer_type="octoprint") == "octoprint"
        _save(home, {"active_printer": "shop", "printers": {"shop": _entry(9, "ender3")}}, monkeypatch)
        with pytest.raises(RenameRefused) as caught:
            rename_printer("shop", "Default")
        assert caught.value.code == "NAME_RESERVED" and caught.value.message == RESERVED


class TestAPrinterSavedUnderTheWordBesideTheActiveOne:
    def test_it_is_named_at_start_listed_under_its_name_and_said_once(self, home, monkeypatch):
        import kiln.server as srv

        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        srv.register_configured_printers()

        saved = yaml.safe_load(path.read_text())
        assert list(saved["printers"]) == ["creality-ender3", "x"] and saved["active_printer"] == "x"
        assert saved["printers"]["creality-ender3"] == BESIDE_ANOTHER["printers"]["default"]
        registry = srv._get_registry()
        assert registry.list_machines() == ["creality-ender3", "x"]

        rows = _rows(_status())
        assert set(rows) == {"creality-ender3", "x"}
        assert rows["creality-ender3"]["printer_model"] == "ender3" and "needs_a_name" not in rows["creality-ender3"]
        assert rows["creality-ender3"]["note"] == (
            "Kiln gave your Creality Ender 3 / Ender 3 Pro, which was saved under the name `default`, a name of its "
            f"own: `creality-ender3`. {WORD}. To call it something else, just say the name you want."
        )
        assert rows["creality-ender3"]["rename"] == {
            "tool": "rename_printer", "old_name": "creality-ender3", "new_name": "<the name the person says>",
        }
        # Once: the next reply that lists printers says nothing more of it.
        assert all("note" not in row for row in _rows(_status()).values())

    def test_the_terminal_says_it_once_too(self, home, monkeypatch):
        from click.testing import CliRunner

        import kiln.server as srv
        from kiln.cli.main import cli

        _save(home, BESIDE_ANOTHER, monkeypatch)
        srv.register_configured_printers()
        first = CliRunner().invoke(cli, ["printers"])
        assert first.exit_code == 0 and "creality-ender3" in first.output
        assert "a name of its own: `creality-ender3`" in first.output and WORD in first.output
        second = CliRunner().invoke(cli, ["printers"])
        assert second.exit_code == 0 and "a name of its own" not in second.output

    def test_a_name_already_taken_gives_the_numbered_one(self, home, monkeypatch):
        import kiln.server as srv

        config = {
            "active_printer": "x",
            "printers": {
                "default": _entry(9, "ender3"), "x": _entry(19, "prusa_mk4"), "creality-ender3": _entry(29, "ender3"),
            },
        }
        path = _save(home, config, monkeypatch)
        srv.register_configured_printers()
        assert list(yaml.safe_load(path.read_text())["printers"]) == ["creality-ender3-2", "x", "creality-ender3"]

    def test_a_door_that_refuses_changes_nothing_and_every_list_shows_it_needing_a_name(self, home, monkeypatch):
        from click.testing import CliRunner

        import kiln.server as srv
        from kiln.cli.main import cli

        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        before = path.read_bytes()
        _door_refuses(monkeypatch)
        srv.register_configured_printers()
        assert path.read_bytes() == before, "a refused rename leaves the saved printers byte for byte"
        assert srv._get_registry().list_machines() == ["x"]

        opening = (
            f"Your Creality Ender 3 / Ender 3 Pro is saved here under the name `default`. {WORD}, so this printer "
            "needs a name of its own"
        )
        # In a chat, what to say; at the terminal, the command.
        note = f"{opening}. Say what you'd like to call it and Kiln will rename it."
        from tests._chat_words import reads_as_chat

        reads_as_chat(note)
        typed = (
            f"{opening}: run `kiln rename-printer default creality-ender3`, with any name you like in "
            "place of the last word."
        )
        for _ in range(2):  # every time, until it has a name
            rows = _rows(_status())
            assert set(rows) == {"x", "default"}
            assert rows["default"] == {
                "name": "default", "needs_a_name": True, "printer_model": "ender3", "note": note,
                "rename": {
                    "tool": "rename_printer", "old_name": "default", "new_name": "<the name the person says>",
                    "suggested_name": "creality-ender3",
                },
            }
            assert rows["x"]["printer_model"] == "prusa_mk4"
        listed = CliRunner().invoke(cli, ["printers"])
        assert listed.exit_code == 0 and typed in listed.output and note not in listed.output
        fleet = srv.fleet_status()
        unnamed = fleet.get("needs_a_name") or [row for row in fleet.get("known_printers", []) if row.get("needs_a_name")]
        assert unnamed and unnamed[0]["note"] == note, fleet
        assert f"PRINTER WITHOUT A NAME: {note}" in srv._build_instructions()

    def test_a_call_naming_the_word_is_about_the_active_printer_and_reads_its_model(self, home, monkeypatch):
        import kiln.server as srv

        _save(home, BESIDE_ANOTHER, monkeypatch)
        _door_refuses(monkeypatch)
        srv.register_configured_printers()
        assert srv._resolve_adapter("default") is srv._resolve_adapter("x")
        assert srv._resolve_printer_model_live("default") == "prusa_mk4"
        assert srv._resolve_target_printer_model("default") == "prusa_mk4"
        effective_id, _profile = srv._resolve_slice_profile_context(profile=None, printer_id=None, printer_name="default")
        assert effective_id == srv._resolve_slice_profile_context(profile=None, printer_id=None, printer_name="x")[0]
        reply = _status(printer_name="default")
        assert reply.get("printer_model", "prusa_mk4") == "prusa_mk4"
        assert "ender3" not in json.dumps({k: v for k, v in reply.items() if k != "known_printers"})

    def test_after_the_person_renames_it_both_list_under_their_names_and_the_note_is_gone(self, home, monkeypatch):
        import kiln.server as srv
        from kiln.printer_rename import rename_printer

        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        with monkeypatch.context() as while_unreadable:
            _door_refuses(while_unreadable)
            srv.register_configured_printers()
            assert _rows(_status())["default"]["needs_a_name"] is True
        # The person renames it once the account can be read again.
        report = rename_printer("default", "b1", config_path=path)
        assert report["success"] is True
        rows = _rows(_status())
        assert set(rows) == {"b1", "x"} and all("note" not in row and "needs_a_name" not in row for row in rows.values())

    def test_several_starts_at_once_name_it_exactly_once(self, home, monkeypatch):
        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        script = textwrap.dedent(
            """
            import json, sys
            import kiln.server as srv
            from kiln import saved_as_default
            import kiln.printers.routine_ledger as ledger

            ledger.machine_is_printing = lambda adapter: False
            srv._PRINTER_HOST, srv._PRINTER_TYPE, srv._PRINTER_API_KEY = "http://127.0.0.1:19", "octoprint", "k"
            report = saved_as_default.name_it_at_start()
            print(json.dumps({"named": report["new_name"] if report else None}))
            """
        )
        env = {
            **os.environ, "HOME": str(home), "KILN_ALLOW_REAL_HOME": "1", "KILN_CLI": "kiln",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        env.pop("KILN_SANDBOX", None)
        starts = [
            subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in range(3)
        ]
        said = []
        for start in starts:
            out, err = start.communicate(timeout=180)
            assert start.returncode == 0, err[-2000:]
            said.append(json.loads(out.strip().splitlines()[-1])["named"])
        assert sorted(said, key=str) == [None, None, "creality-ender3"], said
        saved = yaml.safe_load(path.read_text())
        assert list(saved["printers"]) == ["creality-ender3", "x"] and saved["active_printer"] == "x"
        assert saved["printers"]["creality-ender3"] == BESIDE_ANOTHER["printers"]["default"]
        assert [p.name for p in path.parent.glob("*.tmp")] == []


class TestAPrinterSavedUnderTheWordAlone:
    def test_it_loads_as_before_and_every_list_asks_what_to_call_it(self, home, monkeypatch):
        from click.testing import CliRunner

        import kiln.server as srv
        from kiln import saved_as_default
        from kiln.cli.main import cli

        path = _save(home, ALONE, monkeypatch)
        before = path.read_bytes()
        srv.register_configured_printers()
        assert path.read_bytes() == before
        assert saved_as_default.hidden() is None and saved_as_default.name_it_at_start() is None
        assert srv._get_registry().list_machines() == ["default"]
        # Nobody is signed in, so Kiln did not name it by itself, and asks.
        rows = _rows(_status())
        assert set(rows) == {"default"} and rows["default"].get("printer_model") == "ender3"
        assert rows["default"]["needs_a_name"] is True and rows["default"]["note"] == (
            "Your Creality Ender 3 / Ender 3 Pro doesn't have a name of its own yet. What would you like to call it?"
        )
        listed = CliRunner().invoke(cli, ["printers"])
        assert listed.exit_code == 0 and (
            "Your Creality Ender 3 / Ender 3 Pro doesn't have a name of its own yet. To give it one, run "
            "`kiln rename-printer default creality-ender3`, with any name you like in place of the last word."
        ) in listed.output
        assert srv._resolve_printer_model_live("default") == "ender3"
        # Saved under the word already, it is updated like any other printer.
        from kiln.cli.config import save_printer

        saved = save_printer("default", "octoprint", "http://127.0.0.1:9", api_key="k2", config_path=path, probe=False)
        assert saved.outcome == "updated"
        assert yaml.safe_load(path.read_text())["printers"]["default"]["api_key"] == "k2"


class TestTheStartSummaryCountsPrinters:
    """The summary an agent reads at start says how many printers there are.
    The active one is open under its saved name and under ``default``, and
    is one printer."""

    @staticmethod
    def _said(home: Path, config: dict[str, Any], monkeypatch) -> str:
        import kiln.server as srv

        _save(home, config, monkeypatch)
        srv.register_configured_printers()
        told = [line for line in srv._build_instructions().split("\n\n") if line.startswith(("PRINTER: ", "PRINTERS: "))]
        assert len(told) == 1, told
        return told[0]

    def test_one_saved_printer_is_one_and_is_called_by_its_name(self, home, monkeypatch):
        said = self._said(home, {"active_printer": "shop", "printers": {"shop": _entry(9, "ender3")}}, monkeypatch)
        assert said == 'PRINTER: 1 octoprint printer registered ("shop"). Use `printer_status` to check it.'

    def test_two_saved_printers_are_two(self, home, monkeypatch):
        config = {"active_printer": "shop", "printers": {"shop": _entry(9, "ender3"), "den": _entry(19, "prusa_mk4")}}
        assert self._said(home, config, monkeypatch).startswith("PRINTERS: 2 registered. ")

    def test_a_printer_saved_under_the_word_alone_is_one(self, home, monkeypatch):
        assert self._said(home, ALONE, monkeypatch).startswith('PRINTER: 1 octoprint printer registered ("default"). ')


class TestAStopUnderTheWordHoldsTheName:
    """An emergency stop filed under ``default`` may be about the printer
    saved under it.  While one stands, or the stops saved on this computer
    cannot be read, Kiln gives that printer no name by itself: the stop keeps
    covering the name it was filed under, and the printer lists as needing a
    name.  Read by the real coordinator, from this test's own store."""

    @pytest.fixture(autouse=True)
    def _a_process_that_holds_no_stop(self, monkeypatch):
        from kiln import emergency

        monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "1")
        monkeypatch.setattr(emergency, "_coordinator", None)

    @staticmethod
    def _another_process_stops(name: str, *, then_clears: bool = False) -> None:
        """Another Kiln process on this computer saves a stop of *name*."""
        from kiln.emergency import EmergencyCoordinator

        theirs = EmergencyCoordinator()
        theirs._send_emergency_gcode = lambda printer_id: ([], [])  # type: ignore[method-assign]
        theirs.emergency_stop(name)
        assert theirs.is_stopped(name)
        if then_clears:
            assert theirs.clear_stop(name)

    @staticmethod
    def _a_start_names_nothing(path: Path, before: bytes) -> None:
        import kiln.server as srv

        srv.register_configured_printers()
        assert path.read_bytes() == before, "the saved printers are left byte for byte"
        assert srv._get_registry().list_machines() == ["x"]
        rows = _rows(_status())
        assert set(rows) == {"x", "default"} and rows["default"]["needs_a_name"] is True

    def test_a_stop_another_process_saved_holds_the_name(self, home, monkeypatch):
        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        self._another_process_stops("default")
        self._a_start_names_nothing(path, path.read_bytes())

    @pytest.mark.parametrize("why", ["locked", "not a database"])
    def test_a_store_that_cannot_be_read_holds_the_name(self, home, monkeypatch, why):
        import sqlite3

        from kiln import persistence

        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        self._another_process_stops("default")
        if why == "locked":
            def _locked(self, key, default=None):
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(persistence.KilnDB, "get_setting", _locked)
        else:
            (home / "unreadable.db").write_bytes(b"this is not a database\n" * 64)
            monkeypatch.setenv("KILN_DB_PATH", str(home / "unreadable.db"))
        self._a_start_names_nothing(path, path.read_bytes())

    @pytest.mark.parametrize(
        "text",
        [
            "stopped: default",
            '["default"]',
            "{}",
            '{"version": 1, "stopped_printers": "default", "latches": {}}',
            '{"version": 1, "stopped_printers": [{"name": "default"}], "latches": {}}',
            '{"version": 1, "stopped_printers": [], "latches": ["default"]}',
            '{"version": 1, "stopped_printers": [], "latches": {"default": "stopped"}}',
            '{"version": 1, "stopped_printers": [], "latches": {"default": {"state": "stopped"}}}',
        ],
    )
    def test_a_saved_record_of_another_shape_holds_the_name(self, home, monkeypatch, text):
        from kiln import emergency
        from kiln.persistence import get_db

        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        get_db().set_setting(emergency._PERSIST_SETTING_KEY, text)
        self._a_start_names_nothing(path, path.read_bytes())

    @pytest.mark.parametrize("record", ["nothing saved", "a stop since cleared", "another printer's stop", "saving is off"])
    def test_a_record_that_reads_and_holds_no_stop_lets_it_be_named(self, home, monkeypatch, record):
        import kiln.server as srv
        from kiln import emergency
        from kiln.persistence import get_db

        path = _save(home, BESIDE_ANOTHER, monkeypatch)
        if record == "a stop since cleared":
            self._another_process_stops("default", then_clears=True)
        elif record == "another printer's stop":
            self._another_process_stops("garage")
        elif record == "saving is off":
            get_db().set_setting(emergency._PERSIST_SETTING_KEY, "not read while saving is off")
            monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
        srv.register_configured_printers()
        assert list(yaml.safe_load(path.read_text())["printers"]) == ["creality-ender3", "x"]
        assert srv._get_registry().list_machines() == ["creality-ender3", "x"]


@pytest.mark.skipif(sys.platform == "win32", reason="file modes are POSIX")
def test_the_saved_printers_file_is_never_readable_by_others_while_it_is_written(tmp_path, monkeypatch):
    """The file holds printer codes.  It is private from the moment it is
    created, not only once it is in place."""
    from kiln.cli import config as cfg

    seen: list[int] = []
    real_dump = cfg.yaml.safe_dump

    def _dump(data, fh, **kwargs):
        seen.append(os.fstat(fh.fileno()).st_mode & 0o777)
        return real_dump(data, fh, **kwargs)

    (tmp_path / ".kiln").mkdir(mode=0o700)
    path = tmp_path / ".kiln" / "config.yaml"
    monkeypatch.setattr(cfg.yaml, "safe_dump", _dump)
    old = os.umask(0o022)
    try:
        cfg._write_config_file(path, {"printers": {"x": _entry(19, "prusa_mk4")}})
    finally:
        os.umask(old)

    assert seen == [0o600], [oct(mode) for mode in seen]
    assert path.stat().st_mode & 0o777 == 0o600
    assert yaml.safe_load(path.read_text())["printers"]["x"]["printer_model"] == "prusa_mk4"
    assert [p.name for p in path.parent.iterdir()] == ["config.yaml"], "nothing is left beside the file"
