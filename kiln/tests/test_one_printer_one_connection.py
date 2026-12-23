"""One saved printer is one connection and one name, in every order a fresh
Kiln process can reach it.

A fresh process (an AI app's Kiln, the web bridge, a terminal command) can
first meet a saved printer through any of several doors: a call naming no
printer, a call naming it, the server's start step, the bridge's start, the
bridge's next look at the saved printers.  Whatever the order, the machine is
opened once, the registry holds one adapter for it (under its saved name, and
under ``default`` when it is the active printer), that adapter answers to the
saved name, and the bridge announces it once, by that name.

Pinned against the real startup functions and the real bridge announcement,
for every printer kind Kiln can save (``kiln.printer_backends.PRINTER_TYPES``,
the saved entries in ``tests/_saved_printer_kinds.py``).  Each kind's adapter
class is the real one, counted where it is built; a USB printer's port is a
Marlin stand-in, so the real USB adapter opens it with no pyserial installed.
The last test proves the check itself catches a door that opens a printer a
second time.
"""

from __future__ import annotations

import contextlib
import itertools
import sys
from collections import Counter

import pytest
import yaml

import kiln.registry as registry_module
import kiln.server as server
from kiln import bridge_client
from kiln.printer_backends import PRINTER_TYPES
from kiln.printers.base import outcome_printer_name
from kiln.registry import PrinterRegistry

from ._saved_printer_kinds import ADAPTER_CLASS, found_creality, saved_entry, stand_in_serial_module

SAVED = "airwolf"


@pytest.fixture
def fresh_process(tmp_path, monkeypatch):
    """A Kiln process just started, its saved printers in ``config.yaml``.

    Returns ``save(printers, active)`` and the count of adapters built per kind.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_PORT", "KILN_PRINTER_BAUDRATE",
        "KILN_PRINTER_API_KEY", "KILN_PRINTER_SERIAL", "KILN_PRINTER_MODEL",
        "KILN_PRINTER_CONFIG_IGNORE_YAML", "KILN_PRINTER_MAINBOARD_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, "serial", stand_in_serial_module())
    # The .env files the start step reads, and the network search a Creality
    # adapter makes for its control service when built, are not this test's
    # subject: the adapter objects are the real ones.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr("kiln.printers.creality.diagnose_creality_moonraker", found_creality)

    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_runtime_config_resolved", False)

    built: Counter[str] = Counter()
    for kind, attribute in ADAPTER_CLASS.items():
        real = getattr(server, attribute)

        def _counting(real=real, kind=kind):
            class Counted(real):
                def __init__(self, *args, **kwargs):
                    built[kind] += 1
                    super().__init__(*args, **kwargs)

            Counted.__name__ = real.__name__
            return Counted

        monkeypatch.setattr(server, attribute, _counting())

    config = tmp_path / ".kiln" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)

    def save(printers: dict[str, dict], active: str) -> None:
        config.write_text(yaml.safe_dump({"printers": printers, "active_printer": active}))
        server._reload_env_config()

    yield save, registry, built
    held = {id(a): a for a in registry.list_all().values()}
    if server._adapter is not None:
        held[id(server._adapter)] = server._adapter
    for adapter in held.values():
        with contextlib.suppress(Exception):  # teardown must never mask a failure
            adapter.disconnect()


#: The doors a fresh process can reach a saved printer through.
DOORS = {
    "a call naming no printer": lambda: server._resolve_adapter(None),
    "a call naming the saved printer": lambda: server._resolve_adapter(SAVED),
    "the server's start step": server.register_configured_printers,
    "the bridge's start": bridge_client._default_tool_caller,
}
#: Runs last in every order, as the bridge does every few seconds.
LOOK_AGAIN = bridge_client._load_saved_printers

ORDERS = list(itertools.permutations(DOORS))


def _announced() -> tuple[str, ...] | None:
    client = bridge_client.BridgeClient(
        license_key="test", relay_url="ws://127.0.0.1:9", call_tool=lambda name, args: None,
    )
    return client._printers()


def _problems(kind: str, registry: PrinterRegistry, built: Counter[str]) -> list[str]:
    """What is wrong with one saved printer after a run, in words."""
    problems: list[str] = []
    if built[kind] != 1:
        problems.append(f"{kind}: the printer was opened {built[kind]} times")
    live = {id(a): a for a in registry.list_all().values()}
    if server._adapter is not None:
        live[id(server._adapter)] = server._adapter
    if len(live) != 1:
        problems.append(f"{kind}: {len(live)} adapters hold one printer")
    if registry.list_machines() != [SAVED]:
        problems.append(f"{kind}: the registry counts {registry.list_machines()}")
    announced = _announced()
    if announced != (SAVED,):
        problems.append(f"{kind}: the bridge announces {announced}")
    for adapter in live.values():
        if outcome_printer_name(adapter) != SAVED:
            problems.append(f"{kind}: the printer answers to {outcome_printer_name(adapter)!r}")
    return problems


def test_every_saveable_kind_is_covered():
    assert set(ADAPTER_CLASS) == set(PRINTER_TYPES), (
        "a printer kind Kiln can save has no row in tests/_saved_printer_kinds.py ADAPTER_CLASS, "
        "so nothing checks it is opened once"
    )


@pytest.mark.parametrize("kind", PRINTER_TYPES)
@pytest.mark.parametrize("order", ORDERS, ids=lambda order: " -> ".join(order))
def test_one_saved_printer_is_opened_once_and_announced_once(fresh_process, kind, order):
    save, registry, built = fresh_process
    save({SAVED: saved_entry(kind)}, active=SAVED)

    for door in order:
        DOORS[door]()
    LOOK_AGAIN()

    assert _problems(kind, registry, built) == []


@pytest.mark.parametrize("kind", ["usb", "octoprint"])
def test_two_saved_printers_are_each_opened_once(fresh_process, kind):
    save, registry, built = fresh_process
    first, second = saved_entry(kind, 0), saved_entry(kind, 1)
    save({"shop_a": first, "shop_b": second}, active="shop_a")

    server.register_configured_printers()
    server._resolve_adapter(None)
    server._resolve_adapter("shop_b")
    LOOK_AGAIN()

    assert built[kind] == 2
    assert registry.list_machines() == ["shop_a", "shop_b"]
    assert _announced() == ("shop_a", "shop_b")
    assert registry.get("default") is registry.get("shop_a")


def test_the_terminal_stop_door_opens_a_saved_printer_once(fresh_process, monkeypatch):
    """``kiln emergency-stop --all`` puts the active printer in reach under its
    saved name and ``default``: one machine, one connection."""
    import kiln.printers as printers_package
    from kiln.cli import main as cli

    save, registry, built = fresh_process
    save({SAVED: saved_entry("usb")}, active=SAVED)
    real = printers_package.SerialPrinterAdapter

    class Counted(real):
        def __init__(self, *args, **kwargs):
            built["terminal"] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(printers_package, "SerialPrinterAdapter", Counted)

    cli._reach_saved_printers({SAVED: SAVED, "default": None})

    assert built["terminal"] == 1
    assert registry.get(SAVED) is registry.get("default")
    assert outcome_printer_name(registry.get(SAVED)) == SAVED


def test_the_check_catches_a_door_that_opens_the_printer_again(fresh_process, monkeypatch):
    """The check above can fail: with the startup step building the saved
    printer from its settings every time, it reports the second opening."""
    save, registry, built = fresh_process
    save({SAVED: saved_entry("usb")}, active=SAVED)
    monkeypatch.setattr(server, "_saved_printer_adapter", server._build_adapter_from_config_entry)

    server.register_configured_printers()

    assert any("opened 2 times" in problem for problem in _problems("usb", registry, built))


class _Machine:
    """An adapter-shaped stand-in for registry rules: one address, counted disconnects."""

    def __init__(self, host: str) -> None:
        self.name = "stand-in"
        self.host = host
        self.disconnects = 0

    def disconnect(self) -> None:
        self.disconnects += 1


def test_a_machine_replaced_under_one_name_is_replaced_under_every_name():
    registry = PrinterRegistry()
    old, new = _Machine("192.0.2.5"), _Machine("192.0.2.5")
    registry.register("default", old)
    registry.register(SAVED, old)

    registry.register(SAVED, new)

    assert registry.get("default") is new and registry.get(SAVED) is new
    assert old.disconnects == 1


def test_an_adapter_another_name_still_holds_is_never_disconnected():
    registry = PrinterRegistry()
    shared, other = _Machine("192.0.2.5"), _Machine("192.0.2.6")
    registry.register("default", shared)
    registry.register(SAVED, shared)

    registry.register("default", other)
    registry.unregister("default")

    assert registry.get(SAVED) is shared and shared.disconnects == 0


def test_the_default_alias_never_renames_a_printer_its_owner_named():
    registry = PrinterRegistry()
    printer = _Machine("192.0.2.5")
    registry.register(SAVED, printer)
    registry.register("default", printer)

    assert outcome_printer_name(printer) == SAVED


def test_an_idle_printer_with_two_names_is_offered_once():
    from kiln.printers.base import PrinterState, PrinterStatus

    class _Idle(_Machine):
        def get_state(self) -> PrinterState:
            return PrinterState(connected=True, state=PrinterStatus.IDLE)

    registry = PrinterRegistry()
    printer = _Idle("192.0.2.5")
    registry.register("default", printer)
    registry.register(SAVED, printer)

    assert registry.get_idle_printers() == [SAVED]
    assert registry.get_printers_by_status(PrinterStatus.IDLE) == [SAVED]


def test_the_one_printer_rule_sees_one_printer_under_both_names(fresh_process, monkeypatch, tmp_path):
    """Kiln working with the printer through ``default`` is working with it by
    its saved name too: no plan wall on a person's own printer."""
    from kiln.printers import engagement

    save, registry, _built = fresh_process
    save({SAVED: saved_entry("usb")}, active=SAVED)
    monkeypatch.setenv("KILN_HOME", str(tmp_path / ".kiln"))
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: False)
    monkeypatch.setattr(engagement, "_still_engaged", lambda _engagement, **_kw: True)
    server.register_configured_printers()

    engagement.engage(registry.get("default"), None, reason="started", label=SAVED)

    assert engagement.check_command(registry.get(SAVED), "pause_print") is None
    assert engagement.check_command(registry.get(SAVED), "get_state") is None


def test_setting_up_the_active_printer_again_keeps_one_connection(fresh_process):
    """Adding the printer Kiln already drives under another name moves every
    name to the new connection and closes the old one."""
    save, registry, built = fresh_process
    save({SAVED: saved_entry("usb")}, active=SAVED)
    server.register_configured_printers()
    old = registry.get(SAVED)

    reply = server.register_printer(
        name="garage", printer_type="usb", host=saved_entry("usb")["host"],
        printer_make="Creality", printer_model="Ender 3", persist=False, verify_connection=False,
    )

    assert reply["success"] is True, reply
    new = registry.get("garage")
    assert new is not old
    assert registry.get(SAVED) is new and registry.get("default") is new and server._adapter is new
    assert not old.is_connected
    assert registry.count == 1
    assert outcome_printer_name(new) == "garage"


@pytest.mark.parametrize("kind", ["usb", "octoprint"])
def test_a_printer_opened_before_any_start_step_answers_to_its_saved_name(fresh_process, kind):
    """A terminal command or a door that runs before the start step opens the
    saved printer through a call naming no printer; it still answers to the
    name its owner gave it, never to its connection type."""
    save, registry, _built = fresh_process
    save({SAVED: saved_entry(kind)}, active=SAVED)

    adapter = server._resolve_adapter(None)

    assert registry.list_names() == []
    assert outcome_printer_name(adapter) == SAVED
