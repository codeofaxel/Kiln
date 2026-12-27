"""The doors that save a printer, each driven the way a person or an agent meets it.

:data:`DOORS` maps a door's name to the function in the source that writes the
printer and to a driver.  A driver saves one printer and returns
:class:`Said`: every word the door answered, the words it leads with, and its
fields where it has them.  Nothing leaves this computer, waits are cut short,
and what a door does once a printer has let Kiln in (the camera, the lesson it
offers) is recorded instead of done.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import yaml
from click.testing import CliRunner

from ._login_stand_ins import SERIAL

MODEL = {
    "bambu": "p1s", "octoprint": "prusa_mk3s", "moonraker": "voron_2",
    "creality": "k1_max", "prusalink": "prusa_mk4", "duet": "voron_2",
}


@dataclass
class Said:
    text: str
    #: What the door says before anything else about the save.
    first: str
    fields: dict[str, Any] = field(default_factory=dict)
    exit_code: int = 0


def flat(text: str) -> str:
    """*text* on one line, without the box a terminal draws round it."""
    return " ".join(text.translate(str.maketrans("", "", "│╭╮╰╯─")).split())


class Doors:
    """The doors over one config file of the test's own."""

    def __init__(self, monkeypatch, tmp_path: Path) -> None:
        self.monkeypatch = monkeypatch
        self.config = tmp_path / "config.yaml"
        #: What was asked about a camera and offered a lesson, by printer name.
        self.cameras: list[Any] = []
        self.offers: list[Any] = []
        for name in ("HOST", "TYPE", "API_KEY", "ACCESS_CODE", "SERIAL", "MODEL"):
            monkeypatch.delenv(f"KILN_PRINTER_{name}", raising=False)
        monkeypatch.setenv("KILN_ACCEPT_TERMS", "1")
        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: self.config)
        monkeypatch.setattr("kiln.serve_siblings.printer_connection_holders", lambda _host: {"supported": False})
        monkeypatch.setattr("kiln.serve_siblings.check_serve_siblings", lambda: {"count": 0, "pids": [], "warning": None})
        monkeypatch.setattr("kiln.bridge_client.read_bridge_state", dict)
        monkeypatch.setattr("kiln.octoprint_appkeys.supported", lambda *_a, **_k: False)
        monkeypatch.setattr("kiln.cli.printer_model_prompt.prompt_for_printer_model", lambda *_a, **_k: self._model)
        monkeypatch.setattr("kiln.maker_slicer_notes.setup_line", lambda *_a, **_k: "")
        monkeypatch.setattr("kiln.camera_check.camera_setup_line", self._camera)
        monkeypatch.setattr("kiln.printer_added.after_added", self._offer)
        self._fresh_process()
        self._quicken()
        self._model = ""

    def _fresh_process(self) -> None:
        """No printer open yet, whatever ran before this test."""
        import kiln.registry as registry_module
        from kiln import server

        self.registry = registry_module.PrinterRegistry()
        self.monkeypatch.setattr(registry_module, "_registry_singleton", self.registry)
        self.monkeypatch.setattr(server, "_registry", self.registry)
        self.monkeypatch.setattr(server, "_adapter", None)
        self.monkeypatch.setattr(server, "_SESSION_PRINTERS", {})

    def _camera(self, adapter: Any, *, door: str) -> tuple[None, str]:
        self.cameras.append(adapter)
        return None, "Camera: asked."

    def _offer(self, adapter: Any, name: str, *, state: Any = None, ask_status: bool = True) -> dict[str, Any]:
        self.offers.append((name, state))
        return {}

    def _quicken(self) -> None:
        """Waits a printer that is not there would cost, cut short."""
        from kiln.printers.bambu import BambuAdapter

        rest = time.sleep
        self.monkeypatch.setattr(time, "sleep", lambda seconds: rest(min(seconds, 0.05)))
        opened = BambuAdapter.__init__

        def quick(adapter: Any, *args: Any, **kwargs: Any) -> None:
            opened(adapter, *args, **kwargs)
            adapter._timeout = 0.6

        self.monkeypatch.setattr(BambuAdapter, "__init__", quick)

    # -- the config file ----------------------------------------------------

    def saved(self) -> dict[str, dict[str, Any]]:
        raw = yaml.safe_load(self.config.read_text()) if self.config.exists() else {}
        return (raw or {}).get("printers") or {}

    def holds(self, name: str) -> str:
        """The code, key or password saved under *name*."""
        entry = self.saved()[name]
        return entry.get("access_code") or entry.get("api_key") or ""

    def put(self, name: str, make: str, host: str, word: str, **more: Any) -> None:
        """A printer already saved, as a save writes it."""
        raw = (yaml.safe_load(self.config.read_text()) if self.config.exists() else {}) or {}
        entry = {"type": make, "host": host, "printer_model": MODEL[make], **_credential(make, word), **more}
        raw.setdefault("printers", {})[name] = entry
        raw.setdefault("active_printer", name)
        self.config.write_text(yaml.safe_dump(raw))

    # -- the doors ----------------------------------------------------------

    def save(self, door: str, make: str, host: str, word: str, *, name: str = "mine", serial: str = SERIAL) -> Said:
        self._model = MODEL[make]
        return DOORS[door][1](self, make, host, word, name, serial)

    def _auth_args(self, make: str, host: str, word: str, name: str, serial: str) -> list[str]:
        credential = ["--access-code", word, "--serial", serial] if make == "bambu" else ["--api-key", word]
        return ["auth", "--name", name, "--type", make, "--host", host, "--printer-model", MODEL[make], *credential]

    def _auth(self, make: str, host: str, word: str, name: str, serial: str) -> Said:
        from kiln.cli.main import cli

        done = CliRunner().invoke(cli, self._auth_args(make, host, word, name, serial))
        text = flat(done.output)
        return Said(text, text.removeprefix("Error").strip(), exit_code=done.exit_code)

    def _auth_json(self, make: str, host: str, word: str, name: str, serial: str) -> Said:
        from kiln.cli.main import cli

        done = CliRunner().invoke(cli, [*self._auth_args(make, host, word, name, serial), "--json"])
        reply = json.loads(done.output)
        text = (reply.get("error") or {}).get("message") or (reply["data"].get("login_check") or {}).get("line", "")
        return Said(json.dumps(reply), text, {**reply["data"], "status": reply["status"]}, done.exit_code)

    def _setup(self, make: str, host: str, word: str, name: str, serial: str) -> Said:
        from kiln.cli.main import cli

        self._finds(make, host, serial)
        answers = _credential(make, word) | ({"serial": serial} if make == "bambu" else {})
        self.monkeypatch.setattr("kiln.cli.connection_prompt.ask_connection_needs", lambda *_a, **_k: answers)
        again = ["add"] if self.saved() else []
        done = CliRunner().invoke(
            cli, ["setup", "--skip-discovery"], input="\n".join([*again, host, name, "n", "n", "n", "n"]) + "\n"
        )
        text = flat(done.output)
        return Said(text, text.partition("Testing connection...")[2].strip(), exit_code=done.exit_code)

    def _bridge_enable(self, make: str, host: str, word: str, name: str, serial: str) -> Said:
        from kiln.cli import bridge_commands

        self._finds(make, host, serial)
        answers = _credential(make, word) | ({"serial": serial} if make == "bambu" else {})
        self.monkeypatch.setattr(bridge_commands, "_onboarding_interactive", lambda: True)
        self.monkeypatch.setattr(bridge_commands, "_credential_prompts", lambda *_a, **_k: answers)
        self.monkeypatch.setattr(bridge_commands, "_suggest_printer_name", lambda *_a, **_k: name)
        # The offer is made only where no printer is saved yet.
        self.monkeypatch.setattr("kiln.cli.config.list_printers", list)
        run = click.Command("enable", callback=bridge_commands._offer_first_printer)
        done = CliRunner().invoke(run, [], input="y\n")
        text = flat(done.output)
        return Said(text, text.partition("Use this printer? [Y/n]: y")[2].strip(), exit_code=done.exit_code)

    def _register(self, make: str, host: str, word: str, name: str, serial: str) -> Said:
        from kiln import server

        self.monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
        reply = server.register_printer(
            name=name, printer_type=make, host=host, api_key=word, printer_model=MODEL[make],
            **({"serial": serial} if make == "bambu" else {}),
        )
        message = reply.get("message") or (reply.get("error") or {}).get("message", "")
        return Said(json.dumps(reply, default=str), message, reply, 0 if reply.get("success") else 1)

    def _finds(self, make: str, host: str, serial: str) -> None:
        found = SimpleNamespace(
            name="mine", host=host, address=host, port=0, printer_type=make, discovery_method="mdns",
            serial=serial if make == "bambu" else "",
        )
        self.monkeypatch.setattr("kiln.cli.discovery.discover_printers", lambda *_a, **_k: [found])
        self.monkeypatch.setattr("kiln.cli.discovery.probe_host", lambda *_a, **_k: [found])


def _credential(make: str, word: str) -> dict[str, str]:
    return {"access_code" if make == "bambu" else "api_key": word}


#: Every door that saves a printer: the function in the source that writes it
#: (``file:function``), and the driver.
DOORS: dict[str, tuple[str, Callable[..., Said]]] = {
    "auth": ("cli/main.py:auth", Doors._auth),
    "auth --json": ("cli/main.py:auth", Doors._auth_json),
    "setup": ("cli/main.py:setup", Doors._setup),
    "bridge enable": ("cli/bridge_commands.py:_offer_first_printer", Doors._bridge_enable),
    "register_printer": ("server.py:register_printer", Doors._register),
}
#: The part of a door that saves a printer it cannot open, and the door.
PARTS = {"server.py:_saved_without_opening": "server.py:register_printer"}
