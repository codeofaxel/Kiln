"""What is offered to a background sender while it is sending goes out next.

A sender gathers what it is offered for a moment and sends it from one
background thread.  Something offered while that thread was already on the
wire was too late for that send, and has to be sent by another one.

Pinned twice: by running each sender, and by a check over the source, so a
new background sender cannot arrive without an answer.
"""

from __future__ import annotations

import ast
import importlib
import threading
import time
from pathlib import Path

import pytest

import kiln

SRC = Path(kiln.__file__).resolve().parent

#: Every background sender: the function that does the sending.
SENDERS = {
    "outcome_courier.push_soon": "push_owed",
    "machine_repair_courier.push_soon": "sync",
}
#: Background work that loses nothing when one is already on its way.
NOT_SENDERS = {
    "_pro_printer_checkin_bridge.ask_soon":
        "a question for one printer, asked again at its next ending; it carries no result",
    "auto_record_hook._name_failure_soon":
        "a read, with a thread of its own for each print that stopped, so none waits behind another",
    "print_keeping._refresh_soon": "a read, with a thread of its own each time",
    "print_links.link_soon": "a thread of its own each time, which waits for the one before it",
}


def test_every_background_sender_is_known():
    found = set()
    for path in SRC.rglob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.endswith("_soon"):
                found.add(".".join((*path.relative_to(SRC).with_suffix("").parts, node.name)))
    assert found == set(SENDERS) | set(NOT_SENDERS), (
        "a new background sender must send again what it is offered while it is sending: "
        "add it to SENDERS, or to NOT_SENDERS with why nothing is lost"
    )


@pytest.mark.parametrize("sender", sorted(SENDERS))
def test_what_is_offered_while_sending_is_sent_after(monkeypatch, sender):
    module_name, offer = sender.rsplit(".", 1)
    module = importlib.import_module(f"kiln.{module_name}")
    monkeypatch.setenv(module.TEST_OPT_IN_ENV, "1")
    monkeypatch.setattr(module, "_GATHER_S", 0.01)
    on_the_wire, let_go, sends = threading.Event(), threading.Event(), []

    def slow(**_):
        sends.append(1)
        on_the_wire.set()
        let_go.wait(5)
        return {}

    monkeypatch.setattr(module, SENDERS[sender], slow)
    getattr(module, offer)()
    assert on_the_wire.wait(5)
    getattr(module, offer)()
    let_go.set()
    end = time.monotonic() + 5
    while time.monotonic() < end and not (len(sends) == 2 and module._timer is None):
        time.sleep(0.01)
    assert len(sends) == 2
